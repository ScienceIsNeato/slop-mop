"""Tests for base check module."""

from unittest.mock import MagicMock, patch

import pytest

from slopmop.checks.base import (
    BaseCheck,
    Flaw,
    GateCategory,
    GateDiagnosticResult,
    ToolContext,
    find_tool,
)
from slopmop.checks.mixins import (
    JavaScriptCheckMixin,
    PythonCheckMixin,
    has_python_source_files,
)
from slopmop.core.result import CheckResult, CheckStatus


class ConcreteCheck(BaseCheck):
    """Concrete implementation of BaseCheck for testing."""

    @property
    def name(self) -> str:
        return "test-check"

    @property
    def display_name(self) -> str:
        return "Test Check"

    @property
    def category(self) -> GateCategory:
        return GateCategory.OVERCONFIDENCE

    @property
    def flaw(self) -> Flaw:
        return Flaw.OVERCONFIDENCE

    def is_applicable(self, project_root: str) -> bool:
        return True

    def run(self, project_root: str) -> CheckResult:
        return CheckResult(
            name=self.name,
            status=CheckStatus.PASSED,
            duration=0.1,
        )


class TestBaseCheck:
    """Tests for BaseCheck abstract class."""

    def test_init_with_config(self):
        """Test initialization with config."""
        config = {"key": "value"}
        check = ConcreteCheck(config)
        assert check.config == config

    def test_init_with_runner(self):
        """Test initialization with custom runner."""
        mock_runner = MagicMock()
        check = ConcreteCheck({}, runner=mock_runner)
        assert check._runner is mock_runner

    def test_depends_on_default(self):
        """Test default depends_on is empty list."""
        check = ConcreteCheck({})
        assert check.depends_on == []

    def test_can_auto_fix_default(self):
        """Test default can_auto_fix returns False."""
        check = ConcreteCheck({})
        assert check.can_auto_fix() is False

    def test_init_config_default_is_empty(self, tmp_path):
        """BaseCheck opt-in init discovery should default to no overrides."""
        check = ConcreteCheck({})
        assert check.init_config(str(tmp_path)) == {}

    def test_full_config_schema_no_longer_includes_global_config_path(self):
        """Native config-file lookup is gate-owned, not universal."""
        check = ConcreteCheck({})
        field_names = [field.name for field in check.get_full_config_schema()]
        assert "enabled" in field_names
        assert "auto_fix" in field_names
        assert "config_file_path" not in field_names

    def test_auto_fix_default(self, tmp_path):
        """Test default auto_fix returns False."""
        check = ConcreteCheck({})
        assert check.auto_fix(str(tmp_path)) is False

    def test_create_result(self):
        """Test _create_result helper."""
        check = ConcreteCheck({})
        result = check._create_result(
            status=CheckStatus.PASSED,
            duration=1.5,
            output="Test output",
        )

        # Result name is the full_name (category:name)
        assert result.name == "overconfidence:test-check"
        assert result.status == CheckStatus.PASSED
        assert result.duration == 1.5
        assert result.output == "Test output"

    @pytest.mark.filterwarnings("ignore::UserWarning")
    def test_create_result_with_error(self):
        """Test _create_result with error.

        Suppresses the findings-rail UserWarning — this test predates
        SARIF and is checking error/fix_suggestion plumbing, not
        findings.  The rail itself is tested in test_sarif.py.
        """
        check = ConcreteCheck({})
        result = check._create_result(
            status=CheckStatus.FAILED,
            duration=1.0,
            error="Something went wrong",
            fix_suggestion="Fix it",
        )

        assert result.status == CheckStatus.FAILED
        assert result.error == "Something went wrong"
        assert result.fix_suggestion == "Fix it"

    def test_run_command(self, tmp_path):
        """Test _run_command helper.

        find_tool() is mocked to return a predictable resolved path so the
        assertion is stable across environments regardless of which python / echo
        is on PATH.
        """
        mock_runner = MagicMock()
        mock_runner.run.return_value = MagicMock(returncode=0)
        check = ConcreteCheck({}, runner=mock_runner)

        resolved_echo = "/usr/bin/echo"
        with patch("slopmop.checks.base.find_tool", return_value=resolved_echo):
            check._run_command(["echo", "test"], cwd=str(tmp_path))

        mock_runner.run.assert_called_once_with(
            [resolved_echo, "test"],
            cwd=str(tmp_path),
            timeout=None,
            env=None,
        )


