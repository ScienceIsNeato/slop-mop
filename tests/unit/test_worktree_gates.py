"""Commit gates must run in linked worktrees, not only in the main checkout.

A worktree's private git dir has no hooks: git reads them from the main
checkout. A global hook that looked in the private one found nothing and let
every commit through without a word.

These make real commits with a stand-in ``sm``. The tests they replace compared
the hook's text, and one of them asserted the very line that was wrong.
"""

from __future__ import annotations

import importlib.resources
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from slopmop.checks.base import find_tool
from slopmop.checks.mixins import detect_venv_path
from slopmop.cli.hooks import (
    _generate_hook_script,
    _generate_passthrough_hook,
    get_git_hooks_dir,
)
from slopmop.cli.status import _print_hooks_status

WRAPPER = str(importlib.resources.files("slopmop.data").joinpath("git_wrapper.sh"))


def _write_script(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)


@dataclass
class Checkouts:
    """A repo with a linked worktree, and a log of each fake ``sm`` run."""

    main: Path
    worktree: Path
    sm_log: Path
    global_hooks: Path
    git_config: Path

    def sm_runs(self) -> list[str]:
        """Folder names ``sm`` ran in, in order."""
        if not self.sm_log.exists():
            return []
        return [Path(line).name for line in self.sm_log.read_text().splitlines()]

    def install_repo_hook(self) -> None:
        _write_script(
            self.main / ".git" / "hooks" / "pre-commit", _generate_hook_script("swab")
        )

    def use_global_hook(self, text: str, name: str = "pre-commit") -> None:
        _write_script(self.global_hooks / name, text)
        # By file name, never --global: that would be the developer's own config.
        config = str(self.git_config)
        hooks = str(self.global_hooks)
        _git_in(self.main, "config", "--file", config, "core.hooksPath", hooks)


def _git_in(
    cwd: Path, *args: str, wrapped: bool = False
) -> subprocess.CompletedProcess[str]:
    """Run git in *cwd*, through the press-ganged wrapper when *wrapped*."""
    command = ["bash", WRAPPER] if wrapped else ["git"]
    return subprocess.run([*command, *args], cwd=cwd, capture_output=True, text=True)


def _make_empty_commit(
    cwd: Path, *, wrapped: bool = False
) -> subprocess.CompletedProcess[str]:
    return _git_in(cwd, "commit", "--allow-empty", "-m", "x", wrapped=wrapped)


def _commit_count(cwd: Path) -> int:
    return int(_git_in(cwd, "rev-list", "--count", "HEAD").stdout)


@pytest.fixture
def checkouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_git_env: Path
) -> Checkouts:
    sm_log = tmp_path / "sm.log"
    _write_script(
        tmp_path / "bin" / "sm",
        f'#!/bin/sh\npwd >> "{sm_log}"\nexit "${{FAKE_SM_EXIT:-0}}"\n',
    )
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")

    main = tmp_path / "main"
    main.mkdir()
    _git_in(main, "init", "-q")
    # Deliberately not committed, so the worktree does not get a copy.
    (main / ".sb_config.json").write_text("{}")
    _make_empty_commit(main)
    worktree = tmp_path / "linked"
    added = _git_in(main, "worktree", "add", "-q", str(worktree), "-b", "side")
    assert added.returncode == 0, added.stderr
    hooks = tmp_path / "global-hooks"
    return Checkouts(main, worktree, sm_log, hooks, isolated_git_env)


# A hand-written machine-wide hook that hands over to the repo's own hook, but
# looks for it in the worktree's private git dir.
CUSTOM_GLOBAL_HOOK = """#!/bin/sh
hook="$(git rev-parse --absolute-git-dir)/hooks/pre-commit"
[ -x "$hook" ] && { "$hook" "$@" || exit 1; }
exit 0
"""


