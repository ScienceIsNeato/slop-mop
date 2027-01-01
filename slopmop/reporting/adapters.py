"""Output adapters — pure-transform renderers from RunReport to format.

Each adapter takes a :class:`RunReport` and produces output in one
target format.  Adapters are stateless and side-effect-free (they
return strings or dicts; callers handle I/O).  The exception is
:class:`ConsoleAdapter`, which prints directly — console output is
inherently a stream and batching it into a string would lose
incremental-progress value.

The rule: adapters *format*, they don't *compute*.  Business-logic
derivations (what failed? what's the verify command? where are the
logs?) live in :class:`RunReport`.  Format-specific derivations
(SARIF fingerprints, JSON key ordering, console colouring) live here.
If you find yourself writing ``[r for r in summary.results if ...]``
inside an adapter, that's RunReport's job — add a property there.
"""

from typing import Dict, List, Optional, cast

from slopmop.constants import ROLE_BADGES, format_duration_suffix
from slopmop.core.result import CheckResult
from slopmop.reporting.envelope import (
    Diagnostic,
    NextStep,
    Status,
    build_envelope,
)
from slopmop.reporting.report import RunReport


class JsonAdapter:
    """Render a RunReport as the v3 response envelope.

    The outer frame is the invariant envelope every verb speaks
    (``schema``/``command``/``status``/``exit_code``/``data``/
    ``next_steps``/``diagnostics``).  The validation-specific payload —
    a ``summary`` block, a ``passed_gates`` name list, the actionable
    ``results`` array, plus cache/baseline provenance — lives under
    ``data``.  Execution-context warnings (cache hits, time-budget
    skips) become envelope ``diagnostics``; rerun/inspect/advance
    guidance becomes structured ``next_steps``.
    """

    @staticmethod
    def render(report: RunReport) -> Dict[str, object]:
        """Build the full v3 envelope dict.  Caller owns ``json.dumps``."""
        if report.succeeded:
            status = Status.OK
        elif report.summary.all_passed:
            status = Status.ERROR  # Nothing failed; the request couldn't be met.
        else:
            status = Status.FAIL
        return build_envelope(
            command=report.level or "validation",
            status=status,
            exit_code=0 if report.succeeded else 1,
            data=JsonAdapter._data_payload(report),
            next_steps=JsonAdapter._next_steps(report),
            diagnostics=JsonAdapter._diagnostics(report),
        )

    @staticmethod
    def _data_payload(report: RunReport) -> Dict[str, object]:
        """Build the ``data`` payload — everything below the envelope frame.

        Reuses ``ExecutionSummary.to_dict()`` as the source of truth for
        per-result serialisation, then layers on RunReport enrichment
        (display order, log paths, fix-first pointer, cache/baseline).
        """
        output = report.summary.to_dict()

        # Replace actionable results with the report-derived display
        # order so JSON consumers see the same fix sequence as console.
        output["results"] = [result.to_dict() for result in report.actionable]

        if report.level:
            output["level"] = report.level

        if report.disabled_requests:
            output["disabled_gates"] = [r.name for r in report.disabled_requests]

        # Attach log paths post-hoc — CheckResult.to_dict() doesn't know
        # about log files (a CLI concern), so inject them here where the
        # full picture exists.
        if report.log_files and isinstance(output.get("results"), list):
            for entry in cast(List[Dict[str, object]], output["results"]):
                gate_name = str(entry.get("name", ""))
                if gate_name in report.log_files:
                    entry["log_file"] = report.log_files[gate_name]

        if report.first_to_fix:
            first_to_fix: Dict[str, object] = {"gate": report.first_to_fix}
            log_file = report.per_gate_log_file(report.first_to_fix)
            if log_file:
                first_to_fix["log_file"] = log_file
            if report.verify_command:
                first_to_fix["verify_command"] = report.verify_command
            output["first_to_fix"] = first_to_fix

        if report.baseline_filter:
            output["baseline_filter"] = report.baseline_filter

        cache = report.cache_metadata()
        if cache:
            output["cache"] = cache

        if report.hull_grade is not None:
            output["hull_grade"] = report.hull_grade.to_dict()

        return output

    @staticmethod
    def _next_steps(report: RunReport) -> List[NextStep]:
        """Convert rerun/inspect/advance guidance into structured steps.

        On failure: point at the captured first-failure log (inspect)
        then the rerun command.  On success: surface the workflow
        advance hint, if any.
        """
        steps: List[NextStep] = []
        if report.verify_command:
            if report.first_to_fix:
                log_file = report.per_gate_log_file(report.first_to_fix)
                if log_file:
                    steps.append(
                        NextStep(
                            action="inspect",
                            reason=f"Inspect failure details in {log_file}",
                        )
                    )
            steps.append(
                NextStep(
                    action="rerun",
                    command=report.verify_command,
                    reason="After fixing, rerun to confirm the fix",
                )
            )
        elif report.next_step and not report.commit_blocked:
            steps.append(NextStep(action="advance", reason=report.next_step))
        return steps

    @staticmethod
    def _diagnostics(report: RunReport) -> List[Diagnostic]:
        """Convert execution-context warnings into envelope diagnostics.

        These are run-context signals (cached results, time-budget
        skips), not gate findings — kept orthogonal to ``results``.
        """
        diagnostics: List[Diagnostic] = []
        if report.commit_blocked:
            diagnostics.append(
                Diagnostic(
                    code="commit_blocked",
                    level="error",
                    message=f"{report.commit_blocked}. Stage them, then commit again.",
                )
            )
        budget_skips = report.summary.skip_reason_summary().get("time", 0)
        if budget_skips > 0:
            diagnostics.append(
                Diagnostic(
                    code="swabbing_timeout_budget_skipped",
                    level="warn",
                    message=(
                        "Swabbing-timeout budget skipped timed checks; "
                        "run full coverage when needed."
                    ),
                    suggested_command="sm swab --swabbing-timeout 0",
                )
            )

        for result in report.disabled_requests:
            advice = result.fix_suggestion or f"sm config --enable {result.name}"
            diagnostics.append(
                Diagnostic(
                    code="gate_disabled",
                    level="warn",
                    message=(
                        f"{result.name} did not run: {result.output}. "
                        f"To turn it on: {advice}"
                    ),
                    # Only when it is a command, and all there is to do.
                    suggested_command=advice if advice.startswith("sm ") else None,
                )
            )

        cache = report.cache_metadata()
        if cache:
            diagnostics.append(
                Diagnostic(
                    code="cached_results_present",
                    level="info",
                    message=(
                        "Some results came from cache; rerun with --no-cache "
                        "for a fresh pass."
                    ),
                    suggested_command=str(cache["refresh_command"]),
                )
            )
        return diagnostics


