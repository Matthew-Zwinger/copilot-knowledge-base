"""MCP tools exposed to Copilot sessions."""

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import Field

from kb import db
from kb.ingest import upsert_knowledge
from kb.paths import normalize, separator, sha256_of

Kind = Literal[
    "fact",
    "architecture",
    "file_summary",
    "command",
    "gotcha",
    "decision",
    "how_to",
    "task_summary",
    "session_checkpoint",
]

INSTRUCTIONS = """\
Local, persistent knowledge base shared by every Copilot session on this machine.
Before researching code, call kb_search (or kb_file for a specific file) to reuse earlier findings.
After learning something durable (architecture, how a flow works, commands, gotchas, decisions),
call kb_save with a specific title, repo, paths and symbols. Entries flagged possibly_stale reference
files that changed since they were written: verify, then kb_update(status='verified'|'stale').
Raw tool activity and prompts from past sessions are searchable with include_activity=true or kb_sql.
Never save secrets."""


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items() if k not in ("tsv", "search_text")}
    if isinstance(value, list | tuple):
        return [_jsonable(v) for v in value]
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, memoryview | bytes):
        return "<binary>"
    return value


def or_tsquery(text: str) -> str:
    """'foo bar_baz' -> 'foo:* | bar_baz:*' (safe for to_tsquery)."""
    words = [w for w in re.findall(r"[A-Za-z0-9_]+", text) if len(w) > 1][:20]
    return " | ".join(f"{w}:*" for w in words)


async def _stale_paths(conn, ids: list[int]) -> dict[int, list[str]]:
    if not ids:
        return {}
    cur = await conn.execute(
        "SELECT knowledge_id, path, sha256 FROM knowledge_files WHERE knowledge_id = ANY(%s)", (ids,)
    )
    changed: dict[int, list[str]] = {}
    for r in await cur.fetchall():
        if r["sha256"] is None:
            continue
        if sha256_of(r["path"]) != r["sha256"]:
            changed.setdefault(r["knowledge_id"], []).append(r["path"])
    return changed


async def kb_search(
    query: Annotated[str, Field(description="Keywords, identifiers, file names or a question")],
    repo: Annotated[str | None, Field(description="Limit to a repo (git root folder name)")] = None,
    kind: Annotated[Kind | None, Field(description="Limit to one knowledge kind")] = None,
    include_activity: Annotated[
        bool, Field(description="Also search raw tool calls and prompts from past sessions")
    ] = False,
    limit: Annotated[int, Field(ge=1, le=50)] = 10,
) -> dict[str, Any]:
    """Search curated knowledge (and optionally past session activity) before researching code."""
    tq = or_tsquery(query)
    params = {"tq": tq or "''", "q": query, "like": f"%{query}%", "repo": repo, "kind": kind, "limit": limit}
    async with (await db.pool()).connection() as conn:
        cur = await conn.execute(
            """
            WITH q AS (SELECT to_tsquery('english', %(tq)s) AS e, to_tsquery('simple', %(tq)s) AS s)
            SELECT k.id, k.kind, k.title, k.repo, k.paths, k.symbols, k.tags, k.confidence, k.stale, k.source,
                   k.updated_at, k.verified_at, left(k.body, 700) AS snippet, length(k.body) AS body_chars,
                   ts_rank_cd(k.tsv, q.e) + ts_rank_cd(k.tsv, q.s) + word_similarity(%(q)s, k.search_text)
                       + CASE WHEN k.search_text ILIKE %(like)s THEN 1 ELSE 0 END AS score
            FROM knowledge k, q
            WHERE (k.tsv @@ q.e OR k.tsv @@ q.s OR %(q)s <%% k.search_text OR k.search_text ILIKE %(like)s)
              AND (%(repo)s::text IS NULL OR k.repo ILIKE %(repo)s)
              AND (%(kind)s::text IS NULL OR k.kind = %(kind)s)
            ORDER BY k.stale, score DESC, k.updated_at DESC
            LIMIT %(limit)s
            """,
            params,
        )
        results = await cur.fetchall()
        changed = await _stale_paths(conn, [r["id"] for r in results])
        for r in results:
            r["score"] = round(float(r["score"]), 3)
            if r["id"] in changed:
                r["possibly_stale"] = True
                r["changed_files"] = changed[r["id"]]
        out: dict[str, Any] = {"knowledge": results}
        if include_activity and tq:
            cur = await conn.execute(
                """
                SELECT t.id, t.session_id, t.tool_name, left(t.args_text, 400) AS args, t.paths, t.repo,
                       t.success, t.created_at, left(t.result_excerpt, 300) AS result
                FROM tool_events t
                WHERE t.tsv @@ to_tsquery('simple', %(tq)s)
                  AND (%(repo)s::text IS NULL OR t.repo ILIKE %(repo)s)
                  AND t.tool_name NOT LIKE '%%kb\\_%%'
                ORDER BY ts_rank_cd(t.tsv, to_tsquery('simple', %(tq)s)) DESC, t.created_at DESC
                LIMIT %(limit)s
                """,
                params,
            )
            out["tool_events"] = await cur.fetchall()
            cur = await conn.execute(
                """
                SELECT p.session_id, p.repo, left(p.prompt, 500) AS prompt, p.created_at,
                       left(s.summary, 500) AS session_summary
                FROM prompts p JOIN sessions s ON s.id = p.session_id
                WHERE p.tsv @@ to_tsquery('english', %(tq)s)
                  AND (%(repo)s::text IS NULL OR p.repo ILIKE %(repo)s)
                ORDER BY ts_rank_cd(p.tsv, to_tsquery('english', %(tq)s)) DESC, p.created_at DESC
                LIMIT %(limit)s
                """,
                params,
            )
            out["prompts"] = await cur.fetchall()
    return _jsonable(out)


