"""Integration tests against a real, throwaway Postgres. Never point KB_TEST_DATABASE_URL at the live DB:
setup_reader rotates the cluster-wide kb_reader password.

    docker run --rm -d --name copilot-kb-test -e POSTGRES_USER=kb -e POSTGRES_PASSWORD=test \
        -e POSTGRES_DB=copilot_kb_test -p 127.0.0.1:5434:5432 pgvector/pgvector:pg16
    KB_TEST_DATABASE_URL=postgresql://kb:test@127.0.0.1:5434/copilot_kb_test uv run pytest tests/test_integration.py
"""

import asyncio
import dataclasses
import os
import re
import sys

import pytest

from kb import db, embed, tools
from kb.config import settings
from kb.ingest import ingest, upsert_knowledge

URL = os.environ.get("KB_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="KB_TEST_DATABASE_URL not set")

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

WS = r"C:\Users\me\Documents\Workspace"

# Tiny concept space standing in for the real model: words in the same group share a dimension.
_CONCEPTS = [
    {"login", "authenticate", "authentication", "credentials", "signin", "password"},
    {"carrier", "trucking", "shipper", "freight"},
    {"database", "postgres", "sql", "storage"},
]


def _fake_vec(text: str) -> list[float]:
    words = set(re.findall(r"[a-z]+", text.lower()))
    v = [0.0] * embed.DIM
    for i, group in enumerate(_CONCEPTS):
        v[i] = float(len(words & group))
    v[embed.DIM - 1] = 0.01  # never a zero vector
    norm = sum(x * x for x in v) ** 0.5
    return [x / norm for x in v]


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(db, "settings", dataclasses.replace(settings, database_url=URL))
    monkeypatch.setattr(embed, "_embed_documents", lambda texts: [_fake_vec(t) for t in texts])
    monkeypatch.setattr(embed, "_embed_query", _fake_vec)

    def runner(scenario):
        async def wrapped():
            try:
                async with (await db.pool()).connection() as conn:
                    await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
                    await db.migrate(conn)
                    await db.setup_reader(conn)
                return await scenario()
            finally:
                await db.close()

        return asyncio.run(wrapped())

    return runner


async def _save(**entry):
    async with (await db.pool()).connection() as conn, conn.transaction():
        return await upsert_knowledge(conn, entry)


def test_kb_file_matches_windows_folder_prefix(run):
    async def scenario():
        await _save(title="Vault lookup", body="how vault works", paths=[rf"{WS}\agent\src\vault.py"])
        folder = await tools.kb_file(rf"{WS}\agent")
        other = await tools.kb_file(rf"{WS}\agent2")
        return folder, other

    folder, other = run(scenario)
    assert [k["title"] for k in folder["knowledge"]] == ["Vault lookup"]
    assert other["knowledge"] == []


def test_curated_entry_outranks_large_low_confidence_checkpoint(run):
    async def scenario():
        noise = " ".join(["web automation agent learner vault notes"] * 300)
        await _save(title="Session checkpoint", body=noise, kind="session_checkpoint", confidence="low")
        await _save(
            title="How the web automation learner picks a vault entry",
            body="The learner checks vault_entry_name then falls back.",
            kind="how_to",
            confidence="high",
        )
        return await tools.kb_search("web automation agent learner vault")

    titles = [k["title"] for k in run(scenario)["knowledge"]]
    assert titles[0].startswith("How the web automation learner")


def test_repo_filter_matches_paths_and_derives_repo(run):
    async def scenario():
        kid, _ = await _save(title="Router", body="request routing", paths=[rf"{WS}\my-repo\src\router.py"])
        found = await tools.kb_search("routing", repo="MY-REPO")
        missed = await tools.kb_search("routing", repo="my")
        return kid, found, missed

    kid, found, missed = run(scenario)
    assert [k["id"] for k in found["knowledge"]] == [kid]
    assert missed["knowledge"] == []


def test_history_and_restore(run):
    async def scenario():
        kid, _ = await _save(title="Gotcha", body="original body", kind="gotcha")
        await _save(title="Gotcha", body="poisoned body", kind="gotcha")
        before = await tools.kb_get(kid)
        await tools.kb_update(kid, status="restore")
        after = await tools.kb_get(kid)
        await tools.kb_update(kid, status="delete")
        async with (await db.pool()).connection() as conn:
            cur = await conn.execute("SELECT op FROM knowledge_history WHERE knowledge_id = %s ORDER BY id", (kid,))
            ops = [r["op"] for r in await cur.fetchall()]
        return before, after, ops

    before, after, ops = run(scenario)
    assert before["body"] == "poisoned body" and before["previous_versions"] == 1
    assert after["body"] == "original body"
    assert ops == ["UPDATE", "UPDATE", "DELETE"]


def test_kb_sql_runs_as_unprivileged_reader(run):
    async def scenario():
        await _save(title="Anything", body="x")
        return {
            "who": await tools.kb_sql("SELECT current_user AS u, session_user AS s"),
            "escalate": await tools.kb_sql("SELECT set_config('role', 'kb', false)"),
            "delete": await tools.kb_sql("DELETE FROM knowledge"),
            "multi": await tools.kb_sql("SELECT 1; DELETE FROM knowledge"),
            "count": await tools.kb_sql("SELECT count(*) AS n FROM knowledge"),
        }

    r = run(scenario)
    assert r["who"]["rows"] == [{"u": "kb_reader", "s": "kb_reader"}]
    assert "error" in r["escalate"]
    assert "error" in r["delete"]
    assert "error" in r["multi"]
    assert r["count"]["rows"] == [{"n": 1}]


def test_hook_ingest_stores_redacted_events(run):
    async def scenario():
        async with (await db.pool()).connection() as conn:
            await ingest(conn, "sessionStart", {"sessionId": "s1", "cwd": WS, "timestamp": 1_700_000_000_000})
            await ingest(
                conn,
                "postToolUse",
                {
                    "sessionId": "s1",
                    "cwd": WS,
                    "timestamp": 1_700_000_000_000,
                    "toolName": "powershell",
                    "toolArgs": {"command": 'echo "REDIS_AUTH": "Zk3qP9vLm2Xw8RtY5nB7cD1eF4gH6jK0="'},
                    "toolResult": {"textResultForLlm": "ok"},
                },
            )
            cur = await conn.execute("SELECT args_text FROM tool_events")
            return (await cur.fetchone())["args_text"]

    args = run(scenario)
    assert "Zk3qP9vLm2Xw8RtY5nB7cD1eF4gH6jK0" not in args


def test_restore_recreates_deleted_entry_with_its_metadata(run):
    async def scenario():
        kid, _ = await _save(
            title="Deleted by mistake",
            body="keep me",
            kind="gotcha",
            paths=[rf"{WS}\r\a.py"],
            tags=["t"],
            symbols=["Sym"],
            confidence="high",
        )
        await tools.kb_update(kid, status="delete")
        restored = await tools.kb_update(kid, status="restore")
        return restored, await tools.kb_get(kid)

    restored, row = run(scenario)
    assert restored["action"] == "recreated"
    assert (row["body"], row["kind"], row["tags"], row["symbols"], row["confidence"]) == (
        "keep me",
        "gotcha",
        ["t"],
        ["Sym"],
        "high",
    )
    assert row["paths"] == [rf"{WS}\r\a.py"]


def test_edits_are_redacted_and_marked(run):
    async def scenario():
        kid, _ = await _save(title="Notes", body="clean")
        await tools.kb_update(kid, body="password=Sup3rS3cretValue")
        return await tools.kb_get(kid)

    row = run(scenario)
    assert "Sup3rS3cretValue" not in row["body"]
    assert row["source"].endswith("+edited") and row["auto_captured"] is False


def test_replayed_tool_event_does_not_overwrite_newer_knowledge(run):
    async def scenario():
        event = {
            "sessionId": "s9",
            "cwd": WS,
            "timestamp": 1_700_000_000_000,
            "toolName": "task_complete",
            "toolArgs": {"summary": "Did the thing"},
            "toolResult": {"textResultForLlm": "ok"},
        }
        async with (await db.pool()).connection() as conn:
            await ingest(conn, "postToolUse", event)
            row = await (await conn.execute("SELECT id FROM knowledge")).fetchone()
        await tools.kb_update(row["id"], body="Corrected by a person")
        async with (await db.pool()).connection() as conn:
            await ingest(conn, "postToolUse", event)  # replay
            events = (await (await conn.execute("SELECT count(*) AS n FROM tool_events")).fetchone())["n"]
        return events, await tools.kb_get(row["id"])

    events, row = run(scenario)
    assert events == 1 and row["body"] == "Corrected by a person"


def test_protect_skips_edited_entries(run):
    async def scenario():
        kid, _ = await _save(title="Checkpoint", body="v1", kind="session_checkpoint", source="backfill")
        await tools.kb_update(kid, body="edited")
        return await _save(title="Checkpoint", body="v2", kind="session_checkpoint", source="backfill", protect=True)

    assert run(scenario) == (None, "skipped")


def test_short_and_unicode_queries_find_entries(run):
    async def scenario():
        await _save(title="Über Straße routing", body="x")
        await _save(title="Q", body="single letter topic q")
        return await tools.kb_search("straße"), await tools.kb_search("q")

    uni, short = run(scenario)
    assert [k["title"] for k in uni["knowledge"]] == ["Über Straße routing"]
    assert short["knowledge"]


def test_kb_file_is_case_insensitive_and_exact(run):
    async def scenario():
        await _save(title="One file", body="x", paths=[rf"{WS}\Agent\Src\A.py"])
        return await tools.kb_file(rf"{WS.lower()}\agent\src\a.py"), await tools.kb_file(rf"{WS}\agent")

    exact, folder = run(scenario)
    assert len(exact["knowledge"]) == 1 and len(folder["knowledge"]) == 1


def test_reader_password_is_stable_across_processes(run, monkeypatch):
    async def scenario():
        async with (await db.pool()).connection() as conn:
            first = db._reader_dsn
            await db.setup_reader(conn)
            return first == db._reader_dsn

    assert run(scenario)


def test_semantic_search_finds_paraphrase_that_keywords_miss(run):
    async def scenario():
        await _save(title="Vault entries", body="Credentials for the carrier portals live in vault.", kind="how_to")
        await _save(title="Unrelated", body="Rendering of the chart widget", kind="how_to")
        async with (await db.pool()).connection() as conn:
            await embed.embed_pending(conn)
        question = "how do we authenticate with trucking sites"
        return (
            await tools.kb_search(question, mode="lexical"),
            await tools.kb_search(question),
            await tools.kb_search(question, mode="semantic"),
        )

    lexical, hybrid, semantic = run(scenario)
    assert lexical["knowledge"] == []
    assert [k["title"] for k in hybrid["knowledge"]] == ["Vault entries"]
    assert hybrid["knowledge"][0]["match"] == "semantic" and hybrid["knowledge"][0]["similarity"] > 0.6
    assert [k["title"] for k in semantic["knowledge"]] == ["Vault entries"]


def test_embed_pending_reembeds_edits_and_search_respects_filters(run):
    async def scenario():
        kid, _ = await _save(title="Db notes", body="postgres storage", kind="fact", repo="alpha")
        await _save(title="Db notes", body="postgres storage", kind="fact", repo="beta")
        async with (await db.pool()).connection() as conn:
            first = await embed.embed_pending(conn)
            again = await embed.embed_pending(conn)
        await _save(title="Db notes", body="login credentials", kind="fact", repo="alpha")
        async with (await db.pool()).connection() as conn:
            edited = await embed.embed_pending(conn)
        found = await tools.kb_search("sql database", repo="beta", mode="semantic")
        moved = await tools.kb_search("sql database", repo="alpha", mode="semantic")
        return kid, first, again, edited, found, moved

    kid, first, again, edited, found, moved = run(scenario)
    assert (first, again, edited) == (2, 0, 1)
    assert [k["repo"] for k in found["knowledge"]] == ["beta"]
    assert moved["knowledge"] == []  # the edited alpha entry is about login now


def test_semantic_unavailable_falls_back_to_keywords(run, monkeypatch):
    async def scenario():
        await _save(title="Routing", body="request routing", kind="fact")

        def boom(_):
            raise RuntimeError("no model")

        monkeypatch.setattr(embed, "_embed_query", boom)
        return await tools.kb_search("routing")

    out = run(scenario)
    assert [k["title"] for k in out["knowledge"]] == ["Routing"]
    assert "unavailable" in out["semantic"]


def test_direct_text_change_invalidates_embedding_and_stale_vectors_are_not_stored(run):
    async def scenario():
        kid, _ = await _save(title="Notes", body="postgres storage", kind="fact")
        async with (await db.pool()).connection() as conn:
            await embed.embed_pending(conn)
            await conn.execute("UPDATE knowledge SET body = 'scrubbed' WHERE id = %s", (kid,))  # e.g. repair.py
            cur = await conn.execute("SELECT embedding IS NULL AS cleared FROM knowledge WHERE id = %s", (kid,))
            cleared = (await cur.fetchone())["cleared"]
            # An edit that lands while the vector is being computed must win over the stale vector.
            real = embed.embed_documents

            async def edit_midway(texts):
                await conn.execute("UPDATE knowledge SET body = 'changed again' WHERE id = %s", (kid,))
                return await real(texts)

            embed.embed_documents = edit_midway
            try:
                await embed.embed_pending(conn)
            finally:
                embed.embed_documents = real
            cur = await conn.execute("SELECT embedding IS NULL AS missing FROM knowledge WHERE id = %s", (kid,))
            return cleared, (await cur.fetchone())["missing"]

    cleared, missing = run(scenario)
    assert cleared and missing


def test_filtered_semantic_search_is_exact_with_many_rows(run):
    async def scenario():
        for i in range(60):
            await _save(title=f"Login {i}", body="login credentials", kind="fact", repo="noise")
        await _save(title="Target", body="carrier trucking", kind="fact", repo="wanted")
        async with (await db.pool()).connection() as conn:
            while await embed.embed_pending(conn, batch=100):
                pass
        return await tools.kb_search("freight shipper", repo="wanted", mode="semantic")

    assert [k["title"] for k in run(scenario)["knowledge"]] == ["Target"]


def test_stale_entries_do_not_crowd_out_current_ones_and_old_model_vectors_are_ignored(run):
    async def scenario():
        for i in range(4):
            kid, _ = await _save(title=f"Old login {i}", body="login credentials", kind="fact")
            async with (await db.pool()).connection() as conn:
                await conn.execute("UPDATE knowledge SET stale = true WHERE id = %s", (kid,))
        await _save(title="Current login", body="login credentials", kind="fact")
        async with (await db.pool()).connection() as conn:
            await embed.embed_pending(conn)
            lexical = await tools.kb_search("login credentials", mode="lexical", limit=1)
            semantic = await tools.kb_search("authenticate", mode="semantic", limit=1)
            await conn.execute("UPDATE knowledge SET embedding_model = 'other-model'")
            other_model = await tools.kb_search("authenticate", mode="semantic", limit=1)
        return lexical, semantic, other_model

    lexical, semantic, other_model = run(scenario)
    assert [k["title"] for k in lexical["knowledge"]] == ["Current login"]
    assert [k["title"] for k in semantic["knowledge"]] == ["Current login"]
    assert other_model["knowledge"] == []


def test_similarity_cutoff_applies_before_the_candidate_limit(run):
    async def scenario():
        for i in range(3):
            await _save(title=f"Noise {i}", body="database storage", kind="fact")
        kid, _ = await _save(title="Stale match", body="login credentials", kind="fact")
        async with (await db.pool()).connection() as conn:
            await conn.execute("UPDATE knowledge SET stale = true WHERE id = %s", (kid,))
            await embed.embed_pending(conn)
        return await tools.kb_search("authenticate", mode="semantic", limit=1)

    assert [k["title"] for k in run(scenario)["knowledge"]] == ["Stale match"]
