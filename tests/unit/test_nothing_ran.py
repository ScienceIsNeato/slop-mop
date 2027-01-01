"""Zero gates checked is not a pass (#397)."""

import json

import pytest

from slopmop.core.result import (
    CheckResult,
    CheckStatus,
    ExecutionSummary,
    SkipReason,
)
from slopmop.reporting.adapters import ConsoleAdapter, JsonAdapter, PorcelainAdapter
from slopmop.reporting.report import RunReport
from slopmop.sm import main

OFF = "laziness:debugger-artifacts"
ON = "myopia:code-sprawl"


@pytest.fixture
def gate_off_repo(tmp_path):
    (tmp_path / "app.py").write_text("x = 1\n")
    config = {
        "laziness": {"enabled": True, "gates": {"debugger-artifacts": {}}},
        "myopia": {"enabled": True, "gates": {"code-sprawl": {"enabled": True}}},
    }
    config["laziness"]["gates"]["debugger-artifacts"]["enabled"] = False
    (tmp_path / ".sb_config.json").write_text(json.dumps(config))
    return tmp_path


def _swab(gate_off_repo, *args):
    return main(["swab", "--project-root", str(gate_off_repo), "--static", *args])


def test_naming_a_disabled_gate_is_not_a_clean_result(gate_off_repo, capsys):
    assert _swab(gate_off_repo, "-g", OFF) == 1
    out = capsys.readouterr().out
    assert "NO SLOP" not in out
    assert "NOTHING RAN" in out
    assert f"{OFF} did not run. Disabled in .sb_config.json" in out
    assert f"sm config --enable {OFF}" in out


def test_json_says_the_same(gate_off_repo, capsys):
    assert _swab(gate_off_repo, "-g", OFF, "--json") == 1
    envelope = json.loads(capsys.readouterr().out)
    assert (envelope["status"], envelope["exit_code"]) == ("error", 1)
    assert envelope["data"]["disabled_gates"] == [OFF]
    (diagnostic,) = envelope["diagnostics"]
    assert diagnostic["code"] == "gate_disabled"
    assert diagnostic["level"] == "warn"


def test_porcelain_names_the_gate(gate_off_repo, capsys):
    assert _swab(gate_off_repo, "-g", OFF, "--porcelain") == 1
    assert f"{OFF}: did not run" in capsys.readouterr().out


def test_gates_that_did_run_keep_their_verdict(gate_off_repo, capsys):
    """One of two was off: report it, without failing the one that passed."""
    assert _swab(gate_off_repo, "-g", ON, "-g", OFF) == 0
    out = capsys.readouterr().out
    assert "NO SLOP DETECTED · 1 checks passed" in out
    assert f"{OFF} did not run" in out


def _report(*results, **kwargs):
    return RunReport.from_summary(
        ExecutionSummary.from_results(list(results), 0.0), **kwargs
    )


def _skip(name, reason, output="why", status=CheckStatus.SKIPPED):
    return CheckResult(name, status, 0, output=output, skip_reason=reason)


def test_everything_disabled_does_not_block_but_claims_nothing(capsys):
    """No gate was asked for by name, so this is the config working as written."""
    report = _report(_skip("a:b", SkipReason.DISABLED), level="swab")
    assert report.succeeded
    ConsoleAdapter(report).render()
    out = capsys.readouterr().out
    assert "NO SLOP" not in out and "1 skipped" in out


def test_a_gate_that_does_not_apply_says_why(capsys):
    absent = _skip(
        "a:b", SkipReason.NOT_APPLICABLE, "no tsconfig", CheckStatus.NOT_APPLICABLE
    )
    report = _report(absent, requested_gates=["a:b"])
    assert report.succeeded
    ConsoleAdapter(report).render()
    out = capsys.readouterr().out
    assert "a:b: not applicable. no tsconfig" in out and "NO SLOP" not in out


def test_a_passing_dependency_does_not_stand_in_for_the_gate(capsys):
    """The disabled gate pulled in a dependency, and only that one ran."""
    dependency = CheckResult("a:dep", CheckStatus.PASSED, 0.1)
    off = _skip("a:b", SkipReason.DISABLED)
    report = _report(dependency, off, requested_gates=["a:b"])
    assert not report.succeeded
    ConsoleAdapter(report).render()
    out = capsys.readouterr().out
    assert "NO SLOP" not in out
    assert "NOT CHECKED" in out and "sm config --enable a:b" in out


def test_a_failure_still_reads_as_a_failure():
    failed = CheckResult("a:c", CheckStatus.FAILED, 0.1)
    off = _skip("a:b", SkipReason.DISABLED)
    report = _report(failed, off, requested_gates=["a:b", "a:c"])
    assert JsonAdapter.render(report)["status"] == "fail"
    assert "a:b: did not run" in PorcelainAdapter.render(report)
