from kb.ingest import SENSITIVE_OMITTED, _first_line, parse_tool_event
from kb.tools import or_tsquery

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
