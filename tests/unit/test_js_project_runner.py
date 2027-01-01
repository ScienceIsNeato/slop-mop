"""JavaScript gates on projects that don't look like the jest default."""

import json
import shutil
import subprocess
from unittest.mock import patch

import pytest

from slopmop.checks.javascript.coverage import (
    NO_COVERAGE_COMMAND,
    JavaScriptCoverageCheck,
)
from slopmop.checks.javascript.lint_format import (
    JavaScriptLintFormatCheck,
    _virtualenv_dirs,
)
from slopmop.checks.javascript.tests import JavaScriptTestsCheck
from slopmop.core.result import CheckStatus
from slopmop.subprocess.runner import SubprocessResult

SUITE_GATES = [JavaScriptTestsCheck, JavaScriptCoverageCheck]


def _ran(code=0, out="", err="", timed_out=False):
    return SubprocessResult(code, out, err, 0.1, timed_out=timed_out)


@pytest.fixture
def js_project(tmp_path):
    def make(test=None, **package):
        if test is not None:
            package["scripts"] = {"test": test}
        (tmp_path / "package.json").write_text(json.dumps(package))
        (tmp_path / "test").mkdir(exist_ok=True)
        (tmp_path / "test" / "a.test.mjs").write_text("")
        (tmp_path / "node_modules").mkdir(exist_ok=True)
        return str(tmp_path)

    return make


class TestInitPicksTheProjectsOwnRunner:
    """#396: jest was configured for a project that runs `node --test`."""

    def test_node_test_runner(self, js_project):
        root = js_project("node --test")
        assert JavaScriptTestsCheck({}).init_config(root) == {
            "test_command": "npm test"
        }
        found = JavaScriptCoverageCheck({}).init_config(root)
        assert found["coverage_format"] == "lcov"
        assert found["coverage_command"].startswith("node --experimental-test-coverage")
        assert "jest" not in found["coverage_command"]

    def test_other_runner_leaves_coverage_unset(self, js_project):
        root = js_project("vitest run")
        assert JavaScriptTestsCheck({}).init_config(root) == {
            "test_command": "npm test"
        }
        assert JavaScriptCoverageCheck({}).init_config(root) == {"coverage_command": ""}

    @pytest.mark.parametrize(
        "script",
        [
            "node --test && echo done",
            "node --test test/a.test.mjs > /dev/null",
            "node --test test/a.test.mjs>out.txt",
            "node --test $TEST_FILES",
            "node --test --test-reporter=spec",
            "NODE_ENV=test node --test",
            "node run-tests.js",
            "node --test 'unbalanced",
        ],
    )
    def test_scripts_that_cannot_be_rewritten_safely(self, js_project, script):
        root = js_project(script)
        assert JavaScriptCoverageCheck({}).init_config(root) == {"coverage_command": ""}

    @pytest.mark.parametrize(
        "package",
        [
            {},
            {"test": "jest --ci"},
            {"test": "react-scripts test"},
            {"test": "node run.js", "devDependencies": {"jest": "^29"}},
            {"test": "node run.js", "jest": {"verbose": True}},
            {"test": 'echo "Error: no test specified" && exit 1'},
        ],
    )
    def test_jest_stays_the_default_otherwise(self, js_project, package):
        root = js_project(**package)
        for gate in SUITE_GATES:
            assert gate({}).init_config(root) == {}

    def test_uses_the_projects_package_manager(self, js_project, tmp_path):
        (tmp_path / "pnpm-lock.yaml").write_text("")
        check = JavaScriptTestsCheck(
            JavaScriptTestsCheck({}).init_config(js_project("vitest run"))
        )
        assert check._get_test_command() == ["pnpm", "test"]
        assert check._should_install_dependencies()

    def test_unset_coverage_warns_instead_of_passing(self, js_project):
        check = JavaScriptCoverageCheck({"coverage_command": ""})
        with patch.object(check, "_run_command") as run:
            result = check.run(js_project("vitest run"))
        run.assert_not_called()
        assert result.status == CheckStatus.WARNED
        assert result.output == NO_COVERAGE_COMMAND

    def test_malformed_package_json_is_not_an_error(self, tmp_path):
        for body in ("[]", "{bad", '{"scripts": []}', '{"scripts": {"test": 3}}'):
            (tmp_path / "package.json").write_text(body)
            assert JavaScriptTestsCheck({}).init_config(str(tmp_path)) == {}

    @pytest.mark.skipif(not shutil.which("node"), reason="needs node")
    def test_the_configured_command_really_measures_coverage(
        self, js_project, tmp_path
    ):
        root = js_project("node --test")
        (tmp_path / "a.mjs").write_text("export const a = () => 1;\n")
        (tmp_path / "test" / "a.test.mjs").write_text(
            "import test from 'node:test';\nimport { a } from '../a.mjs';\n"
            "test('a', () => { a(); });\n"
        )
        help_text = subprocess.run(
            ["node", "--help"], capture_output=True, text=True, check=True
        ).stdout
        if "--experimental-test-coverage" not in help_text:
            pytest.skip("this node cannot report coverage")
        check = JavaScriptCoverageCheck(JavaScriptCoverageCheck({}).init_config(root))
        result = check.run(root)
        assert result.status == CheckStatus.PASSED, result.output
        assert "unavailable" not in result.output


