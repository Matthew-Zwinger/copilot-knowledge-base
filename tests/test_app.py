import asyncio
import dataclasses
import json

import psycopg
import pytest
from starlette.testclient import TestClient

from kb import app as kb_app
from kb.config import settings

TOKEN = "t" * 64
URL = "http://127.0.0.1:8765"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(kb_app, "settings", dataclasses.replace(settings, token=TOKEN, spool_dir=tmp_path))
    # No `with`: the lifespan (database startup) is not run.
    return TestClient(kb_app.create_app(), base_url=URL)


def _post(client, path, payload, **headers):
    return client.post(path, content=json.dumps(payload), headers={"content-type": "application/json", **headers})


def test_hook_requires_token(client):
    payload = {"sessionId": "s", "prompt": "hi"}
    assert _post(client, "/hook/userPromptSubmitted", payload).status_code == 401
    assert _post(client, "/hook/wrong/userPromptSubmitted", payload).status_code == 401
    assert _post(client, f"/hook/{TOKEN}/userPromptSubmitted", payload).status_code == 200
    assert (kb_app.settings.spool_dir / "pending.jsonl").read_text().count("\n") == 1


def test_hook_redacts_before_queueing_and_caps_body(client, monkeypatch):
    _post(client, f"/hook/{TOKEN}/userPromptSubmitted", {"sessionId": "s", "prompt": "password=hunter2hunter2"})
    assert "hunter2hunter2" not in (kb_app.settings.spool_dir / "pending.jsonl").read_text()
    monkeypatch.setattr(kb_app, "settings", dataclasses.replace(kb_app.settings, max_body_bytes=100))
    resp = _post(client, f"/hook/{TOKEN}/userPromptSubmitted", {"sessionId": "s", "prompt": "x" * 200})
    assert resp.status_code == 413


def test_hook_rejects_browser_origin(client):
    resp = _post(client, f"/hook/{TOKEN}/sessionStart", {"sessionId": "s"}, origin="https://evil.example")
    assert resp.status_code == 403


def test_mcp_requires_bearer_token(client):
    assert client.post("/mcp", json={}).status_code == 401
    assert client.post("/mcp", json={}, headers={"authorization": "Bearer nope"}).status_code == 401


def _spool_setup(monkeypatch, tmp_path, ingest_fn, **kw):
    monkeypatch.setattr(kb_app, "settings", dataclasses.replace(settings, spool_dir=tmp_path, **kw))
    monkeypatch.setattr(kb_app, "_ingest_one", ingest_fn)


def test_spool_retries_then_dead_letters(monkeypatch, tmp_path):
    seen = []

    async def fake_ingest(event, payload):
        seen.append(payload["sessionId"])
        if payload["sessionId"] == "bad":
            raise RuntimeError("boom")

    _spool_setup(monkeypatch, tmp_path, fake_ingest, spool_max_attempts=2)
    kb_app.spool_event("sessionStart", {"sessionId": "good"})
    kb_app.spool_event("sessionStart", {"sessionId": "bad"})
    assert asyncio.run(kb_app.drain_spool()) == (1, False)
    assert asyncio.run(kb_app.drain_spool()) == (0, True)
    assert seen == ["good", "bad", "bad"]
    assert not list(tmp_path.glob("processing-*.jsonl"))
    dead = (tmp_path / "dead-letter.jsonl").read_text().splitlines()
    assert [json.loads(line)["payload"]["sessionId"] for line in dead] == ["bad"]


def test_transient_errors_keep_events_and_never_dead_letter(monkeypatch, tmp_path):
    down = {"on": True}
    seen = []

    async def flaky(event, payload):
        if down["on"]:
            raise psycopg.OperationalError("db down")
        seen.append(payload["sessionId"])

    _spool_setup(monkeypatch, tmp_path, flaky, spool_max_attempts=1)
    for sid in ("a", "b"):
        kb_app.spool_event("sessionStart", {"sessionId": sid})
    for _ in range(3):
        assert asyncio.run(kb_app.drain_spool()) == (0, False)
    assert not (tmp_path / "dead-letter.jsonl").exists()
    down["on"] = False
    assert asyncio.run(kb_app.drain_spool()) == (2, True)
    assert seen == ["a", "b"]
    assert not list(tmp_path.glob("*.jsonl"))


def test_full_spool_rejects_with_503(client, monkeypatch):
    monkeypatch.setattr(kb_app, "settings", dataclasses.replace(kb_app.settings, spool_max_bytes=1))
    ok = _post(client, f"/hook/{TOKEN}/sessionStart", {"sessionId": "s"})
    assert ok.status_code == 200
    full = _post(client, f"/hook/{TOKEN}/sessionStart", {"sessionId": "s"})
    assert full.status_code == 503
