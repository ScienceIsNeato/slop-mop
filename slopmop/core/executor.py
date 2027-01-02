"""Parallel execution engine for quality gate checks.

The executor manages running multiple checks in parallel, respecting
dependencies, and implementing fail-fast behavior.
"""

import concurrent.futures
import contextlib
import logging
import threading
import time
from typing import Any, Callable, ContextManager, Dict, List, Optional, Set, Tuple

from slopmop.checks.base import BaseCheck
from slopmop.core.cache import (
    compute_fingerprint,
    get_cached_result,
    load_cache,
    save_cache,
    store_result,
)
from slopmop.core.gate_config import enable_advice, gate_enablement
from slopmop.core.named_scope import cannot_check_named_scope
from slopmop.core.registry import CheckRegistry, get_registry
from slopmop.core.result import (
    CheckResult,
    CheckStatus,
    ExecutionSummary,
    ScopeInfo,
    SkipReason,
)

logger = logging.getLogger(__name__)

_SKIP_FAIL_FAST = "Skipped due to fail-fast"
DISABLED_IN_CONFIG = "Disabled in .sb_config.json"


def _collapse_duplicate_findings(result: CheckResult, project_root: str) -> CheckResult:
    """Merge findings repeated across byte-identical copies of a file.

    A repo that distributes templates or vendors a tool contains identical
    copies of the same source file, so every gate reports the same defect once
    per copy. Collapsing here keeps the first-run finding count honest without
    each gate having to know about it. Failures are swallowed deliberately —
    noise reduction must never break a gate's real result.
    """
    if not result.findings:
        return result
    try:
        from slopmop.checks.duplicate_files import collapse_duplicate_file_findings

        merged, collapsed = collapse_duplicate_file_findings(
            result.findings, project_root
        )
        if not collapsed:
            return result
        result.findings = merged
        note = (
            f"({collapsed} finding(s) collapsed: the same issue in "
            f"byte-identical copies of the same file.)"
        )
        result.output = f"{result.output}\n\n{note}" if result.output else note
        # The gate baked its own count into `error` before we collapsed, so a
        # summary reading "5 findings" would contradict the single line now
        # shown. Annotate rather than rewrite — each gate phrases its count
        # differently, and silently changing their number would be worse.
        if result.error:
            result.error = (
                f"{result.error} ({len(merged)} unique; "
                f"{collapsed} in identical copies)"
            )
    except Exception as exc:  # noqa: BLE001 — cosmetic pass, never fatal
        logger.debug(f"finding collapse skipped for {result.name}: {exc}")
    return result


def _is_gate_enabled_in_config(
    check: BaseCheck, config: Dict[str, Any]
) -> Tuple[bool, str]:
    """Check if a gate is enabled in the config.

    Thin wrapper over the canonical
    :func:`slopmop.core.gate_config.gate_enablement` — the executor's
    historical semantics ARE the canonical ones (it decides what actually
    runs), so this delegates instead of re-deriving the nested-dict walk.
    """
    return gate_enablement(config, check.full_name)


