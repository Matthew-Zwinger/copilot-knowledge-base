"""Turn Copilot CLI hook payloads into rows."""

import hashlib
import json
import re
from datetime import UTC, datetime
from typing import Any

from psycopg import AsyncConnection
from psycopg.types.json import Jsonb

from kb.config import settings
from kb.paths import extract_paths, majority_repo, repo_for, sha256_of
from kb.redact import is_sensitive_path, mentions_sensitive_file, redact, redact_json

EVENTS = ("sessionStart", "userPromptSubmitted", "postToolUse", "postToolUseFailure", "sessionEnd")
SHELL_TOOLS = ("powershell", "bash", "shell", "read_powershell", "write_powershell")
SENSITIVE_OMITTED = "[omitted: references a sensitive file]"
# Results from these tools are attacker-controllable web content; keep the call, drop the text.
# Issue/PR/space text is written by third parties too, so it gets the same treatment.
UNTRUSTED_TOOLS = (
    "web_fetch",
    "web_search",
    "issue_read",
    "pull_request_read",
    "list_issues",
    "search_issues",
    "list_pull_requests",
    "search_pull_requests",
    "get_copilot_space",
)
UNTRUSTED_OMITTED = "[omitted: untrusted external content]"


def _is_untrusted(tool_name: str) -> bool:
    return tool_name.rsplit("-", 1)[-1] in UNTRUSTED_TOOLS


def _is_sensitive(tool_name: str, raw_args: Any, paths: list[str]) -> bool:
    return any(is_sensitive_path(p) for p in paths) or (
        tool_name in SHELL_TOOLS
        and isinstance(raw_args, dict)
        and any(isinstance(v, str) and mentions_sensitive_file(v) for v in raw_args.values())
    )


