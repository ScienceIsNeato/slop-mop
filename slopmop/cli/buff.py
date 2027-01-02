"""Post-PR buffing command.

`sm buff` is CI-first post-submit orchestration:
- read latest CI code-scan results
- summarize actionable status
- direct the next local fix/recheck loop
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional, cast

from slopmop.checks.timeouts import VALIDATION_RUN_TIMEOUT
from slopmop.cli._buff_mergeability import NEEDS_WORK_STATES
from slopmop.cli._buff_mergeability import fetch_mergeability as _fetch_mergeability
from slopmop.cli.buff_common import fire_buff_hook as _fire_buff_hook
from slopmop.cli.buff_common import get_branch_pr_number as _get_branch_pr_number
from slopmop.cli.buff_common import get_current_branch as _get_current_branch
from slopmop.cli.buff_common import get_repo_owner_name as _get_repo_owner_name
from slopmop.cli.buff_common import get_repo_slug as _get_repo_slug
from slopmop.cli.buff_common import print_unverified_feedback
from slopmop.cli.buff_common import project_root_from_cwd as _project_root_from_cwd
from slopmop.cli.buff_common import run_pr_feedback_gate as _run_pr_feedback_gate
from slopmop.cli.buff_narration import (
    pr_resolution_reason,
    print_inspect_state_summary,
    print_pr_selection_trace,
)
from slopmop.cli.buff_scan import print_scan_unavailable, run_inspect_scan
from slopmop.cli.scan_triage import (
    PRResolutionSource,
    TriageError,
    print_triage,
    resolve_pr_number,
    resolve_pr_number_with_source,
    write_json_out,
)
from slopmop.core.result import CheckResult, CheckStatus
from slopmop.reporting.envelope import Status, build_envelope
from slopmop.utils.proc import (
    RUN_TIMED_OUT,
    bounded_run,
    bounded_validation_run,
    validation_timed_out_line,
)

_RESOLUTION_SCENARIOS = {
    "fixed_in_code",
    "invalid_with_explanation",
    "no_longer_applicable",
    "out_of_scope_ticketed",
    "needs_human_feedback",
}


def _resolve_buff_pr_number(
    args: argparse.Namespace,
    pr_number: int | None,
    project_root: str,
) -> tuple[int, PRResolutionSource, str]:
    """Resolve and validate the PR before buff inspect reads scan results."""

    repo = _buff_repo_slug(args, project_root)
    number, source = resolve_pr_number_with_source(repo, pr_number, assume_latest=True)
    return number, source, repo


def _buff_repo_slug(args: argparse.Namespace, project_root: str) -> str:
    """Resolve the repository slug used by buff."""

    return getattr(args, "repo", None) or _get_repo_slug(project_root)


def _parse_optional_int(value: str | None, label: str) -> int | None:
    """Parse an optional integer CLI token."""

    if value is None:
        return None
    try:
        return int(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be an integer, got: {value}") from exc


def _normalize_single_pr_action(
    raw_mode: str,
    raw_rest: list[str],
) -> argparse.Namespace:
    """Normalize actions that take at most one PR number."""

    if len(raw_rest) > 1:
        raise ValueError(f"buff {raw_mode} accepts at most one PR number")
    return argparse.Namespace(
        action=raw_mode,
        pr_number=_parse_optional_int(
            raw_rest[0] if raw_rest else None,
            "PR number",
        ),
    )


def _normalize_status_action(
    mode: str,
    raw_rest: list[str],
    interval: int,
    *,
    fail_fast: bool = False,
) -> argparse.Namespace:
    """Normalize buff CI status/watch actions."""

    if len(raw_rest) > 1:
        raise ValueError(f"buff {mode} accepts at most one PR number")
    return argparse.Namespace(
        action="status",
        pr_number=_parse_optional_int(
            raw_rest[0] if raw_rest else None,
            "PR number",
        ),
        watch=mode == "watch",
        interval=interval,
        fail_fast=fail_fast,
    )


def _normalize_buff_args(args: argparse.Namespace) -> argparse.Namespace:
    """Normalize parser output into an action-oriented namespace."""

    raw_mode = getattr(args, "pr_or_action", None)
    raw_rest = list(getattr(args, "action_args", []) or [])

    if raw_mode in (None, ""):
        return argparse.Namespace(action="inspect", pr_number=None)

    if raw_mode == "inspect":
        return _normalize_single_pr_action("inspect", raw_rest)

    if raw_mode == "status":
        return _normalize_status_action(
            mode="status",
            raw_rest=raw_rest,
            interval=int(getattr(args, "interval", 30)),
            fail_fast=bool(getattr(args, "fail_fast", False)),
        )

    if raw_mode == "watch":
        return _normalize_status_action(
            mode="watch",
            raw_rest=raw_rest,
            interval=int(getattr(args, "interval", 30)),
            fail_fast=bool(getattr(args, "fail_fast", False)),
        )

    if raw_mode == "iterate":
        return _normalize_single_pr_action("iterate", raw_rest)

    if raw_mode == "finalize":
        normalized = _normalize_single_pr_action("finalize", raw_rest)
        return argparse.Namespace(
            action=normalized.action,
            pr_number=normalized.pr_number,
            push_changes=bool(getattr(args, "push", False)),
        )

    if raw_mode == "verify":
        return _normalize_single_pr_action("verify", raw_rest)

    if raw_mode == "resolve":
        if len(raw_rest) < 2:
            raise ValueError(
                "buff resolve requires PR number and thread id: "
                "sm buff resolve <pr_number> <thread_id>"
            )
        if len(raw_rest) > 2:
            raise ValueError(
                "buff resolve accepts only PR number and thread id positional arguments"
            )
        return argparse.Namespace(
            action="resolve",
            pr_number=_parse_optional_int(raw_rest[0], "PR number"),
            thread_id=raw_rest[1],
            scenario=getattr(args, "scenario", None),
            message=getattr(args, "message", None),
            resolve_thread=not bool(getattr(args, "no_resolve", False)),
        )

    return argparse.Namespace(
        action="inspect",
        pr_number=_parse_optional_int(raw_mode, "PR number"),
    )


def load_json_file(path: Path) -> dict[str, Any]:
    """Load a JSON file and enforce object shape."""

    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"Expected JSON object in {path}")
    return cast(dict[str, Any], data)


def _latest_protocol_dir(project_root: str, pr_number: int) -> Path | None:
    """Return the newest persistent protocol loop directory for a PR."""

    root = (
        Path(project_root) / ".slopmop" / "buff-persistent-memory" / f"pr-{pr_number}"
    )
    if not root.is_dir():
        return None

    loops = sorted(
        child
        for child in root.iterdir()
        if child.is_dir() and child.name.startswith("loop-")
    )
    return loops[-1] if loops else None


def _load_latest_protocol(project_root: str, pr_number: int) -> dict[str, Any] | None:
    """Load protocol metadata for the newest inspect loop."""

    loop_dir = _latest_protocol_dir(project_root, pr_number)
    if loop_dir is None:
        return None

    protocol_path = loop_dir / "protocol.json"
    if not protocol_path.exists():
        return None
    return load_json_file(protocol_path)


def _select_iteration_batch(
    protocol: dict[str, Any],
) -> tuple[list[dict[str, Any]], int] | None:
    """Select the next deterministic batch for a buff iterate round."""

    ordered_threads_obj = protocol.get("ordered_threads")
    if not isinstance(ordered_threads_obj, list) or not ordered_threads_obj:
        return None
    ordered_threads: list[object] = cast(list[object], ordered_threads_obj)

    first_thread_obj = ordered_threads[0]
    if not isinstance(first_thread_obj, dict):
        return None
    first_thread = cast(dict[str, Any], first_thread_obj)

    first_rank = int(first_thread.get("resolution_priority_rank", 0))
    batch: list[dict[str, Any]] = []
    for thread_obj in ordered_threads:
        if not isinstance(thread_obj, dict):
            continue
        thread = cast(dict[str, Any], thread_obj)
        if int(thread.get("resolution_priority_rank", 0)) != first_rank:
            break
        batch.append(thread)

    if not batch:
        return None
    return batch, first_rank


def _write_iteration_artifact(
    protocol: dict[str, Any],
    batch: list[dict[str, Any]],
    rank: int,
) -> Path:
    """Persist the current iterate round so agents can consume a stable batch."""

    loop_dir = Path(str(protocol["loop_dir"]))
    target = loop_dir / "next_iteration.json"
    target.write_text(
        json.dumps(
            {
                "pr_number": protocol.get("pr_number"),
                "loop_dir": protocol.get("loop_dir"),
                "selected_rank": rank,
                "category": batch[0].get("category"),
                "thread_count": len(batch),
                "thread_ids": [thread.get("thread_id") for thread in batch],
                "threads": batch,
                "instructions": [
                    "Limit this round to the listed threads only.",
                    "Investigate each thread and choose a resolution scenario.",
                    "When the batch is addressed, re-run 'sm buff iterate'.",
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return target


def _build_draft_entries(batch: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build draft investigation placeholders for an iterate round.

    Scenario is NOT pre-assigned — the agent must investigate each
    thread and choose the appropriate scenario at resolution time.
    """

    drafts: list[dict[str, Any]] = []
    for thread in batch:
        signals = thread.get("signals", [])
        signals_hint = f" Signals: {', '.join(signals)}." if signals else ""
        template = (
            "Investigate this thread, choose a scenario "
            "(fixed_in_code / invalid_with_explanation / "
            "no_longer_applicable / out_of_scope_ticketed / "
            "needs_human_feedback), and provide evidence. "
            "Use needs_human_feedback when intent is unclear enough that acting "
            "would mean guessing; leave the thread open with --no-resolve."
            f"{signals_hint}"
        )

        drafts.append(
            {
                "thread_id": thread.get("thread_id"),
                "category": thread.get("category"),
                "path": thread.get("path"),
                "line": thread.get("line"),
                "signals": signals,
                "draft_status": "pending",
                "comment_template": template,
                "notes": "",
            }
        )
    return drafts