class TestToolContext:
    """Tests for ToolContext enum."""

    def test_enum_values(self):
        """ToolContext has exactly the five expected members."""
        assert set(ToolContext.__members__) == {
            "PURE",
            "SM_TOOL",
            "PROJECT",
            "NODE",
            "DENO",
        }

    def test_pure_is_default_on_base_check(self):
        """BaseCheck defaults to ToolContext.PURE."""
        check = ConcreteCheck({})
        assert check.tool_context is ToolContext.PURE

    def test_annotations_on_concrete_checks(self):
        """Spot-check a few real checks for correct tool_context."""
        from slopmop.checks.python.tests import PythonTestsCheck
        from slopmop.checks.quality.complexity import ComplexityCheck
        from slopmop.checks.quality.duplication import RepeatedCodeCheck
        from slopmop.checks.security import SecurityLocalCheck

        assert SecurityLocalCheck.tool_context is ToolContext.SM_TOOL
        assert PythonTestsCheck.tool_context is ToolContext.PROJECT
        assert ComplexityCheck.tool_context is ToolContext.SM_TOOL
        assert RepeatedCodeCheck.tool_context is ToolContext.NODE

    def test_tool_context_does_not_shadow_docstring(self):
        """tool_context placed after docstring so __doc__ is not None.

        Regression: placing tool_context before the class docstring
        causes Python to treat the string as an orphan expression,
        breaking sm help <gate>.
        """
        from slopmop.checks.python.lint_format import PythonLintFormatCheck
        from slopmop.checks.python.tests import PythonTestsCheck
        from slopmop.checks.quality.complexity import ComplexityCheck
        from slopmop.checks.security import SecurityLocalCheck

        for cls in [
            SecurityLocalCheck,
            PythonLintFormatCheck,
            PythonTestsCheck,
            ComplexityCheck,
        ]:
            assert cls.__doc__ is not None, (
                f"{cls.__name__}.__doc__ is None — "
                f"tool_context likely placed before the class docstring"
            )
            assert (
                len(cls.__doc__) > 10
            ), f"{cls.__name__}.__doc__ is suspiciously short"


class TestFindTool:
    """Tests for executable resolution in find_tool()."""

    def test_uses_virtual_env_entrypoint_when_shebang_is_valid(
        self, tmp_path, monkeypatch
    ):
        venv_bin = tmp_path / "env" / "bin"
        venv_bin.mkdir(parents=True)
        tool = venv_bin / "radon"
        tool.write_text("#!/bin/sh\necho ok\n")
        tool.chmod(0o755)

        monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "env"))
        monkeypatch.setattr("shutil.which", lambda name: None)

        assert find_tool("radon", str(tmp_path)) == str(tool)

    def test_skips_broken_virtual_env_shebang_and_falls_back_to_path(
        self, tmp_path, monkeypatch
    ):
        venv_bin = tmp_path / "env" / "bin"
        venv_bin.mkdir(parents=True)
        tool = venv_bin / "vulture"
        tool.write_text("#!/tmp/missing-python\nprint('x')\n")
        tool.chmod(0o755)

        monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "env"))

        fallback = "/opt/homebrew/bin/vulture"
        monkeypatch.setattr(
            "shutil.which",
            lambda name: fallback if name == "vulture" else None,
        )

        assert find_tool("vulture", str(tmp_path)) == fallback

    def test_finds_tools_installed_beside_slopmop_itself(self, tmp_path, monkeypatch):
        """pipx links only sm onto PATH; flake8 stays in its venv (#402)."""
        base_python = tmp_path / "base" / "python3"
        base_python.parent.mkdir()
        base_python.write_text("")
        pipx_bin = tmp_path / "pipx" / "venvs" / "slopmop" / "bin"
        pipx_bin.mkdir(parents=True)
        (pipx_bin / "python").symlink_to(base_python)
        tool = pipx_bin / "flake8"
        tool.write_text("#!/bin/sh\n")
        tool.chmod(0o755)
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)
        monkeypatch.setattr("sys.executable", str(pipx_bin / "python"))
        project = tmp_path / "project"

        monkeypatch.setattr("shutil.which", lambda name: None)
        assert find_tool("flake8", str(project)) == str(tool)
        assert find_tool("radon", str(project)) is None

        # Only a last resort: whatever PATH already offered is still chosen.
        monkeypatch.setattr("shutil.which", lambda name: f"/usr/bin/{name}")
        assert find_tool("flake8", str(project)) == "/usr/bin/flake8"


