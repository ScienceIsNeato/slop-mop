"""Get auto-fix repairs into the commit that triggered them (#390).

A pre-commit hook judges the working tree, but git commits the index. Auto-fix
repaired the working copy, the gate passed on it, and the unrepaired version
was what got committed.

Inside a commit hook, a repair to a file that was fully staged is staged too. A
file with unstaged changes cannot be handled that way, because staging it would
add changes its author left out. Nor can a commit of named paths
(``git commit file.py``), which git builds in a temporary index. Those stop the
commit instead.

Each repair is staged as soon as it is made, whatever becomes of the run. If
another gate failed, or the run was interrupted, the next attempt would
otherwise find the working copy clean and commit the broken version after all.
For the same reason a stopped file is remembered until its staged copy changes.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, Optional, Set, Tuple, cast

from slopmop.utils.proc import bounded_run

#: Set by the git wrapper when it runs the hook itself, ahead of git.
COMMIT_HOOK_ENV = "SLOPMOP_COMMIT_HOOK"
_PENDING_FILE = Path(".slopmop") / "unstaged-repairs.json"


def _in_commit_hook() -> bool:
    """Git names the index it is committing when it runs a commit hook."""
    return bool(os.environ.get("GIT_INDEX_FILE") or os.environ.get(COMMIT_HOOK_ENV))


def _digest(path: Path) -> Optional[str]:
    """Content hash of a regular file; None for anything else."""
    try:
        if path.is_symlink() or not path.is_file():
            return None
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


class StagedRepairs:
    """Tracks what auto-fix does to the files in the commit being made."""

    def __init__(self, top: Path) -> None:
        self._top = top
        self._lock = threading.Lock()
        self._added: Set[str] = set()
        self._error: Optional[Exception] = None
        #: Why the commit must not go ahead, once ``settle`` has said so.
        self.blocked_reason: Optional[str] = None
        self._staged = self._paths("diff", "--cached", "--diff-filter=d")
        # ``git commit <path>`` commits from a throwaway index named like this.
        index = Path(os.environ.get("GIT_INDEX_FILE", "")).name
        self._throwaway_index = index.startswith("next-index-")

    @classmethod
    def for_this_commit(cls, project_root: Path) -> Optional["StagedRepairs"]:
        """A tracker when a commit hook is running, otherwise None."""
        if not _in_commit_hook():
            return None
        try:
            # The environment is passed on as is: it names the index to use.
            top = bounded_run(
                ["git", "rev-parse", "--show-toplevel"],
                cwd=project_root,
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            return cls(Path(top))
        except (OSError, subprocess.SubprocessError):
            return None

    def _git(self, *args: str) -> str:
        return bounded_run(
            ["git", *args],
            cwd=self._top,
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def _paths(self, *args: str) -> Set[str]:
        listing = self._git(*args, "--name-only", "--no-ext-diff", "-z")
        return {path for path in listing.split("\0") if path}

    @contextlib.contextmanager
    def watch(self) -> Iterator[None]:
        """Note which staged files change while a gate's auto-fix runs.

        Comparing around each fix, rather than around the whole run, keeps an
        edit made elsewhere in the meantime from being taken for a repair, or
        staged along with one. Fixes take turns, so that none sees another's
        half-finished work as such an edit.
        """
        with self._lock:
            unstaged = self._unstaged_now()
            before = {path: _digest(self._top / path) for path in self._staged}
            try:
                yield
            finally:
                changed = {
                    path
                    for path, digest in before.items()
                    if digest is not None and _digest(self._top / path) != digest
                }
                if changed:
                    self._stage(changed, unstaged)

    def _unstaged_now(self) -> Set[str]:
        """Files whose working copy differs from what is staged."""
        try:
            return self._paths("diff")
        except (OSError, subprocess.SubprocessError) as exc:
            self._error = exc
            return set(self._staged)  # Unknown, so none is safe to stage.

    def _stage(self, repaired: Set[str], unstaged: Set[str]) -> None:
        unsafe = repaired if self._throwaway_index else repaired & unstaged
        safe = sorted(repaired - unsafe)
        try:
            # All of them first: if staging fails, the next attempt finds the
            # working copy repaired and has only this to go by.
            pending, elsewhere = self._pending()
            pending = {**elsewhere, **pending, **self._staged_blobs(repaired)}
            self._remember(pending)
            if safe:
                # -u touches only files git already tracks.
                self._git("add", "-u", "--", *(f":(top,literal){p}" for p in safe))
                self._added.update(safe)
                self._remember({p: b for p, b in pending.items() if p not in safe})
        except (OSError, subprocess.SubprocessError) as exc:
            self._error = exc

    def settle(self) -> bool:
        """Report on the repairs. False when the commit must not go ahead."""
        if self._added:
            _say(f"🧹 slop-mop staged its repairs to {_listing(self._added)}")
        try:
            pending, elsewhere = self._pending()
            self._remember({**elsewhere, **pending})
        except (OSError, subprocess.SubprocessError) as exc:
            self._error = exc
            pending = {}
        if self._error is not None:
            self.blocked_reason = (
                f"slop-mop repaired files but could not stage them: {self._error}"
            )
            _say(f"❌ {self.blocked_reason}")
            return False
        if pending:
            self.blocked_reason = (
                "slop-mop repaired files it cannot stage for you: "
                f"{_listing(pending)}"
            )
            _say(
                f"❌ Commit stopped: {self.blocked_reason}\n"
                "   They have other changes you did not stage, or the commit "
                "names its files.\n"
                "   Stage what you want with `git add` (or `git add -p`), then "
                "commit again."
            )
        return not pending

    def _pending(self) -> Tuple[Dict[str, str], Dict[str, str]]:
        """Remembered files still staged unrepaired, and those not in this commit.

        ``git commit other.py`` leaves the stopped file staged for a later
        commit, so its record has to outlive this one without blocking it.
        """
        remembered = _load_pending(self._top / _PENDING_FILE)
        staged_now = self._staged_blobs(set(remembered) & self._staged)
        return (
            {p: blob for p, blob in staged_now.items() if remembered[p] == blob},
            {p: blob for p, blob in remembered.items() if p not in self._staged},
        )

    def _remember(self, pending: Dict[str, str]) -> None:
        store = self._top / _PENDING_FILE
        if pending:
            store.parent.mkdir(parents=True, exist_ok=True)
            store.write_text(json.dumps(pending, indent=2), encoding="utf-8")
        else:
            store.unlink(missing_ok=True)

    def _staged_blobs(self, paths: Iterable[str]) -> Dict[str, str]:
        """The object id git has staged for each path."""
        specs = [f":(top,literal){path}" for path in sorted(paths)]
        if not specs:
            return {}
        listing = self._git("ls-files", "-s", "-z", "--", *specs)
        blobs: Dict[str, str] = {}
        for entry in listing.split("\0"):
            if entry:
                meta, path = entry.split("\t", 1)
                blobs[path] = meta.split()[1]
        return blobs


def _load_pending(store: Path) -> Dict[str, str]:
    try:
        data: Any = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in cast(Dict[Any, Any], data).items()}


def _listing(names: Iterable[str]) -> str:
    paths = sorted(names)
    shown = ", ".join(paths[:5])
    extra = len(paths) - 5
    return f"{shown} and {extra} more" if extra > 0 else shown


def _say(message: str) -> None:
    """Stderr, so JSON and porcelain output on stdout stay parseable."""
    print(message, file=sys.stderr)