def _write_iteration_supporting_artifacts(
    protocol: dict[str, Any],
    batch: list[dict[str, Any]],
    rank: int,
) -> dict[str, Path]:
    """Write the local state bundle for the current iterate round."""

    loop_dir = Path(str(protocol["loop_dir"]))
    iteration_path = _write_iteration_artifact(protocol, batch, rank)
    drafts_path = loop_dir / "drafts.json"
    drafts_path.write_text(
        json.dumps(
            {
                "pr_number": protocol.get("pr_number"),
                "loop_dir": protocol.get("loop_dir"),
                "selected_rank": rank,
                "drafts": _build_draft_entries(batch),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    iteration_log = loop_dir / "iteration_log.md"
    iteration_log.write_text(
        "# Buff Iterate Round\n\n"
        f"- pr_number: {protocol.get('pr_number')}\n"
        f"- loop_dir: {protocol.get('loop_dir')}\n"
        f"- selected_rank: {rank}\n"
        f"- thread_count: {len(batch)}\n",
        encoding="utf-8",
    )
    return {
        "iteration": iteration_path,
        "drafts": drafts_path,
        "iteration_log": iteration_log,
    }


def _write_finalize_plan(
    project_root: str,
    pr_number: int,
    *,
    ready_to_push: bool,
    push_requested: bool,
    next_step: str,
) -> Path | None:
    """Write a local finalize plan artifact for the current PR loop."""

    loop_dir = _latest_protocol_dir(project_root, pr_number)
    base_dir = loop_dir or (
        Path(project_root) / ".slopmop" / "buff-persistent-memory" / f"pr-{pr_number}"
    )
    plan_path = base_dir / "finalize_plan.json"
    try:
        base_dir.mkdir(parents=True, exist_ok=True)
        plan_path.write_text(
            json.dumps(
                {
                    "pr_number": pr_number,
                    "loop_dir": str(loop_dir) if loop_dir else None,
                    "ready_to_push": ready_to_push,
                    "push_requested": push_requested,
                    "next_step": next_step,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
    except OSError:
        return None
    return plan_path


def _format_finalize_plan_path(plan_path: Path | None) -> str:
    """Render finalize-plan status without crashing when persistence is unavailable."""

    if plan_path is None:
        return "unavailable (local state directory not writable)"
    return str(plan_path)


def _print_finalize_plan(plan_path: Path | None) -> None:
    """Print finalize plan status in one place to keep wording consistent."""

    print(f"Finalize plan: {_format_finalize_plan_path(plan_path)}")


def _run_scour_quietly(project_root: str) -> int:
    """Run scour through the slop-mop rail without dumping its raw payload."""

    output_path = Path(project_root) / ".slopmop" / "last_buff_iterate_scour.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    return bounded_validation_run(
        [
            sys.executable,
            "-m",
            "slopmop.sm",
            "scour",
            "--json",
            "--output-file",
            str(output_path),
            "--project-root",
            project_root,
        ],
        capture_output=True,
        text=True,
        cwd=project_root,
        check=False,
    )


def _push_current_branch(project_root: str) -> int:
    """Push the current branch to its configured upstream."""

    # A pre-push hook may run the whole suite, so this gets a run's budget.
    try:
        result = bounded_run(
            ["git", "push"],
            timeout=VALIDATION_RUN_TIMEOUT,
            capture_output=True,
            text=True,
            cwd=project_root,
            check=False,
        )
    except subprocess.TimeoutExpired:
        print(f"ERROR: {validation_timed_out_line('git push')}")
        return RUN_TIMED_OUT
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        print(f"ERROR: git push failed: {detail or 'unknown git error'}")
    return result.returncode


def _get_pr_head_branch(project_root: Path, pr_number: int) -> str | None:
    """Return the PR head branch name, if GitHub can provide it."""

    try:
        result = subprocess.run(
            [
                "gh",
                "pr",
                "view",
                str(pr_number),
                "--json",
                "headRefName",
            ],
            capture_output=True,
            text=True,
            timeout=10,
            stdin=subprocess.DEVNULL,
            cwd=project_root,
            check=False,
        )
    except (FileNotFoundError, OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    branch = str(data.get("headRefName") or "").strip()
    return branch or None


def _warn_if_pr_worktree_mismatch(
    project_root: Path, pr_number: int, repo: str
) -> None:
    """Warn when buff is operating on a PR that belongs to a different branch."""

    current_branch = _get_current_branch(project_root)
    pr_head_branch = _get_pr_head_branch(project_root, pr_number)
    if not current_branch or not pr_head_branch or current_branch == pr_head_branch:
        return

    print("Notice: buff is operating on a PR from a different branch.")
    print(f"   Current branch:              {current_branch}")
    print(f"   PR #{pr_number} belongs to branch: {pr_head_branch}")
    branch_pr = _get_branch_pr_number(repo)
    if branch_pr is not None:
        print(f"   Your branch has open PR:     #{branch_pr}")
        print(f"   Suggested command:           sm buff {branch_pr}")
    else:
        print("   Switch to the PR branch or pass the correct PR number explicitly.")
    print()


def _post_pr_comment(
    project_root: str, owner: str, repo: str, pr_number: int, message: str
) -> None:
    """Post a PR comment through gh CLI.

    ``gh pr comment`` can block on inherited stdin in some environments.
    Force a non-interactive stdin so repeated ``sm buff resolve`` calls
    stay deterministic.
    """

    result = subprocess.run(
        [
            "gh",
            "pr",
            "comment",
            str(pr_number),
            "--repo",
            f"{owner}/{repo}",
            "--body",
            message,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        cwd=project_root,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"failed to post PR comment: {detail or 'unknown gh error'}")


def _resolve_review_thread(project_root: str, thread_id: str) -> None:
    """Resolve a PR review thread through the internal GitHub adapter.

    Findings in a review's text have no thread. Given the review's own id
    (``PRR_``, not ``PRRT_``), hide the review as resolved instead.
    """

    mutation = (
        "mutation($threadId: ID!) { "
        "resolveReviewThread(input: {threadId: $threadId}) { "
        "thread { id isResolved } } }"
    )
    if thread_id.startswith("PRR_"):
        mutation = (
            "mutation($threadId: ID!) { "
            "minimizeComment(input: {subjectId: $threadId, classifier: RESOLVED}) { "
            "minimizedComment { isMinimized } } }"
        )
    result = subprocess.run(
        [
            "gh",
            "api",
            "graphql",
            "-F",
            f"threadId={thread_id}",
            "-f",
            f"query={mutation}",
        ],
        capture_output=True,
        text=True,
        timeout=30,
        stdin=subprocess.DEVNULL,
        cwd=project_root,
        check=False,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(
            f"failed to resolve review thread {thread_id}: {detail or 'unknown gh error'}"
        )


def _cmd_buff_verify(pr_number: int | None) -> int:
    """Verify unresolved PR feedback using the buff rail."""

    project_root = _project_root_from_cwd()
    try:
        resolved_pr_number = resolve_pr_number(_get_repo_slug(project_root), pr_number)
    except TriageError as exc:
        print(f"ERROR: {exc}")
        return 1

    feedback_result = _run_pr_feedback_gate(resolved_pr_number, project_root)

    if feedback_result.status == CheckStatus.PASSED:
        target = f"PR #{resolved_pr_number}"
        print(f"Buff verify clean: {target} has no unresolved review threads.")
        return 0

    if feedback_result.status == CheckStatus.FAILED:
        print("Buff verify failed: unresolved PR review threads remain.")
        if feedback_result.output:
            print(feedback_result.output)
        return 1

    print_unverified_feedback("Buff verify error", feedback_result)
    return 1


def _cmd_buff_status(
    pr_number: int | None,
    watch: bool,
    interval: int,
    *,
    fail_fast: bool = False,
    json_output: bool = False,
) -> int:
    """Check PR CI status through the buff rail."""
    from slopmop.cli._buff_status import cmd_buff_status

    return cmd_buff_status(
        pr_number,
        watch,
        interval,
        fail_fast=fail_fast,
        json_output=json_output,
    )


def _cmd_buff_resolve(
    pr_number: int | None,
    thread_id: str,
    scenario: Optional[str],
    message: Optional[str],
    resolve_thread: bool,
) -> int:
    """Post a scenario-tagged comment and optionally resolve the thread."""

    if not message:
        print("ERROR: buff resolve requires --message")
        return 2

    if scenario and scenario not in _RESOLUTION_SCENARIOS:
        print(
            "ERROR: invalid --scenario. Expected one of: "
            + ", ".join(sorted(_RESOLUTION_SCENARIOS))
        )
        return 2

    project_root = _project_root_from_cwd()
    owner, repo = _get_repo_owner_name(project_root)
    if not owner or not repo:
        print("ERROR: could not determine repository owner/name")
        return 1
    try:
        resolved_pr_number = resolve_pr_number(f"{owner}/{repo}", pr_number)
    except TriageError as exc:
        print(f"ERROR: {exc}")
        return 1

    if scenario and not message.startswith("["):
        rendered_message = f"[{scenario}] {message}"
    else:
        rendered_message = message

    try:
        _post_pr_comment(
            project_root,
            owner,
            repo,
            resolved_pr_number,
            rendered_message,
        )
        if resolve_thread:
            _resolve_review_thread(project_root, thread_id)
    except RuntimeError as exc:
        print(f"ERROR: {exc}")
        return 1

    action = "commented and resolved" if resolve_thread else "commented"
    print(f"Buff resolve complete: {action} {thread_id} on PR #{resolved_pr_number}.")
    return 0


def _cmd_buff_iterate(pr_number: int | None) -> int:
    """Advance the post-PR loop by one deterministic thread batch."""

    project_root = _project_root_from_cwd()
    try:
        resolved_pr_number = resolve_pr_number(_get_repo_slug(project_root), pr_number)
    except TriageError as exc:
        print(f"ERROR: {exc}")
        return 1

    feedback_result = _run_pr_feedback_gate(resolved_pr_number, project_root)

    if feedback_result.status in (CheckStatus.ERROR, CheckStatus.WARNED):
        print_unverified_feedback("Buff iterate error", feedback_result)
        return 1

    if feedback_result.status == CheckStatus.PASSED:
        print(
            f"Buff iterate found no unresolved review threads for PR #{resolved_pr_number}."
        )
        print("Falling through to scour before finalization.")
        scour_exit = _run_scour_quietly(project_root)
        if scour_exit == RUN_TIMED_OUT:
            print(validation_timed_out_line("Scour"))
            print("Run 'sm scour' to see which gate does not finish.")
            return 1
        if scour_exit != 0:
            print(
                "Scour found issues. Next loop: return to swab until local fixes are green, then re-run scour."
            )
            print(
                "After scour is green again, run 'sm buff inspect' to refresh the PR loop."
            )
            return 1

        print(
            "Scour is clean. Next step: run 'sm buff inspect' to confirm the PR loop is still clean, then 'sm buff finalize --push'."
        )
        return 0

    protocol = _load_latest_protocol(project_root, resolved_pr_number)
    if protocol is None:
        print(
            "ERROR: buff iterate could not find the latest inspect protocol. Run 'sm buff inspect' first."
        )
        return 1

    selected = _select_iteration_batch(protocol)
    if selected is None:
        print(
            "ERROR: latest inspect protocol has no ordered thread frontier. Re-run 'sm buff inspect'."
        )
        return 1

    batch, rank = selected
    artifact_paths = _write_iteration_supporting_artifacts(protocol, batch, rank)

    print(f"Buff iterate round prepared for PR #{resolved_pr_number}.")
    print(
        "This round is locked to the highest-priority unresolved frontier from the latest inspect loop."
    )
    print(f"Loop dir: {protocol.get('loop_dir')}")
    print(f"Iteration artifact: {artifact_paths['iteration']}")
    print(f"Drafts artifact: {artifact_paths['drafts']}")
    print(f"Iteration log: {artifact_paths['iteration_log']}")
    print(f"Selected category: {batch[0].get('category')} (rank {rank})")
    print("Threads in scope:")
    for idx, thread in enumerate(batch, 1):
        location = str(thread.get("path") or "(no path)")
        if thread.get("line"):
            location += f":{thread['line']}"
        print(
            f"  [{idx}] {thread.get('thread_id')} :: {thread.get('category')} :: {location}"
        )
    print("Next step: address only this batch, then run 'sm buff iterate' again.")
    return 1


def _cmd_buff_finalize(pr_number: int | None, push_changes: bool) -> int:
    """Run final post-PR validation and optionally push the branch."""

    project_root = _project_root_from_cwd()
    try:
        resolved_pr_number = resolve_pr_number(_get_repo_slug(project_root), pr_number)
    except TriageError as exc:
        print(f"ERROR: {exc}")
        return 1

    feedback_result = _run_pr_feedback_gate(resolved_pr_number, project_root)
    if feedback_result.status != CheckStatus.PASSED:
        plan_path = _write_finalize_plan(
            project_root,
            resolved_pr_number,
            ready_to_push=False,
            push_requested=push_changes,
            next_step="sm buff inspect",
        )
        print("Buff finalize blocked: unresolved PR review threads remain.")
        print("Run 'sm buff inspect' and continue the inspect/iterate loop first.")
        _print_finalize_plan(plan_path)
        if feedback_result.output:
            print(feedback_result.output)
        if feedback_result.error:
            print(f"ERROR: {feedback_result.error}")
        return 1

    scour_exit = _run_scour_quietly(project_root)
    if scour_exit != 0:
        plan_path = _write_finalize_plan(
            project_root,
            resolved_pr_number,
            ready_to_push=False,
            push_requested=push_changes,
            next_step="sm scour" if scour_exit == RUN_TIMED_OUT else "sm swab",
        )
        if scour_exit == RUN_TIMED_OUT:
            print(f"Buff finalize blocked: {validation_timed_out_line('scour')}")
            print("Run 'sm scour' to see which gate does not finish.")
        else:
            print("Buff finalize blocked: scour found issues.")
            print(
                "Next loop: return to swab until fixes are green, then scour, then inspect again."
            )
        _print_finalize_plan(plan_path)
        return 1

    if not push_changes:
        plan_path = _write_finalize_plan(
            project_root,
            resolved_pr_number,
            ready_to_push=True,
            push_requested=False,
            next_step="sm buff finalize --push",
        )
        print(
            f"Buff finalize ready: PR #{resolved_pr_number} is clean. Re-run with --push to publish."
        )
        _print_finalize_plan(plan_path)
        return 0

    push_exit = _push_current_branch(project_root)
    if push_exit != 0:
        _write_finalize_plan(
            project_root,
            resolved_pr_number,
            ready_to_push=True,
            push_requested=True,
            next_step="retry git push",
        )
        return 1

    plan_path = _write_finalize_plan(
        project_root,
        resolved_pr_number,
        ready_to_push=True,
        push_requested=True,
        next_step="wait for CI then sm buff inspect",
    )

    print(
        f"Buff finalize complete: pushed the current branch for PR #{resolved_pr_number}."
    )
    _print_finalize_plan(plan_path)
    return 0


def _annotate_inspect_payload(
    payload: dict[str, Any],
    *,
    repo: str,
    pr_number: int | None,
    resolved_pr_number: int,
    pr_resolution_source: PRResolutionSource,
    feedback_result: CheckResult,
) -> None:
    """Attach buff-specific resolution and feedback context to scan payload."""

    payload["pr_resolution"] = {
        "source": pr_resolution_source,
        "pr_number": resolved_pr_number,
        "requested_pr_number": pr_number,
        "repo": repo,
        "reason": pr_resolution_reason(
            resolved_pr_number,
            pr_resolution_source,
            pr_number,
            assume_latest=True,
        ),
    }
    payload["pr_feedback"] = {
        "gate": "myopia:ignored-feedback",
        "status": feedback_result.status.value,
        "status_detail": feedback_result.status_detail,
        "error": feedback_result.error,
        "fix_suggestion": feedback_result.fix_suggestion,
    }


def _print_inspect_output(
    payload: dict[str, Any],
    *,
    scan_exit: int,
    feedback_result: CheckResult,
) -> bool:
    """Print human scan output and state summary, returning scan-unavailable."""

    scan_unavailable = bool(payload.get("scan_unavailable"))
    if scan_unavailable:
        print_scan_unavailable(payload)
    else:
        print_triage(payload, show_low_coverage=False)
    print_inspect_state_summary(
        scan_exit=scan_exit,
        payload=payload,
        feedback_result=feedback_result,
        json_output=False,
    )
    return scan_unavailable


def _render_inspect_failure(
    *,
    scan_exit: int,
    scan_unavailable: bool,
    scan_kind: str,
    feedback_result: CheckResult,
    json_output: bool,
) -> None:
    """Render human inspect failure details."""

    if json_output:
        return
    if scan_exit != 0:
        if scan_unavailable and scan_kind == "artifact_missing":
            print(
                "\nBuff inspect: the code-scanning workflow ran but did not "
                "produce the 'slopmop-results' artifact, so findings could not "
                "be verified. Fix the workflow's artifact upload or re-run CI."
            )
        elif scan_unavailable:
            print(
                "\nBuff inspect: CI scan artifact unavailable "
                "(no code-scanning run for this repo)."
            )
        else:
            print("\nBuff inspect found unresolved CI scan signals.")
    if feedback_result.status == CheckStatus.FAILED:
        print("Buff inspect found unresolved PR review threads.")
        print("Next step: run 'sm buff iterate' to take the highest-priority batch.")
        if feedback_result.output:
            print(feedback_result.output)
    elif feedback_result.status in (CheckStatus.ERROR, CheckStatus.WARNED):
        print_unverified_feedback("Buff inspect failed", feedback_result)


def _branch_needs_work(payload: dict[str, Any]) -> bool:
    """Conflicts and a stale base need work; other merge blocks wait on people."""
    merge = cast(dict[str, Any], payload.get("mergeability") or {})
    return str(merge.get("state")).upper() in NEEDS_WORK_STATES


def _resolve_inspect_verdict(
    scan_exit: int,
    payload: dict[str, Any],
    feedback_result: CheckResult,
) -> tuple[int, bool, str]:
    """Resolve (exit_code, scan_unavailable, scan_kind) for an inspect run.

    Only a *genuinely absent* scan is non-blocking: the repo runs no
    code-scanning gate, so no workflow run exists and the artifact cannot be
    produced. A run that exists but didn't yield the artifact is a CI defect to
    surface, not silence (#252).
    """

    feedback_blocking = feedback_result.status in {
        CheckStatus.FAILED,
        CheckStatus.ERROR,
        CheckStatus.WARNED,  # GitHub did not answer, which is not "resolved".
    }
    scan_unavailable_obj = payload.get("scan_unavailable")
    scan_unavailable = bool(scan_unavailable_obj)
    scan_kind = ""
    if isinstance(scan_unavailable_obj, dict):
        unavailable = cast(dict[str, Any], scan_unavailable_obj)
        scan_kind = str(unavailable.get("kind") or "")
    scan_genuinely_absent = scan_unavailable and scan_kind == "no_workflow_run"
    scan_blocking = scan_exit != 0 and not scan_genuinely_absent
    blocked = scan_blocking or feedback_blocking or _branch_needs_work(payload)
    exit_code = 1 if blocked else 0
    return exit_code, scan_unavailable, scan_kind


def _render_inspect_result(
    *,
    exit_code: int,
    scan_unavailable: bool,
    scan_kind: str,
    scan_exit: int,
    payload: dict[str, Any],
    feedback_result: CheckResult,
) -> int:
    """Print human inspect output + verdict; return the resolved exit code."""

    _print_inspect_output(
        payload=payload,
        scan_exit=scan_exit,
        feedback_result=feedback_result,
    )

    if exit_code == 1:
        _render_inspect_failure(
            scan_exit=scan_exit,
            scan_unavailable=scan_unavailable,
            scan_kind=scan_kind,
            feedback_result=feedback_result,
            json_output=False,
        )
        if _branch_needs_work(payload):
            reasons = "; ".join(payload["mergeability"]["reasons"])
            print(f"Buff inspect: the PR cannot merge yet - {reasons}.")
            print("Next step: merge the base branch in, then push.")
        return 1

    if scan_unavailable:
        # Only reached for a genuinely-absent gate (no workflow run); a missing
        # artifact from an existing run is blocking above.
        print(
            "\nBuff inspect: this repo runs no code-scanning gate, so there is "
            "nothing to verify. PR feedback resolved — nothing to act on."
        )
        print("Next step: run 'sm buff finalize --push' when you want to publish.")
        return 0
    print("\nBuff inspect clean: CI scan signals and PR feedback are resolved.")
    print("Next step: run 'sm buff finalize --push' when you want to publish.")
    return 0


def _cmd_buff_inspect(args: argparse.Namespace, pr_number: int | None) -> int:
    """Run the post-PR inspection rail."""

    if not getattr(args, "json_output", False):
        print("== Buff inspect: checking CI code-scanning results ==")

    project_root = _project_root_from_cwd()
    try:
        resolved_pr_number, pr_resolution_source, repo = _resolve_buff_pr_number(
            args,
            pr_number,
            project_root,
        )
    except TriageError as exc:
        print(f"ERROR: {exc}")
        return 1

    json_output = bool(getattr(args, "json_output", False))
    print_pr_selection_trace(
        repo=repo,
        current_branch=_get_current_branch(Path(project_root)),
        json_output=json_output,
        requested_pr_number=pr_number,
        resolved_pr_number=resolved_pr_number,
        source=pr_resolution_source,
        assume_latest=True,
    )
    if not json_output:
        _warn_if_pr_worktree_mismatch(Path(project_root), resolved_pr_number, repo)

    try:
        scan_exit, payload = run_inspect_scan(
            args,
            resolved_pr_number,
            resolved_repo=repo,
        )
    except TriageError as exc:
        print(f"ERROR: {exc}")
        return 1

    if payload is None:
        print("ERROR: CI triage produced no payload.")
        return 1

    feedback_result = _run_pr_feedback_gate(
        resolved_pr_number,
        project_root,
    )
    _annotate_inspect_payload(
        payload,
        repo=repo,
        pr_number=pr_number,
        resolved_pr_number=resolved_pr_number,
        pr_resolution_source=pr_resolution_source,
        feedback_result=feedback_result,
    )

    merge = _fetch_mergeability(project_root, repo, resolved_pr_number)
    payload["mergeability"] = {**merge.as_dict(), "detail": merge.describe()}

    exit_code, scan_unavailable, scan_kind = _resolve_inspect_verdict(
        scan_exit, payload, feedback_result
    )

    # The triage payload is the buff data slot verbatim — it keeps its own
    # ci-triage sub-schema stamp and instruction list. The envelope adds the
    # invariant frame and carries the pass/fail verdict. Both stdout and the
    # --output file get the same envelope, so a pipeline capturing the file
    # sees the documented contract rather than the bare inner payload.
    envelope = build_envelope(
        command="buff",
        status=Status.OK if exit_code == 0 else Status.FAIL,
        exit_code=exit_code,
        data=payload,
    )
    write_json_out(getattr(args, "output_file", None), envelope)

    if json_output:
        print(json.dumps(envelope, indent=2))
        return exit_code

    return _render_inspect_result(
        exit_code=exit_code,
        scan_unavailable=scan_unavailable,
        scan_kind=scan_kind,
        scan_exit=scan_exit,
        payload=payload,
        feedback_result=feedback_result,
    )


def cmd_buff(args: argparse.Namespace) -> int:
    """Run post-PR CI triage and return non-zero on unresolved signals."""

    # Auto-detect JSON mode for agents only when unset; an explicit
    # --no-json (json_output=False) must be respected.
    if getattr(args, "json_output", None) is None:
        from slopmop.utils.environment import is_agent_environment

        if is_agent_environment():
            args.json_output = True

    if hasattr(args, "pr_or_action"):
        try:
            normalized = _normalize_buff_args(args)
        except ValueError as exc:
            print(f"ERROR: {exc}")
            return 2
    else:
        normalized = argparse.Namespace(
            action="inspect",
            pr_number=getattr(args, "pr_number", None),
            scenario=getattr(args, "scenario", None),
            message=getattr(args, "message", None),
            resolve_thread=not bool(getattr(args, "no_resolve", False)),
            thread_id=getattr(args, "thread_id", None),
            push_changes=bool(getattr(args, "push", False)),
        )

    if normalized.action == "inspect":
        exit_code = _cmd_buff_inspect(args, normalized.pr_number)
        _fire_buff_hook(has_issues=exit_code != 0)
        return exit_code
    if normalized.action == "iterate":
        exit_code = _cmd_buff_iterate(normalized.pr_number)
        if exit_code == 0:
            try:
                from slopmop.workflow.hooks import on_iteration_started

                on_iteration_started(_project_root_from_cwd())
            except Exception:
                pass
        return exit_code
    if normalized.action == "status":
        return _cmd_buff_status(
            normalized.pr_number,
            normalized.watch,
            normalized.interval,
            fail_fast=normalized.fail_fast,
            json_output=bool(getattr(args, "json_output", False)),
        )
    if normalized.action == "finalize":
        return _cmd_buff_finalize(normalized.pr_number, normalized.push_changes)
    if normalized.action == "verify":
        return _cmd_buff_verify(normalized.pr_number)
    if normalized.action == "resolve":
        return _cmd_buff_resolve(
            normalized.pr_number,
            normalized.thread_id,
            normalized.scenario,
            normalized.message,
            normalized.resolve_thread,
        )

    exit_code = _cmd_buff_inspect(args, normalized.pr_number)
    _fire_buff_hook(has_issues=exit_code != 0)
    return exit_code