class TestHasProjectVenv:
    """Tests for PythonCheckMixin.has_project_venv()."""

    def setup_method(self):
        class TestMixin(PythonCheckMixin):
            pass

        self.mixin = TestMixin()

    def test_no_venv(self, tmp_path, monkeypatch):
        """Returns False when no venv directory exists and VIRTUAL_ENV unset."""
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)
        assert self.mixin.has_project_venv(str(tmp_path)) is False

    def test_venv_directory(self, tmp_path):
        """Returns True when venv/ with bin/python exists."""
        venv_bin = tmp_path / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        (venv_bin / "python").touch()
        assert self.mixin.has_project_venv(str(tmp_path)) is True

    def test_dot_venv_directory(self, tmp_path):
        """Returns True when .venv/ with bin/python exists."""
        venv_bin = tmp_path / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        (venv_bin / "python").touch()
        assert self.mixin.has_project_venv(str(tmp_path)) is True

    def test_virtual_env_envvar(self, tmp_path, monkeypatch):
        """Returns False when only an external VIRTUAL_ENV exists."""
        venv_dir = tmp_path / "some_env"
        (venv_dir / "bin").mkdir(parents=True)
        (venv_dir / "bin" / "python").touch()
        monkeypatch.setenv("VIRTUAL_ENV", str(venv_dir))
        assert self.mixin.has_project_venv(str(tmp_path)) is False

    def test_empty_venv_dir_no_python(self, tmp_path, monkeypatch):
        """Bare venv/ dir without bin/python and no VIRTUAL_ENV → False."""
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)
        (tmp_path / "venv").mkdir()
        assert self.mixin.has_project_venv(str(tmp_path)) is False


class TestSuggestVenvCommand:
    """Tests for PythonCheckMixin.suggest_venv_command()."""

    def test_poetry(self, tmp_path):
        (tmp_path / "poetry.lock").touch()
        assert PythonCheckMixin.suggest_venv_command(str(tmp_path)) == "poetry install"

    def test_pipenv(self, tmp_path):
        (tmp_path / "Pipfile").touch()
        assert (
            PythonCheckMixin.suggest_venv_command(str(tmp_path))
            == "pipenv install --dev"
        )

    def test_pdm(self, tmp_path):
        (tmp_path / "pdm.lock").touch()
        assert PythonCheckMixin.suggest_venv_command(str(tmp_path)) == "pdm install"

    def test_pyproject_toml(self, tmp_path):
        (tmp_path / "pyproject.toml").touch()
        cmd = PythonCheckMixin.suggest_venv_command(str(tmp_path))
        assert "pip install -e" in cmd
        assert "venv" in cmd

    def test_requirements_txt(self, tmp_path):
        (tmp_path / "requirements.txt").touch()
        cmd = PythonCheckMixin.suggest_venv_command(str(tmp_path))
        assert "requirements.txt" in cmd
        assert "venv" in cmd

    def test_bare_minimum(self, tmp_path):
        cmd = PythonCheckMixin.suggest_venv_command(str(tmp_path))
        assert "python3 -m venv venv" in cmd