class TestWrapperRunsTheGatesGitSkips:
    def test_plain_git_skips_them(self, checkouts: Checkouts):
        """The precondition: without the wrapper this setup checks nothing."""
        checkouts.install_repo_hook()
        checkouts.use_global_hook(CUSTOM_GLOBAL_HOOK)
        assert _make_empty_commit(checkouts.worktree).returncode == 0
        assert checkouts.sm_runs() == []

    def test_wrapper_runs_them_in_the_worktree(self, checkouts: Checkouts):
        checkouts.install_repo_hook()
        checkouts.use_global_hook(CUSTOM_GLOBAL_HOOK)
        result = _make_empty_commit(checkouts.worktree, wrapped=True)
        assert result.returncode == 0, result.stderr
        assert checkouts.sm_runs() == ["linked"]
        assert "skip this repo's gates in worktrees" in result.stderr

    def test_failing_gates_stop_the_commit(
        self, checkouts: Checkouts, monkeypatch: pytest.MonkeyPatch
    ):
        checkouts.install_repo_hook()
        checkouts.use_global_hook(CUSTOM_GLOBAL_HOOK)
        before = _commit_count(checkouts.worktree)
        monkeypatch.setenv("FAKE_SM_EXIT", "1")
        assert _make_empty_commit(checkouts.worktree, wrapped=True).returncode == 1
        assert _commit_count(checkouts.worktree) == before

    @pytest.mark.parametrize("option", ["-C", "--git-dir"])
    def test_finds_the_worktree_through_global_options(
        self, checkouts: Checkouts, option: str
    ):
        """The command need not be run from inside the worktree."""
        checkouts.install_repo_hook()
        checkouts.use_global_hook(CUSTOM_GLOBAL_HOOK)
        if option == "-C":
            args = ["-C", str(checkouts.worktree)]
        else:
            git_dir = _git_in(checkouts.worktree, "rev-parse", "--absolute-git-dir")
            args = ["--git-dir", git_dir.stdout.strip()]
            args += ["--work-tree", str(checkouts.worktree)]
        result = _git_in(
            checkouts.main.parent,
            *args,
            "commit",
            "--allow-empty",
            "-m",
            "x",
            wrapped=True,
        )
        assert result.returncode == 0, result.stderr
        assert checkouts.sm_runs() == ["linked"]

    def test_hooks_folder_changed_for_one_command(self, checkouts: Checkouts):
        """Git would have run the hook, had the command not pointed elsewhere."""
        checkouts.install_repo_hook()
        elsewhere = ["-c", f"core.hooksPath={checkouts.global_hooks}"]
        args = [*elsewhere, "commit", "--allow-empty", "-m", "x"]
        assert _git_in(checkouts.worktree, *args, wrapped=True).returncode == 0
        assert checkouts.sm_runs() == ["linked"]

    def test_a_message_is_not_mistaken_for_a_dry_run(self, checkouts: Checkouts):
        checkouts.install_repo_hook()
        checkouts.use_global_hook(CUSTOM_GLOBAL_HOOK)
        args = ["commit", "--allow-empty", "-am", "--dry-run"]
        _git_in(checkouts.worktree, *args, wrapped=True)
        assert checkouts.sm_runs() == ["linked"]


