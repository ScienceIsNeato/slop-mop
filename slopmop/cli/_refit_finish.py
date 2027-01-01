"""``sm refit --finish``: close the plan, once a full scour agrees.

The plan is a list of what failed when it was made. Gates it never heard of can
still fail: one that was skipped because a gate it depends on had failed, or one
broken by a later fix. Declaring success from the list alone did exactly that,
and the next scour went red (#380).
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any, Dict, List, cast

import slopmop.cli.refit as _refit
from slopmop.utils.proc import RUN_TIMED_OUT, validation_timed_out_line

_DONE = {"completed", "completed_no_changes"}


def cmd_refit_finish(args: argparse.Namespace, project_root: Path) -> int:
    """Move the repo to maintenance mode, or say what stands in the way."""
    from slopmop.cli.hooks import restore_slopmop_hook

    json_mode = bool(getattr(args, "json_output", False))
    if not _refit._ensure_remediation_phase(project_root):
        # A passing `sm scour` also ends remediation, and leaves the hook parked.
        restore_slopmop_hook(project_root, json_mode=json_mode)
        _refit._emit_standalone_protocol(
            args,
            project_root,
            event="blocked_on_phase",
            status="already_maintenance",
            next_action=_refit._MAINTENANCE_NEXT_ACTION,
            human_lines=[
                "This repo is already in maintenance mode. Nothing to finish."
            ],
        )
        return 0

    plan = _refit._load_continue_plan(args, project_root)
    if plan is None:
        return 1

    items = cast(List[Dict[str, Any]], plan.get("items", []))
    pending = [i for i in items if i.get("status") not in _DONE]
    if pending:
        return _block_on_incomplete_plan(args, project_root, pending)
    if not _full_scour_passes(args, project_root, plan):
        return 1

    from slopmop.workflow.state_store import record_baseline

    record_baseline(project_root)
    restore_slopmop_hook(project_root, json_mode=json_mode)
    _refit._emit_standalone_protocol(
        args,
        project_root,
        event="refit_completed",
        status="maintenance",
        next_action=_refit._POST_REFIT_NEXT_ACTION,
        human_lines=[
            "All remediation gates passed, and so did a full scour.",
            "Repo transitioned from remediation to maintenance mode.",
            _refit._POST_REFIT_NEXT_ACTION,
        ],
    )
    return 0


def _block_on_incomplete_plan(
    args: argparse.Namespace, project_root: Path, pending: List[Dict[str, Any]]
) -> int:
    skipped = [i for i in pending if i.get("status") == "skipped"]
    unresolved = [i for i in pending if i.get("status") != "skipped"]
    lines = [f"Cannot finish: {len(pending)} gate(s) not completed."]
    if unresolved:
        lines.append(
            f"  {len(unresolved)} unresolved. Next: {unresolved[0].get('gate', '?')}. "
            "Run `sm refit --iterate`."
        )
    if skipped:
        lines.append(
            f"  {len(skipped)} skipped. Either resolve them or disable the "
            "checks in .sb_config.json:"
        )
        for item in skipped:
            lines.append(f"    - {item.get('gate')}  ({item.get('skip_reason', '')})")
    _refit._emit_standalone_protocol(
        args,
        project_root,
        event="finish_blocked_incomplete",
        status="finish_blocked_incomplete",
        next_action=(
            "Run `sm refit --iterate` for unresolved gates; disable skipped "
            "gates in .sb_config.json if permanently out of scope."
        ),
        human_lines=lines,
        details={
            "pending_count": len(pending),
            "skipped_count": len(skipped),
            "unresolved_count": len(unresolved),
            "skipped_gates": [i.get("gate") for i in skipped],
        },
        exit_code=1,
    )
    return 1


def _full_scour_passes(
    args: argparse.Namespace, project_root: Path, plan: Dict[str, Any]
) -> bool:
    """Scour the whole repo. Anything that fails goes back on the plan."""
    if not getattr(args, "json_output", False):
        print("Plan complete. Running a full scour to confirm…")
    artifact_path = _refit._refit_dir(project_root) / "final_scour.json"
    # An earlier attempt's artifact must not answer for this run.
    artifact_path.unlink(missing_ok=True)
    exit_code = _refit._run_scour(project_root, artifact_path)
    if exit_code == 0:
        return True

    items = cast(List[Dict[str, Any]], plan.setdefault("items", []))
    found = (
        _refit._plan_items(project_root, artifact_path, first_id=len(items) + 1)
        if exit_code == 1 and artifact_path.exists()
        else []
    )
    if not found:
        problem = (
            validation_timed_out_line("The final scour")
            if exit_code == RUN_TIMED_OUT
            else "The final scour did not produce a result."
        )
        _refit._emit_standalone_protocol(
            args,
            project_root,
            event="finish_scour_error",
            status="finish_scour_error",
            next_action="Run `sm scour --no-auto-fix` to see why, then rerun "
            "`sm refit --finish`.",
            human_lines=[
                f"Cannot finish: {problem}",
                "To see why: sm scour --no-auto-fix",
            ],
            details={"artifact": str(artifact_path)},
            exit_code=1,
        )
        return False

    plan["current_index"] = len(items)
    plan["current_gate"] = found[0]["gate"]
    plan["status"] = "ready"
    plan["expected_head"] = _refit._current_head(project_root)
    items.extend(found)
    _refit._save_plan(project_root, plan)
    gates = [str(item["gate"]) for item in found]
    _refit._emit_protocol(
        args,
        project_root,
        _refit._snapshot_protocol(
            plan,
            event="finish_blocked_gates_failing",
            next_action="Run `sm refit --iterate` for the gates added to the plan, "
            "then rerun `sm refit --finish`.",
            details={"added_gates": gates, "artifact": str(artifact_path)},
        ),
        [
            f"Cannot finish: the full scour found {len(gates)} gate(s) that do "
            "not pass. Added to the plan:",
            *(f"  - {gate}" for gate in gates),
            "Run `sm refit --iterate`.",
        ],
        exit_code=1,
    )
    return False
