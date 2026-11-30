"""Best-effort secret scrubbing applied to everything before it is written to the database."""

import re
from pathlib import PureWindowsPath

REDACTED = "[REDACTED]"

_SECRET_KEYS = (
    r"password|passwd|pwd|secret|client[_-]?secret|api[_-]?key|app[_-]?key|access[_-]?key"
    r"|access[_-]?token|refresh[_-]?token|id[_-]?token|auth[_-]?token|token|private[_-]?key"
    r"|connection[_-]?string|sas[_-]?token|account[_-]?key"
)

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


def redact(text: str | None) -> str | None:
    if not text:
        return text
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def is_sensitive_path(path: str | None) -> bool:
    if not path:
        return False
    return bool(_SENSITIVE_NAMES.match(PureWindowsPath(path).name))


def mentions_sensitive_file(text: str | None) -> bool:
    if not text:
        return False
    return any(is_sensitive_path(tok.strip("'\"`()[]{},;")) for tok in re.split(r"[\s|<>=]+", text))