class TestCoverageCommandFailed:
    """A report above our threshold does not excuse a runner that said no."""

    def _run(self, js_project, tmp_path, pct, result):
        (tmp_path / "coverage").mkdir()
        (tmp_path / "coverage" / "coverage-summary.json").write_text(
            json.dumps({"total": {"lines": {"pct": pct}}})
        )
        check = JavaScriptCoverageCheck({"threshold": 80})
        with patch.object(check, "_run_command", return_value=result):
            return check.run(js_project("node --test"))

    def test_report_passes_but_the_command_failed(self, js_project, tmp_path):
        result = self._run(js_project, tmp_path, 90, _ran(1, "needs 100%"))
        assert result.status == CheckStatus.FAILED
        assert "exit 1" in result.error and "needs 100%" in result.output

    def test_report_passes_and_so_did_the_command(self, js_project, tmp_path):
        result = self._run(js_project, tmp_path, 90, _ran())
        assert result.status == CheckStatus.PASSED

    def test_low_coverage_keeps_its_own_message(self, js_project, tmp_path):
        result = self._run(js_project, tmp_path, 10, _ran(1))
        assert result.status == CheckStatus.FAILED
        assert "exit 1" not in (result.error or "")


class TestSuiteTimeout:
    """#401: the 300s limit could not be raised, or even seen, from config."""

    @pytest.mark.parametrize("gate", SUITE_GATES)
    def test_setting_is_declared_and_enforced(self, gate, js_project):
        check = gate({"timeout": 480})
        assert "timeout" in {field.name for field in check.config_schema}
        with patch.object(check, "_run_command", return_value=_ran()) as run:
            check.run(js_project("node --test"))
        assert run.call_args.kwargs["timeout"] == 480

    @pytest.mark.parametrize("gate", SUITE_GATES)
    def test_message_quotes_the_limit_in_force(self, gate, js_project):
        check = gate({"timeout": 480})
        stopped = _ran(-1, timed_out=True)
        with patch.object(check, "_run_command", return_value=stopped):
            result = check.run(js_project("node --test"))
        assert result.status == CheckStatus.FAILED
        assert "480s" in result.error
        assert "`timeout`" in result.fix_suggestion

    def test_coverage_left_by_an_earlier_run_is_not_this_runs_result(
        self, js_project, tmp_path
    ):
        root = js_project("node --test")
        (tmp_path / "coverage").mkdir()
        (tmp_path / "coverage" / "coverage-summary.json").write_text(
            '{"total": {"lines": {"pct": 100}}}'
        )
        check = JavaScriptCoverageCheck({})
        stopped = _ran(-1, timed_out=True)
        with patch.object(check, "_run_command", return_value=stopped):
            assert check.run(root).status == CheckStatus.FAILED


class TestEslint:
    NO_CONFIG = (
        "Oops! Something went wrong! :(\n\nESLint: 10.17.0\n\n"
        "ESLint couldn't find an eslint.config.* file.\n"
    )

    def _run(self, root, eslint):
        check = JavaScriptLintFormatCheck({})

        def fake(command, **_kwargs):
            return eslint if "eslint" in command else _ran()

        with patch.object(check, "_run_command", side_effect=fake):
            return check.run(root)

    @pytest.mark.parametrize("name", ["eslint.config.*", "eslint.config.(js|mjs|cjs)"])
    def test_missing_config_is_named_as_the_problem(self, js_project, name):
        """#398: reported as unparseable JSON, with ESLint's reason dropped."""
        said = self.NO_CONFIG.replace("eslint.config.*", name)
        result = self._run(js_project(), _ran(2, err=said))
        assert result.status == CheckStatus.FAILED
        (finding,) = result.findings
        assert "no eslint.config.js" in finding.message
        assert "ESLint couldn't find" in finding.message
        assert "JSON" not in finding.message
        assert "@eslint/config" in result.fix_suggestion
        assert "eslint . --fix" not in result.fix_suggestion

    def test_any_other_startup_failure_shows_stderr(self, js_project):
        crash = _ran(2, err="TypeError: bad plugin")
        result = self._run(js_project(), crash)
        assert "TypeError: bad plugin" in result.findings[0].message

    def test_a_tool_that_ran_out_of_time_found_nothing(self, js_project):
        check = JavaScriptLintFormatCheck({})
        stopped = _ran(-1, err="Command timed out after 60s", timed_out=True)
        with patch.object(check, "_run_command", return_value=stopped):
            result = check.run(js_project())
        text = " ".join(f.message for f in result.findings) + result.output
        assert "ESLint did not finish" in text and "Prettier did not finish" in text
        assert "JSON" not in text and "Formatting issues found" not in text

    def test_virtualenvs_are_not_linted_or_reformatted(self, js_project, tmp_path):
        """#399: coverage's own coverage_html.js failed the gate."""
        root = js_project()
        for name in (".venv", "server/env", "node_modules/x/.venv"):
            (tmp_path / name / "lib").mkdir(parents=True)
        (tmp_path / "server" / "env" / "pyvenv.cfg").write_text("")
        assert _virtualenv_dirs(root) == [".venv", "server/env"]

        gate = JavaScriptLintFormatCheck
        for fix in (True, False):
            args = gate._get_node_eslint_args(root, for_fix=fix)
            assert args[:5] == [
                ".",
                "--ignore-pattern",
                ".venv/",
                "--ignore-pattern",
                "server/env/",
            ]
            args = gate._get_node_prettier_args(root, for_write=fix)
            assert args[1:] == [".", "!.venv/**", "!server/env/**"]

    def test_command_is_unchanged_without_a_virtualenv(self, js_project):
        args = JavaScriptLintFormatCheck._get_node_eslint_args(
            js_project(), for_fix=True
        )
        assert args == [".", "--fix"]