class CheckExecutor:
    """Parallel executor for quality gate checks.

    Features:
    - Parallel execution for independent checks
    - Dependency resolution
    - Fail-fast mode
    - Progress callbacks
    - Configurable thread pool
    """

    DEFAULT_MAX_WORKERS = 4

    def __init__(
        self,
        registry: Optional[CheckRegistry] = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
        fail_fast: bool = True,
        process_results_in_remediation_order: bool = False,
    ):
        """Initialize the executor.

        Args:
            registry: Check registry to use (default: global registry)
            max_workers: Maximum parallel workers
            fail_fast: Stop on first failure
            process_results_in_remediation_order: Buffer completed check results
                and process them in remediation order instead of completion
                order. Dispatch order is unchanged. In practice this matters
                for remediation-mode runs; maintenance mode leaves results in
                race-to-completion order.
        """
        self._registry = registry or get_registry()
        self._max_workers = max_workers
        self._fail_fast = fail_fast
        self._process_results_in_remediation_order = (
            process_results_in_remediation_order
        )
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._results: Dict[str, CheckResult] = {}
        self._cache: Dict[str, Any] = {}
        self._fingerprint: Optional[str] = None
        self._cache_dirty = False
        self._skip_cache_reads = False
        self._on_check_complete: Optional[Callable[[CheckResult], None]] = None
        self._on_check_start: Optional[Callable[[str, Optional[str]], None]] = None
        self._on_check_disabled: Optional[Callable[[str], None]] = None
        self._on_check_na: Optional[Callable[[str], None]] = None
        self._on_total_determined: Optional[Callable[[int], None]] = None
        self._on_pending_checks: Optional[
            Callable[[List[tuple[str, Optional[str], bool, Optional[str]]]], None]
        ] = None
        self._processing_priority: Dict[str, Tuple[int, int, str]] = {}
        self._watch_auto_fix: Callable[[], ContextManager[None]] = (
            contextlib.nullcontext
        )

    def set_auto_fix_watcher(self, watch: Callable[[], ContextManager[None]]) -> None:
        """Set a context manager to enter around each gate's auto-fix."""
        self._watch_auto_fix = watch

    def set_progress_callback(self, callback: Callable[[CheckResult], None]) -> None:
        """Set callback for check completion events.

        Args:
            callback: Function called with CheckResult when each check completes
        """
        self._on_check_complete = callback

    def set_start_callback(
        self, callback: Callable[[str, Optional[str]], None]
    ) -> None:
        """Set callback for check start events.

        Args:
            callback: Function called with (check_name, category) when a check starts
        """
        self._on_check_start = callback

    def set_disabled_callback(self, callback: Callable[[str], None]) -> None:
        """Set callback for check disabled events.

        Args:
            callback: Function called with check name when a check is disabled
        """
        self._on_check_disabled = callback

    def set_na_callback(self, callback: Callable[[str], None]) -> None:
        """Set callback for not-applicable check events.

        Args:
            callback: Function called with check name when a check is N/A
        """
        self._on_check_na = callback

    def set_total_callback(self, callback: Callable[[int], None]) -> None:
        """Set callback for when total check count is determined.

        Args:
            callback: Function called with total number of checks to run
        """
        self._on_total_determined = callback

    def set_pending_callback(
        self,
        callback: Callable[
            [List[tuple[str, Optional[str], bool, Optional[str]]]], None
        ],
    ) -> None:
        """Set callback for registering all applicable checks as pending.

        Called after applicability filtering, before execution begins.

        Args:
            callback: Function called with list of
                (full_name, category_key, is_custom, role) tuples
        """
        self._on_pending_checks = callback

    def run_checks(
        self,
        project_root: str,
        check_names: List[str],
        config: Optional[Dict[str, Any]] = None,
        auto_fix: bool = True,
        swabbing_timeout: Optional[int] = None,
        timings: Optional[Dict[str, float]] = None,
        use_cache: bool = True,
    ) -> ExecutionSummary:
        """Run specified checks against a project.

        Args:
            project_root: Path to project root directory
            check_names: List of check names or aliases to run
            config: Configuration dictionary
            auto_fix: Whether to attempt auto-fixing issues
            swabbing_timeout: Wall-clock time budget in seconds.  Gates
                with historical timing data are scheduled using a
                budget-aware dual-lane strategy until budget expires,
                then skipped.
                Gates without timing data always run (to establish a
                baseline).  ``None`` or ``<= 0`` means no limit.
            timings: Historical timing data mapping check full_name to
                average duration in seconds.  Typically loaded via
                ``slopmop.reporting.timings.load_timings()``.

        Returns:
            ExecutionSummary with all results
        """
        start_time = time.time()
        config = config or {}

        # Reset state
        self._stop_event.clear()
        self._results.clear()

        # Load cache and compute fingerprint for this run.
        # When --no-cache: load existing cache (to preserve entries for
        # checks not in this run), compute fingerprint (needed for
        # storing fresh results), but skip reading from cache.  This
        # ensures fresh results replace stale entries so subsequent
        # cached runs see truth, not stale FAILED results.
        if use_cache:
            self._cache = load_cache(project_root)
            self._skip_cache_reads = False
        else:
            self._cache = load_cache(project_root)
            self._skip_cache_reads = True
            logger.debug(
                "Cache reads disabled via --no-cache; "
                "fresh results will still be written back"
            )
        self._fingerprint = compute_fingerprint(project_root, config)
        self._cache_dirty = False

        # Get check instances
        checks = self._registry.get_checks(check_names, config)
        if not checks:
            logger.warning("No checks to run")
            return ExecutionSummary.from_results([], 0)

        # Auto-include dependencies that weren't explicitly requested
        checks = self._expand_dependencies(checks, config)

        # Filter superseded checks: if a check's superseded_by target is
        # also in the run set, skip the weaker check.  This happens during
        # scour runs where both vulnerability-blindness.py (swab) and
        # dependency-risk.py (scour) would otherwise both execute.
        requested_names = {c.full_name for c in checks}
        superseded: Set[str] = set()
        for check in checks:
            target = check.superseded_by
            if target and target in requested_names:
                superseded.add(check.full_name)
                logger.debug(
                    f"Superseded — {check.full_name}: "
                    f"replaced by {target} in this run"
                )
        if superseded:
            for check in checks:
                if check.full_name in superseded:
                    self._results[check.full_name] = CheckResult(
                        name=check.full_name,
                        status=CheckStatus.SKIPPED,
                        duration=0,
                        output=f"Superseded by {check.superseded_by} in this run",
                        skip_reason=SkipReason.SUPERSEDED,
                    )
            checks = [c for c in checks if c.full_name not in superseded]

        # Filter out disabled checks (by config), including dependents
        disabled_gates: Dict[str, str] = {}  # gate -> why
        how_to_enable: Dict[str, str] = {}
        for check in checks:
            is_enabled, reason = _is_gate_enabled_in_config(check, config)
            if not is_enabled:
                disabled_gates[check.full_name] = DISABLED_IN_CONFIG
                how_to_enable[check.full_name] = enable_advice(config, check.full_name)
                if self._on_check_disabled:
                    self._on_check_disabled(check.full_name)
                else:
                    # Disabled gates already show as SKIPPED in the summary; keep
                    # the per-gate reason at debug so scour/CI output isn't buried
                    # under a wall of "Disabled —" lines.
                    logger.debug(f"Disabled — {check.full_name}: {reason}")

        # Propagate: if a dependency is disabled, disable its dependents too
        changed = True
        while changed:
            changed = False
            for check in checks:
                if check.full_name not in disabled_gates:
                    for dep in check.depends_on:
                        if dep in disabled_gates:
                            disabled_gates[check.full_name] = (
                                f"Needs {dep}, which is disabled in config"
                            )
                            # Its own switch is already on; the dependency's isn't.
                            how_to_enable[check.full_name] = how_to_enable[dep]
                            if self._on_check_disabled:
                                self._on_check_disabled(check.full_name)
                            else:
                                logger.debug(
                                    f"Disabled — {check.full_name}: "
                                    f"dependency {dep} is disabled"
                                )
                            changed = True
                            break

        # Record disabled checks in results so they appear in the summary
        for check in checks:
            if check.full_name in disabled_gates:
                self._results[check.full_name] = CheckResult(
                    name=check.full_name,
                    status=CheckStatus.SKIPPED,
                    duration=0,
                    output=disabled_gates[check.full_name],
                    fix_suggestion=how_to_enable[check.full_name],
                    skip_reason=SkipReason.DISABLED,
                )

        enabled_checks: List[BaseCheck] = [
            c for c in checks if c.full_name not in disabled_gates
        ]

        if not enabled_checks:
            logger.warning("All checks are disabled")
            duration = time.time() - start_time
            return ExecutionSummary.from_results(list(self._results.values()), duration)

        # Filter to applicable checks
        applicable = [c for c in enabled_checks if c.is_applicable(project_root)]
        skipped = [c for c in enabled_checks if c not in applicable]
        cannot_run: List[BaseCheck] = []

        # Log non-applicable checks with reason
        for check in skipped:
            reason = check.skip_reason(project_root)
            unchecked = cannot_check_named_scope(check, project_root, config, reason)
            if unchecked is not None:
                self._results[check.full_name] = unchecked
                cannot_run.append(check)
                if self._on_check_complete:
                    self._on_check_complete(unchecked)
                continue
            logger.debug(f"Not applicable — {check.full_name}: {reason}")
            self._results[check.full_name] = CheckResult(
                name=check.full_name,
                status=CheckStatus.NOT_APPLICABLE,
                duration=0,
                output=reason,
                skip_reason=SkipReason.NOT_APPLICABLE,
            )
            # Notify via dedicated N/A callback so display can label them
            # separately from config-disabled checks in the footer.
            if self._on_check_na:
                self._on_check_na(check.full_name)

        if not applicable:
            duration = time.time() - start_time
            return ExecutionSummary.from_results(list(self._results.values()), duration)

        # ── Time budget ───────────────────────────────────────────────
        # Budget enforcement now happens at runtime inside
        # _execute_with_dependencies() using wall-clock time, not as a
        # pre-filter.  swabbing_timeout is passed through so the execution
        # loop can stop scheduling timed gates once wall-clock time
        # exceeds the budget.

        # Notify total checks determined
        if self._on_total_determined:
            self._on_total_determined(len(applicable))

        # Register all applicable checks as pending (for display)
        if self._on_pending_checks:
            pending_info = [
                (
                    c.full_name,
                    c.category.key if c.category else None,
                    getattr(c, "is_custom_gate", False),
                    c.role.value if hasattr(c, "role") else None,
                )
                for c in applicable
            ]
            self._on_pending_checks(pending_info)

        # Build dependency graph
        # Gates that failed without running still hold back what needs them.
        dep_graph = self._build_dependency_graph([*applicable, *cannot_run])
        self._processing_priority = {
            c.full_name: self._registry.remediation_sort_key(c) for c in applicable
        }

        # Execute checks respecting dependencies
        self._execute_with_dependencies(
            applicable,
            dep_graph,
            project_root,
            auto_fix,
            timings=timings,
            swabbing_timeout=swabbing_timeout,
            already_failed={
                c.full_name: self._results[c.full_name] for c in cannot_run
            },
        )

        # Persist cache if any entries were added/updated
        if self._cache_dirty:
            save_cache(project_root, self._cache)

        duration = time.time() - start_time
        return ExecutionSummary.from_results(list(self._results.values()), duration)

    def _expand_dependencies(
        self, checks: List[BaseCheck], config: Dict[str, Any]
    ) -> List[BaseCheck]:
        """Expand check list to include all dependencies.

        If a check depends on another check that wasn't explicitly requested,
        automatically add the dependency to the check list.

        Args:
            checks: Initial list of checks
            config: Configuration dictionary

        Returns:
            Expanded list including all dependencies
        """
        check_map = {c.full_name: c for c in checks}
        to_process = list(checks)
        processed: Set[str] = set()

        while to_process:
            check = to_process.pop(0)
            if check.full_name in processed:
                continue
            processed.add(check.full_name)

            # Check each dependency
            for dep_name in check.depends_on:
                if dep_name not in check_map:
                    # Dependency not in our list - try to get it
                    dep_checks = self._registry.get_checks([dep_name], config)
                    if dep_checks:
                        dep_check = dep_checks[0]
                        check_map[dep_check.full_name] = dep_check
                        to_process.append(dep_check)
                        logger.info(f"  + {dep_check.full_name}")
                        logger.info(f"    (needed by {check.full_name})")

        return list(check_map.values())

    def _build_dependency_graph(self, checks: List[BaseCheck]) -> Dict[str, Set[str]]:
        """Build dependency graph for checks.

        Terminal checks (``check.terminal == True``) automatically depend on
        every non-terminal check in the run, so they only execute after all
        other gates have completed and passed.  No need to enumerate specific
        ``depends_on`` entries in terminal check classes.

        Args:
            checks: List of checks to analyze

        Returns:
            Dict mapping check full_name to set of dependency full_names
        """
        check_names = {c.full_name for c in checks}
        non_terminal_names = {
            c.full_name for c in checks if not getattr(c, "terminal", False)
        }
        graph: Dict[str, Set[str]] = {}

        for check in checks:
            if getattr(check, "terminal", False):
                # Terminal checks depend on everything else that is running.
                deps = non_terminal_names - {check.full_name}
            else:
                # Only include explicit dependencies that are in our check list.
                deps = set(check.depends_on) & check_names
            graph[check.full_name] = deps

        return graph

    def _drain_completed_buffer(
        self,
        buffered_results: Dict[str, CheckResult],
        pending: Set[str],
        futures: Dict[concurrent.futures.Future[CheckResult], str],
        dep_graph: Optional[Dict[str, Set[str]]] = None,
    ) -> None:
        """Process buffered results in completion order or remediation order.

        In remediation mode we wait for the highest remediation-priority
        unresolved gate to complete before processing lower-priority results.
        In maintenance mode, results are processed as soon as they arrive.
        """
        while buffered_results:
            if self._process_results_in_remediation_order:
                next_name = self._select_next_buffered_result_name(
                    buffered_results,
                    pending,
                    futures,
                    dep_graph or {},
                )
                if next_name is None:
                    break
            else:
                next_name = next(iter(buffered_results))

            result = buffered_results.pop(next_name)
            self._results[next_name] = result

            if self._on_check_complete:
                self._on_check_complete(result)

            if self._fail_fast and result.failed and not self._stop_event.is_set():
                logger.debug(f"Fail-fast triggered by {next_name}")
                self._stop_event.set()
                break

    def _select_next_buffered_result_name(
        self,
        buffered_results: Dict[str, CheckResult],
        pending: Set[str],
        futures: Dict[concurrent.futures.Future[CheckResult], str],
        dep_graph: Dict[str, Set[str]],
    ) -> Optional[str]:
        """Choose the next buffered result to commit in remediation mode.

        Normally we wait for the highest-priority unresolved gate. But if that
        gate is still pending and depends on a buffered result, we must commit
        the buffered prerequisite first or the scheduler deadlocks.
        """
        unresolved = sorted(
            (
                (set(pending) - set(self._results))
                | set(futures.values())
                | set(buffered_results)
            ),
            key=lambda name: self._processing_priority.get(name, (0, 999_999, name)),
        )

        for name in unresolved:
            if name in buffered_results:
                return name

            buffered_deps = sorted(
                set(dep_graph.get(name, set())) & set(buffered_results),
                key=lambda dep_name: self._processing_priority.get(
                    dep_name, (0, 999_999, dep_name)
                ),
            )
            if buffered_deps:
                return buffered_deps[0]

            break

        return None

    def _dependency_results_for_scheduler(
        self,
        available_results: Dict[str, CheckResult],
    ) -> Dict[str, CheckResult]:
        """Return the result view that dependency scheduling should trust.

        In remediation mode, downstream gates should only see results that have
        been logically committed via ``self._results``. In maintenance mode,
        completed futures can unblock dependents immediately.
        """
        if self._process_results_in_remediation_order:
            return self._results
        return available_results

    def _collect_remaining_futures(
        self,
        futures: Dict[concurrent.futures.Future[CheckResult], str],
        available_results: Dict[str, CheckResult],
        buffered_results: Dict[str, CheckResult],
        completed: Set[str],
    ) -> None:
        """Harvest any leftover submitted futures into the normal result buffers."""
        for future, name in list(futures.items()):
            if name in available_results:
                continue
            try:
                result = future.result(timeout=0)
            except Exception:
                result = CheckResult(
                    name=name,
                    status=CheckStatus.SKIPPED,
                    duration=0,
                    output=_SKIP_FAIL_FAST,
                    skip_reason=SkipReason.FAIL_FAST,
                )

            available_results[name] = result
            buffered_results[name] = result
            completed.add(name)

    def _execute_with_dependencies(
        self,
        checks: List[BaseCheck],
        dep_graph: Dict[str, Set[str]],
        project_root: str,
        auto_fix: bool,
        timings: Optional[Dict[str, float]] = None,
        swabbing_timeout: Optional[int] = None,
        already_failed: Optional[Dict[str, CheckResult]] = None,
    ) -> None:
        """Execute checks respecting dependencies with wall-clock budget.

        Uses a **budget-aware dual-lane** strategy when a time budget is
        active. The scheduler fills available slots from two ends:

        * one **fast lane** slot for short checks (quick wins), and
        * remaining **heavy lane** slots for longer checks.

        Submission is constrained by projected remaining budget using
        historical expected durations and in-flight estimates, so we
        pack as many checks as possible into the remaining time while
        still making progress on heavier work.

        Wall-clock time determines when to stop: once elapsed time
        exceeds the budget, no new *timed* gates are submitted.
        Already-running gates finish naturally.  Gates without timing
        history always run regardless of budget (to build a baseline).

        Without a budget, all ready gates are submitted at once, sorted
        longest-first (existing behaviour preserved).

        Args:
            checks: Checks to execute
            dep_graph: Dependency graph
            project_root: Project root path
            auto_fix: Whether to auto-fix
            timings: Optional historical timing map (name → seconds)
            swabbing_timeout: Time budget in seconds (None or ≤0 = no limit)
            already_failed: Results of gates in the graph that failed unrun
        """
        check_map = {c.full_name: c for c in checks}
        completed: Set[str] = set()
        pending = set(check_map.keys())
        timings = timings or {}
        available_results: Dict[str, CheckResult] = dict(already_failed or {})
        buffered_results: Dict[str, CheckResult] = {}

        budget_active = swabbing_timeout is not None and swabbing_timeout > 0
        budget_start = time.time()
        budget_expired = False
        budget_elapsed: float = 0.0

        # Don't use `with` — we need to control shutdown behavior for fail-fast.
        # The context manager calls shutdown(wait=True) which blocks until all
        # in-flight futures complete, causing a multi-second hang after fail-fast.
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=self._max_workers)
        futures: Dict[concurrent.futures.Future[CheckResult], str] = {}

        try:
            while (pending or futures) and not self._stop_event.is_set():
                dependency_results = self._dependency_results_for_scheduler(
                    available_results
                )
                satisfied_dependencies = set(dependency_results)
                # Find checks whose dependencies are all completed
                ready: List[str] = []
                skipped_due_to_deps: List[str] = []
                for name in list(pending):  # Iterate over a copy
                    deps = dep_graph.get(name, set())
                    if deps <= satisfied_dependencies:
                        # Check if dependencies all passed
                        deps_passed = all(
                            dependency_results.get(
                                d, CheckResult(d, CheckStatus.PASSED, 0)
                            ).passed
                            for d in deps
                        )
                        if deps_passed or not deps:
                            ready.append(name)
                        else:
                            # Mark for skipping due to failed dependency
                            skipped_due_to_deps.append(name)

                # Process skipped checks
                for name in skipped_due_to_deps:
                    result = CheckResult(
                        name=name,
                        status=CheckStatus.SKIPPED,
                        duration=0,
                        output="Skipped due to failed dependency",
                        skip_reason=SkipReason.FAILED_DEPENDENCY,
                    )
                    available_results[name] = result
                    buffered_results[name] = result
                    pending.discard(name)
                    completed.add(name)

                # ── Wall-clock budget check ────────────────────────
                if budget_active and not budget_expired:
                    budget_elapsed = time.time() - budget_start
                    assert swabbing_timeout is not None  # for type checker
                    if budget_elapsed >= swabbing_timeout:
                        budget_expired = True

                # ── Determine which gates to submit ────────────────
                to_submit = self._select_gates_for_submission(
                    ready,
                    pending,
                    completed,
                    futures,
                    timings,
                    budget_active,
                    budget_expired,
                    budget_elapsed,
                    swabbing_timeout,
                )

                # Submit selected gates
                for name in to_submit:
                    if name in pending:
                        check = check_map[name]

                        future = executor.submit(
                            self._run_single_check,
                            check,
                            project_root,
                            auto_fix,
                        )
                        futures[future] = name
                        pending.discard(name)

                # Wait for at least one check to complete.
                if futures:
                    done, _ = concurrent.futures.wait(
                        futures.keys(),
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )

                    for future in done:
                        name = futures.pop(future)
                        try:
                            result = future.result()
                            with self._lock:
                                available_results[name] = result
                                buffered_results[name] = result
                            completed.add(name)

                        except Exception as e:
                            logger.error(f"Check {name} raised exception: {e}")
                            result = CheckResult(
                                name=name,
                                status=CheckStatus.ERROR,
                                duration=0,
                                error=str(e),
                            )
                            with self._lock:
                                available_results[name] = result
                                buffered_results[name] = result
                            completed.add(name)

                    self._drain_completed_buffer(
                        buffered_results,
                        pending,
                        futures,
                        dep_graph,
                    )

                elif not ready:
                    # No checks ready and no futures pending - deadlock or done
                    break
        finally:
            if self._stop_event.is_set():
                # Fail-fast: cancel queued futures, then perform a
                # *waiting* shutdown.  The waiting shutdown is
                # deliberate — without it, Python's atexit handler
                # for ThreadPoolExecutor calls shutdown(wait=True)
                # during sys.exit(), blocking on worker threads that
                # are still finishing their current task.  By waiting
                # here (where we've already set the stop event so
                # newly-started checks short-circuit via the guard in
                # _run_single_check), all workers finish promptly and
                # the atexit handler becomes a no-op.
                for future in futures:
                    future.cancel()
                executor.shutdown(wait=True, cancel_futures=True)
            else:
                # Normal exit: wait for everything to finish cleanly
                executor.shutdown(wait=True)

        # Handle any remaining pending checks (due to fail-fast)
        for name in list(pending):
            if name not in self._results:
                result = CheckResult(
                    name=name,
                    status=CheckStatus.SKIPPED,
                    duration=0,
                    output=_SKIP_FAIL_FAST,
                    skip_reason=SkipReason.FAIL_FAST,
                )
                self._results[name] = result
                if self._on_check_complete:
                    self._on_check_complete(result)
            pending.discard(name)

        if futures:
            self._collect_remaining_futures(
                futures,
                available_results,
                buffered_results,
                completed,
            )
            futures.clear()

        if buffered_results:
            self._drain_completed_buffer(buffered_results, pending, futures, dep_graph)

    def _select_gates_for_submission(
        self,
        ready: List[str],
        pending: Set[str],
        completed: Set[str],
        futures: Dict[concurrent.futures.Future[CheckResult], str],
        timings: Dict[str, float],
        budget_active: bool,
        budget_expired: bool,
        budget_elapsed: float,
        swabbing_timeout: Optional[int],
    ) -> List[str]:
        """Choose which ready gates to submit this iteration.

        Implements three strategies depending on budget state:

        1. **No budget** — submit all ready gates, longest-first
           (maximise parallelism by starting slow work early).
        2. **Budget expired** — skip all timed ready gates
           (record TIME_BUDGET results), submit only untimed gates.
          3. **Budget active, not expired** — budget-aware dual-lane
              submission: untimed gates first, then one fast-lane timed
              gate plus heavy-lane timed gates chosen to best pack the
              remaining projected budget.

        Gates without timing history are *always* submitted regardless
        of budget state (they need to run to build a baseline).

        Budget-skipped gates are added to ``completed`` so that their
        dependents can be resolved (skipped via FAILED_DEPENDENCY).

        Args:
            ready: Names of checks whose dependencies are satisfied.
            pending: Mutable set of not-yet-submitted check names.  This
                method removes budget-skipped names from pending and adds
                TIME_BUDGET results to ``self._results``.
            completed: Mutable set of completed check names.  Budget-skipped
                gates are added here so dependents proceed correctly.
            futures: Currently in-flight futures (used to calculate
                available thread pool slots).
            timings: Historical timing map (name → seconds).
            budget_active: Whether a positive budget was configured.
            budget_expired: Whether wall-clock time exceeded the budget.
            budget_elapsed: Seconds elapsed since execution started.
            swabbing_timeout: The configured budget in seconds.

        Returns:
            List of check names to submit to the thread pool.
        """
        if not budget_active:
            # No budget: submit all, longest-first (original behaviour)
            if timings:
                ready.sort(key=lambda n: timings.get(n, 0), reverse=True)
            return ready

        # Split ready gates into timed (have estimates) and untimed
        timed = [n for n in ready if n in timings]
        untimed = [n for n in ready if n not in timings]

        if budget_expired:
            # Budget expired: skip all timed gates, run only untimed.
            # Add to completed so dependents get FAILED_DEPENDENCY.
            self._record_budget_skips(timed, timings, budget_elapsed, swabbing_timeout)
            for name in timed:
                pending.discard(name)
                completed.add(name)
            return untimed

        # Budget active, not yet expired — budget-aware dual-lane submission.
        # Only submit to available slots so we maintain control over what
        # actually runs (vs queuing excess tasks in the thread pool).
        available_slots = self._max_workers - len(futures)
        if available_slots <= 0:
            return []

        # Untimed gates always submit first (they always run)
        to_submit = untimed[:available_slots]
        remaining_slots = max(0, available_slots - len(to_submit))

        if remaining_slots > 0 and timed and swabbing_timeout is not None:
            # Project remaining budget by accounting for elapsed wall-clock
            # and expected duration already in-flight.
            inflight_est = sum(
                timings.get(name, 0.0) for name in futures.values() if name in timings
            )
            budget_left = max(
                0.0, float(swabbing_timeout) - budget_elapsed - inflight_est
            )

            # If we have no projected room left, defer timed submissions.
            # Pending gates remain pending and may run later if estimates
            # and elapsed time allow before hard budget expiry.
            if budget_left <= 0:
                return to_submit

            # Sort by duration once; we use both ends for dual-lane.
            timed_sorted = sorted(timed, key=lambda n: timings.get(n, 0.0))

            # 1) Fast lane: pick shortest gate that fits.
            fast_pick: Optional[str] = None
            for name in timed_sorted:
                est = timings.get(name, 0.0)
                if est <= budget_left:
                    fast_pick = name
                    budget_left -= est
                    break

            selected: List[str] = []
            if fast_pick is not None:
                selected.append(fast_pick)

            # 2) Heavy lanes: choose subset that maximizes count first,
            # then total packed duration, under remaining budget.
            heavy_slots = max(0, remaining_slots - len(selected))
            if heavy_slots > 0:
                candidates = [n for n in timed_sorted if n != fast_pick]
                heavy_pick = self._choose_packed_subset(
                    candidates,
                    timings,
                    budget_left,
                    heavy_slots,
                )
                selected.extend(heavy_pick)

            to_submit.extend(selected)

        return to_submit

    def _choose_packed_subset(
        self,
        candidates: List[str],
        timings: Dict[str, float],
        budget_left: float,
        max_items: int,
    ) -> List[str]:
        """Choose a subset that packs budget with count-first objective.

        Objective (lexicographic):
        1. Maximize number of selected checks (throughput)
        2. Maximize total estimated duration (pack remaining budget)

        The returned order is heavy-first to preserve heavy-lane behavior.
        """
        if max_items <= 0 or budget_left <= 0 or not candidates:
            return []

        best: List[str] = []
        best_count = -1
        best_total = -1.0

        ordered = sorted(candidates, key=lambda n: timings.get(n, 0.0), reverse=True)

        def dfs(idx: int, current: List[str], total: float) -> None:
            nonlocal best, best_count, best_total
            count = len(current)

            if count > best_count or (count == best_count and total > best_total):
                best = list(current)
                best_count = count
                best_total = total

            if idx >= len(ordered) or count >= max_items:
                return

            # Upper bound on achievable count from this point.
            remaining = len(ordered) - idx
            if count + remaining < best_count:
                return

            name = ordered[idx]
            est = timings.get(name, 0.0)

            # Include if it fits.
            if total + est <= budget_left:
                current.append(name)
                dfs(idx + 1, current, total + est)
                current.pop()

            # Exclude
            dfs(idx + 1, current, total)

        dfs(0, [], 0.0)
        return best

    def _record_budget_skips(
        self,
        names: List[str],
        timings: Dict[str, float],
        elapsed: float,
        swabbing_timeout: Optional[int],
    ) -> None:
        """Record TIME_BUDGET skip results and fire callbacks.

        Called when the wall-clock budget has expired and timed gates
        can no longer be scheduled.

        Args:
            names: Gate names to mark as budget-skipped.
            timings: Historical timing map (name → seconds).
            elapsed: Wall-clock seconds elapsed when budget expired.
            swabbing_timeout: Configured budget in seconds.
        """
        for name in names:
            est = timings.get(name, 0)
            result = CheckResult(
                name=name,
                status=CheckStatus.SKIPPED,
                duration=0,
                output=(
                    f"Skipped — estimated {est:.1f}s "
                    f"(budget {swabbing_timeout}s expired "
                    f"after {elapsed:.1f}s wall-clock)"
                ),
                skip_reason=SkipReason.TIME_BUDGET,
            )
            self._results[name] = result
            # Advance progress bar
            if self._on_check_complete:
                self._on_check_complete(result)

    def _run_single_check(
        self,
        check: BaseCheck,
        project_root: str,
        auto_fix: bool,
    ) -> CheckResult:
        """Run a single check, optionally attempting auto-fix.

        Args:
            check: Check to run
            project_root: Project root path
            auto_fix: Whether to attempt auto-fix

        Returns:
            CheckResult
        """
        # Short-circuit if fail-fast already triggered — avoids
        # starting expensive work after a failure is detected.
        if self._stop_event.is_set():
            return CheckResult(
                name=check.full_name,
                status=CheckStatus.SKIPPED,
                duration=0,
                output=_SKIP_FAIL_FAST,
                skip_reason=SkipReason.FAIL_FAST,
            )

        # Notify start callback NOW — when the thread pool worker
        # actually picks up this task, not when it was submitted.
        # This ensures start_time aligns with actual execution time,
        # so progress estimates compare apples to apples with the
        # historical durations stored in timings.json.
        if self._on_check_start:
            category = check.category.key if check.category else None
            self._on_check_start(check.full_name, category)

        # ── Cache check ───────────────────────────────────────────
        # Prefer a per-check fingerprint when the check declares its
        # input scope (e.g. "I only read *.py in src/").  Fall back to
        # the global project fingerprint for checks that don't override.
        fingerprint: Optional[str] = None
        if self._fingerprint:
            fingerprint = check.cache_inputs(project_root) or self._fingerprint
            if not self._skip_cache_reads:
                cached = get_cached_result(self._cache, check.full_name, fingerprint)
                if cached is not None:
                    logger.debug(
                        f"Cache hit for {check.full_name} "
                        f"(status={cached.status.value})"
                    )
                    # Caches written before the collapse existed (or by an
                    # older slop-mop) still hold per-copy duplicates, so a
                    # cache hit would report inflated counts. Normalize on the
                    # way out too — the operation is idempotent.
                    return _collapse_duplicate_findings(cached, project_root)

        logger.debug(f"Running {check.display_name}")

        # Measure scope before running (lightweight file count)
        scope: Optional[ScopeInfo] = None
        measure_fn = getattr(check, "measure_scope", None)
        if callable(measure_fn):
            try:
                scope_result = measure_fn(project_root)
                if isinstance(scope_result, ScopeInfo):
                    scope = scope_result
            except Exception as e:
                logger.debug(f"Scope measurement failed for {check.full_name}: {e}")

        # Try auto-fix first if enabled
        if auto_fix and check.can_auto_fix():
            try:
                with self._watch_auto_fix():
                    fixed = check.auto_fix(project_root)
                if fixed:
                    logger.debug(f"Auto-fixed issues for {check.name}")
            except Exception as e:
                logger.warning(f"Auto-fix failed for {check.name}: {e}")

        # Run the check
        try:
            result = check.run(project_root)
            # Collapse the same defect repeated across byte-identical copies of
            # a file (distributed templates, vendored tools, starter packs).
            # Applied here rather than per-gate so every gate benefits from one
            # hook — see checks/duplicate_files.py.
            result = _collapse_duplicate_findings(result, project_root)
            # Attach scope metrics if the check reported them
            if scope is not None and result.scope is None:
                result.scope = scope
            # Store result in cache for next run
            if fingerprint:
                stored = store_result(
                    self._cache,
                    check.full_name,
                    fingerprint,
                    result,
                    project_root=project_root,
                )
                if stored:
                    self._cache_dirty = True
            return result
        except Exception as e:
            logger.error(f"Check {check.full_name} failed with exception: {e}")
            return CheckResult(
                name=check.full_name,
                status=CheckStatus.ERROR,
                duration=0,
                error=str(e),
                scope=scope,
            )


# Convenience function
def run_quality_checks(
    project_root: str,
    checks: List[str],
    config: Optional[Dict[str, Any]] = None,
    fail_fast: bool = True,
    auto_fix: bool = True,
) -> ExecutionSummary:
    """Run quality checks against a project.

    Args:
        project_root: Path to project root
        checks: List of check names or aliases
        config: Configuration dictionary
        fail_fast: Stop on first failure
        auto_fix: Attempt auto-fixing

    Returns:
        ExecutionSummary with all results
    """
    executor = CheckExecutor(fail_fast=fail_fast)
    return executor.run_checks(project_root, checks, config, auto_fix)
