"""A gate pointed at code it cannot check must not read as a pass (#381)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import pytest

from slopmop.checks import ensure_checks_registered
from slopmop.checks.javascript.coverage import JavaScriptCoverageCheck
from slopmop.checks.javascript.inline_scripts import flag_inline_scripts
from slopmop.checks.javascript.tests import JavaScriptTestsCheck
from slopmop.core.executor import CheckExecutor
from slopmop.core.result import (
    CheckResult,
    CheckStatus,
    ExecutionSummary,
    SkipReason,
)

GATE = "overconfidence:untested-code.js"
LONG_SCRIPT = "\n".join(f"let v{n} = {n};" for n in range(40))


def _run_gate(
    root: Path,
    gate: Optional[Dict[str, Any]] = None,
    category: Optional[Dict[str, Any]] = None,
    seen: Optional[List[CheckResult]] = None,
) -> ExecutionSummary:
    ensure_checks_registered()
    config: Dict[str, Any] = {
        "overconfidence": {
            "enabled": True,
            **(category or {}),
            "gates": {"untested-code.js": {"enabled": True, **(gate or {})}},
        }
    }
    (root / ".sb_config.json").write_text(json.dumps(config))
    executor = CheckExecutor()
    if seen is not None:
        executor.set_progress_callback(seen.append)
    return executor.run_checks(str(root), [GATE], config)


@pytest.fixture
def python_repo_with_a_page(tmp_path: Path) -> Path:
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "index.html").write_text(f"<script>{LONG_SCRIPT}</script>")
    (tmp_path / "app.py").write_text("x = 1\n")
    return tmp_path


class TestGatePointedAtCode:
    def test_it_fails_and_says_why(self, python_repo_with_a_page: Path) -> None:
        seen: List[CheckResult] = []
        scope = {"include_paths": ["web"]}
        summary = _run_gate(python_repo_with_a_page, scope, seen=seen)
        assert not summary.all_passed
        (failure,) = [r for r in summary.results if r.failed]
        assert failure.name == GATE
        assert "Enabled for web, but not applicable: No package.json" in str(
            failure.error
        )
        assert [r.name for r in seen if r.failed] == [GATE]

    @pytest.mark.parametrize(
        "spelling", ["./web/", "web/**", "web/index.html", "web/*.html", "**/*.html"]
    )
    def test_other_ways_to_write_the_path(
        self, python_repo_with_a_page: Path, spelling: str
    ) -> None:
        summary = _run_gate(python_repo_with_a_page, {"include_paths": [spelling]})
        assert summary.failed == 1

    def test_hidden_folders_are_not_the_whole_repo(self, tmp_path: Path) -> None:
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        (tmp_path / ".site").mkdir()
        (tmp_path / ".site" / "index.html").write_text("<p>hi</p>")
        summary = _run_gate(tmp_path, {"include_paths": [".*/**"]})
        assert summary.failed == 1

    @pytest.mark.parametrize(
        ("gate", "category"),
        [
            ({}, {}),
            ({"include_paths": []}, {}),
            # The whole repo, or a folder that is not there, points at nothing.
            ({"include_dirs": [".", "web"]}, {}),
            ({"include_paths": ["**"]}, {}),
            ({"include_paths": ["**/*.*"]}, {}),
            ({"include_paths": ["gone"]}, {}),
            ({"include_paths": ["web/*.htmx"]}, {}),
            # A category covers gates for every language.
            ({}, {"include_paths": ["web"]}),
        ],
    )
    def test_otherwise_it_is_skipped_quietly(
        self,
        python_repo_with_a_page: Path,
        gate: Dict[str, Any],
        category: Dict[str, Any],
    ) -> None:
        summary = _run_gate(python_repo_with_a_page, gate, category)
        assert summary.failed == 0
        assert summary.not_applicable >= 1


def _flag(
    root: Path, page: str, status: CheckStatus = CheckStatus.PASSED, **config: Any
) -> CheckResult:
    (root / "web").mkdir(exist_ok=True)
    (root / "web" / "index.html").write_text(page)
    check = JavaScriptTestsCheck({"include_paths": ["web"], **config})
    return flag_inline_scripts(
        check, str(root), CheckResult(GATE, status, 0.1, output="ok")
    )


def test_gates_that_need_it_are_held_back(tmp_path: Path) -> None:
    """type-blindness.js needs the formatter, which has no package.json here."""
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "a.ts").write_text("let a = 1;\n")
    (tmp_path / "tsconfig.json").write_text("{}")
    ensure_checks_registered()
    formatter = {"enabled": True, "include_paths": ["web"]}
    config = {
        "laziness": {"enabled": True, "gates": {"sloppy-formatting.js": formatter}},
        "overconfidence": {
            "enabled": True,
            "gates": {"type-blindness.js": {"enabled": True}},
        },
    }
    for remediation_order in (False, True):
        executor = CheckExecutor(
            process_results_in_remediation_order=remediation_order, fail_fast=False
        )
        summary = executor.run_checks(
            str(tmp_path), ["overconfidence:type-blindness.js"], config
        )
        by_name = {result.name: result for result in summary.results}
        assert by_name["laziness:sloppy-formatting.js"].failed
        blocked = by_name["overconfidence:type-blindness.js"]
        assert blocked.skip_reason is SkipReason.FAILED_DEPENDENCY


class TestInlineScripts:
    @pytest.mark.parametrize(
        "scope",
        ["web/*.html", "**/*.html", "**", ".", "./web/", "web/[!_]*", "**/[!_]*.html"],
    )
    def test_scope_can_be_a_pattern(self, tmp_path: Path, scope: str) -> None:
        page = f"<script>{LONG_SCRIPT}</script>"
        result = _flag(tmp_path, page, include_paths=[scope])
        assert result.status is CheckStatus.WARNED

    def test_the_cache_sees_manifests_and_every_page_scanned(
        self, tmp_path: Path
    ) -> None:
        # In a git repo, git decides what is a project file, so build/ counts.
        subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
        check = JavaScriptTestsCheck({"include_paths": ["web"]})
        page = tmp_path / "web" / "build" / "index.html"
        page.parent.mkdir(parents=True)
        page.write_text("<p>hi</p>")
        (tmp_path / "package.json").write_text("{}")
        seen = [check.cache_inputs(str(tmp_path))]
        (tmp_path / "package.json").write_text('{"scripts": {"test": "false"}}')
        seen.append(check.cache_inputs(str(tmp_path)))
        page.write_text(f"<script>{LONG_SCRIPT}</script>")
        seen.append(check.cache_inputs(str(tmp_path)))
        assert len(set(seen)) == 3

    def test_a_pass_becomes_a_warning_naming_the_page(self, tmp_path: Path) -> None:
        result = _flag(tmp_path, f"<html>\n<script>\n{LONG_SCRIPT}\n</script></html>")
        assert result.status is CheckStatus.WARNED
        (finding,) = result.findings
        assert (finding.file, finding.line) == ("web/index.html", 2)
        assert "40 lines of inline <script>" in finding.message

    @pytest.mark.parametrize(
        "page",
        [
            "<script>track();</script>",
            '<script src="app.js"></script>',
            f'<script type="application/json">{LONG_SCRIPT}</script>',
            f"<pre>{LONG_SCRIPT}</pre>",
        ],
    )
    def test_pages_without_real_inline_code_still_pass(
        self, tmp_path: Path, page: str
    ) -> None:
        assert _flag(tmp_path, page).status is CheckStatus.PASSED

    def test_only_when_the_gate_is_pointed_at_the_page(self, tmp_path: Path) -> None:
        page = f"<script>{LONG_SCRIPT}</script>"
        assert _flag(tmp_path, page, include_paths=[]).status is CheckStatus.PASSED
        excluded = _flag(tmp_path, page, exclude_dirs=["web"])
        assert excluded.status is CheckStatus.PASSED

    def test_an_unreadable_page_is_not_an_empty_one(self, tmp_path: Path) -> None:
        check = JavaScriptTestsCheck({"include_paths": ["web"]})
        with patch.object(Path, "read_text", side_effect=PermissionError):
            result = _flag(tmp_path, "<p>hi</p>")
            unreadable = check.cache_inputs(str(tmp_path))
        assert result.status is CheckStatus.WARNED
        assert "web/index.html - could not be read" in result.output
        assert check.cache_inputs(str(tmp_path)) != unreadable

    def test_the_cache_sees_a_folder_named_outside_the_config_file(
        self, tmp_path: Path
    ) -> None:
        # There is no .sb_config.json, as when pyproject.toml names the folder.
        bundle = tmp_path / "dist" / "app.js"
        bundle.parent.mkdir()
        bundle.write_text("export const ok = true;\n")
        check = JavaScriptTestsCheck({"include_paths": ["dist"]})
        before = check.cache_inputs(str(tmp_path))
        bundle.write_text("export const ok = false;\n")
        assert check.cache_inputs(str(tmp_path)) != before

    def test_a_failure_is_left_alone(self, tmp_path: Path) -> None:
        page = f"<script>{LONG_SCRIPT}</script>"
        result = _flag(tmp_path, page, status=CheckStatus.FAILED)
        assert result.status is CheckStatus.FAILED
        assert result.findings == []

    @pytest.mark.parametrize("gate", [JavaScriptTestsCheck, JavaScriptCoverageCheck])
    def test_both_gates_apply_it_and_notice_edited_pages(
        self, tmp_path: Path, gate: Any
    ) -> None:
        page = tmp_path / "web" / "index.html"
        page.parent.mkdir()
        page.write_text("<p>hi</p>")
        check = gate({"include_paths": ["web"]})
        before = check.cache_inputs(str(tmp_path))
        page.write_text(f"<script>{LONG_SCRIPT}</script>")
        assert check.cache_inputs(str(tmp_path)) != before
        assert gate({}).cache_inputs(str(tmp_path)) is None

        passed = CheckResult(check.full_name, CheckStatus.PASSED, 0.1)
        with patch.object(check, "_run_suite", return_value=passed):
            assert check.run(str(tmp_path)).status is CheckStatus.WARNED
