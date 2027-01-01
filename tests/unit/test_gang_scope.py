"""Press-ganged shells enforce slop-mop only in repos that use it.

The marker used to be a ``.slopmop`` folder found anywhere above the current
one. ``sm gang press`` keeps its own files in ``~/.slopmop``, so every repo
under the home folder was treated as a slop-mop repo.
"""

from __future__ import annotations

import importlib.resources
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from slopmop.cli.gang import _generate_aliases_sh

WRAPPER = str(importlib.resources.files("slopmop.data").joinpath("git_wrapper.sh"))

pytestmark = pytest.mark.usefixtures("isolated_git_env")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A press-ganged home folder, with stand-in tools on PATH."""
    for tool in ("sm", "mypy"):
        script = tmp_path / "bin" / tool
        script.parent.mkdir(exist_ok=True)
        script.write_text(f"#!/bin/sh\necho real-{tool}\n")
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "t")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")
    home = tmp_path / "home"
    (home / ".slopmop").mkdir(parents=True)
    (home / ".slopmop" / "aliases.sh").write_bytes(_generate_aliases_sh("0"))
    monkeypatch.setenv("HOME", str(home))
    return home


def _new_repo(path: Path, **files: str) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    for name, text in files.items():
        (path / name).write_text(text)
    return path


CONFIG = {".sb_config.json": "{}"}
PYPROJECT = {"pyproject.toml": '[tool.slopmop.myopia.gates."x"]\nenabled = true\n'}


def _mypy_is_blocked(home: Path, cwd: Path, shell: str = "bash") -> bool:
    aliases = shlex.quote(str(home / ".slopmop" / "aliases.sh"))
    result = subprocess.run(
        [shell, "-c", f"source {aliases}; mypy x.py"],
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    blocked = "[slop-mop]" in result.stderr
    assert blocked != ("real-mypy" in result.stdout), result
    return blocked


def _wrapped_git(cwd: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", WRAPPER, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**os.environ, **env},
    )


EMPTY_COMMIT = ("commit", "--allow-empty", "-m", "x")


class TestReposWithoutSlopMop:
    def test_tools_run_normally_under_the_home_folder(self, home: Path):
        assert not _mypy_is_blocked(home, _new_repo(home / "plain"))

    def test_a_leftover_cache_folder_does_not_opt_in(self, home: Path):
        repo = _new_repo(home / "plain")
        (repo / ".slopmop").mkdir()
        assert not _mypy_is_blocked(home, repo)
        assert _wrapped_git(repo, *EMPTY_COMMIT, "--no-verify").returncode == 0

    def test_a_repo_cloned_inside_a_slop_mop_project(self, home: Path):
        outer = _new_repo(home / "outer", **CONFIG)
        inner = _new_repo(outer / "vendor" / "inner")
        assert not _mypy_is_blocked(home, inner)
        assert _wrapped_git(inner, *EMPTY_COMMIT, "--no-verify").returncode == 0

    @pytest.mark.parametrize("flag", ["--no-verify", "-n"])
    def test_hook_bypass_flags_are_allowed(self, home: Path, flag: str):
        result = _wrapped_git(_new_repo(home / "plain"), *EMPTY_COMMIT, flag)
        assert result.returncode == 0, result.stdout

    def test_skip_variable_is_allowed(self, home: Path):
        repo = _new_repo(home / "plain")
        assert _wrapped_git(repo, *EMPTY_COMMIT, SKIP="lint").returncode == 0


class TestReposWithSlopMop:
    @pytest.mark.parametrize("files", [CONFIG, PYPROJECT], ids=["json", "pyproject"])
    def test_still_enforced(self, home: Path, files: dict[str, str]):
        repo = _new_repo(home / "bolted", **files)
        (repo / "src" / "deep").mkdir(parents=True)
        for cwd in (repo, repo / "src" / "deep"):
            assert _mypy_is_blocked(home, cwd)
            assert _wrapped_git(cwd, *EMPTY_COMMIT, "--no-verify").returncode == 1
            assert _wrapped_git(cwd, *EMPTY_COMMIT, "-n").returncode == 1
            assert _wrapped_git(cwd, *EMPTY_COMMIT, SKIP="lint").returncode == 1

    @pytest.mark.skipif(shutil.which("zsh") is None, reason="zsh not installed")
    def test_zsh_reads_the_same_check(self, home: Path):
        bolted = _new_repo(home / "bolted", **PYPROJECT)
        assert _mypy_is_blocked(home, bolted, "zsh")
        assert not _mypy_is_blocked(home, _new_repo(home / "plain"), "zsh")

    def test_bypass_is_blocked_from_anywhere(self, home: Path):
        """Pointing git at the repo from outside is not a way around it."""
        repo = _new_repo(home / "bolted", **CONFIG)
        elsewhere = home / "elsewhere"
        elsewhere.mkdir()
        for options in (
            ["-C", str(repo)],
            ["--git-dir", str(repo / ".git"), "--work-tree", str(elsewhere)],
        ):
            result = _wrapped_git(elsewhere, *options, *EMPTY_COMMIT, "--no-verify")
            assert result.returncode == 1, options
            assert "STOP" in result.stdout

    @pytest.mark.parametrize("files", [CONFIG, PYPROJECT], ids=["json", "pyproject"])
    def test_config_in_a_subfolder_counts(self, home: Path, files: dict[str, str]):
        repo = _new_repo(home / "mono")
        (repo / "app").mkdir()
        for name, text in files.items():
            (repo / "app" / name).write_text(text)
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        assert _wrapped_git(repo, *EMPTY_COMMIT, "--no-verify").returncode == 1
        assert _mypy_is_blocked(home, repo / "app")

    def test_worktree_without_its_own_config(self, home: Path):
        """An uncommitted config file exists only in the main checkout."""
        repo = _new_repo(home / "bolted", **CONFIG)
        subprocess.run(["git", *EMPTY_COMMIT], cwd=repo, check=True)
        linked = home / "linked"
        add = ["git", "worktree", "add", "-q", str(linked), "-b", "side"]
        subprocess.run(add, cwd=repo, check=True)
        assert _wrapped_git(linked, *EMPTY_COMMIT, "--no-verify").returncode == 1
