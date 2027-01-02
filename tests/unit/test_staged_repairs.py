"""Auto-fix repairs must end up in the commit, or stop it (#390).

The first half makes real commits through the real hook and this checkout's
``sm``. The second half drives the tracker directly, in the environment git
gives a hook.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Callable

import pytest

import slopmop
from slopmop.checks.base import git_project_files
from slopmop.cli.hooks import _generate_hook_script
from slopmop.core.staged_repairs import COMMIT_HOOK_ENV, StagedRepairs

UGLY = "def  probe( a,b ):\n    return a+b\n"
TIDY = "def probe(a, b):\n    return a + b\n"

Git = Callable[..., "subprocess.CompletedProcess[str]"]


@pytest.fixture
def git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_git_env: Path) -> Git:
    """Git in a repo with one commit, and ``repo`` as its folder."""
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")
    repo = tmp_path / "repo"
    repo.mkdir()

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=repo, capture_output=True, text=True, timeout=60
        )

    run("init", "-q")
    (repo / ".gitignore").write_text(".slopmop/\n")
    (repo / ".sb_config.json").write_text("{}")
    (repo / "kept.py").write_text(TIDY)
    run("add", "-A")
    assert run("commit", "-qm", "base").returncode == 0
    return run


@pytest.fixture
def commit_repo(tmp_path: Path, git: Git) -> Path:
    return tmp_path / "repo"


@pytest.fixture
def hooked(commit_repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The repo, with the managed hook calling this checkout's ``sm``."""
    source = Path(slopmop.__file__).resolve().parent.parent
    sm = tmp_path / "bin" / "sm"
    sm.parent.mkdir()
    sm.write_text(
        f'#!/bin/sh\nPYTHONPATH="{source}" exec "{sys.executable}" '
        '-m slopmop.sm "$@" --auto-fix -g laziness:sloppy-formatting.py\n'
    )
    sm.chmod(0o755)
    monkeypatch.setenv("PATH", f"{sm.parent}{os.pathsep}{os.environ['PATH']}")
    hook = commit_repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(_generate_hook_script("swab"))
    hook.chmod(0o755)
    return commit_repo


def test_the_commit_holds_the_repaired_file(hooked: Path, git: Git) -> None:
    (hooked / "a.py").write_text(UGLY)
    (hooked / "kept.py").write_text(TIDY + "\n\n# not part of this commit\n")
    git("add", "a.py")
    done = git("commit", "-m", "x")
    assert done.returncode == 0, done.stderr
    assert git("show", "HEAD:a.py").stdout == TIDY
    assert "staged its repairs to a.py" in done.stderr
    # The unrelated edit is still there, and still not staged.
    assert git("show", "HEAD:kept.py").stdout == TIDY
    assert git("status", "--porcelain").stdout == " M kept.py\n"


def test_a_partly_staged_file_stops_the_commit_until_restaged(
    hooked: Path, git: Git
) -> None:
    (hooked / "a.py").write_text(UGLY)
    git("add", "a.py")
    (hooked / "a.py").write_text(UGLY + "\n\nleft_out = 1\n")

    # Twice: on the second try the working copy is already clean.
    for _ in range(2):
        stopped = git("commit", "-m", "x")
        assert stopped.returncode != 0
        assert "Commit stopped" in stopped.stderr and "a.py" in stopped.stderr
        assert git("show", ":a.py").stdout == UGLY, "nothing was staged behind them"

    git("add", "a.py")
    done = git("commit", "-m", "x")
    assert done.returncode == 0, done.stderr
    assert git("show", "HEAD:a.py").stdout.startswith(TIDY)


def test_commit_all_holds_the_repaired_file(hooked: Path, git: Git) -> None:
    (hooked / "kept.py").write_text(UGLY.replace("probe", "renamed"))
    done = git("commit", "-am", "x")
    assert done.returncode == 0, done.stderr
    assert git("show", "HEAD:kept.py").stdout == TIDY.replace("probe", "renamed")
    assert git("status", "--porcelain").stdout == ""


def test_a_commit_of_named_files_stops_once(hooked: Path, git: Git) -> None:
    (hooked / "kept.py").write_text(UGLY.replace("probe", "renamed"))
    assert git("commit", "-m", "x", "kept.py").returncode != 0
    done = git("commit", "-m", "x", "kept.py")
    assert done.returncode == 0, done.stderr
    assert git("show", "HEAD:kept.py").stdout == TIDY.replace("probe", "renamed")
    assert git("status", "--porcelain").stdout == ""


def test_committing_another_file_does_not_forget_a_stopped_one(
    hooked: Path, git: Git
) -> None:
    (hooked / "a.py").write_text(UGLY)
    git("add", "a.py")
    (hooked / "a.py").write_text(UGLY + "\n\nleft_out = 1\n")
    assert git("commit", "-m", "x").returncode != 0

    (hooked / "kept.py").write_text(TIDY + "\n\nmore = 1\n")
    other = git("commit", "-m", "x", "kept.py")
    assert other.returncode == 0, other.stderr

    stopped = git("commit", "-m", "x")
    assert stopped.returncode != 0
    assert "a.py" in stopped.stderr
    git("add", "a.py")
    assert git("commit", "-m", "x").returncode == 0
    assert git("show", "HEAD:a.py").stdout.startswith(TIDY)


def test_outside_a_commit_hook_nothing_is_tracked(commit_repo: Path) -> None:
    assert StagedRepairs.for_this_commit(commit_repo) is None


