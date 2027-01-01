"""Iteration pipeline for the refit remediation process.

Contains the per-plan-item processing logic that drives `sm refit --iterate`.
Separated from the main refit module to keep file size within code-sprawl
limits.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, cast

import slopmop.cli.refit as _refit
from slopmop.cli._refit_formatting import (
    drain_formatting_before_commit as _drain_before_commit,
)
from slopmop.reporting.envelope import Status
from slopmop.utils.proc import RUN_TIMED_OUT, validation_timed_out_line

_HEAD_DRIFT_NEXT_ACTION = (
    "Review the repo state, then rerun `sm refit --iterate` once HEAD is stable."
)
_HEAD_DRIFT_HUMAN_LINE = "Review the repo state before resuming."
_HEAD_DRIFT_AGENT_COMMITTED_HINT = (
    "If you manually committed a fix for this gate, "
    "run `sm refit --skip` to mark it as resolved and advance to the next gate."
)

_MAX_SURFACED_FINDINGS = 5


def _artifact_says_disabled(artifact_path: Path, gate: str) -> bool:
    """True when config disables *gate* and that is all scour had against it.

    The ``error`` status means nothing failed. A disabled gate's prerequisites
    still run, and when one of those fails the status is ``fail``: that has to
    stop the plan, not advance it.
    """
    try:
        envelope = json.loads(artifact_path.read_text(encoding="utf-8"))
        return envelope["status"] == Status.ERROR.value and gate in envelope[
            "data"
        ].get("disabled_gates", [])
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


# Statuses that indicate the agent has already made code changes to fix the
# current gate and is now retrying.  The dirty-entry guard is bypassed for
# these because dirty working-tree files are *expected* — the agent staged
# them as part of the fix.  All other blocked statuses (including
# blocked_on_dirty_entry itself) must not bypass the guard; if the worktree
# is still dirty after being told to clean it, the guard should fire again.
_RETRY_STATUSES_BYPASS_DIRTY_GUARD = frozenset(
    {
        "blocked_on_failure",
        "blocked_on_dirty_worktree",
        "blocked_on_commit",
    }
)


def _summarise_failure_artifact(artifact_path: Path) -> List[str]:
    """Pull the top findings + fix_suggestion out of a scour artifact.

    The block message otherwise says "Inspect: <path>" and nothing else —
    forcing the agent to parse JSON to learn *anything* about what failed.
    This surfaces enough to act without the round-trip.
    """
    try:
        raw = json.loads(artifact_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict):
        return []
    payload = cast(Dict[str, Any], raw)
    # The artifact is a v3 response envelope; results live under ``data``.
    data_raw = payload.get("data")
    data = cast(Dict[str, Any], data_raw) if isinstance(data_raw, dict) else {}
    results_raw = data.get("results")
    if not isinstance(results_raw, list) or not results_raw:
        return []
    raw_entries = cast(List[Any], results_raw)
    entries = [cast(Dict[str, Any], r) for r in raw_entries if isinstance(r, dict)]
    if not entries:
        return []
    # A targeted scour also runs the gate's dependencies, so the first result
    # is not necessarily the one that failed.
    failed = [r for r in entries if r.get("status") == "failed"]
    result = failed[0] if failed else entries[0]

    lines: List[str] = []
    findings_raw = result.get("findings")
    if isinstance(findings_raw, list) and findings_raw:
        findings = cast(List[Dict[str, Any]], findings_raw)
        total = len(findings)
        lines.append(f"  {total} finding(s). Top {min(total, _MAX_SURFACED_FINDINGS)}:")
        for f in findings[:_MAX_SURFACED_FINDINGS]:
            loc = str(f.get("file") or "?")
            line_no = f.get("line")
            if line_no is not None:
                loc = f"{loc}:{line_no}"
            msg = str(f.get("message", ""))[:120]
            lines.append(f"    {loc} — {msg}")
        if total > _MAX_SURFACED_FINDINGS:
            lines.append(f"    ... and {total - _MAX_SURFACED_FINDINGS} more")

    fix = result.get("fix_suggestion")
    if isinstance(fix, str) and fix.strip():
        lines.append(f"  Fix: {fix.strip()}")

    return lines


def _artifact_failing_gate(artifact_path: Path) -> Tuple[Optional[str], Optional[str]]:
    """Return ``(gate, log_file)`` for the gate that actually failed.

    A targeted scour runs the requested gate *and its dependencies*, so the
    gate being iterated is not always the one that failed. The artifact's
    ``first_to_fix`` names the real one; reporting the iterated gate instead
    sends the reader to a log that was never rewritten.
    """
    try:
        raw = json.loads(artifact_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(raw, dict):
        return None, None
    data_raw = cast(Dict[str, Any], raw).get("data")
    if not isinstance(data_raw, dict):
        return None, None
    first_raw = cast(Dict[str, Any], data_raw).get("first_to_fix")
    if not isinstance(first_raw, dict):
        return None, None
    first = cast(Dict[str, Any], first_raw)
    gate = first.get("gate")
    log_file = first.get("log_file")
    return (
        gate if isinstance(gate, str) and gate else None,
        log_file if isinstance(log_file, str) and log_file else None,
    )


def _block_continue_plan(
    args: argparse.Namespace,
    project_root: Path,
    plan: Dict[str, Any],
    *,
    event: str,
    status: str,
    next_action: str,
    human_lines: List[str],
    details: Dict[str, Any],
    current_item: Optional[Dict[str, Any]] = None,
    artifact_path: Optional[Path] = None,
    increment_attempt: bool = False,
) -> int:
    if current_item is not None:
        current_item["status"] = status
        if artifact_path is not None:
            current_item["last_artifact"] = str(artifact_path)
        if increment_attempt:
            current_item["attempt_count"] = (
                int(current_item.get("attempt_count", 0)) + 1
            )
    plan["status"] = status
    _refit._save_plan(project_root, plan)
    protocol = _refit._snapshot_protocol(
        plan,
        event=event,
        next_action=next_action,
        details=details,
    )
    _refit._emit_protocol(args, project_root, protocol, human_lines, exit_code=1)
    return 1


def _block_on_repo_state_error(
    args: argparse.Namespace,
    project_root: Path,
    plan: Dict[str, Any],
    *,
    error: RuntimeError,
    current_item: Optional[Dict[str, Any]] = None,
    gate: Optional[str] = None,
    artifact_path: Optional[Path] = None,
) -> int:
    lines = [
        "Refit blocked: could not read repository state safely.",
        str(error),
    ]
    if gate:
        lines.insert(0, f"Refit blocked on {gate}: repository state check failed.")
    return _block_continue_plan(
        args,
        project_root,
        plan,
        event="blocked_on_repo_state_error",
        status="blocked_on_repo_state_error",
        next_action="Resolve the repository state problem, then rerun `sm refit --iterate`.",
        human_lines=lines,
        details={
            "reason": "repo_state_unreadable",
            "error": str(error),
            "gate": gate,
            "artifact": str(artifact_path) if artifact_path is not None else None,
        },
        current_item=current_item,
        artifact_path=artifact_path,
    )


def _advance_without_commit(
    args: argparse.Namespace,
    project_root: Path,
    plan: Dict[str, Any],
    current_item: Dict[str, Any],
    gate: str,
    artifact_path: Path,
) -> int:
    current_item["status"] = "completed_no_changes"
    current_item["last_artifact"] = str(artifact_path)
    current_item["attempt_count"] = int(current_item.get("attempt_count", 0)) + 1
    plan = _refit._advance_plan(plan)
    _refit._save_plan(project_root, plan)
    protocol = _refit._snapshot_protocol(
        plan,
        event="advanced_without_commit",
        next_action=(
            "Run `sm refit --iterate` again to keep advancing the plan."
            if plan.get("status") != "completed"
            else _refit._POST_REFIT_NEXT_ACTION
        ),
        details={"gate": gate, "artifact": str(artifact_path)},
    )
    _refit._emit_protocol(
        args,
        project_root,
        protocol,
        [f"Refit advanced {gate}: gate already passes with no new commit required."],
    )
    return 0 if plan.get("status") == "completed" else _refit._CONTINUE_LOOP


def _commit_and_advance(
    args: argparse.Namespace,
    project_root: Path,
    plan: Dict[str, Any],
    current_item: Dict[str, Any],
    gate: str,
    artifact_path: Path,
    status_before_commit: Optional[List[str]] = None,
) -> int:
    _drain_before_commit(args, project_root, gate, status_before_commit or [])
    # If drain created a commit, update expected_head now so a subsequent
    # gate-fix commit failure doesn't trigger false HEAD-drift on next --iterate.
    post_drain_head = _refit._current_head(project_root)
    if post_drain_head and post_drain_head != plan.get("expected_head"):
        plan["expected_head"] = post_drain_head
    commit_code, detail = _refit._commit_current_changes(
        project_root, str(current_item.get("commit_message"))
    )
    current_item["attempt_count"] = int(current_item.get("attempt_count", 0)) + 1
    current_item["last_artifact"] = str(artifact_path)
    if commit_code != 0:
        return _block_continue_plan(
            args,
            project_root,
            plan,
            event="blocked_on_commit",
            status="blocked_on_commit",
            next_action="Resolve the git commit problem, then rerun `sm refit --iterate`.",
            human_lines=[
                line
                for line in [
                    f"Refit blocked on {gate}: automatic commit failed.",
                    detail,
                ]
                if line
            ],
            details={"gate": gate, "artifact": str(artifact_path), "detail": detail},
            current_item=current_item,
        )

    new_head = _refit._current_head(project_root)
    current_item["status"] = "completed"
    current_item["commit_sha"] = new_head
    plan["expected_head"] = new_head
    plan = _refit._advance_plan(plan)
    _refit._save_plan(project_root, plan)
    protocol = _refit._snapshot_protocol(
        plan,
        event="committed",
        next_action=(
            "Run `sm refit --iterate` again to keep advancing the plan."
            if plan.get("status") != "completed"
            else _refit._POST_REFIT_NEXT_ACTION
        ),
        details={
            "committed_gate": gate,
            "commit_message": current_item.get("commit_message"),
            "commit_sha": new_head,
            "artifact": str(artifact_path),
        },
    )
    _refit._emit_protocol(
        args,
        project_root,
        protocol,
        [f"Refit committed {gate}: {current_item['commit_message']}"],
    )
    return 0 if plan.get("status") == "completed" else _refit._CONTINUE_LOOP


def process_current_plan_item(
    args: argparse.Namespace,
    project_root: Path,
    plan: Dict[str, Any],
) -> int:
    """Process the current plan item: run the gate, handle outcomes."""
    items = cast(List[Dict[str, Any]], plan.get("items", []))
    current_index = int(plan.get("current_index", 0))
    if current_index >= len(items):
        return _refit._emit_continue_completion(args, project_root, plan)

    current_item = items[current_index]
    gate_value = current_item.get("gate")
    if not isinstance(gate_value, str) or not gate_value.strip():
        return _block_continue_plan(
            args,
            project_root,
            plan,
            event="blocked_on_plan_corruption",
            status="blocked_on_plan_corruption",
            next_action=(
                "The refit plan appears to be corrupt. Inspect or regenerate the plan "
                "before rerunning `sm refit --iterate`."
            ),
            human_lines=[
                "Refit blocked: current plan item has no gate. The refit plan appears to be corrupt."
            ],
            details={
                "reason": "current_plan_item_missing_gate",
                "current_index": current_index,
                "current_item": current_item,
            },
            current_item=current_item,
        )
    gate = gate_value

    expected_head = cast(Optional[str], plan.get("expected_head"))
    live_head = _refit._current_head(project_root)
    if expected_head and live_head != expected_head:
        # Allow HEAD to advance when the user is expected to be making
        # commits.  Two scenarios:
        #   1. No items completed yet — the user committed plan artifacts
        #      between --start and the first --iterate.
        #   2. The current item is in a blocked/failing state — the user
        #      was told to fix the issue and re-run, which naturally
        #      requires committing changes.
        any_completed = any(
            i.get("status") in {"completed", "completed_no_changes"} for i in items
        )
        current_is_blocked = current_item.get("status", "").startswith("blocked")
        if not any_completed or current_is_blocked:
            if not live_head:
                return _block_continue_plan(
                    args,
                    project_root,
                    plan,
                    event="blocked_on_head_drift",
                    status="blocked_on_head_drift",
                    next_action=_HEAD_DRIFT_NEXT_ACTION,
                    human_lines=[
                        "Refit blocked: cannot resolve HEAD. " + _HEAD_DRIFT_HUMAN_LINE
                    ],
                    details={"expected_head": expected_head, "current_head": live_head},
                )
            plan["expected_head"] = live_head
            _refit._save_plan(project_root, plan)
            expected_head = live_head
        else:
            return _block_continue_plan(
                args,
                project_root,
                plan,
                event="blocked_on_head_drift",
                status="blocked_on_head_drift",
                next_action=_HEAD_DRIFT_NEXT_ACTION,
                human_lines=[
                    "Refit blocked: HEAD changed unexpectedly since the plan last advanced. "
                    + _HEAD_DRIFT_HUMAN_LINE,
                    _HEAD_DRIFT_AGENT_COMMITTED_HINT,
                ],
                details={"expected_head": expected_head, "current_head": live_head},
            )

    try:
        status_before = _refit._worktree_status(project_root)
    except RuntimeError as exc:
        return _block_on_repo_state_error(
            args,
            project_root,
            plan,
            error=exc,
            current_item=current_item,
            gate=gate,
        )

    # Guard: block if the worktree is dirty before the gate runs and the
    # agent hasn't been told to make fixes (i.e. is not in a blocked/retry
    # state).  Without this guard, `git add -A` inside _commit_current_changes
    # would silently bundle the agent's unrelated changes into the gate-fix
    # commit, breaking commit attribution and potentially hiding real slop.
    current_item_status = str(current_item.get("status") or "")
    if status_before and current_item_status not in _RETRY_STATUSES_BYPASS_DIRTY_GUARD:
        return _block_continue_plan(
            args,
            project_root,
            plan,
            event="blocked_on_dirty_entry",
            status="blocked_on_dirty_entry",
            next_action=(
                "Commit, stash, or discard the uncommitted changes listed below, "
                "then rerun `sm refit --iterate`."
            ),
            human_lines=[
                f"Refit blocked on {gate}: worktree has uncommitted changes that "
                "were not made by the refit pipeline.",
                "These changes would be silently bundled into the gate-fix commit.",
                "Commit, stash, or discard them, then rerun `sm refit --iterate`.",
                "Uncommitted files: " + ", ".join(s.strip() for s in status_before),
            ],
            details={
                "gate": gate,
                "uncommitted_files": status_before,
            },
            current_item=current_item,
        )

    artifact_path = _refit._continue_scour_path(project_root)
    exit_code = _refit._run_scour(project_root, artifact_path, gate=gate)
    if exit_code == 1 and _artifact_says_disabled(artifact_path, gate):
        # Switched off since the plan was made. Scour refuses to call that a
        # pass, but for the plan it settles the item: there is nothing to fix.
        exit_code = 0
    live_head_after_run = _refit._current_head(project_root)
    try:
        status_after = _refit._worktree_status(project_root)
    except RuntimeError as exc:
        return _block_on_repo_state_error(
            args,
            project_root,
            plan,
            error=exc,
            current_item=current_item,
            gate=gate,
            artifact_path=artifact_path,
        )

    if expected_head and live_head_after_run != expected_head:
        return _block_continue_plan(
            args,
            project_root,
            plan,
            event="blocked_on_head_drift",
            status="blocked_on_head_drift",
            next_action=_HEAD_DRIFT_NEXT_ACTION,
            human_lines=[
                f"Refit blocked on {gate}: HEAD changed during execution. "
                + _HEAD_DRIFT_HUMAN_LINE
            ],
            details={
                "expected_head": expected_head,
                "current_head": live_head_after_run,
                "artifact": str(artifact_path),
            },
            current_item=current_item,
            artifact_path=artifact_path,
            increment_attempt=True,
        )
    if exit_code not in {0, 1}:
        timed_out = exit_code == RUN_TIMED_OUT
        return _block_continue_plan(
            args,
            project_root,
            plan,
            event="blocked_on_execution_error",
            status="blocked_on_execution_error",
            next_action=(
                f"Run `sm scour -g {gate}` to see why it does not finish "
                "before rerunning `sm refit --iterate`."
                if timed_out
                else "Inspect the artifact and execution environment, then rerun `sm refit --iterate`."
            ),
            human_lines=[
                f"Refit blocked on {gate}: "
                + (
                    validation_timed_out_line("the targeted scour")
                    if timed_out
                    else "targeted scour errored instead of producing a normal gate result."
                ),
                *([f"To see why: sm scour -g {gate}"] if timed_out else []),
            ],
            details={"gate": gate, "artifact": str(artifact_path)},
            current_item=current_item,
            artifact_path=artifact_path,
            increment_attempt=True,
        )
    if exit_code == 1:
        actual_gate, actual_log = _artifact_failing_gate(artifact_path)
        failing_gate = actual_gate or gate
        lines = [
            f"Refit stopped on failing gate: {failing_gate}",
        ]
        if actual_gate and actual_gate != gate:
            lines.append(f"  ({gate} depends on it and cannot run until it passes)")
        lines.extend(_summarise_failure_artifact(artifact_path))
        lines.append(f"Full artifact: {artifact_path}")
        if actual_gate and actual_gate != gate:
            # The iterated gate's log belongs to a different gate and was not
            # rewritten by this run — showing it is what caused the confusion.
            log_file = actual_log
        else:
            log_file = actual_log or current_item.get("log_file")
        if log_file:
            lines.append(f"Latest log: {log_file}")
        lines.append("Fix the issue, then rerun: sm refit --iterate")
        return _block_continue_plan(
            args,
            project_root,
            plan,
            event="blocked_on_failure",
            status="blocked_on_failure",
            next_action="Fix the failing gate, then rerun `sm refit --iterate`.",
            human_lines=lines,
            details={"gate": gate, "artifact": str(artifact_path)},
            current_item=current_item,
            artifact_path=artifact_path,
            increment_attempt=True,
        )
    if not status_before and status_after:
        return _block_continue_plan(
            args,
            project_root,
            plan,
            event="blocked_on_dirty_worktree",
            status="blocked_on_dirty_worktree",
            next_action="Review unexpected worktree changes, then rerun `sm refit --iterate`.",
            human_lines=[
                f"Refit blocked on {gate}: worktree changed during validation even though the item started clean."
            ],
            details={
                "gate": gate,
                "status_before": status_before,
                "status_after": status_after,
                "artifact": str(artifact_path),
            },
            current_item=current_item,
            artifact_path=artifact_path,
            increment_attempt=True,
        )
    if status_before and not _refit._status_is_same(status_before, status_after):
        return _block_continue_plan(
            args,
            project_root,
            plan,
            event="blocked_on_dirty_worktree",
            status="blocked_on_dirty_worktree",
            next_action="Review the changed worktree state, then rerun `sm refit --iterate`.",
            human_lines=[
                f"Refit blocked on {gate}: worktree changed during validation beyond the planned remediation edits."
            ],
            details={
                "gate": gate,
                "status_before": status_before,
                "status_after": status_after,
                "artifact": str(artifact_path),
            },
            current_item=current_item,
            artifact_path=artifact_path,
            increment_attempt=True,
        )
    if not status_after:
        return _advance_without_commit(
            args, project_root, plan, current_item, gate, artifact_path
        )
    return _commit_and_advance(
        args, project_root, plan, current_item, gate, artifact_path, status_after
    )
