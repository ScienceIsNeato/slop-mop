"""A nested validation run outlives the bound meant for git and gh (#392).

``sm refit --start`` ran a whole scour under ``bounded_run``'s 120s default and
died with a TimeoutExpired traceback, on every retry. #356 had fixed the same
mistake in one caller, so these cover every command that starts a gate run.
"""

import argparse
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from slopmop.checks.timeouts import SLOW_TOOL_TIMEOUT, VALIDATION_RUN_TIMEOUT
from slopmop.cli import _refit_iteration, _refit_precheck, audit
from slopmop.cli import buff as buff_mod
from slopmop.cli import refit as refit_mod
from slopmop.cli._refit_formatting import FormattingCommit
from slopmop.core.result import CheckStatus
from slopmop.subprocess.runner import SubprocessRunner
from slopmop.utils import proc

RUN = "slopmop.utils.proc.subprocess.run"

CALLERS = {
    "refit scour": lambda root: refit_mod._run_scour(root, root / "a" / "s.json"),
    "refit commit": lambda root: _commit(root),
    "buff scour": lambda root: buff_mod._run_scour_quietly(str(root)),
    "buff push": lambda root: buff_mod._push_current_branch(str(root)),
    "audit": lambda root: audit._run_gate_inventory(root, quiet=True),
}


def _commit(root: Path):
    return refit_mod._commit_current_changes(root, "msg")[0]


def _only_git_add_finishes(command, **kwargs):
    if command[0] == "git" and "add" in command:
        return subprocess.CompletedProcess(command, 0, "", "")
    raise subprocess.TimeoutExpired(command, kwargs["timeout"])


@pytest.mark.parametrize("name", CALLERS)
def test_gate_runs_get_a_gate_runs_budget(name, tmp_path):
    with patch(RUN, return_value=Mock(returncode=0, stdout="", stderr="")) as run:
        CALLERS[name](tmp_path)
    assert run.call_args.kwargs["timeout"] == VALIDATION_RUN_TIMEOUT


@pytest.mark.parametrize("name", CALLERS)
def test_running_out_of_time_is_reported_not_raised(name, tmp_path, capsys):
    with patch(RUN, side_effect=_only_git_add_finishes):
        outcome = CALLERS[name](tmp_path)
    assert outcome in (proc.RUN_TIMED_OUT, None)


def test_the_budget_exceeds_what_single_gates_are_allowed():
    assert VALIDATION_RUN_TIMEOUT > 3 * SubprocessRunner.MAX_TIMEOUT
    assert VALIDATION_RUN_TIMEOUT > SLOW_TOOL_TIMEOUT


def test_a_real_overrun_returns_the_sentinel(monkeypatch):
    monkeypatch.setattr(proc, "VALIDATION_RUN_TIMEOUT", 0.2)
    command = [sys.executable, "-c", "import time; time.sleep(20)"]
    assert proc.bounded_validation_run(command) == proc.RUN_TIMED_OUT


def test_refit_start_explains_the_timeout_and_writes_no_plan(tmp_path, capsys):
    args = argparse.Namespace(json_output=False, output_file=None)
    with patch.object(refit_mod, "_run_scour", return_value=proc.RUN_TIMED_OUT):
        status = refit_mod._generate_plan_from_trustworthy_scour(
            args, tmp_path, FormattingCommit()
        )
    assert status == 1
    out = capsys.readouterr().out
    assert "stopped after 60 minutes" in out
    assert "sm scour --no-auto-fix" in out
    assert not refit_mod._plan_path(tmp_path).exists()


def test_audit_does_not_report_a_previous_runs_inventory(tmp_path):
    stale = tmp_path / ".slopmop" / "audit-gate-inventory.json"
    stale.parent.mkdir()
    stale.write_text('{"data": {"summary": {}}}')
    with patch(RUN, side_effect=_only_git_add_finishes):
        assert audit._run_gate_inventory(tmp_path, quiet=True) is None


def test_buff_finalize_does_not_blame_the_code(monkeypatch, capsys):
    args = argparse.Namespace(pr_or_action="finalize", action_args=["85"], push=True)
    args.json_output = args.no_resolve = False
    args.repo = args.run_id = args.output_file = None
    args.scenario = args.message = args.workflow = args.artifact = None
    push = Mock()
    for name, value in {
        "_project_root_from_cwd": Mock(return_value="/repo"),
        "_get_repo_slug": Mock(return_value="o/r"),
        "resolve_pr_number": Mock(return_value=85),
        "_run_pr_feedback_gate": Mock(
            return_value=Mock(status=CheckStatus.PASSED, output="", error=None)
        ),
        "_write_finalize_plan": Mock(return_value=None),
        "_run_scour_quietly": Mock(return_value=proc.RUN_TIMED_OUT),
        "_push_current_branch": push,
    }.items():
        monkeypatch.setattr(buff_mod, name, value)
    assert buff_mod.cmd_buff(args) == 1
    out = capsys.readouterr().out
    assert "without finishing" in out and "found issues" not in out
    push.assert_not_called()


def test_finish_without_a_plan_does_not_ask_for_decisions(tmp_path, capsys):
    """Everything reviewed, plan never written: there is nothing to approve."""
    _refit_precheck.save_precheck(tmp_path, {"gates": [], "status": "ready_for_plan"})
    args = argparse.Namespace(json_output=False, output_file=None)
    assert refit_mod._load_continue_plan(args, tmp_path) is None
    out = capsys.readouterr().out
    assert "no refit plan yet" in out
    assert "sm refit --start" in out
    assert "--approve-gate" not in out and "Pending decisions" not in out


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('{"status": "error", "data": {"disabled_gates": ["a:b"]}}', True),
        ('{"status": "error", "data": {"disabled_gates": ["a:c"]}}', False),
        # The gate is off, but something it depends on ran and failed.
        ('{"status": "fail", "data": {"disabled_gates": ["a:b"]}}', False),
        ('{"status": "error", "data": {}}', False),
        ("[]", False),
        ("nope", False),
    ],
)
def test_refit_recognises_a_gate_switched_off_mid_plan(tmp_path, body, expected):
    artifact = tmp_path / "scour.json"
    artifact.write_text(body)
    assert _refit_iteration._artifact_says_disabled(artifact, "a:b") is expected