def test_the_wrapper_can_say_a_commit_is_under_way(
    commit_repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(COMMIT_HOOK_ENV, "1")
    assert StagedRepairs.for_this_commit(commit_repo) is not None


def test_a_repair_is_staged_even_if_the_run_is_cut_short(
    commit_repo: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    (commit_repo / "a b [1].py").write_text(UGLY)
    git("add", "-A")
    tracker = _tracker(commit_repo, monkeypatch)
    with pytest.raises(KeyboardInterrupt):
        with tracker.watch():
            (commit_repo / "a b [1].py").write_text(TIDY)
            raise KeyboardInterrupt
    assert git("show", ":a b [1].py").stdout == TIDY


def test_an_edit_made_between_fixes_is_not_a_repair(
    commit_repo: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    (commit_repo / "a.py").write_text(UGLY)
    git("add", "a.py")
    tracker = _tracker(commit_repo, monkeypatch)
    with tracker.watch():
        pass
    (commit_repo / "a.py").write_text("edited = 'by someone else'\n")
    assert tracker.settle() is True
    assert git("show", ":a.py").stdout == UGLY


def test_a_repair_that_cannot_be_staged_stops_the_commit(
    commit_repo: Path,
    git: Git,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (commit_repo / "a.py").write_text(UGLY)
    git("add", "a.py")
    tracker = _tracker(commit_repo, monkeypatch)
    (commit_repo / ".git" / "index.lock").write_text("")
    with tracker.watch():
        (commit_repo / "a.py").write_text(TIDY)
    assert tracker.settle() is False
    assert "could not stage" in capsys.readouterr().err


def test_a_deleted_file_is_not_offered_to_gates(commit_repo: Path) -> None:
    assert "kept.py" in (git_project_files(str(commit_repo), {".py"}) or [])
    (commit_repo / "kept.py").unlink()
    assert git_project_files(str(commit_repo), {".py"}) == []


def _tracker(repo: Path, monkeypatch: pytest.MonkeyPatch) -> StagedRepairs:
    monkeypatch.setenv(COMMIT_HOOK_ENV, "1")
    tracker = StagedRepairs.for_this_commit(repo)
    assert tracker is not None
    return tracker


def test_a_repair_that_was_not_staged_still_stops_the_next_attempt(
    commit_repo: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By then the working copy is repaired, so nothing looks wrong with it."""
    (commit_repo / "kept.py").write_text(UGLY)
    git("add", "kept.py")
    tracker = _tracker(commit_repo, monkeypatch)
    lock = commit_repo / ".git" / "index.lock"
    with tracker.watch():
        (commit_repo / "kept.py").write_text(TIDY + "# fixed\n")
        lock.touch()
    assert tracker.settle() is False
    lock.unlink()

    retry = _tracker(commit_repo, monkeypatch)
    assert retry.settle() is False
    assert "kept.py" in str(retry.blocked_reason)
    git("add", "kept.py")
    assert _tracker(commit_repo, monkeypatch).settle() is True


def test_a_repair_to_another_file_does_not_forget_a_stopped_one(
    commit_repo: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = commit_repo / ".slopmop" / "unstaged-repairs.json"
    store.parent.mkdir(exist_ok=True)
    store.write_text(json.dumps({"stopped.py": "abc"}))
    (commit_repo / "kept.py").write_text(UGLY)
    git("add", "kept.py")
    tracker = _tracker(commit_repo, monkeypatch)
    with tracker.watch():
        (commit_repo / "kept.py").write_text(TIDY + "# fixed\n")
    assert json.loads(store.read_text()) == {"stopped.py": "abc"}
    assert tracker.settle() is True
    assert json.loads(store.read_text()) == {"stopped.py": "abc"}


def test_an_edit_made_during_the_hook_is_not_staged_with_a_repair(
    commit_repo: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    (commit_repo / "kept.py").write_text(UGLY)
    git("add", "kept.py")
    tracker = _tracker(commit_repo, monkeypatch)
    (commit_repo / "kept.py").write_text(UGLY + "mine = 1\n")
    with tracker.watch():
        (commit_repo / "kept.py").write_text(TIDY + "mine = 1\n")
    assert tracker.settle() is False
    assert "mine" not in git("show", ":kept.py").stdout


def test_two_repairs_to_one_file_are_both_staged(
    commit_repo: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    (commit_repo / "kept.py").write_text(UGLY)
    git("add", "kept.py")
    tracker = _tracker(commit_repo, monkeypatch)
    for text in (TIDY + "# one\n", TIDY + "# two\n"):
        with tracker.watch():
            (commit_repo / "kept.py").write_text(text)
    assert tracker.settle() is True
    assert git("show", ":kept.py").stdout.endswith("# two\n")


def test_structured_output_says_the_commit_was_stopped(
    hooked: Path, git: Git, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate passes, so only the envelope can tell a JSON reader (#390)."""
    (hooked / "kept.py").write_text(UGLY)
    git("add", "kept.py")
    (hooked / "kept.py").write_text(UGLY + "mine  = 1\n")
    monkeypatch.setenv(COMMIT_HOOK_ENV, "1")
    for output in ("--json", "--porcelain"):
        run = subprocess.run(
            ["sm", "swab", output], cwd=hooked, capture_output=True, text=True
        )
        assert run.returncode == 1
        assert "cannot stage for you: kept.py" in run.stdout
        if output == "--json":
            envelope = json.loads(run.stdout)
            assert (envelope["status"], envelope["exit_code"]) == ("error", 1)
            assert envelope["diagnostics"][0]["code"] == "commit_blocked"
