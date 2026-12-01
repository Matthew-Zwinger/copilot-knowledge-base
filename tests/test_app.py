import asyncio
import dataclasses
import json

import pytest
from starlette.testclient import TestClient

from kb import app as kb_app
from kb.config import settings

TOKEN = "t" * 64
URL = "http://127.0.0.1:8765"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(kb_app, "settings", dataclasses.replace(settings, token=TOKEN, spool_dir=tmp_path))
    while not kb_app._queue.empty():
        kb_app._queue.get_nowait()
    # No `with`: the lifespan (database startup) is not run.
    return TestClient(kb_app.create_app(), base_url=URL)


def _post(client, path, payload, **headers):
    return client.post(path, content=json.dumps(payload), headers={"content-type": "application/json", **headers})


def test_hook_requires_token(client):
    payload = {"sessionId": "s", "prompt": "hi"}
    assert _post(client, "/hook/userPromptSubmitted", payload).status_code == 401
    assert _post(client, "/hook/wrong/userPromptSubmitted", payload).status_code == 401
    assert _post(client, f"/hook/{TOKEN}/userPromptSubmitted", payload).status_code == 200
    assert kb_app._queue.qsize() == 1


def test_hook_redacts_before_queueing_and_caps_body(client, monkeypatch):
    _post(client, f"/hook/{TOKEN}/userPromptSubmitted", {"sessionId": "s", "prompt": "password=hunter2hunter2"})
    _, queued = kb_app._queue.get_nowait()
    assert "hunter2hunter2" not in queued["prompt"]
    monkeypatch.setattr(kb_app, "settings", dataclasses.replace(kb_app.settings, max_body_bytes=100))
    resp = _post(client, f"/hook/{TOKEN}/userPromptSubmitted", {"sessionId": "s", "prompt": "x" * 200})
    assert resp.status_code == 413


def test_hook_rejects_browser_origin(client):
    resp = _post(client, f"/hook/{TOKEN}/sessionStart", {"sessionId": "s"}, origin="https://evil.example")
    assert resp.status_code == 403


def test_mcp_requires_bearer_token(client):
    assert client.post("/mcp", json={}).status_code == 401
    assert client.post("/mcp", json={}, headers={"authorization": "Bearer nope"}).status_code == 401


def test_spool_retries_then_dead_letters(monkeypatch, tmp_path):
    monkeypatch.setattr(kb_app, "settings", dataclasses.replace(settings, spool_dir=tmp_path, spool_max_attempts=2))
    seen = []

    async def fake_ingest(event, payload):
        seen.append(payload["sessionId"])
        if payload["sessionId"] == "bad":
            raise RuntimeError("boom")

    monkeypatch.setattr(kb_app, "_ingest_one", fake_ingest)

    async def scenario():
        await kb_app._spool("sessionStart", {"sessionId": "good"})
        await kb_app._spool("sessionStart", {"sessionId": "bad"})
        first = await kb_app._flush_spool()
        second = await kb_app._flush_spool()
        return first, second

    assert asyncio.run(scenario()) == (1, 0)
    assert seen == ["good", "bad", "bad"]
    assert not (tmp_path / "pending.jsonl").exists()
    assert not list(tmp_path.glob("processing-*.jsonl"))
    dead = (tmp_path / "dead-letter.jsonl").read_text().splitlines()
    assert [json.loads(line)["payload"]["sessionId"] for line in dead] == ["bad"]
