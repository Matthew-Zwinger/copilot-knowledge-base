"""Import history from Copilot CLI's local session store (~/.copilot/session-store.db) into the KB.

Run on the host:  uv run python scripts/backfill.py
Reads KB connection settings from .env (connects to 127.0.0.1:KB_DB_PORT). Safe to re-run.
"""

import asyncio
import os
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

from psycopg import AsyncConnection
from psycopg.rows import dict_row

from kb.ingest import upsert_knowledge
from kb.paths import is_absolute, majority_repo, repo_for
from kb.redact import redact

ROOT = Path(__file__).resolve().parent.parent


def _env() -> dict[str, str]:
    env = {}
    for line in (ROOT / ".env").read_text().splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _repo(repository: str | None, cwd: str | None) -> str | None:
    if repository:
        return repository.rsplit("/", 1)[-1]
    return repo_for(cwd)


def open_store() -> sqlite3.Connection:
    store = Path(os.environ.get("COPILOT_HOME", Path.home() / ".copilot")) / "session-store.db"
    src = sqlite3.connect(f"file:{store}?mode=ro", uri=True)
    src.row_factory = sqlite3.Row
    return src


def db_url() -> str:
    env = _env()
    return f"postgresql://kb:{env['KB_DB_PASSWORD']}@127.0.0.1:{env.get('KB_DB_PORT', '5433')}/copilot_kb"


def session_files(src: sqlite3.Connection) -> dict[str, list[str]]:
    files: dict[str, list[str]] = {}
    for f in src.execute("SELECT session_id, file_path FROM session_files"):
        files.setdefault(f["session_id"], []).append(f["file_path"])
    return files


def checkpoint_paths(files: dict[str, list[str]], sid: str) -> list[str]:
    return [p for p in files.get(sid, []) if is_absolute(p)][:30]


def session_repos(src: sqlite3.Connection, files: dict[str, list[str]]) -> dict[str, str | None]:
    """Repo per session: its git repo, else the repo most of its files are in (for non-repo start folders)."""
    return {
        s["id"]: _repo(s["repository"], s["cwd"])
        or majority_repo([p for p in files.get(s["id"], []) if is_absolute(p)])
        for s in src.execute("SELECT id, cwd, repository FROM sessions")
    }


def checkpoint_repo(paths: list[str], sid: str, repos: dict[str, str | None]) -> str | None:
    return majority_repo(paths) or repos.get(sid)


async def main() -> None:
    src = open_store()
    counts = dict.fromkeys(("sessions", "prompts", "checkpoints", "files"), 0)
    async with await AsyncConnection.connect(db_url(), row_factory=dict_row, autocommit=True) as conn:
        files = session_files(src)
        counts["files"] = sum(len(v) for v in files.values())
        repos = session_repos(src, files)
        sessions = src.execute("SELECT id, cwd, repository, summary, created_at, updated_at FROM sessions").fetchall()
        for s in sessions:
            await conn.execute(
                """
                INSERT INTO sessions (id, cwd, repo, source, summary, started_at, last_seen_at)
                VALUES (%s, %s, %s, 'backfill', %s, coalesce(%s, now()), coalesce(%s, now()))
                ON CONFLICT (id) DO UPDATE SET summary = coalesce(sessions.summary, EXCLUDED.summary),
                    repo = coalesce(sessions.repo, EXCLUDED.repo)
                """,
                (s["id"], s["cwd"], repos[s["id"]], redact(s["summary"]), _ts(s["created_at"]), _ts(s["updated_at"])),
            )
            counts["sessions"] += 1

        for t in src.execute(
            "SELECT session_id, user_message, timestamp FROM turns WHERE coalesce(user_message, '') <> ''"
        ):
            cur = await conn.execute(
                "INSERT INTO prompts (session_id, repo, prompt, created_at) VALUES (%s, %s, %s, coalesce(%s, now())) "
                "ON CONFLICT DO NOTHING",
                (t["session_id"], repos.get(t["session_id"]), redact(t["user_message"][:20000]), _ts(t["timestamp"])),
            )
            counts["prompts"] += cur.rowcount

        cols = {r[1] for r in src.execute("PRAGMA table_info(checkpoints)")}
        wanted = [
            c for c in ("overview", "work_done", "technical_details", "important_files", "next_steps") if c in cols
        ]
        created = ", created_at" if "created_at" in cols else ", NULL AS created_at"
        for c in src.execute(
            f"SELECT session_id, checkpoint_number, title, {', '.join(wanted)}{created} FROM checkpoints"
        ):
            parts = [f"## {col.replace('_', ' ').title()}\n{c[col]}" for col in wanted if c[col]]
            if not parts:
                continue
            sid = c["session_id"]
            paths = checkpoint_paths(files, sid)
            async with conn.transaction():  # the entry and its file rows land together or not at all
                await upsert_knowledge(
                    conn,
                    {
                        "kind": "session_checkpoint",
                        "title": f"{c['title'] or 'Checkpoint'} ({sid[:8]} #{c['checkpoint_number']})",
                        "body": "\n\n".join(parts),
                        "repo": checkpoint_repo(paths, sid, repos),
                        "paths": paths,
                        "tags": ["checkpoint", "backfill"],
                        "source": "backfill",
                        "source_session": sid,
                        "confidence": "low",
                        # The files may have changed between the checkpoint and now: judge staleness by mtime.
                        "hash_files": False,
                        "protect": True,  # never overwrite an entry a person has edited
                        "as_of": _ts(c["created_at"]),
                    },
                )
            counts["checkpoints"] += 1
    print(counts)


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main())
