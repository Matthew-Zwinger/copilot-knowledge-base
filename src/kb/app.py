"""ASGI app: Copilot hook ingestion (/hook/{event}) + MCP server (/mcp)."""

import asyncio
import contextlib
import json
import logging
from contextlib import asynccontextmanager
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import JSONResponse

from kb import db
from kb.config import settings
from kb.ingest import EVENTS, ingest
from kb.tools import ALL_TOOLS, INSTRUCTIONS

log = logging.getLogger("kb")

LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")

mcp = MCPServer("knowledge-base", instructions=INSTRUCTIONS)
for _tool in ALL_TOOLS:
    mcp.tool()(_tool)

_queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(maxsize=10_000)
_spool_lock = asyncio.Lock()


def _spool_file():
    settings.spool_dir.mkdir(parents=True, exist_ok=True)
    return settings.spool_dir / "pending.jsonl"


async def _spool(event: str, payload: dict[str, Any]) -> None:
    async with _spool_lock:
        with _spool_file().open("a", encoding="utf-8") as f:
            f.write(json.dumps({"event": event, "payload": payload}) + "\n")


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
    async with _spool_lock:
        path = _spool_file()
        if not path.exists() or path.stat().st_size == 0:
            return 0
        lines = path.read_text(encoding="utf-8").splitlines()
        path.unlink()
    remaining, done = [], 0
    for line in lines:
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        try:
            await _ingest_one(item["event"], item["payload"])
            done += 1
        except Exception:
            remaining.append(line)
    if remaining:
        async with _spool_lock:
            with _spool_file().open("a", encoding="utf-8") as f:
                f.write("\n".join(remaining) + "\n")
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
        except Exception:
            log.exception("maintenance failed")
        await asyncio.sleep(60)


async def _startup() -> list[asyncio.Task]:
    for attempt in range(30):
        try:
            async with (await db.pool()).connection() as conn:
                applied = await db.migrate(conn)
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


@mcp.custom_route("/hook/{event}", methods=["POST"])
async def hook(request: Request) -> JSONResponse:
    event = request.path_params["event"]
    if not _is_local(request):
        return JSONResponse({"error": "forbidden"}, status_code=403)
    if event not in EVENTS:
        return JSONResponse({}, status_code=200)
    if not (request.headers.get("content-type") or "").startswith("application/json"):
        return JSONResponse({"error": "expected application/json"}, status_code=415)
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return JSONResponse({"error": "invalid json"}, status_code=400)
    if isinstance(payload, dict):
        try:
            _queue.put_nowait((event, payload))
        except asyncio.QueueFull:
            await _spool(event, payload)
    # Empty object: never alter the tool result or block the session.
    return JSONResponse({})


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


def create_app():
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
    return app