async def kb_get(id: Annotated[int, Field(description="Knowledge entry id")]) -> dict[str, Any]:
    """Fetch a full knowledge entry, with a staleness check of the files it references."""
    async with (await db.pool()).connection() as conn:
        cur = await conn.execute("SELECT * FROM knowledge WHERE id = %s", (id,))
        row = await cur.fetchone()
        if row is None:
            return {"error": f"knowledge {id} not found"}
        changed = (await _stale_paths(conn, [id])).get(id)
        if changed:
            row["possibly_stale"] = True
            row["changed_files"] = changed
    return _jsonable(row)


async def kb_save(
    title: Annotated[str, Field(description="Specific, searchable title, e.g. 'How X routes Y to Z'")],
    body: Annotated[str, Field(description="The finding. Markdown. Include the why and where.")],
    kind: Kind = "fact",
    repo: Annotated[str | None, Field(description="Repo (git root folder name) this applies to")] = None,
    paths: Annotated[list[str] | None, Field(description="Absolute paths of relevant files")] = None,
    symbols: Annotated[list[str] | None, Field(description="Classes, functions, env vars, endpoints")] = None,
    tags: list[str] | None = None,
    confidence: Literal["low", "medium", "high"] = "medium",
) -> dict[str, Any]:
    """Save or update a durable finding. Same kind+repo+title updates the existing entry."""
    entry = {
        "title": title,
        "body": body,
        "kind": kind,
        "repo": repo,
        "paths": [normalize(p) for p in paths or []],
        "symbols": symbols,
        "tags": tags,
        "confidence": confidence,
        "source": "mcp",
    }
    async with (await db.pool()).connection() as conn, conn.transaction():
        kid, action = await upsert_knowledge(conn, entry)
    return {"id": kid, "action": action}


async def kb_update(
    id: int,
    status: Annotated[
        Literal["verified", "stale", "delete"] | None,
        Field(description="verified: still correct (re-hashes files); stale: outdated; delete: remove"),
    ] = None,
    body: str | None = None,
    title: str | None = None,
    tags: list[str] | None = None,
) -> dict[str, Any]:
    """Mark an entry verified/stale, delete it, or edit its body/title/tags."""
    async with (await db.pool()).connection() as conn, conn.transaction():
        if status == "delete":
            cur = await conn.execute("DELETE FROM knowledge WHERE id = %s RETURNING id", (id,))
            return {"id": id, "deleted": await cur.fetchone() is not None}
        cur = await conn.execute(
            """
            UPDATE knowledge SET body = coalesce(%(body)s, body), title = coalesce(%(title)s, title),
                tags = coalesce(%(tags)s, tags),
                stale = CASE %(status)s WHEN 'stale' THEN true WHEN 'verified' THEN false ELSE stale END,
                verified_at = CASE WHEN %(status)s = 'verified' THEN now() ELSE verified_at END,
                updated_at = now()
            WHERE id = %(id)s RETURNING id, stale, verified_at
            """,
            {"id": id, "body": body, "title": title, "tags": tags, "status": status},
        )
        row = await cur.fetchone()
        if row is None:
            return {"error": f"knowledge {id} not found"}
        if status == "verified" or body is not None:
            cur = await conn.execute("SELECT path FROM knowledge_files WHERE knowledge_id = %s", (id,))
            for r in await cur.fetchall():
                await conn.execute(
                    "UPDATE knowledge_files SET sha256 = %s WHERE knowledge_id = %s AND path = %s",
                    (sha256_of(r["path"]), id, r["path"]),
                )
    return _jsonable(row)