class TestCheckProjectVenvOrWarn:
    """Tests for PythonCheckMixin.check_project_venv_or_warn()."""

    def _make_check(self):
        """Create a concrete PROJECT check with both BaseCheck and mixin."""

        class ProjectCheck(BaseCheck, PythonCheckMixin):
            tool_context = ToolContext.PROJECT

            @property
            def name(self):
                return "project-test"

            @property
            def display_name(self):
                return "Project Test"

            @property
            def category(self):
                return GateCategory.OVERCONFIDENCE

            @property
            def flaw(self):
                return Flaw.OVERCONFIDENCE

            def is_applicable(self, project_root):
                return True

            def run(self, project_root):
                raise NotImplementedError

        return ProjectCheck({})

    def test_returns_warned_when_no_venv(self, tmp_path, monkeypatch):
        """Returns a WARNED CheckResult when no project venv found."""
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)
        check = self._make_check()
        import time

        result = check.check_project_venv_or_warn(str(tmp_path), time.time())
        assert result is not None
        assert result.status is CheckStatus.WARNED
        assert "No project virtual environment" in result.error

    def test_returns_none_when_venv_exists(self, tmp_path):
        """Returns None so the caller can continue normally."""
        venv_bin = tmp_path / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        (venv_bin / "python").touch()

        check = self._make_check()
        import time

        result = check.check_project_venv_or_warn(str(tmp_path), time.time())
        assert result is None

    def test_active_external_virtual_env_does_not_count_as_project_venv(
        self, tmp_path, monkeypatch
    ):
        external_venv = tmp_path / "external" / "bin"
        external_venv.mkdir(parents=True)
        (external_venv / "python").touch()
        monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "external"))

        check = self._make_check()
        import time

        result = check.check_project_venv_or_warn(str(tmp_path), time.time())
        assert result is not None
        assert result.status is CheckStatus.WARNED
        assert "No project virtual environment" in result.error

    def test_fix_suggestion_contains_command(self, tmp_path, monkeypatch):
        """Fix suggestion includes the suggest_venv_command output."""
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)
        (tmp_path / "requirements.txt").touch()
        check = self._make_check()
        import time

        result = check.check_project_venv_or_warn(str(tmp_path), time.time())
        assert result is not None
        assert "requirements.txt" in result.fix_suggestion


