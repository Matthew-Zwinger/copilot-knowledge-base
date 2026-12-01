"""ASGI app: Copilot hook ingestion (/hook/{event}) + MCP server (/mcp)."""

import asyncio
import hmac
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import psycopg
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from psycopg_pool import PoolTimeout
from starlette.requests import Request
from starlette.responses import JSONResponse

from kb import db, embed
from kb.config import settings
from kb.ingest import EVENTS, ingest, sanitize_payload
from kb.redact import redact
from kb.tools import ALL_TOOLS, INSTRUCTIONS

log = logging.getLogger("kb")

LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")

mcp = MCPServer("knowledge-base", instructions=INSTRUCTIONS)
for _tool in ALL_TOOLS:
    mcp.tool()(_tool)

# Transient failures leave an event queued; only events the database actively rejects count toward dead-letter.
TRANSIENT = (psycopg.OperationalError, PoolTimeout, TimeoutError, ConnectionError)
_ready = False


def _spool_dir() -> Path:
    settings.spool_dir.mkdir(parents=True, exist_ok=True)
    return settings.spool_dir


def _append(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")
        f.flush()
        os.fsync(f.fileno())


def _queued_bytes() -> int:
    d = _spool_dir()
    return sum(f.stat().st_size for f in (d / "pending.jsonl", *d.glob("processing-*.jsonl")) if f.exists())


def spool_event(event: str, payload: dict[str, Any]) -> bool:
    """Durably append a sanitized event before it is acknowledged. False when it cannot be stored."""
    try:
        path = _spool_dir() / "pending.jsonl"
        if event in ("postToolUse", "postToolUseFailure") and not payload.get("toolCallId"):
            # Fixed at spool time, so a replay of this event dedupes but a distinct identical call does not.
            payload = {**payload, "toolCallId": "k:" + uuid.uuid4().hex}
        if _queued_bytes() > settings.spool_max_bytes:
            log.error("spool is over %d bytes; rejecting %s event", settings.spool_max_bytes, event)
            return False
        _append(path, json.dumps({"event": event, "payload": payload, "attempts": 0}))
        return True
    except OSError:
        log.exception("could not spool %s event", event)
        return False


async def _ingest_one(event: str, payload: dict[str, Any]) -> None:
    async with (await db.pool()).connection() as conn, conn.transaction():
        await ingest(conn, event, payload)


def _rewrite(batch: Path, lines: list[str]) -> None:
    """Atomically replace a batch file with the lines still to do (delete it when none are left)."""
    if not lines:
        batch.unlink(missing_ok=True)
        return
    tmp = batch.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, batch)


async def drain_spool() -> tuple[int, bool]:
    """Ingest spooled events in order. Returns (ingested, healthy); unhealthy means back off and retry."""
    spool = _spool_dir()
    pending = spool / "pending.jsonl"
    if pending.exists() and pending.stat().st_size > 0:
        pending.rename(spool / f"processing-{time.time_ns()}.jsonl")
    dead_letter = spool / "dead-letter.jsonl"
    done, healthy = 0, True
    for batch in sorted(spool.glob("processing-*.jsonl")):
        lines = batch.read_text(encoding="utf-8").splitlines()
        keep: list[str] = []
        for i, line in enumerate(lines):
            try:
                item = json.loads(line)
                event, payload = item["event"], sanitize_payload(item["event"], item["payload"])
            except (json.JSONDecodeError, KeyError, TypeError):
                log.error("unreadable spool line moved to dead-letter")
                _append(dead_letter, redact(line) or "")
                continue
            try:
                await _ingest_one(event, payload)
                done += 1
            except TRANSIENT as e:
                log.warning("database unavailable (%s); keeping %d spooled events", e, len(lines) - i)
                keep.extend(lines[i:])
                healthy = False
                break
            except Exception:
                attempts = int(item.get("attempts", 0)) + 1
                entry = json.dumps({"event": event, "payload": payload, "attempts": attempts})
                if attempts >= settings.spool_max_attempts:
                    log.exception("spooled %s event rejected %d times; moved to dead-letter", event, attempts)
                    _append(dead_letter, entry)
                else:
                    # Keep order: later events may depend on this one, so retry it before them.
                    keep.append(entry)
                    keep.extend(lines[i + 1 :])
                    healthy = False
                    break
        _rewrite(batch, keep)
        if not healthy:
            break
    return done, healthy


async def _drainer() -> None:
    while True:
        delay = 1
        if _ready:
            try:
                n, healthy = await drain_spool()
                if n:
                    log.info("ingested %d spooled events", n)
                delay = 1 if healthy else 10
            except Exception:
                log.exception("spool drain failed")
                delay = 10
        await asyncio.sleep(delay)


async def _maintenance() -> None:
    while True:
        await asyncio.sleep(60)
        if not _ready:
            continue
        try:
            async with (await db.pool()).connection() as conn:
                await conn.execute(
                    "DELETE FROM tool_events WHERE created_at < now() - make_interval(days => %s)",
                    (settings.retention_days,),
                )
                if settings.prompt_retention_days > 0:
                    days = (settings.prompt_retention_days,)
                    await conn.execute("DELETE FROM prompts WHERE created_at < now() - make_interval(days => %s)", days)
                    await conn.execute(
                        "UPDATE sessions SET initial_prompt = NULL, summary = NULL WHERE (initial_prompt IS NOT NULL"
                        " OR summary IS NOT NULL) AND last_seen_at < now() - make_interval(days => %s)",
                        days,
                    )
        except Exception:
            log.exception("maintenance failed")


