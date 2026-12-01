import re

from kb.ingest import SENSITIVE_OMITTED, UNTRUSTED_OMITTED, _first_line, parse_tool_event, sanitize_payload
from kb.tools import like_escape, or_tsquery, repo_path_regex

BASE = {"sessionId": "s1", "timestamp": 1796074154340, "cwd": r"C:\nowhere", "toolCallId": "t1"}


def test_parse_success_event_redacts_and_extracts():
    row = parse_tool_event(
        "postToolUse",
        {
            **BASE,
            "toolName": "view",
            "toolArgs": {"path": r"C:\nowhere\app.py"},
            "toolResult": {"resultType": "success", "textResultForLlm": 'password = "hunter2hunter2"'},
        },
    )
    assert row["success"] is True
    assert row["paths"] == [r"C:\nowhere\app.py"]
    assert "hunter2hunter2" not in row["result_excerpt"]
    assert row["created_at"].year == 2026


def test_parse_failure_event():
    row = parse_tool_event("postToolUseFailure", {**BASE, "toolName": "view", "error": "Path does not exist"})
    assert row["success"] is False
    assert row["error"] == "Path does not exist"
    assert row["result_excerpt"] is None


def test_sensitive_file_results_are_omitted():
    row = parse_tool_event(
        "postToolUse",
        {
            **BASE,
            "toolName": "powershell",
            "toolArgs": {"command": r"Get-Content C:\x\vault\secrets\secrets.json"},
            "toolResult": {"textResultForLlm": '{"Okta": {"ClientId": "abc"}}'},
        },
    )
    assert row["result_excerpt"] == SENSITIVE_OMITTED


def test_long_results_are_truncated():
    row = parse_tool_event("postToolUse", {**BASE, "toolName": "grep", "toolResult": {"textResultForLlm": "x" * 9000}})
    assert len(row["result_excerpt"]) < 4100
    assert "truncated" in row["result_excerpt"]


def test_first_line_skips_markdown_headers():
    assert _first_line("## Summary\n**Added** the `kb` server\nmore") == "Added the kb server"


def test_or_tsquery_is_safe():
    assert or_tsquery("vault entry; DROP TABLE x' | !") == "vault:* | entry:* | DROP:* | TABLE:*"
    assert or_tsquery("!!") == ""


def test_sanitize_payload_redacts_before_queueing():
    out = sanitize_payload("userPromptSubmitted", {**BASE, "prompt": 'set "REDIS_AUTH": "hunter2hunter2xyz"'})
    assert "hunter2hunter2xyz" not in out["prompt"]
    assert out["sessionId"] == "s1"


def test_sanitize_payload_drops_sensitive_and_untrusted_results():
    secret = {**BASE, "toolName": "view", "toolArgs": {"path": r"C:\x\.env"}, "toolResult": {"textResultForLlm": "A=1"}}
    assert sanitize_payload("postToolUse", secret)["toolResult"] == {"textResultForLlm": SENSITIVE_OMITTED}
    web = {**BASE, "toolName": "web_fetch", "toolArgs": {"url": "https://x"}, "toolResult": {"textResultForLlm": "hi"}}
    assert sanitize_payload("postToolUse", web)["toolResult"] == {"textResultForLlm": UNTRUSTED_OMITTED}
    assert parse_tool_event("postToolUse", web)["result_excerpt"] == UNTRUSTED_OMITTED


def test_like_escape_and_repo_regex():
    assert like_escape(r"C:\a_b%") == r"C:\\a\_b\%"
    pattern = re.compile(repo_path_regex("my-repo"))
    assert pattern.search(r"C:\ws\my-repo\src\a.py")
    assert pattern.search("/Users/me/my-repo")
    assert not pattern.search(r"C:\ws\my-repo2\a.py")
