import os
from dataclasses import dataclass, field
from pathlib import Path


def _host_roots() -> list[tuple[str, str]]:
    """Parse KB_PATH_MAP: 'C:\\Users\\me\\Documents\\Workspace=/host/workspace;D:\\src=/host/src'."""
    raw = os.environ.get("KB_PATH_MAP", "")
    roots = []
    for item in raw.split(";"):
        if "=" in item:
            host, mount = item.split("=", 1)
            host = host.strip()
            stripped = host.rstrip("\\/")
            if len(stripped) == 2 and stripped.endswith(":"):
                stripped += "\\"  # keep a drive root such as C:\\
            roots.append((stripped, mount.strip().rstrip("/") or "/"))
    return roots


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default_factory=lambda: os.environ.get("KB_DATABASE_URL", ""))
    spool_dir: Path = field(default_factory=lambda: Path(os.environ.get("KB_SPOOL_DIR", "/data/spool")))
    result_max_chars: int = field(default_factory=lambda: int(os.environ.get("KB_RESULT_MAX_CHARS", "4000")))
    args_max_chars: int = field(default_factory=lambda: int(os.environ.get("KB_ARGS_MAX_CHARS", "8000")))
    retention_days: int = field(default_factory=lambda: int(os.environ.get("KB_RETENTION_DAYS", "180")))
    # 0 keeps prompts and session summaries forever.
    prompt_retention_days: int = field(default_factory=lambda: int(os.environ.get("KB_PROMPT_RETENTION_DAYS", "0")))
    # Shared secret for /hook and /mcp; empty disables auth (not recommended).
    token: str = field(default_factory=lambda: os.environ.get("KB_TOKEN", ""))
    max_body_bytes: int = field(default_factory=lambda: int(os.environ.get("KB_MAX_BODY_BYTES", "2000000")))
    spool_max_bytes: int = field(default_factory=lambda: int(os.environ.get("KB_SPOOL_MAX_BYTES", "50000000")))
    spool_max_attempts: int = field(default_factory=lambda: int(os.environ.get("KB_SPOOL_MAX_ATTEMPTS", "5")))
    embeddings: bool = field(default_factory=lambda: os.environ.get("KB_EMBEDDINGS", "1") != "0")
    embed_model: str = field(default_factory=lambda: os.environ.get("KB_EMBED_MODEL", "BAAI/bge-small-en-v1.5"))
    embed_cache: str = field(default_factory=lambda: os.environ.get("KB_EMBED_CACHE", "/data/models"))
    # Cosine similarity below this is treated as unrelated (bge-small: related 0.64-0.75, unrelated up to ~0.56).
    min_similarity: float = field(default_factory=lambda: float(os.environ.get("KB_MIN_SIMILARITY", "0.6")))
    path_map: list[tuple[str, str]] = field(default_factory=_host_roots)


settings = Settings()
