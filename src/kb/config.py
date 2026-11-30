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
            roots.append((host.strip().rstrip("\\/"), mount.strip().rstrip("/")))
    return roots


@dataclass(frozen=True)
class Settings:
    database_url: str = field(default_factory=lambda: os.environ.get("KB_DATABASE_URL", ""))
    spool_dir: Path = field(default_factory=lambda: Path(os.environ.get("KB_SPOOL_DIR", "/data/spool")))
    result_max_chars: int = field(default_factory=lambda: int(os.environ.get("KB_RESULT_MAX_CHARS", "4000")))
    args_max_chars: int = field(default_factory=lambda: int(os.environ.get("KB_ARGS_MAX_CHARS", "8000")))
    retention_days: int = field(default_factory=lambda: int(os.environ.get("KB_RETENTION_DAYS", "180")))
    path_map: list[tuple[str, str]] = field(default_factory=_host_roots)


settings = Settings()