class SarifAdapter:
    """Render a RunReport as SARIF 2.1.0.

    Thin wrapper over :class:`SarifReporter` — that class already
    encapsulates the SARIF-specific derivations (fingerprinting, rule
    dedup, artifactLocation normalisation) and they *should* stay
    there because they're format-specific, not business-logic.

    This adapter's value is the uniform RunReport interface. SARIF
    format-specific derivations (fingerprinting, rule shaping,
    artifactLocation normalization) remain in ``SarifReporter``.
    """

    @staticmethod
    def render(report: RunReport) -> Dict[str, object]:
        """Build the SARIF document dict.  Caller owns serialisation."""
        from slopmop.reporting.sarif import SarifReporter

        # SarifReporter needs a project root for artifactLocation
        # normalisation and file reads (fingerprint line content).
        # When RunReport has no project root (tests), use "." — SARIF
        # still validates, fingerprints just won't resolve file content.
        root = report.project_root or "."
        return SarifReporter(root).generate(report.summary)


class PorcelainAdapter:
    """Render terse, stable validation output for agent hot loops."""

    @staticmethod
    def render(report: RunReport) -> str:
        """Return a compact line-oriented validation summary."""
        lines = [PorcelainAdapter._summary_line(report)]
        if report.hull_grade is not None:
            lines.append(f"grade: {report.hull_grade.label}")
        for result in report.disabled_requests:
            lines.append(f"{result.name}: did not run. {result.output}")
        for result in report.actionable:
            lines.append(result.name)
            detail = PorcelainAdapter._detail_line(result)
            if detail:
                lines.append(f"  {detail}")
            if result.fix_suggestion:
                lines.append(f"  fix: {result.fix_suggestion}")
            lines.append(f"  next: {report.per_gate_verify_command(result.name)}")

        if report.verify_command and len(report.actionable) > 1:
            lines.append(f"first: {report.verify_command}")

        if report.commit_blocked:
            lines.append(f"commit stopped: {report.commit_blocked}")
        elif report.next_step and not report.failed and not report.errored:
            lines.append(f"next: {report.next_step}")

        cache = report.cache_metadata()
        if cache:
            lines.append(
                "cache: "
                f"{cache['cached_results']}/{cache['total_ran']} cached; "
                f"fresh: {cache['refresh_command']}"
            )

        budget_skips = report.summary.skip_reason_summary().get("time", 0)
        if budget_skips:
            lines.append(
                f"warning: {budget_skips} timed check(s) skipped; "
                "fresh: sm swab --swabbing-timeout 0"
            )

        return "\n".join(lines)

    @staticmethod
    def _summary_line(report: RunReport) -> str:
        summary = report.summary
        parts = [
            f"{summary.failed + summary.errors} fail",
            f"{summary.passed} pass",
        ]
        if summary.warned:
            parts.append(f"{summary.warned} warn")
        if summary.not_applicable:
            parts.append(f"{summary.not_applicable} n/a")
        if summary.skipped:
            parts.append(f"{summary.skipped} skip")
        return f"sm {report.level or 'validation'}: " + " · ".join(parts)

    @staticmethod
    def _detail_line(result: CheckResult) -> Optional[str]:
        if result.findings:
            finding = result.findings[0]
            location = finding.file or "(location unknown)"
            if finding.file and finding.line is not None:
                location = f"{finding.file}:{finding.line}"
            return f"{location} - {finding.message}"
        if result.error:
            return result.error
        for raw_line in result.output.splitlines():
            line = raw_line.strip()
            if line and "✅" not in line:
                return line
        return None


