"""Validation commands for slop-mop CLI.

Provides ``sm swab`` (quick, every-commit) and ``sm scour`` (thorough, PR)
top-level commands.
"""

import argparse
import contextlib
import json
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from slopmop.baseline import baseline_snapshot_path, filter_summary_against_baseline
from slopmop.checks import ensure_checks_registered
from slopmop.checks.base import GateLevel
from slopmop.core.executor import CheckExecutor
from slopmop.core.lock import SmLockError, max_expected_duration, sm_lock
from slopmop.core.registry import get_registry
from slopmop.core.result import CheckResult, CheckStatus
from slopmop.core.run_context import set_run_level
from slopmop.core.staged_repairs import StagedRepairs
from slopmop.reporting.adapters import (
    ConsoleAdapter,
    JsonAdapter,
    PorcelainAdapter,
    SarifAdapter,
)
from slopmop.reporting.console import ConsoleReporter
from slopmop.reporting.dynamic import DynamicDisplay
from slopmop.reporting.report import RunReport
from slopmop.reporting.timings import clear_timings, load_timing_averages
from slopmop.subprocess.runner import get_runner
from slopmop.workflow.state_machine import RepoPhase
from slopmop.workflow.state_store import read_phase


def _default_json_artifact_path(project_root: Path, artifact_name: str) -> str:
    """Return the default JSON artifact path anchored to the project root."""
    return str(project_root / ".slopmop" / artifact_name)


def _resolve_swabbing_timeout(
    args: argparse.Namespace,
    project_root: Path,
    preloaded_config: Optional[Dict[str, Any]] = None,
) -> Optional[int]:
    """Resolve effective swabbing-timeout budget for this run.

    Resolution order:
    1. CLI ``--swabbing-timeout``
    2. ``.sb_config.json`` value
    3. None (no budget)
    """
    swabbing_timeout: Optional[int] = getattr(args, "swabbing_timeout", None)
    if swabbing_timeout is None:
        if preloaded_config is not None:
            config = preloaded_config
        else:
            from slopmop.sm import load_config

            config = load_config(project_root)
        config_val = config.get("swabbing_timeout")
        if config_val is None:
            # Backward-compat: accept the deprecated key name
            config_val = config.get("swabbing_time")
        if isinstance(config_val, (int, float)) and config_val > 0:
            swabbing_timeout = int(config_val)

    if swabbing_timeout is not None and swabbing_timeout > 0:
        return int(swabbing_timeout)
    return None


def _is_json_mode(args: argparse.Namespace) -> bool:
    """Determine whether output should be JSON.

    Resolution order:
    1. Explicit --json → True
    2. Explicit --no-json → False
    3. Default: False (human-readable console output)
    """
    explicit = getattr(args, "json_output", None)
    if explicit is not None:
        return explicit
    return False


def _is_porcelain_mode(args: argparse.Namespace) -> bool:
    """Return whether validation should print token-terse agent output."""
    if getattr(args, "porcelain", False):
        return True

    # Don't auto-enable agent/porcelain output when the user has explicitly
    # chosen --json or --no-json; only auto-detect when json mode is unset.
    if getattr(args, "json_output", None) is not None:
        return False

    from slopmop.utils.environment import is_agent_environment

    return is_agent_environment()


def _parse_quality_gates(args: argparse.Namespace) -> Optional[List[str]]:
    """Parse explicit -g quality gates from args, if any.

    Returns a flat list of gate names, or None if -g was not used.
    """
    if not getattr(args, "quality_gates", None):
        return None
    gates: List[str] = []
    for gate in args.quality_gates:
        gates.extend(g.strip() for g in gate.split(",") if g.strip())
    return gates


def _print_header(
    project_root: Path,
    gates: List[str],
    args: argparse.Namespace,
    swabbing_timeout: "Optional[int]" = None,
) -> None:
    """Print validation header.

    Single-line banner with optional time budget appended.
    """
    parts = ["\u2728 scanning the code for slop to mop"]
    if swabbing_timeout is not None and swabbing_timeout > 0:
        parts.append(f"  \u23f1\ufe0f  Time budget: {swabbing_timeout}s")
    print("".join(parts))
    print()


