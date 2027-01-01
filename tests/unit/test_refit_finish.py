"""``sm refit --finish`` must mean a green scour (#380), and refit's commit
hooks and JSON must hold up around it (#299, #360)."""

from __future__ import annotations

import argparse
import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import Mock

import pytest

import slopmop.cli.refit as refit_mod
from slopmop.cli._refit_formatting import FormattingCommit
from slopmop.cli.hooks import (
    HOOK_PARK_SUFFIX,
    REFIT_MARKER,
    _generate_hook_script,
    park_slopmop_hook,
    restore_slopmop_hook,
)
from slopmop.core.result import (
    CheckResult,
    CheckStatus,
    ExecutionSummary,
    SkipReason,
)
from slopmop.utils.proc import RUN_TIMED_OUT

TESTS_GATE = "overconfidence:untested-code.py"
COVERAGE_GATE = "overconfidence:coverage-gaps.py"
SPRAWL_GATE = "myopia:code-sprawl"


def _artifact(path: Path, failed: List[str], unchecked: List[str]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "results": [{"name": name, "status": "failed"} for name in failed],
        "unchecked_gates": unchecked,
    }
    path.write_text(json.dumps({"data": data}), encoding="utf-8")
    return path


def test_the_artifact_names_gates_a_failure_kept_from_running() -> None:
    results = [
        CheckResult(TESTS_GATE, CheckStatus.FAILED, 0.1),
        CheckResult(
            COVERAGE_GATE,
            CheckStatus.SKIPPED,
            0.0,
            skip_reason=SkipReason.FAILED_DEPENDENCY,
        ),
        CheckResult(
            SPRAWL_GATE, CheckStatus.SKIPPED, 0.0, skip_reason=SkipReason.DISABLED
        ),
    ]
    payload = ExecutionSummary.from_results(results, 0.1).to_dict()
    assert payload["unchecked_gates"] == [COVERAGE_GATE]


class TestPlan:
    def test_it_includes_gates_that_were_never_checked(self, tmp_path: Path) -> None:
        scour = _artifact(tmp_path / "s.json", [TESTS_GATE], [COVERAGE_GATE])
        items = refit_mod._plan_items(tmp_path, scour)
        assert [item["gate"] for item in items] == [TESTS_GATE, COVERAGE_GATE]
        assert "Not checked yet" in items[1]["summary"]

    def test_an_unchecked_gate_comes_after_what_blocks_it(self) -> None:
        def check(name: str, *needs: str) -> Any:
            return Mock(full_name=name, depends_on=list(needs))

        ordered = [check("c", "b"), check("b", "a"), check("x"), check("a")]
        result = refit_mod._unchecked_after_dependencies(ordered, {"c", "b"})
        assert [c.full_name for c in result] == ["x", "a", "b", "c"]

    def test_a_dependency_loop_does_not_hang(self) -> None:
        loop: Any = [
            Mock(full_name="a", depends_on=["b"]),
            Mock(full_name="b", depends_on=["a"]),
        ]
        result = refit_mod._unchecked_after_dependencies(loop, {"a", "b"})
        assert len(result) == 2