async def _init_db() -> None:
    """Retry migrations and reader setup until the database is up; hooks are accepted (spooled) meanwhile."""
    global _ready
    delay = 2
    while True:
        try:
            async with (await db.pool()).connection() as conn:
                applied = await db.migrate(conn)
                await db.setup_reader(conn)
            log.info("database ready; applied migrations: %s", applied or "none")
            _ready = True
            return
        except Exception as e:
            log.warning("database not ready (%s); retrying in %ds", e, delay)
            await db.close()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)


async def _embedder() -> None:
    """Embed new or edited knowledge and prompts in the background; never blocks hooks or the spool."""
    if not settings.embeddings:
        return
    while True:
        delay = 5
        if _ready:
            try:
                await embed.ensure_loaded()
                async with (await db.pool()).connection() as conn:
                    n = await embed.embed_pending(conn)
                if n:
                    delay = 0.5
                embed.status = "ready"
            except Exception:
                embed.status = "unavailable"
                log.exception("embedding failed; retrying in 60s")
                delay = 60
        await asyncio.sleep(delay)


async def _startup() -> list[asyncio.Task]:
    return [asyncio.create_task(t) for t in (_init_db(), _drainer(), _maintenance(), _embedder())]


def _is_local(request: Request) -> bool:
    host = (request.headers.get("host") or "").rsplit(":", 1)[0]
    return host in LOCAL_HOSTS and request.headers.get("origin") is None


def _token_ok(presented: str | None) -> bool:
    if not settings.token:
        return True
    return presented is not None and hmac.compare_digest(presented.encode(), settings.token.encode())


async def _hook(request: Request, event: str, token: str | None) -> JSONResponse:
    if not _is_local(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if not _token_ok(token):
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    if event not in EVENTS:
        return JSONResponse({}, status_code=200)
    if not (request.headers.get("content-type") or "").startswith("application/json"):
        return JSONResponse({"error": "expected application/json"}, status_code=415)
    if int(request.headers.get("content-length") or 0) > settings.max_body_bytes:
        return JSONResponse({"error": "payload too large"}, status_code=413)
    body = await request.body()
    if len(body) > settings.max_body_bytes:
        return JSONResponse({"error": "payload too large"}, status_code=413)
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JSONResponse({"error": "invalid json"}, status_code=400)
    if isinstance(payload, dict) and not spool_event(event, sanitize_payload(event, payload)):
        return JSONResponse({"error": "spool unavailable"}, status_code=503)
    # Empty object: never alter the tool result or block the session.
    return JSONResponse({})


@mcp.custom_route("/hook/{token}/{event}", methods=["POST"])
async def hook(request: Request) -> JSONResponse:
    return await _hook(request, request.path_params["event"], request.path_params["token"])


@mcp.custom_route("/hook/{event}", methods=["POST"])
async def legacy_hook(request: Request) -> JSONResponse:
    """Token-less hook URL, accepted only when KB_TOKEN is unset."""
    return await _hook(request, request.path_params["event"], None)


def _spool_stats() -> dict[str, int]:
    d = settings.spool_dir
    size = lambda files: sum(f.stat().st_size for f in files if f.exists())  # noqa: E731
    return {
        "spool_bytes": size([d / "pending.jsonl", *d.glob("processing-*.jsonl")]),
        "dead_letter_bytes": size([d / "dead-letter.jsonl"]),
    }


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    try:
        async with (await db.pool()).connection() as conn:
            cur = await conn.execute(
                "SELECT (SELECT count(*) FROM knowledge) AS knowledge, (SELECT count(*) FROM tool_events) AS "
                "tool_events, (SELECT count(*) FROM sessions) AS sessions, "
                "(SELECT count(*) FROM knowledge WHERE embedding IS NULL) AS knowledge_unembedded"
            )
            counts = await cur.fetchone()
            return JSONResponse(
                {"status": "ok", "ready": _ready, "embeddings": embed.status, **_spool_stats(), **counts}
            )
    except Exception as e:
        return JSONResponse({"status": "degraded", "error": str(e), **_spool_stats()}, status_code=503)


class _McpTokenAuth:
    """Require `Authorization: Bearer <KB_TOKEN>` on /mcp (hooks carry the token in their path)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope["path"].startswith("/mcp") and settings.token:
            auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
            scheme, _, presented = auth.partition(" ")
            if scheme.lower() != "bearer" or not _token_ok(presented.strip()):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self.app(scope, receive, send)


def create_app():
    if not settings.token:
        log.warning("KB_TOKEN is not set: /hook and /mcp accept any local caller")
    app = mcp.streamable_http_app(
        json_response=True,
        stateless_http=True,
        host="0.0.0.0",
        transport_security=TransportSecuritySettings(
            allowed_hosts=["127.0.0.1:*", "localhost:*", "127.0.0.1", "localhost"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*"],
        ),
    )
    inner = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(a):
        tasks = await _startup()
        try:
            async with inner(a) as state:
                yield state
        finally:
            for t in tasks:
                t.cancel()
            await db.close()

    app.router.lifespan_context = lifespan
    return _McpTokenAuth(app)
