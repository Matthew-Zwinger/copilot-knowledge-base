"""Embed every knowledge/prompt row that has no (or an outdated) embedding. Idempotent and resumable.

Usage: KB_DATABASE_URL=... uv run python scripts/embed_backfill.py
(The running API also does this in the background; use this to drain a large backlog in one go.)
"""

import asyncio
import os

import psycopg
from psycopg.rows import dict_row

from kb import embed


async def main() -> None:
    url = os.environ["KB_DATABASE_URL"]
    total = 0
    async with await psycopg.AsyncConnection.connect(url, row_factory=dict_row, autocommit=True) as conn:
        while n := await embed.embed_pending(conn, batch=32):
            total += n
            print(f"embedded {total} rows", flush=True)
    print(f"done: {total} rows embedded")


if __name__ == "__main__":
    asyncio.run(main())