class TestPythonCheckMixin:
    """Tests for PythonCheckMixin."""

    def setup_method(self):
        """Create a mixin instance for testing."""

        class TestMixin(PythonCheckMixin):
            pass

        self.mixin = TestMixin()

    def test_has_python_files_true(self, tmp_path):
        """Test has_python_files returns True when Python files exist."""
        (tmp_path / "test.py").touch()
        assert self.mixin.has_python_files(str(tmp_path)) is True

    def test_has_python_files_false(self, tmp_path):
        """Test has_python_files returns False when no Python files."""
        (tmp_path / "test.txt").touch()
        assert self.mixin.has_python_files(str(tmp_path)) is False

    def test_has_python_files_nested(self, tmp_path):
        """Test has_python_files finds nested Python files."""
        subdir = tmp_path / "subdir"
        subdir.mkdir()
        (subdir / "test.py").touch()
        assert self.mixin.has_python_files(str(tmp_path)) is True

    def test_has_python_files_ignores_excluded_dirs(self, tmp_path):
        """Excluded junk dirs should not make a repo look like Python."""
        nested = tmp_path / "node_modules" / "pkg"
        nested.mkdir(parents=True)
        (nested / "tool.py").touch()
        assert self.mixin.has_python_files(str(tmp_path)) is False

    def test_has_python_source_files_honors_empty_exclude_set(self, tmp_path):
        """An explicit empty exclude set should disable directory exclusions."""
        nested = tmp_path / "node_modules" / "pkg"
        nested.mkdir(parents=True)
        (nested / "tool.py").touch()
        assert has_python_source_files(tmp_path, exclude_dirs=set()) is True

    def test_has_python_source_files_uses_git_ls_files(self, tmp_path, monkeypatch):
        """Uses git ls-files so gitignored .py files are not counted."""
        from slopmop.checks import mixins as mixins_mod

        (tmp_path / "cursor-rules").mkdir()
        (tmp_path / "cursor-rules" / "script.py").write_text("# gitignored\n")

        monkeypatch.setattr(
            mixins_mod,
            "_git_tracked_python_files_exist",
            lambda _root: False,
        )
        assert has_python_source_files(tmp_path) is False

    def test_has_python_source_files_git_detects_tracked_py(
        self, tmp_path, monkeypatch
    ):
        """Returns True when git ls-files reports tracked .py files."""
        from slopmop.checks import mixins as mixins_mod

        monkeypatch.setattr(
            mixins_mod,
            "_git_tracked_python_files_exist",
            lambda _root: True,
        )
        assert has_python_source_files(tmp_path) is True

    def test_has_python_source_files_falls_back_when_git_unavailable(
        self, tmp_path, monkeypatch
    ):
        """Falls back to os.walk when git is unavailable."""
        from slopmop.checks import mixins as mixins_mod

        (tmp_path / "app.py").write_text("x = 1\n")
        monkeypatch.setattr(
            mixins_mod,
            "_git_tracked_python_files_exist",
            lambda _root: None,
        )
        assert has_python_source_files(tmp_path) is True

    def test_has_setup_py_true(self, tmp_path):
        """Test has_setup_py returns True when setup.py exists."""
        (tmp_path / "setup.py").touch()
        assert self.mixin.has_setup_py(str(tmp_path)) is True

    def test_has_setup_py_false(self, tmp_path):
        """Test has_setup_py returns False when setup.py doesn't exist."""
        assert self.mixin.has_setup_py(str(tmp_path)) is False

    def test_has_pyproject_toml_true(self, tmp_path):
        """Test has_pyproject_toml returns True when pyproject.toml exists."""
        (tmp_path / "pyproject.toml").touch()
        assert self.mixin.has_pyproject_toml(str(tmp_path)) is True

    def test_has_pyproject_toml_false(self, tmp_path):
        """Test has_pyproject_toml returns False when pyproject.toml doesn't exist."""
        assert self.mixin.has_pyproject_toml(str(tmp_path)) is False

    def test_has_requirements_txt_true(self, tmp_path):
        """Test has_requirements_txt returns True when requirements.txt exists."""
        (tmp_path / "requirements.txt").touch()
        assert self.mixin.has_requirements_txt(str(tmp_path)) is True

    def test_has_requirements_txt_false(self, tmp_path):
        """Test has_requirements_txt returns False when requirements.txt doesn't exist."""
        assert self.mixin.has_requirements_txt(str(tmp_path)) is False

    def test_is_python_project_with_setup_py(self, tmp_path):
        """Test is_python_project returns True with setup.py."""
        (tmp_path / "setup.py").touch()
        assert self.mixin.is_python_project(str(tmp_path)) is True

    def test_is_python_project_with_pyproject_alone_is_not_python(self, tmp_path):
        """pyproject.toml alone is not sufficient — TS/JS projects use it for tool config."""
        (tmp_path / "pyproject.toml").touch()
        assert self.mixin.is_python_project(str(tmp_path)) is False

    def test_is_python_project_pyproject_plus_py_files(self, tmp_path, monkeypatch):
        """pyproject.toml plus tracked Python source IS a Python project."""
        (tmp_path / "pyproject.toml").touch()
        py_file = tmp_path / "main.py"
        py_file.touch()
        from slopmop.checks import mixins as mixins_mod

        monkeypatch.setattr(
            mixins_mod,
            "_git_tracked_python_files_exist",
            lambda root: True,
        )
        assert self.mixin.is_python_project(str(tmp_path)) is True

    def test_is_python_project_false_with_requirements_only(self, tmp_path):
        """requirements.txt alone should not enable Python gates."""
        (tmp_path / "requirements.txt").touch()
        assert self.mixin.is_python_project(str(tmp_path)) is False

    def test_is_python_project_with_requirements_and_py_files(self, tmp_path):
        """requirements.txt plus Python files should count as Python."""
        (tmp_path / "requirements.txt").touch()
        (tmp_path / "main.py").touch()
        assert self.mixin.is_python_project(str(tmp_path)) is True

    def test_is_python_project_with_py_files(self, tmp_path):
        """Test is_python_project returns True with .py files."""
        (tmp_path / "main.py").touch()
        assert self.mixin.is_python_project(str(tmp_path)) is True

    def test_is_python_project_false(self, tmp_path):
        """Test is_python_project returns False for non-Python project."""
        (tmp_path / "index.js").touch()
        assert self.mixin.is_python_project(str(tmp_path)) is False

    def test_skip_reason_no_python_files(self, tmp_path):
        """Test skip_reason returns correct message when no Python files."""
        (tmp_path / "index.js").touch()
        reason = self.mixin.skip_reason(str(tmp_path))
        assert "No Python files" in reason

    def test_skip_reason_with_python_files(self, tmp_path):
        """Test skip_reason returns generic message when Python files exist."""
        (tmp_path / "main.py").touch()
        (tmp_path / "pyproject.toml").touch()
        reason = self.mixin.skip_reason(str(tmp_path))
        assert "not applicable" in reason.lower()

    def test_get_project_python_uses_venv(self, tmp_path, monkeypatch):
        """Test get_project_python prefers ./venv/bin/python."""
        venv_dir = tmp_path / "venv" / "bin"
        venv_dir.mkdir(parents=True)
        python_path = venv_dir / "python"
        python_path.touch()
        python_path.chmod(0o755)

        # Clear VIRTUAL_ENV to ensure it doesn't interfere
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)

        result = self.mixin.get_project_python(str(tmp_path))
        assert result == str(python_path)

    def test_get_project_python_uses_dot_venv(self, tmp_path, monkeypatch):
        """Test get_project_python prefers ./.venv/bin/python when ./venv doesn't exist."""
        venv_dir = tmp_path / ".venv" / "bin"
        venv_dir.mkdir(parents=True)
        python_path = venv_dir / "python"
        python_path.touch()
        python_path.chmod(0o755)

        # Clear VIRTUAL_ENV to ensure it doesn't interfere
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)

        result = self.mixin.get_project_python(str(tmp_path))
        assert result == str(python_path)

    def test_get_project_python_prefers_virtual_env_var(self, tmp_path, monkeypatch):
        """Test get_project_python prefers project venv over VIRTUAL_ENV."""
        # Create venv from env var
        env_venv = tmp_path / "env_venv" / "bin"
        env_venv.mkdir(parents=True)
        env_python = env_venv / "python"
        env_python.touch()
        env_python.chmod(0o755)

        # Also create project venv (should be preferred)
        project_venv = tmp_path / "venv" / "bin"
        project_venv.mkdir(parents=True)
        project_python = project_venv / "python"
        project_python.touch()
        project_python.chmod(0o755)

        monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "env_venv"))

        result = self.mixin.get_project_python(str(tmp_path))
        assert result == str(project_python)

    def test_get_project_python_falls_back_to_sys_executable(
        self, tmp_path, monkeypatch
    ):
        """get_project_python prefers sys.executable over system Python when no venv.

        When no project venv or VIRTUAL_ENV exists, sys.executable is preferred
        because it's slop-mop's own Python which has all bundled tools (pip-audit,
        bandit, detect-secrets). System Python from PATH is a last resort.
        """
        import sys

        # Clear VIRTUAL_ENV
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)

        result = self.mixin.get_project_python(str(tmp_path))

        # Should use sys.executable (slop-mop's Python with bundled tools)
        assert result == sys.executable

    def test_get_project_python_falls_back_to_sys_executable_no_path(
        self, tmp_path, monkeypatch
    ):
        """get_project_python falls back to sys.executable even if no Python in PATH."""
        import sys

        # Clear VIRTUAL_ENV
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)

        # Mock shutil.which to return None (no Python in PATH)
        monkeypatch.setattr("shutil.which", lambda x: None)

        result = self.mixin.get_project_python(str(tmp_path))
        assert result == sys.executable

    def test_get_project_python_falls_back_to_system_python_no_sys_executable(
        self, tmp_path, monkeypatch
    ):
        """get_project_python falls through to system Python when sys.executable is empty."""
        import shutil
        import sys

        # Clear VIRTUAL_ENV
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)

        # Simulate sys.executable being falsy (e.g. embedded interpreters)
        monkeypatch.setattr(sys, "executable", "")

        result = self.mixin.get_project_python(str(tmp_path))

        # Should fall through to system Python in PATH
        expected = shutil.which("python3") or shutil.which("python")
        if expected:
            assert result == expected
        else:
            # Edge case: nothing found at all, returns "python3" literal
            assert result == "python3"

    def test_get_project_python_logs_warning_no_venv(
        self, tmp_path, monkeypatch, caplog
    ):
        """get_project_python logs warning when no venv found."""
        import logging

        # Clear VIRTUAL_ENV
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)

        with caplog.at_level(logging.WARNING):
            self.mixin.get_project_python(str(tmp_path))

        # Should have logged a warning about no venv
        assert any("No virtual environment found" in msg for msg in caplog.messages)

    def test_python_execution_failed_hint(self):
        """Test _python_execution_failed_hint returns helpful text."""
        hint = self.mixin._python_execution_failed_hint()
        assert "venv" in hint
        assert "module not found" in hint

    def test_get_project_python_venv_takes_priority_over_dot_venv(
        self, tmp_path, monkeypatch
    ):
        """Test get_project_python prefers ./venv over ./.venv."""
        # Create both venvs
        venv_dir = tmp_path / "venv" / "bin"
        venv_dir.mkdir(parents=True)
        venv_python = venv_dir / "python"
        venv_python.touch()
        venv_python.chmod(0o755)

        dot_venv_dir = tmp_path / ".venv" / "bin"
        dot_venv_dir.mkdir(parents=True)
        (dot_venv_dir / "python").touch()

        monkeypatch.delenv("VIRTUAL_ENV", raising=False)

        result = self.mixin.get_project_python(str(tmp_path))
        assert result == str(venv_python)