def _setup_dynamic_display(
    executor: "CheckExecutor",
    reporter: "ConsoleReporter",
    quiet: bool,
    project_root: Path,
) -> tuple["DynamicDisplay", List[CheckResult]]:
    """Configure and start the dynamic display, wiring all executor callbacks.

    Failure details are buffered during the live animation and returned
    so the caller can print them after ``display.stop()``.

    Args:
        executor: The check executor to wire callbacks onto.
        reporter: The console reporter (used for failure details).
        quiet: Whether to suppress output.
        project_root: Project root for loading historical timings.

    Returns:
        Tuple of (started DynamicDisplay, list to be filled with deferred
        failure CheckResults).
    """
    display = DynamicDisplay(quiet=quiet)
    display.load_historical_timings(str(project_root))
    display.start()
    executor.set_start_callback(display.on_check_start)
    executor.set_disabled_callback(display.on_check_disabled)
    executor.set_na_callback(display.on_check_not_applicable)
    executor.set_total_callback(display.set_total_checks)
    executor.set_pending_callback(display.register_pending_checks)

    # Buffer failures/errors — printing during the live animation corrupts
    # cursor tracking.  The caller drains this list after display.stop().
    deferred_failures: List[CheckResult] = []

    def _combined(result: CheckResult) -> None:
        display.on_check_complete(result)
        if result.failed or result.status == CheckStatus.ERROR:
            deferred_failures.append(result)

    executor.set_progress_callback(_combined)
    return display, deferred_failures


# ─── Shared execution pipeline ───────────────────────────────────────────