async def kb_file(
    path: Annotated[str, Field(description="Absolute path of a file or folder")],
    limit: Annotated[int, Field(ge=1, le=50)] = 15,
) -> dict[str, Any]:
    """Everything known about a file or folder: knowledge entries and past sessions that touched it."""
    p = normalize(path)
    sep = separator(p)
    params = {"p": p, "prefix": p.rstrip(sep) + sep + "%", "limit": limit}
    async with (await db.pool()).connection() as conn:
        cur = await conn.execute(
            """
            SELECT id, kind, title, repo, stale, updated_at, left(body, 500) AS snippet FROM knowledge
            WHERE EXISTS (SELECT 1 FROM unnest(paths) x WHERE lower(x) = lower(%(p)s) OR x ILIKE %(prefix)s)
            ORDER BY stale, updated_at DESC LIMIT %(limit)s
            """,
            params,
        )
        knowledge = await cur.fetchall()
        changed = await _stale_paths(conn, [k["id"] for k in knowledge])
        for k in knowledge:
            if k["id"] in changed:
                k["possibly_stale"] = True
        cur = await conn.execute(
            """
            SELECT t.session_id, left(s.initial_prompt, 200) AS session_prompt, left(s.summary, 300) AS session_summary,
                   array_agg(DISTINCT t.tool_name) AS tools, count(*) AS calls, max(t.created_at) AS last_at
            FROM tool_events t JOIN sessions s ON s.id = t.session_id
            WHERE t.paths @> ARRAY[%(p)s]
            GROUP BY t.session_id, s.initial_prompt, s.summary
            ORDER BY last_at DESC LIMIT %(limit)s
            """,
            params,
        )
        sessions = await cur.fetchall()
    return _jsonable({"path": p, "knowledge": knowledge, "sessions": sessions})


async def kb_recent(
    repo: str | None = None,
    days: Annotated[int, Field(ge=1, le=365)] = 14,
    limit: Annotated[int, Field(ge=1, le=50)] = 15,
) -> dict[str, Any]:
    """Recent sessions (prompt + summary) and recently saved knowledge, optionally for one repo."""
    params = {"repo": repo, "days": days, "limit": limit}
    async with (await db.pool()).connection() as conn:
        cur = await conn.execute(
            """
            SELECT s.id, s.repo, s.cwd, s.started_at, s.ended_at, left(s.initial_prompt, 300) AS initial_prompt,
                   left(s.summary, 600) AS summary,
                   (SELECT count(*) FROM tool_events t WHERE t.session_id = s.id) AS tool_calls
            FROM sessions s
            WHERE s.last_seen_at > now() - make_interval(days => %(days)s)
              AND (%(repo)s::text IS NULL OR s.repo ILIKE %(repo)s
                   OR EXISTS (SELECT 1 FROM tool_events t WHERE t.session_id = s.id AND t.repo ILIKE %(repo)s))
            ORDER BY s.last_seen_at DESC LIMIT %(limit)s
            """,
            params,
        )
        sessions = await cur.fetchall()
        cur = await conn.execute(
            """
            SELECT id, kind, title, repo, stale, updated_at FROM knowledge
            WHERE updated_at > now() - make_interval(days => %(days)s)
              AND (%(repo)s::text IS NULL OR repo ILIKE %(repo)s)
            ORDER BY updated_at DESC LIMIT %(limit)s
            """,
            params,
        )
        knowledge = await cur.fetchall()
    return _jsonable({"sessions": sessions, "knowledge": knowledge})


async def kb_sql(
    query: Annotated[
        str,
        Field(
            description="One read-only SELECT. Tables: sessions, prompts, tool_events, knowledge, knowledge_files. "
            "Use tsv @@ websearch_to_tsquery(...) for text search."
        ),
    ],
    max_rows: Annotated[int, Field(ge=1, le=500)] = 100,
) -> dict[str, Any]:
    """Run a single read-only SQL query against the knowledge base (10s timeout)."""
    async with (await db.pool()).connection() as conn:
        try:
            async with conn.transaction():
                await conn.execute("SET TRANSACTION READ ONLY")
                await conn.execute("SET LOCAL statement_timeout = '10s'")
                await conn.execute("SET LOCAL ROLE kb_reader")
                # prepare=True forces the extended protocol, which rejects multi-statement input ("...; COMMIT; ...").
                cur = await conn.execute(query, prepare=True)
                rows = await cur.fetchmany(max_rows) if cur.description else []
        except Exception as e:  # report SQL errors to the model instead of failing the tool call
            return {"error": f"{type(e).__name__}: {e}"}
    return _jsonable({"rows": rows, "row_count": len(rows), "truncated": len(rows) == max_rows})


ALL_TOOLS = (kb_search, kb_get, kb_save, kb_update, kb_file, kb_recent, kb_sql)
