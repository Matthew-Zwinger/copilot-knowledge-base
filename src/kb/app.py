"""ASGI app: Copilot hook ingestion (/hook/{event}) + MCP server (/mcp)."""

import asyncio
import contextlib
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from kb import db
from kb.config import settings
from kb.ingest import EVENTS, ingest, sanitize_payload
from kb.redact import redact
from kb.tools import ALL_TOOLS, INSTRUCTIONS

log = logging.getLogger("kb")

LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")

mcp = MCPServer("knowledge-base", instructions=INSTRUCTIONS)
for _tool in ALL_TOOLS:
    mcp.tool()(_tool)

_queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=10_000)
_spool_lock = asyncio.Lock()


def _spool_dir() -> Path:
    settings.spool_dir.mkdir(parents=True, exist_ok=True)
    return settings.spool_dir


def _append(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


async def _spool(event: str, payload: dict[str, Any], attempts: int = 0) -> None:
    """Persist an already-sanitized event for retry; payloads never reach disk unredacted."""
    async with _spool_lock:
        path = _spool_dir() / "pending.jsonl"
        if path.exists() and path.stat().st_size > settings.spool_max_bytes:
            log.error("spool is over %d bytes; dropping %s event", settings.spool_max_bytes, event)
            return
        _append(path, json.dumps({"event": event, "payload": payload, "attempts": attempts}))


async def _ingest_one(event: str, payload: dict[str, Any]) -> None:
    async with (await db.pool()).connection() as conn, conn.transaction():
        await ingest(conn, event, payload)


async def _worker() -> None:
    while True:
        event, payload = await _queue.get()
        try:
            await _ingest_one(event, payload)
        except Exception:
            log.exception("ingest failed for %s; spooling", event)
            await _spool(event, payload)
        finally:
            _queue.task_done()


async def _flush_spool() -> int:
    """Re-ingest spooled events. The batch is renamed first, so a crash re-runs it rather than losing it."""
    async with _spool_lock:
        spool = _spool_dir()
        pending = spool / "pending.jsonl"
        if pending.exists() and pending.stat().st_size > 0:
            pending.rename(spool / f"processing-{time.time_ns()}.jsonl")
        batches = sorted(spool.glob("processing-*.jsonl"))
    dead_letter = settings.spool_dir / "dead-letter.jsonl"
    done = 0
    for batch in batches:
        for line in batch.read_text(encoding="utf-8").splitlines():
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
            except Exception:
                attempts = int(item.get("attempts", 0)) + 1
                if attempts >= settings.spool_max_attempts:
                    log.exception("spooled %s event failed %d times; moved to dead-letter", event, attempts)
                    _append(dead_letter, json.dumps({"event": event, "payload": payload, "attempts": attempts}))
                else:
                    await _spool(event, payload, attempts)
        batch.unlink()
    return done


async def _maintenance() -> None:
    while True:
        try:
            n = await _flush_spool()
            if n:
                log.info("re-ingested %d spooled events", n)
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
        await asyncio.sleep(60)


async def _startup() -> list[asyncio.Task]:
    for attempt in range(30):
        try:
            async with (await db.pool()).connection() as conn:
                applied = await db.migrate(conn)
                await db.setup_reader(conn)
            log.info("database ready; applied migrations: %s", applied or "none")
            break
        except Exception as e:
            log.warning("database not ready (%s), retrying (%d)", e, attempt)
            await db.close()
            await asyncio.sleep(2)
    return [asyncio.create_task(_worker()), asyncio.create_task(_maintenance())]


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
    if isinstance(payload, dict):
        payload = sanitize_payload(event, payload)
        try:
            _queue.put_nowait((event, payload))
        except asyncio.QueueFull:
            await _spool(event, payload)
    # Empty object: never alter the tool result or block the session.
    return JSONResponse({})


@mcp.custom_route("/hook/{token}/{event}", methods=["POST"])
async def hook(request: Request) -> JSONResponse:
    return await _hook(request, request.path_params["event"], request.path_params["token"])


@mcp.custom_route("/hook/{event}", methods=["POST"])
async def legacy_hook(request: Request) -> JSONResponse:
    """Token-less hook URL, accepted only when KB_TOKEN is unset."""
    return await _hook(request, request.path_params["event"], None)


@mcp.custom_route("/health", methods=["GET"])
async def health(_: Request) -> JSONResponse:
    try:
        async with (await db.pool()).connection() as conn:
            cur = await conn.execute(
                "SELECT (SELECT count(*) FROM knowledge) AS knowledge, (SELECT count(*) FROM tool_events) AS "
                "tool_events, (SELECT count(*) FROM sessions) AS sessions"
            )
            counts = await cur.fetchone()
        return JSONResponse({"status": "ok", "queue": _queue.qsize(), **counts})
    except Exception as e:
        return JSONResponse({"status": "degraded", "error": str(e)}, status_code=503)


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
            with contextlib.suppress(Exception):
                await asyncio.wait_for(_queue.join(), timeout=5)
            for t in tasks:
                t.cancel()
            await db.close()

    app.router.lifespan_context = lifespan
    return _McpTokenAuth(app)