class TestWrapperStaysOutOfTheWay:
    def test_main_checkout_is_left_to_git(self, checkouts: Checkouts):
        checkouts.install_repo_hook()
        checkouts.use_global_hook(CUSTOM_GLOBAL_HOOK)
        _make_empty_commit(checkouts.main, wrapped=True)
        assert checkouts.sm_runs() == ["main"]

    def test_runs_once_when_git_finds_the_hook_itself(self, checkouts: Checkouts):
        checkouts.install_repo_hook()
        _make_empty_commit(checkouts.worktree, wrapped=True)
        assert checkouts.sm_runs() == ["linked"]

    def test_runs_once_under_our_own_global_hook(self, checkouts: Checkouts):
        checkouts.install_repo_hook()
        checkouts.use_global_hook(_generate_hook_script("swab", global_install=True))
        _make_empty_commit(checkouts.worktree, wrapped=True)
        assert checkouts.sm_runs() == ["linked"]

    def test_covers_our_global_hook_from_before_the_fix(self, checkouts: Checkouts):
        """Installed hooks are not rewritten by an upgrade."""
        checkouts.install_repo_hook()
        new = _generate_hook_script("swab", global_install=True)
        old = new.replace("--git-common-dir", "--git-dir").replace("/../", "/none/")
        checkouts.use_global_hook(old)
        _make_empty_commit(checkouts.worktree, wrapped=True)
        assert checkouts.sm_runs() == ["linked"]

    def test_repo_without_the_hook_is_not_gated(self, checkouts: Checkouts):
        checkouts.use_global_hook(CUSTOM_GLOBAL_HOOK)
        assert _make_empty_commit(checkouts.worktree, wrapped=True).returncode == 0
        assert checkouts.sm_runs() == []

    def test_other_tools_hooks_are_not_run(self, checkouts: Checkouts):
        """Only slop-mop's hook is ours to run on someone's behalf."""
        marker = checkouts.main.parent / "ran"
        _write_script(
            checkouts.main / ".git" / "hooks" / "pre-commit",
            f'#!/bin/sh\ntouch "{marker}"\n',
        )
        checkouts.use_global_hook(CUSTOM_GLOBAL_HOOK)
        assert _make_empty_commit(checkouts.worktree, wrapped=True).returncode == 0
        assert not marker.exists()

    @pytest.mark.parametrize(
        "args", [["status"], ["commit", "-h"], ["commit", "--dry-run"]]
    )
    def test_commands_that_do_not_commit(self, checkouts: Checkouts, args: list[str]):
        checkouts.install_repo_hook()
        checkouts.use_global_hook(CUSTOM_GLOBAL_HOOK)
        _git_in(checkouts.worktree, *args, wrapped=True)
        assert checkouts.sm_runs() == []


class TestOurGlobalHookInAWorktree:
    @pytest.mark.parametrize("config", [".sb_config.json", "pyproject.toml"])
    def test_gates_run(self, checkouts: Checkouts, config: str):
        """The config file is uncommitted, so only the main checkout has it."""
        (checkouts.main / ".sb_config.json").unlink()
        (checkouts.main / config).write_text("[tool.slopmop]\n")
        checkouts.use_global_hook(_generate_hook_script("swab", global_install=True))
        _make_empty_commit(checkouts.worktree)
        assert checkouts.sm_runs() == ["linked"]

    def test_pyproject_with_only_gate_tables_counts_as_using_it(
        self, checkouts: Checkouts
    ):
        """``[tool.slopmop.<category>...]`` configures it without a bare table."""
        (checkouts.main / ".sb_config.json").unlink()
        (checkouts.main / "pyproject.toml").write_text(
            '[tool.slopmop.myopia.gates."x"]\nenabled = true\n'
        )
        checkouts.use_global_hook(_generate_hook_script("swab", global_install=True))
        _make_empty_commit(checkouts.main)
        assert checkouts.sm_runs() == ["main"]

    def test_repo_that_does_not_use_slop_mop_is_left_alone(self, checkouts: Checkouts):
        (checkouts.main / ".sb_config.json").unlink()
        checkouts.use_global_hook(_generate_hook_script("swab", global_install=True))
        assert _make_empty_commit(checkouts.worktree).returncode == 0
        assert checkouts.sm_runs() == []

    @pytest.mark.parametrize("hook", ["pre-commit", "commit-msg"])
    def test_hands_over_to_the_repos_own_hook(self, checkouts: Checkouts, hook: str):
        marker = checkouts.main.parent / "ran"
        _write_script(
            checkouts.main / ".git" / "hooks" / hook, f'#!/bin/sh\ntouch "{marker}"\n'
        )
        text = (
            _generate_hook_script("swab", global_install=True)
            if hook == "pre-commit"
            else _generate_passthrough_hook(hook)
        )
        checkouts.use_global_hook(text, hook)
        _make_empty_commit(checkouts.worktree)
        assert marker.exists()