class TestJavaScriptCheckMixin:
    """Tests for JavaScriptCheckMixin."""

    def setup_method(self):
        """Create a mixin instance for testing."""

        class TestMixin(JavaScriptCheckMixin):
            pass

        self.mixin = TestMixin()

    def test_has_package_json_true(self, tmp_path):
        """Test has_package_json returns True when package.json exists."""
        (tmp_path / "package.json").touch()
        assert self.mixin.has_package_json(str(tmp_path)) is True

    def test_has_package_json_false(self, tmp_path):
        """Test has_package_json returns False when package.json doesn't exist."""
        assert self.mixin.has_package_json(str(tmp_path)) is False

    def test_has_js_files_true(self, tmp_path):
        """Test has_js_files returns True when JS files exist."""
        (tmp_path / "app.js").touch()
        assert self.mixin.has_js_files(str(tmp_path)) is True

    def test_has_js_files_ts(self, tmp_path):
        """Test has_js_files returns True for TypeScript files."""
        (tmp_path / "app.ts").touch()
        assert self.mixin.has_js_files(str(tmp_path)) is True

    def test_has_js_files_false(self, tmp_path):
        """Test has_js_files returns False when no JS files."""
        (tmp_path / "app.py").touch()
        assert self.mixin.has_js_files(str(tmp_path)) is False

    def test_is_javascript_project_with_package_json(self, tmp_path):
        """Test is_javascript_project returns True with package.json."""
        (tmp_path / "package.json").touch()
        assert self.mixin.is_javascript_project(str(tmp_path)) is True

    def test_is_javascript_project_with_js_files(self, tmp_path):
        """Test is_javascript_project returns False with only JS files (no package.json)."""
        (tmp_path / "index.js").touch()
        assert self.mixin.is_javascript_project(str(tmp_path)) is False

    def test_is_javascript_project_false(self, tmp_path):
        """Test is_javascript_project returns False for non-JS project."""
        (tmp_path / "main.py").touch()
        assert self.mixin.is_javascript_project(str(tmp_path)) is False

    def test_has_node_modules_true(self, tmp_path):
        """Test has_node_modules returns True when node_modules exists."""
        (tmp_path / "node_modules").mkdir()
        assert self.mixin.has_node_modules(str(tmp_path)) is True

    def test_has_node_modules_false(self, tmp_path):
        """Test has_node_modules returns False when node_modules doesn't exist."""
        assert self.mixin.has_node_modules(str(tmp_path)) is False

    def test_has_javascript_test_files_by_pattern(self, tmp_path):
        """Detect JS tests via *.test.* naming."""
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "math.test.ts").write_text("test('x', () => {})")
        assert self.mixin.has_javascript_test_files(str(tmp_path)) is True

    def test_has_javascript_test_files_by_directory(self, tmp_path):
        """Detect JS tests when files live under test directories."""
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "smoke.js").write_text("test('x', () => {})")
        assert self.mixin.has_javascript_test_files(str(tmp_path)) is True

    def test_has_javascript_test_files_ignores_node_modules(self, tmp_path):
        """Do not treat node_modules tests as project tests."""
        (tmp_path / "node_modules" / "pkg" / "tests").mkdir(parents=True)
        (tmp_path / "node_modules" / "pkg" / "tests" / "smoke.test.js").write_text(
            "test('x', () => {})"
        )
        assert self.mixin.has_javascript_test_files(str(tmp_path)) is False

    def test_skip_reason_no_package_json(self, tmp_path):
        """Test skip_reason returns correct message when no package.json."""
        (tmp_path / "app.py").touch()
        reason = self.mixin.skip_reason(str(tmp_path))
        assert "No package.json" in reason

    def test_skip_reason_with_package_json_no_js_files(self, tmp_path):
        """Test skip_reason when package.json exists but no JS files."""
        (tmp_path / "package.json").touch()
        # When package.json exists, is_javascript_project returns True
        # So skip_reason should give a generic message
        # But our implementation checks for JS files absence
        reason = self.mixin.skip_reason(str(tmp_path))
        # With package.json but no JS files, it returns the JS files message
        assert "JavaScript" in reason or "not applicable" in reason.lower()


class TestGateDiagnosticResult:
    def test_diagnose_default_returns_empty_list(self, tmp_path):
        """BaseCheck.diagnose() default implementation returns []."""
        from slopmop.checks.python.lint_format import PythonLintFormatCheck

        instance = PythonLintFormatCheck(config={})
        results = instance.diagnose(str(tmp_path))
        assert results == []

    def test_gate_diagnostic_result_fields(self):
        r = GateDiagnosticResult(
            severity="warn", summary="test warning", detail="some detail"
        )
        assert r.severity == "warn"
        assert r.summary == "test warning"
        assert r.detail == "some detail"
        assert r.fix_hint == ""  # default
