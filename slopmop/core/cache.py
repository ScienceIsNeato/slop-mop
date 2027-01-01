"""Fingerprint-based result cache for quality gate checks.

When source files and configuration haven't changed between runs,
re-running every check from scratch is wasted work.  This module
computes a project-wide fingerprint (based on file modification times
and config content) and caches check results keyed by that fingerprint.

On a cache hit the executor returns the stored result instantly,
making back-to-back ``sm swab`` runs take virtually zero time.

Cache location: ``.slopmop/cache.json`` (separate from timings.json).

Design decisions:
- **Project-wide fingerprint**: One fingerprint covers all checks.
  If *any* source file changes, all caches invalidate.  Conservative
  but cheap and always correct.
- **ERROR results are not cached**: Errors are often transient (missing
  tool, network issue) and should be retried.
- **auto_fixed results are not cached**: Auto-fix is a side effect;
  caching would skip the fix on the next run.
"""

import hashlib
import json
import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, cast

from slopmop.checks.base import NAMING_KEYS, SOURCE_EXTENSIONS, iter_project_files
from slopmop.core.result import CheckResult, CheckStatus
from slopmop.utils import as_str_list

logger = logging.getLogger(__name__)

CACHE_DIR = ".slopmop"
CACHE_FILE = "cache.json"

# Directories to skip when computing the source fingerprint.
# Dot-directories are excluded automatically via d.startswith(".") in the
# walk filter; this set covers non-dot noise dirs.
_EXCLUDED_DIRS = {
    "node_modules",
    "venv",  # non-hidden venv installs
    "__pycache__",
    "dist",
    "build",
    "htmlcov",
    "cursor-rules",
    "logs",
}

# Non-code inputs that still change what a gate should conclude. Markdown is
# here because some gates read generated docs and README state; excluding docs
# would let those gates return stale cache hits.
_NON_CODE_EXTENSIONS = {
    ".md",
    ".json",
    ".cfg",
    ".ini",
    ".lock",
    ".arb",
}

# Source extensions to include in the fingerprint.
#
# Derived from the language list rather than kept in parallel with it. A
# hand-maintained copy had drifted: it never gained ``.dart``, so a Dart-only
# edit left the fingerprint unchanged and every Dart gate replayed its last
# cached PASS — a formatter rejecting a file while slop-mop reported it clean
# (#364). Go, Rust, Java, Kotlin, Swift, C, C++, C#, PHP and Ruby were invisible
# for the same reason. One list means the next language added cannot be
# forgotten here.
_SOURCE_EXTENSIONS = set(SOURCE_EXTENSIONS) | _NON_CODE_EXTENSIONS


def _cache_path(project_root: str) -> Path:
    return Path(project_root) / CACHE_DIR / CACHE_FILE


def named_dirs_in(config: Any) -> List[str]:
    """Every directory any part of *config* names as one to scan.

    A gate told to read ``dist`` has to have ``dist`` in its fingerprint too,
    or an edit there replays the last cached pass (#393).
    """
    if not isinstance(config, dict):
        return []
    found: List[str] = []
    for key, value in cast(Dict[str, Any], config).items():
        if key in NAMING_KEYS:
            found.extend(as_str_list(value))
        else:
            found.extend(named_dirs_in(value))
    return found


def hash_file_scope(
    project_root: str,
    dirs: list[str],
    extensions: set[str],
    config: Dict[str, Any],
    exclude_dirs: Optional[set[str]] = None,
) -> str:
    """Compute a fingerprint scoped to specific directories and extensions.

    Used by checks that override ``BaseCheck.cache_inputs()`` to declare
    a narrow input scope.  Only files matching *dirs* and *extensions*
    contribute to the hash, so edits outside this scope won't invalidate
    the check's cache.

    Args:
        project_root: Project root directory.
        dirs: Directories to scan (relative to root, e.g. ``["slopmop"]``).
        extensions: File extensions to include (e.g. ``{".py"}``).
        config: Check-specific config dict — hashed so config changes
            also invalidate the cache.
        exclude_dirs: Extra directories to exclude (merged with the
            module-level ``_EXCLUDED_DIRS``).

    Returns:
        Hex digest string.
    """
    hasher = hashlib.sha256()
    root = Path(project_root)

    # 1. Hash the check config so config changes invalidate
    hasher.update(b"config:")
    hasher.update(json.dumps(config, sort_keys=True).encode())

    # 2. Collect paths, sort, then stream reads into the hasher.
    # Content hashing rather than mtime means IDE auto-saves or git
    # operations that touch mtimes without changing content won't bust
    # the cache — only genuine content changes do.
    # Streaming avoids holding all file contents in memory at once.
    # Same file set the gate will actually scan, so a gitignored file can
    # neither contribute to the key nor bust the cache when it changes.
    paths: list[tuple[str, Path]] = [
        (str(file_path.relative_to(root)), file_path)
        for file_path in iter_project_files(
            project_root,
            extensions=extensions,
            exclude_dirs=exclude_dirs,
            include_dirs=dirs,
            default_excludes=_EXCLUDED_DIRS,
            named_dirs=named_dirs_in(config),
        )
    ]

    paths.sort(key=lambda e: e[0])
    for rel_path, file_path in paths:
        try:
            content = file_path.read_bytes()
        except OSError:
            continue
        hasher.update(f"file:{rel_path}\n".encode())
        hasher.update(content)

    return hasher.hexdigest()