class TestHooksDir:
    def test_worktree_uses_the_folder_git_reads(self, checkouts: Checkouts):
        found = get_git_hooks_dir(checkouts.worktree)
        assert found is not None
        assert found.resolve() == (checkouts.main / ".git" / "hooks").resolve()

    def test_submodule_keeps_its_own(self, tmp_path: Path):
        own = tmp_path / "super" / ".git" / "modules" / "sub"
        own.mkdir(parents=True)
        sub = tmp_path / "super" / "sub"
        sub.mkdir()
        (sub / ".git").write_text("gitdir: ../.git/modules/sub\n")
        found = get_git_hooks_dir(sub)
        assert found is not None
        assert found.resolve() == (own / "hooks").resolve()

    def test_status_sees_the_hook_from_a_worktree(
        self, checkouts: Checkouts, capsys: pytest.CaptureFixture[str]
    ):
        checkouts.install_repo_hook()
        _print_hooks_status(checkouts.worktree)
        out = capsys.readouterr().out
        assert "pre-commit" in out
        assert "No hooks directory" not in out


class TestWorktreeUsesTheProjectsTools:
    """Gates that now block a commit must not fail it for the wrong reason.

    mypy came from PATH instead of the project venv, could not see the
    project's type stubs, and reported errors in clean code.
    """

    def test_tool_comes_from_the_main_checkout(
        self, checkouts: Checkouts, monkeypatch: pytest.MonkeyPatch
    ):
        tool = checkouts.main / "venv" / "bin" / "mypy"
        _write_script(tool, "#!/bin/sh\n")
        other = checkouts.main.parent / "other"
        _write_script(other / "bin" / "mypy", "#!/bin/sh\n")
        monkeypatch.setenv("VIRTUAL_ENV", str(other))
        found = find_tool("mypy", str(checkouts.worktree))
        assert found is not None
        assert Path(found).resolve() == tool.resolve()

    def test_a_worktrees_own_venv_still_wins(self, checkouts: Checkouts):
        for root in (checkouts.main, checkouts.worktree):
            _write_script(root / "venv" / "bin" / "mypy", "#!/bin/sh\n")
        found = find_tool("mypy", str(checkouts.worktree))
        assert found == str(checkouts.worktree / "venv" / "bin" / "mypy")

    def test_pyright_is_given_the_main_checkouts_venv(self, checkouts: Checkouts):
        """An empty ``venv`` is passed over, as it is when choosing a python."""
        (checkouts.main / "venv").mkdir()
        _write_script(checkouts.main / ".venv" / "bin" / "python", "#!/bin/sh\n")
        parent, name = detect_venv_path(str(checkouts.worktree))
        assert parent is not None
        assert (Path(parent).resolve(), name) == (checkouts.main.resolve(), ".venv")


def test_test_repos_ignore_the_repo_being_committed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
):
    """This suite runs in a pre-commit hook, where git names its own repo."""
    monkeypatch.delenv("GIT_DIR", raising=False)
    real = tmp_path / "real"
    real.mkdir()
    _git_in(real, "init", "-q")
    monkeypatch.setenv("GIT_DIR", str(real / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/index")
    repos: Checkouts = request.getfixturevalue("checkouts")
    assert _commit_count(repos.main) == 1
    monkeypatch.delenv("GIT_DIR", raising=False)
    assert _git_in(real, "rev-parse", "--verify", "HEAD").returncode != 0


def test_sm_is_told_a_commit_is_under_way_when_git_does_not_run_the_hook(
    checkouts: Checkouts, tmp_path: Path
) -> None:
    """sm stages its repairs only during a commit, which git normally signals."""
    told = tmp_path / "told"
    _write_script(
        tmp_path / "bin" / "sm", f'#!/bin/sh\necho "$SLOPMOP_COMMIT_HOOK" > "{told}"\n'
    )
    checkouts.install_repo_hook()
    checkouts.use_global_hook(CUSTOM_GLOBAL_HOOK)
    assert _make_empty_commit(checkouts.worktree, wrapped=True).returncode == 0
    assert told.read_text().strip() == "1"