def sanitize_payload(event: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Scrub a raw hook payload before it is queued or spooled, so secrets never touch disk."""
    if event in ("postToolUse", "postToolUseFailure"):
        tool_name = str(payload.get("toolName") or "")
        raw_args = payload.get("toolArgs")
        omitted = None
        if _is_sensitive(tool_name, raw_args, extract_paths(raw_args)):
            omitted = SENSITIVE_OMITTED
        elif _is_untrusted(tool_name):
            omitted = UNTRUSTED_OMITTED
        if omitted:
            payload = {**payload, "toolResult": {"textResultForLlm": omitted}}
    return redact_json(payload)


def _ts(payload: dict[str, Any]) -> datetime:
    ms = payload.get("timestamp")
    if isinstance(ms, int | float):
        return datetime.fromtimestamp(ms / 1000, tz=UTC)
    return datetime.now(tz=UTC)


def _truncate(text: str | None, limit: int) -> str | None:
    if text is None or len(text) <= limit:
        return text
    return text[:limit] + f"\n…[truncated {len(text) - limit} chars]"


def parse_tool_event(event: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Build a redacted tool_events row from a postToolUse / postToolUseFailure payload."""
    tool_name = str(payload.get("toolName") or "unknown")
    raw_args = payload.get("toolArgs")
    args = redact_json(raw_args) if raw_args is not None else None
    paths = extract_paths(raw_args)
    args_text = _truncate(json.dumps(args, ensure_ascii=False) if args is not None else None, settings.args_max_chars)

    result = None
    tool_result = payload.get("toolResult")
    if isinstance(tool_result, dict):
        result = tool_result.get("textResultForLlm")
        if result is None and tool_result:
            result = json.dumps(tool_result, ensure_ascii=False)
    elif tool_result is not None:
        result = str(tool_result)

    sensitive = _is_sensitive(tool_name, raw_args, paths)
    if sensitive:
        result = SENSITIVE_OMITTED
    elif _is_untrusted(tool_name):
        result = UNTRUSTED_OMITTED
    limit = 500 if "kb_" in tool_name else settings.result_max_chars
    cwd = payload.get("cwd")
    repo = next((r for r in (repo_for(p) for p in paths) if r), None) or repo_for(cwd)
    session_id = payload.get("sessionId") or "unknown"
    # Without a call id, a content hash keeps replays of the same event idempotent.
    call_id = (
        payload.get("toolCallId")
        or "h:"
        + hashlib.sha1(f"{session_id}|{tool_name}|{payload.get('timestamp')}|{args_text}".encode()).hexdigest()[:24]
    )
    return {
        "session_id": session_id,
        "tool_call_id": call_id,
        "tool_name": tool_name,
        "args": Jsonb(args) if args is not None else None,
        "args_text": args_text,
        "result_excerpt": _truncate(redact(result), limit),
        "success": event == "postToolUse",
        "error": _truncate(redact(payload.get("error") if isinstance(payload.get("error"), str) else None), 2000),
        "cwd": cwd,
        "repo": repo,
        "paths": paths,
        "created_at": _ts(payload),
    }


def _first_line(text: str, limit: int = 150) -> str:
    for line in text.splitlines():
        line = re.sub(r"^[#>*\-\s]+|[*`_]+", "", line).strip()
        if line and line.lower().rstrip(":") not in ("summary", "done", "changes"):
            return line[:limit]
    return text.strip()[:limit] or "untitled"


def _short_title(text: str, limit: int = 80) -> str:
    line = _first_line(text, 1000)
    if len(line) <= limit:
        return line
    cut = line[:limit].rsplit(" ", 1)[0] or line[:limit]
    return cut.rstrip(" ,;:.") + "…"


_KB_READ_TOOLS = ("kb_search", "kb_get", "kb_file", "kb_recent", "kb_sql")


async def _upsert_session(conn: AsyncConnection, payload: dict[str, Any]) -> None:
    cwd = payload.get("cwd")
    await conn.execute(
        """
        INSERT INTO sessions (id, cwd, repo, started_at, last_seen_at) VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (id) DO UPDATE SET last_seen_at = GREATEST(sessions.last_seen_at, EXCLUDED.last_seen_at),
            cwd = coalesce(sessions.cwd, EXCLUDED.cwd), repo = coalesce(sessions.repo, EXCLUDED.repo)
        """,
        (payload.get("sessionId") or "unknown", cwd, repo_for(cwd), _ts(payload), _ts(payload)),
    )


async def _session_repo(conn: AsyncConnection, session_id: str) -> str | None:
    cur = await conn.execute(
        """
        SELECT coalesce(
            (SELECT repo FROM sessions WHERE id = %(s)s),
            (SELECT repo FROM tool_events WHERE session_id = %(s)s AND repo IS NOT NULL
             GROUP BY repo ORDER BY count(*) DESC LIMIT 1)) AS repo
        """,
        {"s": session_id},
    )
    row = await cur.fetchone()
    return row["repo"] if row else None


async def _session_edited_paths(conn: AsyncConnection, session_id: str) -> list[str]:
    cur = await conn.execute(
        """
        SELECT DISTINCT unnest(paths) AS p FROM tool_events
        WHERE session_id = %s AND tool_name IN ('edit', 'create', 'apply_patch') AND success
        LIMIT 30
        """,
        (session_id,),
    )
    return [r["p"] for r in await cur.fetchall()]


async def replace_knowledge_files(
    conn: AsyncConnection, kid: int, paths: list[str], as_of: datetime | None = None, hash_files: bool = True
) -> None:
    await conn.execute("DELETE FROM knowledge_files WHERE knowledge_id = %s", (kid,))
    as_of = as_of or datetime.now(tz=UTC)
    for p in paths:
        await conn.execute(
            "INSERT INTO knowledge_files (knowledge_id, path, sha256, as_of) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (kid, p, sha256_of(p) if hash_files else None, as_of),
        )


async def upsert_knowledge(conn: AsyncConnection, entry: dict[str, Any]) -> tuple[int | None, str]:
    """Insert or update a knowledge row keyed by (kind, repo, lower(title)). Returns (id, action).

    Optional entry keys: as_of (when the paths were observed, default now), hash_files (default True; False when
    the files may have changed since, e.g. backfilled history, so staleness falls back to mtime) and protect
    (True: never overwrite a row whose source differs, i.e. one a person has edited; returns (None, "skipped")).
    """
    paths = list(dict.fromkeys(entry.get("paths") or []))
    row = {
        "kind": entry.get("kind", "fact"),
        "title": redact(entry["title"].strip())[:300],
        "body": redact(entry["body"].strip()),
        "repo": entry.get("repo") or majority_repo(paths),
        "paths": paths,
        "symbols": [redact(x) for x in dict.fromkeys(entry.get("symbols") or [])],
        "tags": [redact(x) for x in dict.fromkeys(entry.get("tags") or [])],
        "confidence": entry.get("confidence", "medium"),
        "source": entry.get("source", "manual"),
        "source_session": entry.get("source_session"),
    }
    guard = "WHERE knowledge.source = EXCLUDED.source" if entry.get("protect") else ""
    cur = await conn.execute(
        f"""
        INSERT INTO knowledge (kind, title, body, repo, paths, symbols, tags, confidence, source, source_session)
        VALUES (%(kind)s, %(title)s, %(body)s, %(repo)s, %(paths)s, %(symbols)s, %(tags)s, %(confidence)s,
                %(source)s, %(source_session)s)
        ON CONFLICT (kind, coalesce(repo, ''), lower(title)) DO UPDATE SET
            body = EXCLUDED.body, paths = EXCLUDED.paths, symbols = EXCLUDED.symbols, tags = EXCLUDED.tags,
            confidence = EXCLUDED.confidence, source = EXCLUDED.source,
            source_session = coalesce(EXCLUDED.source_session,
            knowledge.source_session), stale = false, updated_at = now()
        {guard}
        RETURNING id, (xmax = 0) AS inserted
        """,  # noqa: S608 - guard is a constant
        row,
    )
    result = await cur.fetchone()
    if result is None:
        return None, "skipped"
    await replace_knowledge_files(conn, result["id"], paths, entry.get("as_of"), entry.get("hash_files", True))
    return result["id"], "created" if result["inserted"] else "updated"


async def _derive_knowledge(conn: AsyncConnection, row: dict[str, Any], raw_args: Any) -> None:
    """Promote some tool calls into curated knowledge automatically."""
    if not row["success"] or not isinstance(raw_args, dict):
        return
    sid = row["session_id"]
    name = row["tool_name"]
    if name == "task_complete" and isinstance(raw_args.get("summary"), str) and raw_args["summary"].strip():
        summary = raw_args["summary"]
        edited = await _session_edited_paths(conn, sid)
        repo = majority_repo(edited) or row["repo"] or await _session_repo(conn, sid)
        await upsert_knowledge(
            conn,
            {
                "kind": "task_summary",
                "title": f"{_short_title(summary)} ({sid[:8]})",
                "body": summary,
                "repo": repo,
                "paths": edited,
                "tags": ["task"],
                "source": "task_complete",
                "source_session": sid,
            },
        )
        await conn.execute("UPDATE sessions SET summary = %s WHERE id = %s", (redact(summary)[:4000], sid))
    elif name == "store_memory" and isinstance(raw_args.get("fact"), str):
        subject = str(raw_args.get("subject") or "memory")
        body = raw_args["fact"]
        if raw_args.get("reason"):
            body += f"\n\nReason: {raw_args['reason']}"
        if raw_args.get("citations"):
            body += f"\n\nCitations: {raw_args['citations']}"
        await upsert_knowledge(
            conn,
            {
                "kind": "fact",
                "title": f"{subject}: {raw_args['fact'][:150]}",
                "body": body,
                "repo": row["repo"] or await _session_repo(conn, sid),
                "tags": [subject, "memory"],
                "confidence": "medium",
                "source": "store_memory",
                "source_session": sid,
            },
        )
    elif name.endswith("kb_save") and row["result_excerpt"]:
        m = re.search(r'"id"\s*:\s*(\d+)', row["result_excerpt"])
        if m:
            await conn.execute(
                "UPDATE knowledge SET source_session = %s WHERE id = %s AND source_session IS NULL",
                (sid, int(m.group(1))),
            )


async def ingest(conn: AsyncConnection, event: str, payload: dict[str, Any]) -> None:
    sid = payload.get("sessionId") or "unknown"
    await _upsert_session(conn, payload)
    if event == "sessionStart":
        await conn.execute(
            "UPDATE sessions SET source = %s, initial_prompt = coalesce(%s, initial_prompt), "
            "started_at = LEAST(started_at, %s) "
            "WHERE id = %s",
            (payload.get("source"), redact(payload.get("initialPrompt")), _ts(payload), sid),
        )
    elif event == "userPromptSubmitted" and payload.get("prompt"):
        cwd = payload.get("cwd")
        await conn.execute(
            "INSERT INTO prompts (session_id, cwd, repo, prompt, created_at) VALUES (%s, %s, %s, %s, %s) "
            "ON CONFLICT DO NOTHING",
            (sid, cwd, repo_for(cwd), redact(payload["prompt"]), _ts(payload)),
        )
    elif event in ("postToolUse", "postToolUseFailure"):
        if str(payload.get("toolName") or "").rsplit("-", 1)[-1] in _KB_READ_TOOLS:
            return  # the KB's own lookups are noise; kb_save/kb_update still record provenance
        row = parse_tool_event(event, payload)
        cur = await conn.execute(
            """
            INSERT INTO tool_events (session_id, tool_call_id, tool_name, args, args_text, result_excerpt, success,
                                     error, cwd, repo, paths, created_at)
            VALUES (%(session_id)s, %(tool_call_id)s, %(tool_name)s, %(args)s, %(args_text)s, %(result_excerpt)s,
                    %(success)s, %(error)s, %(cwd)s, %(repo)s, %(paths)s, %(created_at)s)
            ON CONFLICT (session_id, tool_call_id) DO NOTHING
            RETURNING id
            """,
            row,
        )
        inserted = await cur.fetchone() is not None
        if row["repo"]:
            # Sessions started outside a repo (e.g. a workspace root) take the first repo they touch.
            await conn.execute(
                "UPDATE sessions SET repo = %s WHERE id = %s AND repo IS NULL", (row["repo"], row["session_id"])
            )
        if inserted:  # a replayed event must not re-run derivation and overwrite newer knowledge
            await _derive_knowledge(conn, row, payload.get("toolArgs"))
    elif event == "sessionEnd":
        await conn.execute(
            "UPDATE sessions SET ended_at = %s, end_reason = %s WHERE id = %s",
            (_ts(payload), payload.get("reason"), sid),
        )