class ConsoleAdapter:
    """Render a RunReport to stdout as human-readable text.

    Owns end-of-run summary output.  ``ConsoleReporter`` remains the
    real-time progress handler (``on_check_complete`` callbacks).

    Unlike the other adapters this one prints directly rather than
    returning a string.  Console output is a stream — buffering the
    whole summary into a string and then printing it gains nothing
    and costs the memory.  For testing, capture stdout via capsys.
    """

    def __init__(self, report: RunReport) -> None:
        self.report = report

    def render(self) -> None:
        """Print the end-of-run summary to stdout."""
        r = self.report
        s = r.summary

        print("═" * 60)

        if r.nothing_ran or (s.all_passed and not r.succeeded):
            self._render_no_verdict()
            return
        if s.all_passed:
            self._render_success()
            return

        self._render_failure()

    def _render_no_verdict(self) -> None:
        """No verdict on what was asked is not a clean one, so skip that banner."""
        r = self.report
        if r.commit_blocked:
            print("⛔ COMMIT STOPPED · the checks pass, but repairs are not staged")
            print(f"   {r.commit_blocked}")
            print("═" * 60)
            return
        if r.nothing_ran:
            print("⏭️  NOTHING RAN · no gate was checked, so this is not a pass")
        else:
            # A dependency ran, but the gate that needed it is switched off.
            print("⏭️  NOT CHECKED · the gate asked for is off, so this is not a pass")
        self._render_hull_grade()
        self._render_disabled_requests()
        if r.requested_gates:
            for result in r.not_applicable:
                print(f"   {result.name}: not applicable. {result.output}")
        elif r.skipped or r.not_applicable:
            print(
                f"   {len(r.skipped)} skipped, "
                f"{len(r.not_applicable)} not applicable to this repo"
            )
        self._render_time_budget_warning()
        print("═" * 60)

    def _render_disabled_requests(self) -> None:
        for result in self.report.disabled_requests:
            print(f"   {result.name} did not run. {result.output}")
            if result.fix_suggestion:
                print(f"   ▸ to turn it on: {result.fix_suggestion}")

    def _render_success(self) -> None:
        r = self.report
        s = r.summary
        passed_label = f"{s.passed} checks passed"
        if r.warned:
            passed_label += f", {len(r.warned)} warned"

        # Role breakdown — distinguish "standard tooling green" from
        # "diagnostic analysis clean".  Only shown when both tiers
        # have results; single-role runs don't need the split.
        roles = r.role_counts()
        if roles["foundation"] and roles["diagnostic"]:
            passed_label += (
                f" (🔧 {roles['foundation']} foundation,"
                f" 🔬 {roles['diagnostic']} diagnostic)"
            )

        header = f"✨ NO SLOP DETECTED · {passed_label} in {s.total_duration:.1f}s"
        if len(header) > 60:
            print(f"✨ NO SLOP DETECTED · {passed_label}")
            print(f"   in {s.total_duration:.1f}s")
        else:
            print(header)

        self._render_disabled_requests()
        self._render_hull_grade()

        cache_line = r.cache_summary()
        if cache_line:
            print(f"   {cache_line}")
            self._render_cache_refresh_hint()

        self._render_baseline_filter_note()

        self._render_time_budget_warning()

        print("═" * 60)
        if r.warned:
            self._render_warnings()
        if r.next_step:
            print(f"   ▸ next: {r.next_step}")
            print()

    def _render_failure(self) -> None:
        r = self.report
        s = r.summary

        counts: List[str] = []
        if r.passed:
            counts.append(f"✅ {len(r.passed)} passed")
        if r.warned:
            counts.append(f"⚠️  {len(r.warned)} warned")
        if r.failed:
            counts.append(f"❌ {len(r.failed)} failed")
        if r.errored:
            counts.append(f"💥 {len(r.errored)} errored")
        if r.skipped:
            counts.append(f"⏭️  {self._skipped_line()}")

        duration = format_duration_suffix(s.total_duration)
        header = f"🪣 SLOP DETECTED · {' · '.join(counts)}{duration}"
        # Keep summary under 60 cols (separator width) to avoid PTY wrapping
        if len(header) > 60:
            print("🪣 SLOP DETECTED")
            print(f"   {' · '.join(counts)}{duration}")
        else:
            print(header)

        self._render_disabled_requests()
        self._render_hull_grade()

        cache_line = r.cache_summary()
        if cache_line:
            print(f"   {cache_line}")
            self._render_cache_refresh_hint()

        self._render_baseline_filter_note()

        self._render_time_budget_warning()

        print("─" * 60)

        self._render_first_to_fix_hint()

        self._render_failure_details()
        if r.warned:
            self._render_warnings()

        print("═" * 60)

    def _render_failure_details(self) -> None:
        """Per-gate breakdown of failures and errors."""
        r = self.report

        for emoji, default_detail, bucket in [
            ("❌", "", r.failed),
            ("💥", "unknown error", r.errored),
        ]:
            for res in bucket:
                badge = _role_badge(res)
                detail = res.error or default_detail
                header = f"{emoji} {badge}{res.name}"
                if detail:
                    header += f" — {detail}"
                print(header)

                for line in r.console_detail_lines(res):
                    print(line)

                if res.fix_suggestion and not (res.why_it_matters and res.findings):
                    print(f"   💡 {res.fix_suggestion}")

                log_path = r.log_files.get(res.name)
                if log_path:
                    print(f"   📄 full details: {log_path}")
                if not (res.why_it_matters and res.findings):
                    print("   ▸ after fixing: " + r.per_gate_verify_command(res.name))

    def _render_first_to_fix_hint(self) -> None:
        """Call out the first blocking gate explicitly when 2+ failures exist."""
        first_gate = self.report.first_to_fix
        if not first_gate:
            return
        if len(self.report.failed) + len(self.report.errored) < 2:
            return
        print(f"🎯 Fix First: {first_gate}")
        log_path = self.report.per_gate_log_file(first_gate)
        if log_path:
            print(f"   ▸ inspect details: {log_path}")
        if self.report.verify_command:
            print(f"   ▸ after fixing: {self.report.verify_command}")
        print()

    def _render_warnings(self) -> None:
        print()
        print("⚠️  WARNINGS (non-blocking):")
        for res in self.report.warned:
            print(f"   • {_role_badge(res)}{res.name}")
            if res.error:
                print(f"     └─ {res.error}")
            log_path = self.report.per_gate_log_file(res.name)
            if log_path:
                print(f"     📄 full details: {log_path}")
            if res.fix_suggestion:
                print(f"     💡 {res.fix_suggestion}")

    def _render_time_budget_warning(self) -> None:
        """Warn when timed gates were skipped due to swabbing-timeout budget."""
        counts = self.report.summary.skip_reason_summary()
        skipped_for_budget = counts.get("time", 0)
        if skipped_for_budget <= 0:
            return

        print(
            "   ⚠️  Swabbing-timeout budget skipped "
            f"{skipped_for_budget} timed check(s); "
            "run `sm swab --swabbing-timeout 0` for full coverage."
        )

    def _render_cache_refresh_hint(self) -> None:
        """Print a short freshness hint when cached results were used."""
        cache = self.report.cache_metadata()
        if not cache:
            return
        print(
            "   🔄 Fresh run: rerun `"
            + str(cache["refresh_command"])
            + "` if you need uncached results."
        )

    def _render_hull_grade(self) -> None:
        """Print the hull rating line for full-suite runs."""
        grade = self.report.hull_grade
        if grade is None:
            return
        print(f"   ⚓ hull rating: {grade.label}")

    def _render_baseline_filter_note(self) -> None:
        """Print a short note when baseline filtering was applied."""
        baseline = self.report.baseline_filter
        if not baseline:
            return
        raw_filtered_failed = baseline.get("filtered_failed", 0)
        raw_net_new_failed = baseline.get("net_new_failed", 0)
        filtered_failed = (
            int(raw_filtered_failed)
            if isinstance(raw_filtered_failed, (int, float))
            else 0
        )
        net_new_failed = (
            int(raw_net_new_failed)
            if isinstance(raw_net_new_failed, (int, float))
            else 0
        )
        if filtered_failed <= 0:
            return
        print(
            "   🧷 Baseline filter: "
            f"ignored {filtered_failed} previously-known failed gate(s); "
            f"{net_new_failed} net-new failure(s) remain"
        )

    def _skipped_line(self) -> str:
        """Compact skip-reason breakdown, e.g. '5 skipped (3 n/a · 2 ff)'.

        Results without an explicit ``skip_reason`` are bucketed under
        the neutral ``"skip"`` code rather than guessed.  Defaulting a
        missing reason to ``ff`` (fail-fast) would misreport: a check
        that marked itself SKIPPED for its own reasons would show up
        as if an earlier failure caused it.  The enum docstring says
        ``skip_reason`` should always be set on skipped results, so
        ``"skip"`` showing up is a signal that a check's skip path
        needs fixing — not a fail-fast tally to inflate.
        """
        r = self.report
        n = len(r.skipped)
        reason_counts: Dict[str, int] = {}
        for res in r.skipped:
            code = res.skip_reason.value if res.skip_reason else "skip"
            reason_counts[code] = reason_counts.get(code, 0) + 1
        if not reason_counts:
            return f"{n} skipped"
        parts = [f"{v} {k}" for k, v in sorted(reason_counts.items())]
        return f"{n} skipped ({' · '.join(parts)})"


# ─── helpers ─────────────────────────────────────────────────────────────


def _role_badge(result: CheckResult) -> str:
    """Short emoji prefix distinguishing foundation vs diagnostic gates.

    Foundation = wrench (tooling).  Diagnostic = microscope (analysis).
    Unknown/None → empty string — don't guess.  Map lives in
    constants.py (shared with `sm status`) so both surfaces agree.
    """
    return ROLE_BADGES.get(result.role or "", "")
