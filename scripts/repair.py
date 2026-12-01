"""Repair stored data after redaction or attribution rules change. Safe to re-run.

1. Re-applies the current redactor to every stored text column (and tool_events.args), without copying the
   old values into knowledge_history.
2. Re-attributes repos for sessions, prompts and knowledge using the same rules as backfill and ingest,
   so re-running backfill afterwards updates rows in place instead of creating duplicates.

Run on the host after the API has applied its migrations:
    uv run python scripts/repair.py --dry-run
    uv run python scripts/repair.py
"""

import argparse
import asyncio
import sys

import psycopg
from backfill import checkpoint_repo, db_url, open_store, session_files, session_repos
from psycopg import AsyncConnection, sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from kb.paths import majority_repo
from kb.redact import redact, redact_json

TEXT_COLUMNS = [
    ("prompts", "prompt"),
    ("sessions", "initial_prompt"),
    ("sessions", "summary"),
    ("knowledge", "title"),
    ("knowledge", "body"),
    ("knowledge_history", "title"),
    ("knowledge_history", "body"),
    ("tool_events", "args_text"),
    ("tool_events", "result_excerpt"),
    ("tool_events", "error"),
]


async def _update(conn: AsyncConnection, query: sql.Composable, params: tuple) -> bool:
    """Run one UPDATE in a savepoint; False when it would break a unique key (left unchanged)."""
    try:
        async with conn.transaction():
            await conn.execute(query, params)
        return True
    except psycopg.errors.UniqueViolation:
        return False


async def rescrub(conn: AsyncConnection) -> dict[str, int]:
    changed: dict[str, int] = {}
    conflicts: list[int] = []
    for table, column in TEXT_COLUMNS:
        cur = await conn.execute(
            sql.SQL("SELECT id, {c} AS v FROM {t} WHERE {c} IS NOT NULL").format(
                c=sql.Identifier(column), t=sql.Identifier(table)
            )
        )
        update = sql.SQL("UPDATE {t} SET {c} = %s WHERE id = %s").format(
            c=sql.Identifier(column), t=sql.Identifier(table)
        )
        n = 0
        for r in await cur.fetchall():
            new = redact(r["v"])
            if new == r["v"]:
                continue
            if await _update(conn, update, (new, r["id"])):
                n += 1
            elif (table, column) == ("knowledge", "title") and await _update(
                conn, update, (f"{new[:280]} [dup {r['id']}]", r["id"])
            ):
                n += 1
                conflicts.append(r["id"])
        changed[f"{table}.{column}"] = n
    cur = await conn.execute("SELECT id, args FROM tool_events WHERE args IS NOT NULL")
    n = 0
    for r in await cur.fetchall():
        new = redact_json(r["args"])
        if new != r["args"]:
            await conn.execute("UPDATE tool_events SET args = %s WHERE id = %s", (Jsonb(new), r["id"]))
            n += 1
    changed["tool_events.args"] = n
    for table in ("knowledge", "knowledge_history"):
        for column in ("tags", "symbols"):
            cur = await conn.execute(
                sql.SQL("SELECT id, {c} AS v FROM {t}").format(c=sql.Identifier(column), t=sql.Identifier(table))
            )
            for r in await cur.fetchall():
                new = [redact(x) for x in r["v"]]
                if new != r["v"]:
                    await conn.execute(
                        sql.SQL("UPDATE {t} SET {c} = %s WHERE id = %s").format(
                            t=sql.Identifier(table), c=sql.Identifier(column)
                        ),
                        (new, r["id"]),
                    )
                    changed[f"{table}.{column}"] = changed.get(f"{table}.{column}", 0) + 1
    if conflicts:
        print("knowledge titles renamed to avoid a duplicate after redaction:", conflicts)
    return changed


async def reattribute(conn: AsyncConnection) -> dict[str, int]:
    src = open_store()
    files = session_files(src)
    store_repos = session_repos(src, files)
    counts = {"sessions": 0, "prompts": 0, "knowledge": 0, "knowledge_conflicts": 0}

    cur = await conn.execute("SELECT id FROM sessions WHERE repo IS NULL")
    for r in await cur.fetchall():
        repo = store_repos.get(r["id"])
        if not repo:
            c2 = await conn.execute(
                "SELECT repo FROM tool_events WHERE session_id = %s AND repo IS NOT NULL "
                "GROUP BY repo ORDER BY count(*) DESC LIMIT 1",
                (r["id"],),
            )
            row = await c2.fetchone()
            repo = row["repo"] if row else None
        if repo:
            await conn.execute("UPDATE sessions SET repo = %s WHERE id = %s", (repo, r["id"]))
            counts["sessions"] += 1

    cur = await conn.execute(
        "UPDATE prompts p SET repo = s.repo FROM sessions s WHERE s.id = p.session_id AND p.repo IS NULL "
        "AND s.repo IS NOT NULL"
    )
    counts["prompts"] = cur.rowcount

    cur = await conn.execute(
        "SELECT k.id, k.repo, k.paths, k.source, k.source_session, s.repo AS session_repo "
        "FROM knowledge k LEFT JOIN sessions s ON s.id = k.source_session"
    )
    update = sql.SQL("UPDATE knowledge SET repo = %s WHERE id = %s")
    for r in await cur.fetchall():
        if r["source"] == "backfill" and r["source_session"]:
            # Same rule backfill uses, so a later backfill run hits the same (kind, repo, title) key.
            repo = checkpoint_repo(r["paths"], r["source_session"], store_repos)
        elif r["repo"] is None:
            repo = majority_repo(r["paths"]) or r["session_repo"]
        else:
            continue
        if repo and repo != r["repo"]:
            if await _update(conn, update, (repo, r["id"])):
                counts["knowledge"] += 1
            else:
                counts["knowledge_conflicts"] += 1
    return counts


async def main(dry_run: bool) -> None:
    async with await AsyncConnection.connect(db_url(), row_factory=dict_row) as conn:
        try:
            async with conn.transaction():
                await conn.execute("SET LOCAL kb.skip_history = 'on'")
                print("redacted:", await rescrub(conn))
                print("re-attributed:", await reattribute(conn))
                if dry_run:
                    raise psycopg.Rollback()
        finally:
            print("dry run: nothing written" if dry_run else "committed")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="report what would change, then roll back")
    args = parser.parse_args()
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main(args.dry_run))