def _should_skip_repo_lock() -> bool | None:
    """Check whether a nested validation run should skip lock acquisition.

    Returns ``True`` when the caller is the refit pipeline's internal nested
    validation (opt-in via ``SLOPMOP_SKIP_REPO_LOCK``).  Returns ``None``
    when the env-var is set but the owner is not ``refit`` — a disallowed
    caller that should be rejected.  Returns ``False`` otherwise (normal
    locking path).
    """
    skip = os.environ.get("SLOPMOP_SKIP_REPO_LOCK", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if not skip:
        return False
    owner = os.environ.get("SLOPMOP_NESTED_VALIDATE_OWNER", "").strip()
    if owner != "refit":
        return None  # disallowed caller
    return True


@contextlib.contextmanager
def _translate_termination_signals() -> Any:
    """Convert SIGINT/SIGTERM into Python exceptions so cleanup can run."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    previous_handlers: Dict[signal.Signals, Any] = {}

    def _raise_termination(signum: int, _frame: Any) -> None:
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + signum)

    handled_signals = (signal.SIGINT, signal.SIGTERM)
    for handled in handled_signals:
        previous_handlers[handled] = signal.getsignal(handled)
        signal.signal(handled, _raise_termination)

    try:
        yield
    finally:
        for handled, previous in previous_handlers.items():
            signal.signal(handled, previous)


def _run_validation(
    args: argparse.Namespace,
    gates: List[str],
    level_name: Optional[str],
    *,
    preloaded_config: Optional[Dict[str, Any]] = None,
    custom_gates_registered: bool = False,
) -> int:
    """Core validation pipeline shared by swab and scour.

    Args:
        args: Parsed CLI arguments (must have project_root,
              quiet, verbose, no_fail_fast, no_auto_fix, static,
              clear_history flags).
        gates: List of gate names or aliases to run.
        level_name: Display label (e.g. "swab", "scour").

    Returns:
        Exit code (0 = all passed, 1 = failures).
    """
    # Gates that are useful on every commit but only *blocking* before a PR
    # need to know which run they are in. The level is known here and nowhere
    # else downstream, so record it rather than thread a parameter through the
    # registry, executor and every check signature. An explicit -g run has no
    # level, and None is read as the stricter setting.
    set_run_level(level_name)

    # Determine project root
    project_root = Path(args.project_root).resolve()

    if not project_root.is_dir():
        print(f"❌ Project root not found: {project_root}")
        return 1

    # Acquire repo-level lock — prevents concurrent sm runs from racing.
    verb = level_name or "validation"
    lock_stale_after: Optional[float] = None
    lock_expected_duration: Optional[float] = None
    resolved_swabbing_timeout: Optional[int] = None

    timing_averages = load_timing_averages(str(project_root))
    historical_estimate = (
        sum(timing_averages.values())
        if timing_averages
        else max_expected_duration(project_root)
    )

    if level_name == "swab":
        resolved_swabbing_timeout = _resolve_swabbing_timeout(
            args,
            project_root,
            preloaded_config=preloaded_config,
        )
        if resolved_swabbing_timeout is not None:
            lock_stale_after = float(resolved_swabbing_timeout * 3)
            lock_expected_duration = min(
                max(float(resolved_swabbing_timeout), 1.0),
                max(float(historical_estimate), 1.0),
            )
        else:
            lock_expected_duration = max(float(historical_estimate), 1.0)
    else:
        lock_expected_duration = max(float(historical_estimate), 1.0)

    def _run_locked() -> int:
        return _run_validation_locked(
            args,
            gates,
            level_name,
            project_root,
            resolved_swabbing_timeout=resolved_swabbing_timeout,
            preloaded_config=preloaded_config,
            custom_gates_registered=custom_gates_registered,
        )

    lock_skip = _should_skip_repo_lock()
    if lock_skip is None:
        print(
            "SLOPMOP_SKIP_REPO_LOCK is reserved for internal nested validation runs.",
            file=sys.stderr,
        )
        return 1
    if lock_skip:
        return _run_locked()

    try:
        with _translate_termination_signals():
            try:
                with sm_lock(
                    project_root,
                    verb,
                    stale_after_seconds=lock_stale_after,
                    expected_duration_seconds=lock_expected_duration,
                ):
                    return _run_locked()
            except SmLockError as exc:
                print(str(exc), file=sys.stderr)
                return 1
    finally:
        get_runner().terminate_all()


def _run_validation_locked(
    args: argparse.Namespace,
    gates: List[str],
    level_name: Optional[str],
    project_root: Path,
    resolved_swabbing_timeout: Optional[int] = None,
    *,
    preloaded_config: Optional[Dict[str, Any]] = None,
    custom_gates_registered: bool = False,
) -> int:
    """Inner validation pipeline, called while holding the repo lock."""
    from slopmop.sm import load_config

    json_mode = _is_json_mode(args)
    porcelain_mode = _is_porcelain_mode(args)

    # Clear timing history if requested
    if getattr(args, "clear_history", False):
        if clear_timings(str(project_root)):
            if not args.quiet and not json_mode and not porcelain_mode:
                print("🗑️  Timing history cleared")

    # Create executor.
    # Scour never uses fail-fast — it runs every gate to give the full picture.
    # Swab respects the --no-fail-fast flag (default: fail-fast ON).
    # In REMEDIATION phase, result processing follows remediation order rather
    # than race-to-completion order. In MAINTENANCE, results are evaluated as
    # soon as they complete. Dispatch order stays unchanged in both modes.
    registry = get_registry()
    use_fail_fast = False if level_name == "scour" else not args.no_fail_fast
    process_results_in_remediation_order = (
        read_phase(project_root) == RepoPhase.REMEDIATION
    )
    executor = CheckExecutor(
        registry=registry,
        fail_fast=use_fail_fast,
        process_results_in_remediation_order=process_results_in_remediation_order,
    )

    # Set up progress reporting (per-check status lines during the run;
    # RunReport + ConsoleAdapter own the end-of-run summary)
    reporter = ConsoleReporter(quiet=args.quiet, verbose=args.verbose)

    # Load configuration (must happen early — swabbing-timeout default lives here)
    config = (
        preloaded_config if preloaded_config is not None else load_config(project_root)
    )

    # Register user-defined custom gates from config
    if not custom_gates_registered:
        from slopmop.checks.custom import register_custom_gates

        register_custom_gates(config)

    # Validate explicit -g gate names against the registry.
    # Level-based discovery (level_name != None) uses registry-produced
    # names, so they're guaranteed valid.  User-supplied names need
    # checking so typos don't silently produce an empty run.
    if level_name is None:
        available = set(registry.list_checks())
        unknown = [g for g in gates if g not in available]
        if unknown:
            print(
                f"❌ Unknown quality gate(s): {', '.join(unknown)}",
                file=sys.stderr,
            )
            print("\nAvailable gates:", file=sys.stderr)
            for gate in sorted(available):
                print(f"  {gate}", file=sys.stderr)
            return 1

    # Determine if we should use dynamic display
    # JSON mode suppresses all interactive output
    # SARIF-to-stdout mode also suppresses console output so the JSON
    # payload is not corrupted by progress/header text.
    from slopmop.utils.environment import is_interactive_terminal

    sarif_to_stdout = getattr(args, "sarif_output", False) and not getattr(
        args, "output_file", None
    )
    use_dynamic = (
        not json_mode
        and not porcelain_mode
        and not sarif_to_stdout
        and is_interactive_terminal()
        and not args.quiet
        and not getattr(args, "static", False)
    )

    # Handle time budget (swabbing-timeout).
    # Only applies to swab, not scour.  Read from CLI flag first,
    # fall back to config value.  <= 0 means no limit.
    swabbing_timeout: Optional[int] = resolved_swabbing_timeout
    if swabbing_timeout is None:
        swabbing_timeout = _resolve_swabbing_timeout(
            args,
            project_root,
            preloaded_config=preloaded_config,
        )

    # Only enforce for swab runs
    if level_name != "swab":
        swabbing_timeout = None

    # Print header BEFORE starting dynamic display
    if not args.quiet and not json_mode and not porcelain_mode and not sarif_to_stdout:
        _print_header(project_root, gates, args, swabbing_timeout=swabbing_timeout)

    # Load timing history for budget filtering
    timings: Optional[dict[str, float]] = None
    if swabbing_timeout is not None and swabbing_timeout > 0:
        timings = load_timing_averages(str(project_root))

    # Set up dynamic display if appropriate
    dynamic_display: Optional[DynamicDisplay] = None
    deferred_failures: List[CheckResult] = []
    if use_dynamic:
        dynamic_display, deferred_failures = _setup_dynamic_display(
            executor, reporter, args.quiet, project_root
        )
    elif not json_mode and not porcelain_mode and not sarif_to_stdout:
        # Fall back to traditional reporter (no progress in JSON mode
        # or SARIF-to-stdout mode)
        executor.set_progress_callback(reporter.on_check_complete)

    # Remediation-mode auto-fix suppression: in REMEDIATION phase, auto-fix
    # defaults OFF to prevent unexpected file mutations in a high-slop codebase
    # (e.g. a pre-commit hook reformatting 100+ unrelated files mid-refit).
    # Maintenance mode restores the normal default (auto-fix ON).
    # Override with --auto-fix to enable explicitly in remediation,
    # or --no-auto-fix to suppress explicitly in maintenance.
    auto_fix: bool
    if args.no_auto_fix:
        auto_fix = False
    elif getattr(args, "explicit_auto_fix", False):
        auto_fix = True
    else:
        phase = read_phase(project_root)
        if phase == RepoPhase.REMEDIATION:
            auto_fix = False
            in_ci = bool(os.environ.get("CI"))
            if (
                not args.quiet
                and not json_mode
                and not porcelain_mode
                and not sarif_to_stdout
                and not in_ci
            ):
                print(
                    "ℹ  Remediation mode: auto-fix disabled "
                    "(pass --auto-fix to enable, or run `sm refit --finish` "
                    "to transition to maintenance mode)"
                )
        else:
            auto_fix = True

    # A commit hook judges the working tree but git commits the index, so a
    # repair has to be staged to count (#390).
    repairs = StagedRepairs.for_this_commit(project_root) if auto_fix else None
    if repairs is not None:
        executor.set_auto_fix_watcher(repairs.watch)

    try:
        # Run checks
        summary = executor.run_checks(
            project_root=str(project_root),
            check_names=gates,
            config=config,
            auto_fix=auto_fix,
            swabbing_timeout=swabbing_timeout,
            timings=timings,
            use_cache=not getattr(args, "no_cache", False),
        )

        # Stop dynamic display before printing summary
        if dynamic_display:
            dynamic_display.stop()
            dynamic_display.save_historical_timings(str(project_root))

            # Deferred failures are NOT printed here — the summary
            # adapter already shows failure details.  Printing them
            # individually via on_check_complete() too caused
            # double-reported failures (token sink #1).

        if repairs is not None:
            repairs.settle()

        # ── Unified output pipeline ─────────────────────────────────
        # RunReport derives everything any adapter needs — once, here.
        # Adapters below are pure-transform: they format, they don't
        # compute.  Log writing is a side-effect owned by RunReport
        # (not adapters) so every format can reference the same files.
        baseline_metadata: Optional[Dict[str, object]] = None
        effective_summary = summary
        if getattr(args, "ignore_baseline_failures", False):
            from slopmop.baseline import load_baseline_snapshot

            snapshot = load_baseline_snapshot(project_root)
            if snapshot is None:
                print(
                    "❌ No baseline snapshot found. Run `sm status "
                    "--generate-baseline-snapshot` first.",
                    file=sys.stderr,
                )
                return 1
            filtered = filter_summary_against_baseline(
                summary,
                snapshot,
                snapshot_path=baseline_snapshot_path(project_root),
            )
            effective_summary = filtered.filtered_summary
            baseline_metadata = filtered.metadata

        # sail_mode is only set in args by cmd_sail; direct swab/scour use default TACKING
        sail_mode = getattr(args, "_sail_mode", None)
        report = RunReport.from_summary(
            effective_summary,
            level=level_name,
            project_root=str(project_root),
            registry=registry,
            sort_actionable_by_remediation_order=True,
            verbose=args.verbose,
            sail_mode=sail_mode,
            requested_gates=gates if level_name is None else None,
        )
        report.baseline_filter = baseline_metadata
        report.commit_blocked = repairs.blocked_reason if repairs else None

        sarif_requested = getattr(args, "sarif_output", False)
        output_file = getattr(args, "output_file", None)
        json_file = getattr(args, "json_file", None)

        # Log files are needed by both console and JSON.  SARIF doesn't
        # reference them but writing is cheap and idempotent, so do it
        # unconditionally when we have a project root.  Writing BEFORE
        # dispatch means adapters read log_files, never create them.
        report.write_logs()

        # --json-file is orthogonal to everything else.  When set,
        # always write JSON to that path, regardless of the primary
        # output mode.  This enables console + SARIF + JSON from one
        # run.
        if json_file:
            json_output = JsonAdapter.render(report)
            json_path = Path(json_file)
            json_path.parent.mkdir(parents=True, exist_ok=True)
            # Files are read by humans and archived as artifacts — pretty-print.
            json_path.write_text(
                json.dumps(json_output, indent=2),
                encoding="utf-8",
            )

        # SARIF emission is orthogonal to the json/console choice — it's
        # a third output format with its own shape.  Handle it first;
        # fall through to human-facing output unless SARIF goes to
        # stdout (in which case mixing would corrupt both streams).
        if sarif_requested:
            sarif_doc = SarifAdapter.render(report)
            payload = json.dumps(sarif_doc, indent=2)
            if output_file:
                Path(output_file).write_text(payload, encoding="utf-8")
                # SARIF went to a file — human output continues below.
            else:
                print(payload)
                return 0 if report.succeeded else 1

        if json_mode:
            output = JsonAdapter.render(report)
            if output_file and not sarif_requested:
                # Mirror JSON to disk for archival — pretty-printed for humans.
                Path(output_file).write_text(
                    json.dumps(output, indent=2), encoding="utf-8"
                )
            # Keep the stdout payload compact so callers can consume it
            # directly in pipelines.
            print(json.dumps(output, separators=(",", ":")))
        elif porcelain_mode:
            print(PorcelainAdapter.render(report))
        else:
            ConsoleAdapter(report).render()

        return 0 if report.succeeded else 1
    finally:
        # Ensure display is stopped on any exit
        if dynamic_display:
            dynamic_display.stop()


# ─── Top-level commands ──────────────────────────────────────────────────


def cmd_swab(args: argparse.Namespace) -> int:
    """Handle the swab command (quick, every-commit validation)."""
    ensure_checks_registered()

    # Explicit -g overrides level-based discovery; skip state hook for partial runs.
    explicit = _parse_quality_gates(args)
    if explicit:
        return _run_validation(args, explicit, None)

    from slopmop.checks.custom import register_custom_gates
    from slopmop.sm import load_config

    project_root = Path(getattr(args, "project_root", "."))
    if getattr(args, "json_file", None) is None:
        args.json_file = _default_json_artifact_path(project_root, "last_swab.json")

    # Silently ensure .slopmop/ is gitignored on every swab run.
    # Catches repos that skipped `sm init` and went straight to `sm swab`.
    try:
        from slopmop.utils import ensure_slopmop_gitignored

        ensure_slopmop_gitignored(project_root)
    except Exception:  # noqa: BLE001 — never block swab over gitignore housekeeping
        pass

    config = load_config(project_root)
    register_custom_gates(config)
    registry = get_registry()
    gate_names = registry.get_gate_names_for_level(GateLevel.SWAB, config)
    exit_code = _run_validation(
        args,
        gate_names,
        "swab",
        preloaded_config=config,
        custom_gates_registered=True,
    )

    try:
        from slopmop.workflow.hooks import on_swab_complete

        on_swab_complete(
            Path(getattr(args, "project_root", ".")), passed=exit_code == 0
        )
    except Exception:
        pass

    return exit_code


def cmd_scour(args: argparse.Namespace) -> int:
    """Handle the scour command (thorough, PR-readiness validation)."""
    ensure_checks_registered()

    # Explicit -g overrides level-based discovery; skip state hook for partial runs.
    explicit = _parse_quality_gates(args)
    if explicit:
        return _run_validation(args, explicit, None)

    project_root = Path(getattr(args, "project_root", "."))
    if getattr(args, "json_file", None) is None:
        args.json_file = _default_json_artifact_path(project_root, "last_scour.json")

    from slopmop.checks.custom import register_custom_gates
    from slopmop.sm import load_config

    config = load_config(project_root)
    register_custom_gates(config)
    registry = get_registry()
    gate_names = registry.get_gate_names_for_level(GateLevel.SCOUR, config)
    exit_code = _run_validation(
        args,
        gate_names,
        "scour",
        preloaded_config=config,
        custom_gates_registered=True,
    )

    try:
        from slopmop.workflow.hooks import on_scour_complete

        config = _load_config_for_hook(project_root)
        disabled_gates = config.get("disabled_gates")
        all_gates_enabled = not disabled_gates
        on_scour_complete(
            project_root,
            passed=exit_code == 0,
            all_gates_enabled=all_gates_enabled,
        )
    except Exception:
        pass

    return exit_code


def _load_config_for_hook(project_root: Path) -> Dict[str, Any]:
    """Load raw config dict for hook use — never raises."""
    try:
        from slopmop.sm import load_config

        return load_config(project_root)
    except Exception:
        return {}
