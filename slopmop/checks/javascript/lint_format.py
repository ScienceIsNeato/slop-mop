"""JavaScript lint and format check using ESLint and Prettier."""

import json
import logging
import os
import shlex
import time
from typing import List, Optional, Tuple

from slopmop.checks.base import (
    BaseCheck,
    CheckRole,
    ConfigField,
    Flaw,
    GateCategory,
    RemediationChurn,
    ToolContext,
    is_vendored_dir,
    should_prune_dir,
)
from slopmop.checks.javascript.package_scripts import (
    SHELL_OPERATORS,
    load_package_scripts,
)
from slopmop.checks.mixins import JavaScriptCheckMixin
from slopmop.checks.timeouts import DEFAULT_TOOL_TIMEOUT, SLOW_TOOL_TIMEOUT
from slopmop.constants import ISSUES_FOUND_TEMPLATE, NPM_INSTALL_FAILED
from slopmop.core.result import CheckResult, CheckStatus, Finding, FindingLevel

logger = logging.getLogger(__name__)

_ESLINT_NO_CONFIG = "ESLint could not start: the project has no eslint.config.js"
_ESLINT_NO_CONFIG_FIX = (
    "Create one with: npm init @eslint/config@latest (ESLint 9 and later do not "
    "read .eslintrc files)"
)
_VENV_NAMES = ("venv", ".venv")
_VENV_SEARCH_DEPTH = 3


def _virtualenv_dirs(project_root: str) -> List[str]:
    """Python environments under the project, as posix paths relative to it.

    ESLint and Prettier walk ``.`` and know nothing about Python, so a project
    in both languages had its installed packages linted as its own code, and
    reformatted by the auto-fix (#399).
    """
    found: List[str] = []
    for dirpath, dirnames, _ in os.walk(project_root):
        rel = os.path.relpath(dirpath, project_root)
        depth = 0 if rel == "." else rel.count(os.sep) + 1
        keep: List[str] = []
        for name in dirnames:
            path = os.path.join(dirpath, name)
            if name in _VENV_NAMES or is_vendored_dir(path):
                found.append(os.path.relpath(path, project_root).replace(os.sep, "/"))
            elif not should_prune_dir(name) and depth + 1 < _VENV_SEARCH_DEPTH:
                keep.append(name)
        dirnames[:] = keep
    return sorted(found)


