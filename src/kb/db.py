import asyncio
import hashlib
import hmac
import logging
from importlib import resources

from psycopg import AsyncConnection, sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from kb.config import settings

log = logging.getLogger(__name__)

_pool: AsyncConnectionPool | None = None
_reader: AsyncConnectionPool | None = None
_reader_dsn: str | None = None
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


async def setup_reader(conn: AsyncConnection) -> None:
    """Give kb_reader a password derived from the DSN, so concurrent API processes agree on it."""
    global _reader_dsn
    password = hmac.new(settings.database_url.encode(), b"kb_reader", hashlib.sha256).hexdigest()
    await conn.execute(
        sql.SQL("ALTER ROLE kb_reader WITH LOGIN PASSWORD {} CONNECTION LIMIT 4").format(sql.Literal(password))
    )
    _reader_dsn = make_conninfo(settings.database_url, user="kb_reader", password=password)


async def reader_pool() -> AsyncConnectionPool:
    """Pool of connections authenticated as kb_reader: SELECT-only grants, read-only by default."""
    global _reader
    if _reader is None:
        if _reader_dsn is None:
            raise RuntimeError("reader role not initialised")
        async with _lock:
            if _reader is None:
                p = AsyncConnectionPool(
                    _reader_dsn,
                    min_size=0,
                    max_size=3,
                    open=False,
                    kwargs={"row_factory": dict_row, "autocommit": True},
                )
                await p.open(wait=False)
                _reader = p
    return _reader


async def close() -> None:
    global _pool, _reader
    if _reader is not None:
        await _reader.close()
        _reader = None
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
