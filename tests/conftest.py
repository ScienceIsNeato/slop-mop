"""Pytest configuration and fixtures for slopmop tests."""

import os
from pathlib import Path
from typing import Generator
from unittest.mock import MagicMock, Mock

import pytest

from slopmop.cli import _buff_status as status_mod
from slopmop.cli import buff as buff_mod
from slopmop.cli._buff_mergeability import Mergeability
from slopmop.cli.barnacle import AUTO_FILE_DISABLED_ENVAR
from slopmop.core.result import CheckResult, CheckStatus


@pytest.fixture(autouse=True)
def _disable_barnacle_auto_file(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent tests from creating real upstream GitHub barnacle issues."""

    monkeypatch.setenv(AUTO_FILE_DISABLED_ENVAR, "1")


class _FakeLock:
    """Synchronous no-op context manager for mocking sm_lock in refit tests."""

    def __enter__(self):
        return None

    def __exit__(self, _exc_type, _exc, _tb):
        return False


def fake_lock(_project_root, _verb):
    """Drop-in replacement for sm_lock that never blocks."""
    return _FakeLock()


@pytest.fixture(autouse=True)
def _github_allows_merging(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep buff tests off the network; tests of a blocked merge override it."""
    allowed = Mock(return_value=Mergeability("CLEAN", True))
    monkeypatch.setattr(buff_mod, "_fetch_mergeability", allowed)
    monkeypatch.setattr(status_mod, "_fetch_mergeability", allowed)


@pytest.fixture
def temp_project(tmp_path: Path) -> Generator[Path, None, None]:
    """Create a temporary project directory with Python files."""
    # Create a minimal Python project
    (tmp_path / "setup.py").write_text("# setup")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "__init__.py").write_text("")
    (tmp_path / "src" / "main.py").write_text('''"""Main module."""

def hello() -> str:
    """Return greeting."""
    return "Hello, World!"
''')
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "__init__.py").write_text("")
    (tmp_path / "tests" / "test_main.py").write_text('''"""Tests for main."""

from src.main import hello


def test_hello():
    """Test hello function."""
    assert hello() == "Hello, World!"
''')

    yield tmp_path


@pytest.fixture
def temp_js_project(tmp_path: Path) -> Generator[Path, None, None]:
    """Create a temporary JavaScript project directory."""
    # Create a minimal JS project
    (tmp_path / "package.json").write_text("""{
  "name": "test-project",
  "version": "1.0.0",
  "scripts": {
    "test": "jest"
  },
  "devDependencies": {
    "jest": "^29.0.0"
  }
}""")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "index.js").write_text("""function hello() {
  return "Hello, World!";
}
module.exports = { hello };
""")

    yield tmp_path


@pytest.fixture
def slopmop_root() -> Path:
    """Return the slopmop project root directory."""
    return Path(__file__).parent.parent


# ---------------------------------------------------------------------------
# Shared test helpers
# ---------------------------------------------------------------------------


def make_feedback_result(status: CheckStatus, **kwargs) -> CheckResult:
    """Build a CheckResult for the ``myopia:ignored-feedback`` gate."""
    return CheckResult(
        name="myopia:ignored-feedback",
        status=status,
        duration=0.01,
        output=kwargs.get("output", ""),
        error=kwargs.get("error"),
        fix_suggestion=kwargs.get("fix_suggestion"),
        status_detail=kwargs.get("status_detail"),
    )


def patch_buff_pr_resolution(
    monkeypatch: pytest.MonkeyPatch,
    pr_number: int,
    source: str = "explicit",
) -> Mock:
    """Patch buff PR resolution for inspect command unit tests."""

    resolver = Mock(return_value=(pr_number, source))
    monkeypatch.setattr(buff_mod, "_get_repo_slug", Mock(return_value="o/r"))
    monkeypatch.setattr(buff_mod, "resolve_pr_number_with_source", resolver)
    return resolver


def make_mock_status_registry(all_gates=None, swab_gates=None, scour_gates=None):
    """Build a mock registry for status tests."""
    mock_reg = MagicMock()
    mock_reg.list_checks.return_value = all_gates or []

    def _gate_names_for_level(level, _config=None):
        from slopmop.checks.base import GateLevel

        if level == GateLevel.SWAB:
            return swab_gates or all_gates or []
        return scour_gates or all_gates or []

    mock_reg.get_gate_names_for_level.side_effect = _gate_names_for_level

    mock_check = MagicMock()
    mock_check.is_applicable.return_value = True
    mock_check.skip_reason.return_value = ""
    mock_reg.get_check.return_value = mock_check
    return mock_reg


@pytest.fixture
def isolated_git_env(monkeypatch, tmp_path_factory):
    """Shield real-git tests from the developer's machine git config.

    Functional tests that create real repos and commit in them inherit the
    developer's global/system git config through the environment — most
    destructively a machine-wide ``core.hooksPath`` (e.g. slop-mop's own gang
    hooks), whose hooks then intercept the test repos' commits and change
    observable behavior (tests pass on bare CI runners, fail on hook-managed
    workstations). Point git at an empty global config and a null system
    config so tests see the same bare environment CI does. Env vars propagate
    to every subprocess the code under test spawns.

    Also drop the repo git names for its hooks. The suite runs inside a
    pre-commit hook, where ``GIT_INDEX_FILE`` is set and, in a worktree,
    ``GIT_DIR`` too. Those win over the working directory, so a test's commit
    could land in the repo being committed.
    """
    for var in list(os.environ):
        if var.startswith("GIT_") and not var.startswith("GIT_CONFIG"):
            monkeypatch.delenv(var)
    fake_global = tmp_path_factory.mktemp("gitcfg") / "gitconfig"
    fake_global.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(fake_global))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    return fake_global
