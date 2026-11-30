import asyncio
import logging
from importlib import resources

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from kb.config import settings

log = logging.getLogger(__name__)

_pool: AsyncConnectionPool | None = None
_lock = asyncio.Lock()


async def pool() -> AsyncConnectionPool:
    global _pool
    if _pool is None:
        async with _lock:
            if _pool is None:
                p = AsyncConnectionPool(
                    settings.database_url,
                    min_size=1,
                    max_size=8,
                    open=False,
                    kwargs={"row_factory": dict_row, "autocommit": True},
                )
                await p.open(wait=True, timeout=15)
                _pool = p
    return _pool


async def close() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def migrate(conn: AsyncConnection) -> list[str]:
    """Apply any migrations in kb/migrations that have not been applied yet."""
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz DEFAULT now())"
    )
    cur = await conn.execute("SELECT name FROM schema_migrations")
    done = {r["name"] if isinstance(r, dict) else r[0] for r in await cur.fetchall()}
    files = sorted(
        (f for f in resources.files("kb.migrations").iterdir() if f.name.endswith(".sql")), key=lambda f: f.name
    )
    applied = []
    for f in files:
        if f.name in done:
            continue
        async with conn.transaction():
            await conn.execute(f.read_text(encoding="utf-8"))
            await conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (f.name,))
        applied.append(f.name)
        log.info("applied migration %s", f.name)
    return applied