@pytest.fixture
def finished_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repo whose plan is complete, one ``--finish`` away from maintenance."""
    plan = {
        "project_root": str(tmp_path),
        "branch": "b",
        "expected_head": "old",
        "status": "completed",
        "current_index": 1,
        "current_gate": None,
        "items": [{"id": 1, "gate": TESTS_GATE, "status": "completed"}],
    }
    refit_mod._save_plan(tmp_path, plan)
    monkeypatch.setattr(refit_mod, "_current_head", lambda _root: "new")
    return tmp_path


def _finish(root: Path, json_output: bool = False) -> int:
    return refit_mod._cmd_refit_finish(
        argparse.Namespace(
            project_root=str(root), json_output=json_output, output_file=None
        )
    )


def _scour_returns(
    monkeypatch: pytest.MonkeyPatch, code: int, failed: Optional[List[str]] = None
) -> None:
    def fake(_root: Path, artifact: Path, gate: Optional[str] = None) -> int:
        assert gate is None, "the last scour has to cover every gate"
        if failed is not None:
            _artifact(artifact, failed, [])
        return code

    monkeypatch.setattr(refit_mod, "_run_scour", fake)


def _phase_is_remediation(root: Path) -> bool:
    return refit_mod._ensure_remediation_phase(root)


class TestFinish:
    def test_a_green_scour_finishes(
        self,
        finished_plan: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _scour_returns(monkeypatch, 0)
        assert _finish(finished_plan) == 0
        assert "maintenance mode" in capsys.readouterr().out
        assert not _phase_is_remediation(finished_plan)

    def test_a_failing_gate_goes_on_the_plan(
        self,
        finished_plan: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _scour_returns(monkeypatch, 1, [COVERAGE_GATE])
        assert _finish(finished_plan) == 1
        assert COVERAGE_GATE in capsys.readouterr().out
        assert _phase_is_remediation(finished_plan)

        plan: Dict[str, Any] = refit_mod._load_plan(finished_plan)
        assert [i["gate"] for i in plan["items"]] == [TESTS_GATE, COVERAGE_GATE]
        assert [i["id"] for i in plan["items"]] == [1, 2]
        # Where --iterate picks up, and the HEAD it compares against.
        assert plan["status"] == "ready"
        assert plan["current_index"] == 1
        assert plan["current_gate"] == COVERAGE_GATE
        assert plan["expected_head"] == "new"

    @pytest.mark.parametrize("code", [1, 2, RUN_TIMED_OUT])
    def test_a_scour_without_a_result_does_not_finish(
        self, finished_plan: Path, monkeypatch: pytest.MonkeyPatch, code: int
    ) -> None:
        # Left over from an earlier attempt; it must not answer for this one.
        refit_dir = refit_mod._refit_dir(finished_plan)
        _artifact(refit_dir / "final_scour.json", [COVERAGE_GATE], [])
        _scour_returns(monkeypatch, code)
        assert _finish(finished_plan) == 1
        assert _phase_is_remediation(finished_plan)
        assert len(refit_mod._load_plan(finished_plan)["items"]) == 1

    def test_json_output_is_one_object(
        self,
        finished_plan: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        _scour_returns(monkeypatch, 1, [COVERAGE_GATE])
        _finish(finished_plan, json_output=True)
        payload = json.loads(capsys.readouterr().out)
        assert COVERAGE_GATE in json.dumps(payload)


def test_finish_restores_the_hook_if_a_scour_already_ended_the_refit(
    finished_plan: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    restore = Mock()
    monkeypatch.setattr("slopmop.cli.hooks.restore_slopmop_hook", restore)
    _scour_returns(monkeypatch, 0)
    assert _finish(finished_plan) == 0
    assert _finish(finished_plan) == 0
    assert restore.call_count == 2


def test_start_reports_the_formatting_commit_in_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The commit lands unasked, so a JSON reader has to hear of it (#360)."""
    made = FormattingCommit("abc", ("a.py", "b.py"), "1 file(s) fall outside")
    _scour_returns(monkeypatch, 1, [COVERAGE_GATE])
    monkeypatch.setattr(
        refit_mod,
        "generate_baseline_snapshot_from_artifact",
        Mock(return_value=(tmp_path / "b.json", tmp_path / "s.json")),
    )
    args = argparse.Namespace(json_output=True, output_file=None)
    assert refit_mod._generate_plan_from_trustworthy_scour(args, tmp_path, made) == 0

    expected = {
        "commit_sha": "abc",
        "files": ["a.py", "b.py"],
        "scope_warning": "1 file(s) fall outside",
    }
    printed = json.loads(capsys.readouterr().out)
    assert printed["data"]["details"]["formatting_commit"] == expected
    protocol = json.loads(refit_mod._protocol_path(tmp_path).read_text())
    assert protocol["details"]["formatting_commit"] == expected
    assert refit_mod._load_plan(tmp_path)["formatting_commit"] == expected