def compute_fingerprint(
    project_root: str, config: Optional[Dict[str, Any]] = None
) -> str:
    """Compute a project-wide fingerprint from source file mtimes and config.

    The fingerprint changes whenever:
    - Any source file is created, modified, or deleted
    - .sb_config.json changes

    *config* is the resolved configuration the run uses. Directories can be
    named in pyproject.toml or ``SB_CONFIG_FILE`` as well as .sb_config.json,
    so without it only the last of those is consulted.

    Returns a hex digest string.
    """
    hasher = hashlib.sha256()
    root = Path(project_root)

    # 1. Hash .sb_config.json content (if it exists)
    config_path = root / ".sb_config.json"
    named_dirs: List[str] = []
    if config_path.exists():
        try:
            config_bytes = config_path.read_bytes()
            hasher.update(b"config:")
            hasher.update(config_bytes)
            named_dirs = named_dirs_in(json.loads(config_bytes))
        except ValueError:
            pass  # Not JSON; its bytes are hashed, and it names nothing.
        except OSError:
            hasher.update(b"config:unreadable")
    else:
        hasher.update(b"config:missing")
    if config is not None:
        named_dirs = named_dirs_in(config)
    hasher.update(f"named:{sorted(set(named_dirs))}".encode())

    # 2. Collect paths, sort, then stream reads into the hasher.
    # Content hashing rather than mtime: IDE auto-saves, git checkouts,
    # and stash operations that touch mtimes without changing file content
    # won't invalidate the cache — only genuine content changes do.
    # Streaming avoids holding all file contents in memory at once.
    # The project's own files, per git. Tracked dot-directories such as
    # .github stay in the fingerprint, so a workflow edit still invalidates
    # the cache, while ignored trees cannot invalidate anything.
    paths: list[tuple[str, Path]] = [
        (str(file_path.relative_to(root)), file_path)
        for file_path in iter_project_files(
            str(root),
            extensions=_SOURCE_EXTENSIONS,
            default_excludes=_EXCLUDED_DIRS,
            named_dirs=named_dirs,
        )
    ]

    # Sort for deterministic ordering
    paths.sort(key=lambda e: e[0])

    # Stream reads: one file at a time instead of all at once
    for rel_path, file_path in paths:
        try:
            content = file_path.read_bytes()
        except OSError:
            continue
        hasher.update(f"file:{rel_path}\n".encode())
        hasher.update(content)

    return hasher.hexdigest()


def load_cache(project_root: str) -> Dict[str, Any]:
    """Load the cache file, returning an empty dict on any error."""
    path = _cache_path(project_root)
    if not path.exists():
        return {}
    try:
        with open(path) as f:
            data = json.load(f)
        if isinstance(data, dict):
            return cast(Dict[str, Any], data)
        return {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_cache(project_root: str, cache: Dict[str, Any]) -> None:
    """Write the cache dict to disk."""
    path = _cache_path(project_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "w") as f:
            json.dump(cache, f, indent=2)
    except OSError as e:
        logger.debug(f"Failed to write cache: {e}")


def get_cached_result(
    cache: Dict[str, Any],
    check_name: str,
    fingerprint: str,
) -> Optional[CheckResult]:
    """Return cached CheckResult if fingerprint matches, else None."""
    entry = cache.get(check_name)
    if not isinstance(entry, dict):
        return None
    entry_d = cast(Dict[str, Any], entry)
    if entry_d.get("fingerprint") != fingerprint:
        return None
    result_dict = entry_d.get("result")
    if not isinstance(result_dict, dict):
        return None
    try:
        result = CheckResult.from_dict(cast(Dict[str, Any], result_dict))
        result.duration = 0.0
        result.cached = True
        result.cache_timestamp = entry_d.get("timestamp")
        result.cache_commit = entry_d.get("commit")
        return result
    except Exception:
        return None


def _get_head_short(project_root: Optional[str] = None) -> Optional[str]:
    """Return the short (7-char) HEAD commit hash, or None on failure."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            cwd=project_root,
            timeout=5,
        )
        if out.returncode == 0:
            return out.stdout.strip()
    except Exception:
        pass
    return None


def store_result(
    cache: Dict[str, Any],
    check_name: str,
    fingerprint: str,
    result: CheckResult,
    project_root: Optional[str] = None,
) -> bool:
    """Store a check result in the cache dict (call save_cache to persist).

    Skips ERROR results (transient) and auto_fixed results (side-effecting).
    """
    if result.status == CheckStatus.ERROR:
        return False
    if result.auto_fixed:
        return False
    cache[check_name] = {
        "fingerprint": fingerprint,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "commit": _get_head_short(project_root),
        "result": result.to_dict(),
    }
    return True
