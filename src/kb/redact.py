"""Best-effort secret scrubbing applied to everything before it is written to the database or spool."""

import math
import re
from collections import Counter
from pathlib import PureWindowsPath
from typing import Any

REDACTED = "[REDACTED]"

# A key matches when its name ENDS with one of these (REDIS_AUTH, DD_API_KEY, db.password, ...).
_SECRET_KEYS = (
    r"password|passwd|passphrase|pwd|secret|client[_-]?secret|api[_-]?key|app[_-]?key|access[_-]?key"
    r"|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|token|private[_-]?key"
    r"|connection[_-]?string|conn[_-]?str|sas[_-]?token|sas|account[_-]?key|[_.-]auth|credentials?|signature"
    r"|signing[_-]?key|encryption[_-]?key|master[_-]?key|shared[_-]?key|webhook[_-]?secret"
)

# Bare, high-entropy tokens (base64/base64url) that carry no telling key name.
_CANDIDATE = re.compile(r"(?<![A-Za-z0-9+/_\-])[A-Za-z0-9+/_\-]{32,}={0,2}(?![A-Za-z0-9+/_\-=])")

# (pattern, replacement); replacements keep a prefix group where it helps readability.
_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"), REDACTED),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{4,}"), REDACTED),
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{12,}"), r"\1 " + REDACTED),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})"), REDACTED),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), REDACTED),
    (re.compile(r"\bhv[sbr]\.[A-Za-z0-9_-]{20,}"), REDACTED),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), REDACTED),
    (re.compile(r"(?i)\b(AccountKey|SharedAccessKey|SharedAccessSignature|sig)=[^;&\s\"']+"), r"\1=" + REDACTED),
    (re.compile(r"\b([a-z][a-z0-9+.-]*://[^:/\s@]+:)[^@\s/]+(@)"), r"\1" + REDACTED + r"\2"),
    # Knowledge base hook URLs carry the API token as a path segment.
    (re.compile(r"(/hook/)[A-Za-z0-9_-]{20,}(?=/)"), r"\1" + REDACTED),
    # key = value / "key": "value" / key: value; skip values that look like code (calls, attribute access).
    (
        re.compile(
            r"(?i)(\b[\w.-]*(?:" + _SECRET_KEYS + r")[\"']?\s*[:=]\s*[\"']?)"
            r"(?![\"']?\s*(?:\$|\{|os\.|env|getenv|process\.|None|null|true|false|\[REDACTED|[A-Za-z_]\w*\.[A-Za-z_]))"
            r"([^\s\"',;&}(){}<>]{6,})(?![\w(.])"
        ),
        r"\1" + REDACTED,
    ),
]

_SENSITIVE_NAMES = re.compile(
    r"(?i)^(secrets?(\.[\w-]+)?\.json|vault\.env|\.env(\..+)?|.*\.(pem|key|pfx|p12|kdbx|jks)"
    r"|id_(rsa|ed25519|ecdsa)(\.pub)?|credentials(\.json)?|\.netrc|\.pgpass|.*\.publishsettings)$"
)


def _entropy(s: str) -> float:
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in Counter(s).values())


def _looks_random(token: str) -> bool:
    body = token.rstrip("=")
    if not (re.search(r"[a-z]", body) and re.search(r"[A-Z]", body) and re.search(r"[0-9]", body)):
        return False  # hex digests, UUID-ish ids and identifiers lack mixed case + digits
    if re.fullmatch(r"(?:[A-Za-z][a-z0-9]*[_-]?)+", body) and not re.search(r"[0-9].*[A-Z].*[0-9]", body):
        return False  # CamelCase / snake identifiers such as TestAgentCallbackRouter2
    segments = re.split(r"[/_-]", body)
    if len(segments) > 1 and any(re.fullmatch(r"[a-z]{4,}", s) for s in segments):
        return False  # paths, URL fragments and named files such as copilot-tool-result-call_Vzd...
    return _entropy(body) >= 4.3


def _redact_random(match: re.Match[str]) -> str:
    return REDACTED if _looks_random(match.group(0)) else match.group(0)


def redact(text: str | None) -> str | None:
    if not text:
        return text
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return _CANDIDATE.sub(_redact_random, text)


def redact_json(value: Any) -> Any:
    """Recursively redact every string in a JSON-like structure."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: redact_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_json(v) for v in value]
    return value


def is_sensitive_path(path: str | None) -> bool:
    if not path:
        return False
    return bool(_SENSITIVE_NAMES.match(PureWindowsPath(path).name))


def mentions_sensitive_file(text: str | None) -> bool:
    if not text:
        return False
    return any(is_sensitive_path(tok.strip("'\"`()[]{},;")) for tok in re.split(r"[\s|<>=]+", text))