class TestMachineWideHook:
    """With ``core.hooksPath`` set, parking the repo's hook does nothing (#299)."""

    @pytest.fixture
    def commit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_git_env: Path
    ) -> Any:
        """Commit in a named repo; True if slop-mop's gates ran."""
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        hooks = tmp_path / "home" / ".slopmop" / "git-hooks"
        hooks.mkdir(parents=True)
        (hooks / "pre-commit").write_text(
            _generate_hook_script("swab", global_install=True)
        )
        (hooks / "pre-commit").chmod(0o755)
        ran = tmp_path / "ran"
        sm = tmp_path / "bin" / "sm"
        sm.parent.mkdir()
        sm.write_text(f'#!/bin/sh\ntouch "{ran}"\n')
        sm.chmod(0o755)
        monkeypatch.setenv("PATH", f"{sm.parent}:/usr/bin:/bin")
        for role in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{role}_NAME", "t")
            monkeypatch.setenv(f"GIT_{role}_EMAIL", "t@example.com")
        # A named file, never --global: that could be the developer's own.
        subprocess.run(
            ["git", "config", "--file", isolated_git_env, "core.hooksPath", hooks],
            check=True,
        )

        def run(name: str) -> bool:
            root = tmp_path / name
            if not root.exists():
                root.mkdir()
                subprocess.run(["git", "init", "-q"], cwd=root, check=True)
                (root / ".sb_config.json").write_text("{}")
            ran.unlink(missing_ok=True)
            subprocess.run(
                ["git", "commit", "-q", "--allow-empty", "-m", "x"],
                cwd=root,
                check=True,
            )
            return ran.exists()

        return run

    @pytest.mark.parametrize("with_repo_hook", [False, True])
    def test_it_stands_down_in_the_repo_being_refitted_only(
        self, commit: Any, tmp_path: Path, with_repo_hook: bool
    ) -> None:
        assert commit("here") and commit("elsewhere")
        here = tmp_path / "here"
        repo_hook = here / ".git" / "hooks" / "pre-commit"
        if with_repo_hook:
            repo_hook.parent.mkdir(exist_ok=True)
            repo_hook.write_text(_generate_hook_script("swab"))

        park_slopmop_hook(here)
        park_slopmop_hook(here)  # --start is run again after each review
        assert not commit("here")
        assert commit("elsewhere")

        restore_slopmop_hook(here)
        assert commit("here")
        assert repo_hook.exists() is with_repo_hook
        assert not repo_hook.with_suffix(HOOK_PARK_SUFFIX).exists()
        assert not (repo_hook.parent / REFIT_MARKER).exists()

    def test_it_comes_back_when_another_hook_took_the_repo_hooks_place(
        self, commit: Any, tmp_path: Path
    ) -> None:
        commit("here")
        repo_hook = tmp_path / "here" / ".git" / "hooks" / "pre-commit"
        repo_hook.parent.mkdir(exist_ok=True)
        repo_hook.write_text(_generate_hook_script("swab"))
        park_slopmop_hook(tmp_path / "here")
        repo_hook.write_text("#!/bin/sh\nexit 0\n")
        restore_slopmop_hook(tmp_path / "here")
        assert repo_hook.with_suffix(HOOK_PARK_SUFFIX).exists()
        assert commit("here")

    def test_an_outdated_hook_is_pointed_out(
        self, commit: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        commit("here")
        hook = tmp_path / "home" / ".slopmop" / "git-hooks" / "pre-commit"
        hook.write_text(hook.read_text().replace(REFIT_MARKER, "old"))
        park_slopmop_hook(tmp_path / "here")
        assert "sm commit-hooks install --global" in capsys.readouterr().out
