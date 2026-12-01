"""Map host paths (Windows or macOS/Linux) into the container mount, find git repos, and hash files."""

import hashlib
import ntpath
import os
import posixpath
import re
from collections import Counter
from functools import lru_cache
from pathlib import Path

from kb.config import settings

_WIN_ABS = re.compile(r"^(?:[A-Za-z]:[\\/]|\\\\[^\\/]+[\\/])")  # C:\x or \\server\share
_PATH_KEYS = ("path", "paths", "file_path", "filePath", "file", "directory", "cwd")


def is_absolute(path: str | None) -> bool:
    """True for absolute host paths: C:\\x on Windows, /x on macOS/Linux."""
    return bool(path) and (bool(_WIN_ABS.match(path)) or (path.startswith("/") and len(path) > 1))


def separator(path: str) -> str:
    return "\\" if _WIN_ABS.match(path) else "/"


def normalize(path: str) -> str:
    if _WIN_ABS.match(path):
        return ntpath.normpath(path)  # also collapses .. so a path cannot climb out of its root
    if path.startswith("/"):
        return posixpath.normpath(path)
    return path


def to_mount(path: str | None, path_map: list[tuple[str, str]] | None = None) -> Path | None:
    """Translate a host path into its location inside the container, or None if unmapped."""
    if not is_absolute(path):
        return None
    p = normalize(path)
    sep = separator(p)
    mapping = path_map if path_map is not None else settings.path_map
    if not mapping:
        # Running directly on the host (tests, backfill): use the path as-is if it matches this OS.
        return Path(p) if (os.name == "nt") == (sep == "\\") else None
    for host, mount in mapping:
        if not is_absolute(host) or separator(host) != sep:
            continue
        host_n = normalize(host).rstrip(sep)  # a drive root "C:\\" becomes "C:"
        if p.lower() == host_n.lower() or p.lower().startswith(host_n.lower() + sep):
            rel = p[len(host_n) :].strip(sep)
            target = Path(mount, *rel.split(sep)) if rel else Path(mount)
            # Symlinks and odd segments must not lead outside the mount.
            return target if target.resolve().is_relative_to(Path(mount).resolve()) else None
    return None


@lru_cache(maxsize=4096)
def _repo_for_mount_dir(mount_dir: str) -> str | None:
    d = Path(mount_dir)
    for candidate in (d, *d.parents):
        if (candidate / ".git").exists():
            return candidate.name
        if str(candidate) in ("/", ""):
            break
    return None


def repo_for(path: str | None) -> str | None:
    """Name of the git repo containing a host path (folder name of the git root)."""
    mounted = to_mount(path)
    if mounted is None:
        return None
    directory = mounted if mounted.is_dir() else mounted.parent
    return _repo_for_mount_dir(str(directory))


def majority_repo(paths: list[str] | None) -> str | None:
    """The repo most of these paths belong to (ties go to the first seen), or None."""
    counts = Counter(r for r in (repo_for(p) for p in paths or []) if r)
    return counts.most_common(1)[0][0] if counts else None


def file_state(path: str) -> tuple[str, float | None]:
    """('file', mtime) | ('missing', None) | ('dir', None) | ('unmapped', None) for staleness checks."""
    mounted = to_mount(path)
    if mounted is None:
        return "unmapped", None
    try:
        st = mounted.stat()
    except OSError:
        # Missing only counts when the mount itself is visible (top-level folder exists).
        top = mounted.parents[-2] if len(mounted.parents) >= 2 else mounted.parent
        return ("missing", None) if top.exists() else ("unmapped", None)
    return ("dir", None) if mounted.is_dir() else ("file", st.st_mtime)


def extract_paths(args: object) -> list[str]:
    """Absolute host paths referenced by a tool call's arguments."""
    found: list[str] = []
    if not isinstance(args, dict):
        return found
    for key in _PATH_KEYS:
        value = args.get(key)
        values = value if isinstance(value, list) else [value]
        for v in values:
            if isinstance(v, str) and is_absolute(v):
                found.append(normalize(v))
    return list(dict.fromkeys(found))


def sha256_of(path: str) -> str | None:
    mounted = to_mount(path)
    if mounted is None or not mounted.is_file():
        return None
    h = hashlib.sha256()
    with mounted.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