class JavaScriptLintFormatCheck(BaseCheck, JavaScriptCheckMixin):
    """JavaScript/TypeScript lint and format enforcement.

    For Node projects: wraps ESLint and Prettier.
    For Deno projects: wraps ``deno lint`` and ``deno fmt``.

    Auto-fix runs the appropriate tool's fix mode before checking.
    Node projects get npm dependency installation automatically if
    node_modules/ is missing.

    Level: swab

    Configuration:
      Node: uses project's .eslintrc and .prettierrc.
      Deno: uses project's deno.json lint/fmt config.

    Common failures:
      ESLint errors: Run ``npx eslint . --fix`` to auto-fix.
      Prettier drift: Run ``npx prettier --write .`` to reformat.
      deno lint errors: Run ``deno lint --fix``.
      deno fmt drift: Run ``deno fmt``.

    Re-check:
      sm swab -g laziness:sloppy-formatting.js --verbose
    """

    # Dual-context gate: NODE for npm/npx projects, DENO for deno projects.
    # is_applicable() accepts both; run()/auto_fix() branch at runtime.
    # Declared as NODE since that's the original/majority case.
    tool_context = ToolContext.NODE
    role = CheckRole.FOUNDATION
    remediation_churn = RemediationChurn.DOWNSTREAM_CHANGES_VERY_UNLIKELY
    is_formatting_gate = True

    @property
    def name(self) -> str:
        return "sloppy-formatting.js"

    @property
    def display_name(self) -> str:
        return "🎨 Lint & Format (JS/TS)"

    @property
    def gate_description(self) -> str:
        return "🎨 Lint + Format — ESLint/Prettier or deno lint/fmt (auto-fix 🔧)"

    @property
    def category(self) -> GateCategory:
        return GateCategory.LAZINESS

    @property
    def flaw(self) -> Flaw:
        return Flaw.LAZINESS

    @property
    def config_schema(self) -> List[ConfigField]:
        return [
            ConfigField(
                name="npm_install_flags",
                field_type="string[]",
                default=[],
                description=(
                    "Additional flags for npm install (e.g., ['--legacy-peer-deps']). "
                    "Also checks .npmrc for legacy-peer-deps=true."
                ),
                required=False,
            ),
        ]

    def is_applicable(self, project_root: str) -> bool:
        return self.is_javascript_project(project_root) or self.is_deno_project(
            project_root
        )

    def skip_reason(self, project_root: str) -> str:
        return (
            "No package.json or deno.json found "
            "(not a JavaScript/TypeScript project)"
        )

    def can_auto_fix(self) -> bool:
        return True

    @staticmethod
    def _tool_args_from_tokens(tokens: List[str], tool: str) -> Optional[List[str]]:
        """Return argv after a direct tool invocation inside a script segment."""
        if not tokens:
            return None

        if tokens[0] == tool:
            return tokens[1:]

        if tokens[0] in ("npx", "bunx"):
            index = 1
            while index < len(tokens) and tokens[index].startswith("-"):
                index += 1
            if index < len(tokens) and tokens[index] == tool:
                return tokens[index + 1 :]

        if len(tokens) >= 2 and tokens[0] in ("npm", "pnpm") and tokens[1] == "exec":
            index = 2
            if index < len(tokens) and tokens[index] == "--":
                index += 1
            while index < len(tokens) and tokens[index].startswith("-"):
                index += 1
            if index < len(tokens) and tokens[index] == tool:
                return tokens[index + 1 :]

        if len(tokens) >= 2 and tokens[0] == "yarn" and tokens[1] == tool:
            return tokens[2:]

        return None

    @classmethod
    def _extract_tool_args_from_script(
        cls, command: str, tool: str
    ) -> Optional[List[str]]:
        """Extract argv for a tool from one package.json script."""
        try:
            tokens = shlex.split(command)
        except ValueError:
            return None

        segment: List[str] = []
        for token in tokens:
            if token in SHELL_OPERATORS:
                if segment:
                    args = cls._tool_args_from_tokens(segment, tool)
                    if args is not None:
                        return args
                    segment = []
                continue
            segment.append(token)

        if segment:
            return cls._tool_args_from_tokens(segment, tool)
        return None

    @classmethod
    def _extract_node_tool_args(
        cls,
        project_root: str,
        tool: str,
        preferred_scripts: tuple[str, ...],
    ) -> List[str]:
        """Extract scoped tool args from package.json scripts when available."""
        scripts = load_package_scripts(project_root)
        if not scripts:
            return []

        for script_name in preferred_scripts:
            command = scripts.get(script_name)
            if command is None:
                continue
            args = cls._extract_tool_args_from_script(command, tool)
            if args is not None:
                return args

        for command in scripts.values():
            args = cls._extract_tool_args_from_script(command, tool)
            if args is not None:
                return args

        return []

    @staticmethod
    def _strip_flag(args: List[str], flag: str) -> List[str]:
        return [arg for arg in args if arg != flag]

    @staticmethod
    def _strip_flag_with_value(args: List[str], flag: str) -> List[str]:
        stripped: List[str] = []
        skip_next = False
        for arg in args:
            if skip_next:
                skip_next = False
                continue
            if arg == flag:
                skip_next = True
                continue
            stripped.append(arg)
        return stripped

    @staticmethod
    def _has_positional_arg(args: List[str], options_with_values: set[str]) -> bool:
        skip_next = False
        for arg in args:
            if skip_next:
                skip_next = False
                continue
            if arg in options_with_values:
                skip_next = True
                continue
            if arg == "--":
                return True
            if not arg.startswith("-"):
                return True
        return False

    @classmethod
    def _get_node_eslint_args(cls, project_root: str, *, for_fix: bool) -> List[str]:
        raw_args = cls._extract_node_tool_args(
            project_root,
            "eslint",
            preferred_scripts=(
                (
                    "lint:fix",
                    "lint:auto-fix",
                    "lint:strict",
                    "lint:errors-only",
                    "lint",
                )
                if for_fix
                else (
                    "lint:errors-only",
                    "lint",
                    "lint:strict",
                    "lint:fix",
                    "lint:auto-fix",
                )
            ),
        )
        args = cls._strip_flag(list(raw_args), "--fix")
        args = cls._strip_flag(args, "--quiet")
        args = cls._strip_flag_with_value(args, "--format")
        args = cls._strip_flag_with_value(args, "--max-warnings")

        if not cls._has_positional_arg(
            args,
            {
                "--config",
                "--ext",
                "--fix-type",
                "--format",
                "--ignore-pattern",
                "--parser",
                "--plugin",
                "--rule",
                "--stdin-filename",
            },
        ):
            args.append(".")
        for venv in _virtualenv_dirs(project_root):
            args.extend(["--ignore-pattern", f"{venv}/"])

        if for_fix:
            args.append("--fix")
        else:
            args.extend(["--format", "json"])
        return args

    @classmethod
    def _get_node_prettier_args(
        cls, project_root: str, *, for_write: bool
    ) -> List[str]:
        raw_args = cls._extract_node_tool_args(
            project_root,
            "prettier",
            preferred_scripts=(
                (
                    "format:fix",
                    "format:auto-fix",
                    "format:check",
                )
                if for_write
                else (
                    "format:check",
                    "format:auto-fix",
                    "format:fix",
                )
            ),
        )
        args = cls._strip_flag(list(raw_args), "--check")
        args = cls._strip_flag(args, "--write")

        if not cls._has_positional_arg(
            args,
            {
                "--cache-location",
                "--config",
                "--find-config-path",
                "--ignore-path",
                "--log-level",
                "--parser",
                "--plugin",
            },
        ):
            args.append(".")
        args.extend(f"!{venv}/**" for venv in _virtualenv_dirs(project_root))

        mode = "--write" if for_write else "--check"
        return [mode, *args]

    def _node_fix_suggestion(
        self, project_root: str, *, eslint_has_config: bool = True
    ) -> str:
        eslint_cmd = shlex.join(
            ["npx", "eslint", *self._get_node_eslint_args(project_root, for_fix=True)]
        )
        prettier_cmd = shlex.join(
            [
                "npx",
                "prettier",
                *self._get_node_prettier_args(project_root, for_write=True),
            ]
        )
        if not eslint_has_config:
            return f"{_ESLINT_NO_CONFIG_FIX}. Formatting: {prettier_cmd}"
        return f"Run: {eslint_cmd} && {prettier_cmd}"

    def auto_fix(self, project_root: str) -> bool:
        """Auto-fix formatting issues."""
        is_deno = self.is_deno_project(project_root)
        has_node = self.has_package_json(project_root)
        if is_deno:
            fixed = self._auto_fix_deno(project_root)
            if has_node:
                fixed = self._auto_fix_node(project_root) or fixed
            return fixed
        return self._auto_fix_node(project_root)

    # ------------------------------------------------------------------
    @staticmethod
    def _get_deno_target_dirs(project_root: str) -> List[str]:
        """Extract lint/fmt target directories from package.json scripts.

        Projects often scope ``deno lint`` / ``deno fmt`` to a subdirectory
        (e.g. ``"lint": "deno lint supabase/functions/"``).  When target
        dirs are found, we pass them explicitly so the gate doesn't lint
        files outside the project's intended scope.

        Returns an empty list when no scoped targets are detected (bare
        ``deno lint`` / ``deno fmt`` with no path argument).
        """
        pkg_path = os.path.join(project_root, "package.json")
        if not os.path.isfile(pkg_path):
            return []

        try:
            with open(pkg_path) as fh:
                pkg = json.load(fh)
        except (json.JSONDecodeError, OSError):
            return []

        scripts = pkg.get("scripts", {})
        targets: List[str] = []
        for cmd in scripts.values():
            if not isinstance(cmd, str):
                continue
            # Match patterns like "deno lint supabase/functions/"
            for prefix in ("deno lint ", "deno fmt "):
                if prefix in cmd:
                    # Take the token immediately after the prefix
                    rest = cmd.split(prefix, 1)[1].strip()
                    path_arg = rest.split()[0] if rest else ""
                    # Only accept relative paths (not flags)
                    if path_arg and not path_arg.startswith("-"):
                        resolved = os.path.join(project_root, path_arg)
                        if os.path.isdir(resolved) and path_arg not in targets:
                            targets.append(path_arg)
        return targets

    def _auto_fix_deno(self, project_root: str) -> bool:
        fixed = False
        targets = self._get_deno_target_dirs(project_root)
        result = self._run_command(
            ["deno", "lint", "--fix"] + targets,
            cwd=project_root,
            timeout=DEFAULT_TOOL_TIMEOUT,
        )
        if result.success:
            fixed = True
        result = self._run_command(
            ["deno", "fmt"] + targets,
            cwd=project_root,
            timeout=DEFAULT_TOOL_TIMEOUT,
        )
        if result.success:
            fixed = True
        return fixed

    # ------------------------------------------------------------------
    # Node path
    # ------------------------------------------------------------------

    def _auto_fix_node(self, project_root: str) -> bool:
        fixed = False
        prettier_args = self._get_node_prettier_args(project_root, for_write=True)

        # Install deps if needed
        if not self.has_node_modules(project_root):
            npm_cmd = self._get_npm_install_command(project_root)
            self._run_command(npm_cmd, cwd=project_root, timeout=SLOW_TOOL_TIMEOUT)

        # Keep implicit Node auto-fix formatter-only. Type-aware ESLint --fix
        # can be arbitrarily expensive in hook/agent contexts and is better
        # left as an explicit user action via the gate's fix suggestion.
        result = self._run_command(
            ["npx", "--yes", "prettier", *prettier_args],
            cwd=project_root,
            timeout=DEFAULT_TOOL_TIMEOUT,
        )
        if result.success:
            fixed = True

        return fixed

    def run(self, project_root: str) -> CheckResult:
        """Run lint and format checks."""
        is_deno = self.is_deno_project(project_root)
        has_node = self.has_package_json(project_root)
        if is_deno and has_node:
            return self._run_hybrid(project_root)
        if is_deno:
            return self._run_deno(project_root)
        return self._run_node(project_root)

    # ------------------------------------------------------------------
    # Deno run
    # ------------------------------------------------------------------

    def _run_deno(self, project_root: str) -> CheckResult:
        start_time = time.time()
        issues: List[str] = []
        output_parts: List[str] = []

        # deno lint --json
        lint_result, lint_findings = self._check_deno_lint(project_root)
        if lint_result:
            issues.append(lint_result)
            output_parts.append(f"deno lint: {lint_result}")
        else:
            output_parts.append("deno lint: \u2705 No lint errors")

        # deno fmt --check
        fmt_result, fmt_findings = self._check_deno_fmt(project_root)
        if fmt_result:
            issues.append(fmt_result)
            output_parts.append(f"deno fmt: {fmt_result}")
        else:
            output_parts.append("deno fmt: \u2705 Formatting OK")

        duration = time.time() - start_time

        if issues:
            msg = ISSUES_FOUND_TEMPLATE.format(count=len(issues))
            all_findings = lint_findings + fmt_findings
            return self._create_result(
                status=CheckStatus.FAILED,
                duration=duration,
                output="\n".join(output_parts),
                error=msg,
                fix_suggestion="Run: deno lint --fix && deno fmt",
                findings=all_findings
                or [Finding(message=msg, level=FindingLevel.ERROR)],
            )

        return self._create_result(
            status=CheckStatus.PASSED,
            duration=duration,
            output="\n".join(output_parts),
        )

    def _run_hybrid(self, project_root: str) -> CheckResult:
        """Run both Deno and Node checks for hybrid repos."""
        start_time = time.time()
        deno_result = self._run_deno(project_root)
        node_result = self._run_node(project_root)
        duration = time.time() - start_time

        deno_failed = deno_result.status in (CheckStatus.FAILED, CheckStatus.ERROR)
        node_failed = node_result.status in (CheckStatus.FAILED, CheckStatus.ERROR)

        if not deno_failed and not node_failed:
            output_parts: List[str] = []
            if deno_result.output:
                output_parts.append(f"[deno] {deno_result.output}")
            if node_result.output:
                output_parts.append(f"[node] {node_result.output}")
            return self._create_result(
                status=CheckStatus.PASSED,
                duration=duration,
                output="\n".join(output_parts),
            )

        # Propagate ERROR status if either sub-result errored
        aggregate_status = CheckStatus.FAILED
        if (
            deno_result.status == CheckStatus.ERROR
            or node_result.status == CheckStatus.ERROR
        ):
            aggregate_status = CheckStatus.ERROR
        failed_count = int(deno_failed) + int(node_failed)
        msg = ISSUES_FOUND_TEMPLATE.format(count=failed_count)
        all_findings: List[Finding] = list(deno_result.findings) + list(
            node_result.findings
        )
        fail_parts: List[str] = []
        if deno_result.output:
            fail_parts.append(f"[deno]\n{deno_result.output}")
        if node_result.output:
            fail_parts.append(f"[node]\n{node_result.output}")
        return self._create_result(
            status=aggregate_status,
            duration=duration,
            output="\n".join(fail_parts),
            error=msg,
            fix_suggestion=(
                "Run: deno lint --fix && deno fmt && "
                + (
                    node_result.fix_suggestion
                    or self._node_fix_suggestion(project_root)
                ).removeprefix("Run: ")
            ),
            findings=all_findings or [Finding(message=msg, level=FindingLevel.ERROR)],
        )

    def _check_deno_lint(
        self, project_root: str
    ) -> Tuple[Optional[str], List[Finding]]:
        targets = self._get_deno_target_dirs(project_root)
        result = self._run_command(
            ["deno", "lint", "--json"] + targets,
            cwd=project_root,
            timeout=DEFAULT_TOOL_TIMEOUT,
        )
        if not result.success:
            findings: List[Finding] = []
            stdout = result.stdout.strip()
            if stdout:
                try:
                    data = json.loads(stdout)
                    for diag in data.get("diagnostics", []):
                        # deno lint --json uses 0-indexed line numbers
                        # (LSP convention); Finding.line is 1-indexed.
                        raw_line = diag.get("range", {}).get("start", {}).get("line")
                        line = (raw_line + 1) if raw_line is not None else None
                        findings.append(
                            Finding(
                                message=diag.get("message", ""),
                                level=FindingLevel.ERROR,
                                file=diag.get("filename"),
                                line=line,
                                rule_id=diag.get("code"),
                            )
                        )
                    if not findings:
                        findings.append(
                            Finding(
                                message=(
                                    "deno lint exited with error"
                                    " but reported no diagnostics"
                                ),
                                level=FindingLevel.ERROR,
                            )
                        )
                except (json.JSONDecodeError, TypeError):
                    findings.append(
                        Finding(
                            message=(
                                "deno lint reported issues but output"
                                " could not be parsed as JSON:"
                                f" {stdout[:200]}"
                            ),
                            level=FindingLevel.ERROR,
                        )
                    )
                count = len(findings)
                return f"{count} lint issue(s)", findings
            message = (
                "deno lint failed with no output; check Deno "
                "installation and configuration."
            )
            findings.append(Finding(message=message, level=FindingLevel.ERROR))
            return message, findings
        return None, []

    def _check_deno_fmt(self, project_root: str) -> Tuple[Optional[str], List[Finding]]:
        targets = self._get_deno_target_dirs(project_root)
        result = self._run_command(
            ["deno", "fmt", "--check"] + targets,
            cwd=project_root,
            timeout=DEFAULT_TOOL_TIMEOUT,
        )
        if not result.success:
            msg = "Formatting issues found"
            # deno fmt --check lists misformatted files on stdout
            findings: List[Finding] = []
            for line in result.stdout.splitlines():
                line = line.strip()
                if line:
                    findings.append(
                        Finding(
                            message=f"deno fmt: {line}",
                            level=FindingLevel.WARNING,
                        )
                    )
            if not findings:
                findings = [Finding(message=msg, level=FindingLevel.ERROR)]
            return msg, findings
        return None, []

    # ------------------------------------------------------------------
    # Node run
    # ------------------------------------------------------------------

    def _run_node(self, project_root: str) -> CheckResult:
        start_time = time.time()
        issues: List[str] = []
        output_parts: List[str] = []

        # Install deps if needed
        if not self.has_node_modules(project_root):
            npm_cmd = self._get_npm_install_command(project_root)
            npm_result = self._run_command(
                npm_cmd, cwd=project_root, timeout=SLOW_TOOL_TIMEOUT
            )
            if not npm_result.success:
                return self._create_result(
                    status=CheckStatus.ERROR,
                    duration=time.time() - start_time,
                    error=NPM_INSTALL_FAILED,
                    output=npm_result.output,
                )

        # Check ESLint
        eslint_result, eslint_findings = self._check_eslint(project_root)
        if eslint_result:
            issues.append(eslint_result)
            output_parts.append(f"ESLint: {eslint_result}")
        else:
            output_parts.append("ESLint: ✅ No lint errors")

        # Check Prettier
        prettier_result = self._check_prettier(project_root)
        if prettier_result:
            issues.append(prettier_result)
            output_parts.append(f"Prettier: {prettier_result}")
        else:
            output_parts.append("Prettier: ✅ Formatting OK")

        duration = time.time() - start_time

        if issues:
            msg = ISSUES_FOUND_TEMPLATE.format(count=len(issues))
            # Prefer eslint_findings if available; if none, use generic message
            final_findings = (
                eslint_findings
                if eslint_findings
                else [Finding(message=msg, level=FindingLevel.ERROR)]
            )
            return self._create_result(
                status=CheckStatus.FAILED,
                duration=duration,
                output="\n".join(output_parts),
                error=msg,
                fix_suggestion=self._node_fix_suggestion(
                    project_root,
                    eslint_has_config=eslint_result != _ESLINT_NO_CONFIG,
                ),
                findings=final_findings,
            )

        return self._create_result(
            status=CheckStatus.PASSED,
            duration=duration,
            output="\n".join(output_parts),
        )

    def _check_eslint(self, project_root: str) -> Tuple[Optional[str], List[Finding]]:
        """Check ESLint."""
        result = self._run_command(
            [
                "npx",
                "--yes",
                "eslint",
                *self._get_node_eslint_args(project_root, for_fix=False),
                "--quiet",
            ],
            cwd=project_root,
            timeout=DEFAULT_TOOL_TIMEOUT,
        )

        if result.timed_out:
            message = f"ESLint did not finish within {DEFAULT_TOOL_TIMEOUT}s"
            return message, [Finding(message=message, level=FindingLevel.ERROR)]
        if not result.success and result.output.strip():
            # ESLint exits non-zero when no config is found — not a lint
            # failure, just an unconfigured project.  Don't count the
            # error message lines as lint issues.
            if "couldn't find a configuration file" in result.output.lower():
                logger.debug("ESLint: no configuration file found — skipping")
                return None, []
            if "couldn't find an eslint.config" in result.output.lower():
                said = result.output.strip()[:500]
                return _ESLINT_NO_CONFIG, [
                    Finding(
                        message=f"{_ESLINT_NO_CONFIG}. ESLint said:\n{said}",
                        level=FindingLevel.ERROR,
                    )
                ]

            findings: List[Finding] = []
            try:
                data = json.loads(result.stdout)
                for file_result in data:
                    filepath = file_result.get("filePath", "")
                    if filepath.startswith(project_root):
                        filepath = os.path.relpath(filepath, project_root)
                    for msg in file_result.get("messages", []):
                        findings.append(
                            Finding(
                                message=msg.get("message", ""),
                                level=(
                                    FindingLevel.ERROR
                                    if msg.get("severity") == 2
                                    else FindingLevel.WARNING
                                ),
                                file=filepath,
                                line=msg.get("line"),
                                column=msg.get("column"),
                                rule_id=msg.get("ruleId"),
                            )
                        )
            except (json.JSONDecodeError, TypeError):
                # JSON parsing failed; include raw output for debugging
                findings.append(
                    Finding(
                        message=(
                            "ESLint output could not be parsed as JSON. "
                            # output, not stdout: ESLint explains on stderr.
                            "Raw output:\n"
                            + result.output.strip()[:500]
                        ),
                        level=FindingLevel.ERROR,
                    )
                )
            if not findings:
                # ESLint exited non-zero but produced no per-file diagnostics:
                # e.g. a config/plugin error printed to stderr, an empty "[]"
                # JSON body, or all messages filtered out. Surface the raw
                # output so the failure is diagnosable inline — otherwise the
                # gate reports an opaque "N lint issue(s)" with no location and
                # the only way to find the cause is a rerun (which may pass from
                # cache once the working tree changes).
                raw = result.output.strip()
                findings.append(
                    Finding(
                        message=(
                            "ESLint exited non-zero but reported no per-file "
                            "diagnostics. Raw output:\n" + raw[:500]
                            if raw
                            else "ESLint exited non-zero with no output."
                        ),
                        level=FindingLevel.ERROR,
                    )
                )
            count = len(findings)
            return f"{count} lint issue(s)", findings
        return None, []

    def _check_prettier(self, project_root: str) -> Optional[str]:
        """Check Prettier formatting."""
        result = self._run_command(
            [
                "npx",
                "--yes",
                "prettier",
                *self._get_node_prettier_args(project_root, for_write=False),
            ],
            cwd=project_root,
            timeout=DEFAULT_TOOL_TIMEOUT,
        )

        if result.timed_out:
            return f"Prettier did not finish within {DEFAULT_TOOL_TIMEOUT}s"
        if not result.success:
            return "Formatting issues found"
        return None
