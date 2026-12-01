"""Integration tests against a real, throwaway Postgres. Never point KB_TEST_DATABASE_URL at the live DB:
setup_reader rotates the cluster-wide kb_reader password.

    docker run --rm -d --name copilot-kb-test -e POSTGRES_USER=kb -e POSTGRES_PASSWORD=test \
        -e POSTGRES_DB=copilot_kb_test -p 127.0.0.1:5434:5432 postgres:16
    KB_TEST_DATABASE_URL=postgresql://kb:test@127.0.0.1:5434/copilot_kb_test uv run pytest tests/test_integration.py
"""

import asyncio
import dataclasses
import os
import sys

import pytest

from kb import db, tools
from kb.config import settings
from kb.ingest import ingest, upsert_knowledge

URL = os.environ.get("KB_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not URL, reason="KB_TEST_DATABASE_URL not set")

if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

WS = r"C:\Users\me\Documents\Workspace"


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(db, "settings", dataclasses.replace(settings, database_url=URL))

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
