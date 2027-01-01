"""JavaScript/TypeScript dead code detection using knip."""

import json
import os
import time
from typing import Any, Dict, Iterator, List, Optional, Tuple, cast

from slopmop.checks.base import (
    BaseCheck,
    CheckRole,
    ConfigField,
    Flaw,
    GateCategory,
    ToolContext,
)
from slopmop.checks.mixins import JavaScriptCheckMixin
from slopmop.checks.timeouts import SLOW_TOOL_TIMEOUT
from slopmop.constants import NPM_INSTALL_FAILED
from slopmop.core.result import CheckResult, CheckStatus, Finding, FindingLevel
from slopmop.utils.jsonc import loads_jsonc

_LABELS = {
    "exports": "Unused export",
    "nsExports": "Unused export",
    "types": "Unused type",
    "nsTypes": "Unused type",
    "duplicates": "Duplicate export",
    "enumMembers": "Unused enum member",
    "classMembers": "Unused class member",
    "namespaceMembers": "Unused namespace member",
    "dependencies": "Unused dependency",
    "devDependencies": "Unused dev dependency",
    "optionalPeerDependencies": "Optional peer dependency in use",
    "unlisted": "Used but not in package.json",
    "binaries": "Command not provided by package.json",
    "unresolved": "Import that does not resolve",
}


class JavaScriptDeadCodeCheck(BaseCheck, JavaScriptCheckMixin):
    """Dead code and unused export detection via knip.

    Finds unused files, exports, types, enum members, class members,
    and unresolved imports. Runs knip with JSON output for structured
    findings.

    Level: swab

    Configuration:
      knip_config: path to knip config file (relative to project root).
          Knip auto-discovers knip.json, knip.ts, etc. when not set.

    Common failures:
      Unused exports: remove the export or add a consumer.
      Unused files: delete or import them somewhere.
      Unresolved imports: fix the import path or add the dependency.

    Re-check:
      sm swab -g laziness:dead-code.js --verbose
    """

    tool_context = ToolContext.NODE
    role = CheckRole.FOUNDATION

    @property
    def name(self) -> str:
        return "dead-code.js"

    @property
    def display_name(self) -> str:
        return "🧹 Dead Code (JS/TS)"

    @property
    def gate_description(self) -> str:
        return "🧹 Dead code detection — unused exports, files, and imports (knip)"

    @property
    def category(self) -> GateCategory:
        return GateCategory.LAZINESS

    @property
    def flaw(self) -> Flaw:
        return Flaw.LAZINESS

    @property
    def depends_on(self) -> List[str]:
        return ["laziness:sloppy-formatting.js"]

    @property
    def config_schema(self) -> List[ConfigField]:
        return [
            ConfigField(
                name="knip_config",
                field_type="string",
                default="",
                description=(
                    "Path to knip config file relative to project root "
                    "(e.g., 'knip.json'). Leave empty for knip auto-discovery."
                ),
                required=False,
            ),
            ConfigField(
                name="ignore_patterns",
                field_type="string[]",
                default=[],
                description=(
                    "Glob patterns for files knip should ignore "
                    "(e.g., ['.detoxrc.js', '.maestro/**', 'scripts/internal/**']). "
                    "Only used when knip_config is not set."
                ),
                required=False,
            ),
            ConfigField(
                name="ignore_dependencies",
                field_type="string[]",
                default=[],
                description=(
                    "Dependency names knip should treat as used "
                    "(e.g., ['@jest/globals', 'geojson']). "
                    "Only used when knip_config is not set."
                ),
                required=False,
            ),
        ]

    def is_applicable(self, project_root: str) -> bool:
        return self.is_javascript_project(project_root)

    def skip_reason(self, project_root: str) -> str:
        return "No package.json found (not a JavaScript/TypeScript project)"

    def run(self, project_root: str) -> CheckResult:
        """Run knip dead code detection."""
        start_time = time.time()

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

        cmd = ["npx", "--yes", "knip", "--reporter", "json"]
        knip_config = self.config.get("knip_config", "")
        tmp_config_path: Optional[str] = None

        if knip_config:
            cmd.extend(["--config", knip_config])
        else:
            ignore_patterns: List[str] = self.config.get("ignore_patterns", [])
            ignore_deps: List[str] = self.config.get("ignore_dependencies", [])
            if ignore_patterns or ignore_deps:
                tmp_config_path = self._write_temp_knip_config(
                    project_root, ignore_patterns, ignore_deps
                )
                cmd.extend(["--config", "_sm_knip.json"])
            else:
                # No gate-level ignores: explicitly use knip.json from project
                # so knip doesn't auto-discover (which could find wrong config or use cache)
                for config_name in [
                    "knip.json",
                    "knip.jsonc",
                    ".knip.json",
                    ".knip.jsonc",
                ]:
                    config_path = os.path.join(project_root, config_name)
                    if os.path.exists(config_path):
                        cmd.extend(["--config", config_name])
                        break

        try:
            result = self._run_command(cmd, cwd=project_root, timeout=SLOW_TOOL_TIMEOUT)
        finally:
            if tmp_config_path and os.path.exists(tmp_config_path):
                os.unlink(tmp_config_path)
        duration = time.time() - start_time

        if result.timed_out:
            msg = "Dead code check timed out after 2 minutes"
            return self._create_result(
                status=CheckStatus.FAILED,
                duration=duration,
                output=result.output,
                error=msg,
                findings=[Finding(message=msg, level=FindingLevel.ERROR)],
            )

        if result.success:
            return self._create_result(
                status=CheckStatus.PASSED,
                duration=duration,
                output=result.output,
            )

        findings = self._parse_knip_output(result.stdout)
        if not findings:
            # Non-JSON error (missing package.json, config parse error, etc.)
            err = result.output.strip() or "knip exited with errors"
            return self._create_result(
                status=CheckStatus.ERROR,
                duration=duration,
                output=result.output,
                error=err,
                findings=[Finding(message=err, level=FindingLevel.ERROR)],
            )

        msg = f"{len(findings)} dead code issue(s) found"
        return self._create_result(
            status=CheckStatus.FAILED,
            duration=duration,
            output=result.output,
            error=msg,
            fix_suggestion=(
                "Remove unused exports/files or add consumers. "
                "For tooling entry points (jest configs, .detoxrc.js, scripts/), "
                "add them to ignore_patterns via: "
                "sm config laziness:dead-code.js set ignore_patterns "
                "['<glob>,...']. "
                "For deps used via config (not imports), use ignore_dependencies. "
                "Re-check: sm swab -g laziness:dead-code.js --verbose"
            ),
            findings=findings,
        )

    def _write_temp_knip_config(
        self,
        project_root: str,
        ignore_patterns: List[str],
        ignore_deps: List[str],
    ) -> str:
        """Write _sm_knip.json and return its path.

        Merges ignore fields into any existing parseable JSON knip config so
        entry points and plugins are preserved. TS/JS configs are skipped
        (not safely parseable); in that case the user should use knip_config.
        """
        cfg = self._load_repo_knip_config(project_root)
        if ignore_patterns:
            existing = cfg.get("ignore", [])
            cfg["ignore"] = existing + [p for p in ignore_patterns if p not in existing]
        if ignore_deps:
            existing_deps = cfg.get("ignoreDependencies", [])
            cfg["ignoreDependencies"] = existing_deps + [
                d for d in ignore_deps if d not in existing_deps
            ]
        path = os.path.join(project_root, "_sm_knip.json")
        with open(path, "w") as f:
            json.dump(cfg, f)
        return path

    def _load_repo_knip_config(self, project_root: str) -> Dict[str, Any]:
        """Return parsed contents of the repo's knip config, or {} if none found.

        Handles knip.json and knip.jsonc (stripping // line comments so typical
        JSONC files parse correctly). TS/JS configs are skipped.
        """
        for filename in ["knip.json", "knip.jsonc", ".knip.json", ".knip.jsonc"]:
            cfg_path = os.path.join(project_root, filename)
            if not os.path.exists(cfg_path):
                continue
            try:
                with open(cfg_path) as f:
                    text = f.read()
                # knip configs are JSONC (comments + trailing commas); parse
                # with the shared string-aware stripper.
                parsed: Any = loads_jsonc(text)
                if isinstance(parsed, dict):
                    return cast(Dict[str, Any], parsed)
            except (json.JSONDecodeError, OSError):
                pass
        return {}

    def _parse_knip_output(self, stdout: str) -> List[Finding]:
        """Parse knip --reporter json output into Finding objects.

        Handles both legacy bare-array format (knip <5) and the
        {"issues": [...]} envelope format used by knip 5+/6+.
        """
        if not stdout.strip():
            return []

        try:
            raw: Any = json.loads(stdout)
        except (json.JSONDecodeError, ValueError):
            return []

        # knip 5+/6+ wraps the array: {"issues": [...]}
        if isinstance(raw, dict):
            raw = cast(Dict[str, Any], raw).get("issues") or []

        if not isinstance(raw, list):
            return []

        findings: List[Finding] = []
        raw_entry: Any
        for raw_entry in cast(List[Any], raw):
            if not isinstance(raw_entry, dict):
                continue
            findings.extend(_findings_for_file(cast(Dict[str, Any], raw_entry)))
        return findings


def _findings_for_file(file_entry: Dict[str, Any]) -> List[Finding]:
    """Every issue knip lists for one file, whatever kind it is.

    knip adds kinds and changes their shape between majors, and it runs
    unpinned. A kind without a label here is reported under knip's own name: an
    issue left out reads as a crash, or not at all.
    """
    filepath = str(file_entry.get("file") or "")
    # ``true`` before knip 6, a list naming the file since.
    if file_entry.get("files"):
        return [_finding(f"Unused file: {filepath}", filepath, {})]
    return [
        _finding(
            f"{_LABELS.get(kind, kind)}: {parent}{symbol.get('name') or ''}",
            filepath,
            symbol,
        )
        for kind, value in file_entry.items()
        for parent, symbol in _symbols(value)
    ]


def _symbols(value: Any, parent: str = "") -> Iterator[Tuple[str, Dict[str, Any]]]:
    """Each symbol in *value*, with the prefix that says what it belongs to.

    Symbols come in a list, in a list of groups (duplicates), or in a mapping
    from the enum or class they are in, which newer versions put in the symbol.
    """
    if isinstance(value, list):
        for item in cast(List[Any], value):
            if isinstance(item, dict):
                symbol = cast(Dict[str, Any], item)
                owner = symbol.get("namespace")
                yield (f"{owner}." if owner else parent), symbol
            else:
                yield from _symbols(item, parent)
    elif isinstance(value, dict):
        for name, members in cast(Dict[str, Any], value).items():
            yield from _symbols(members, f"{name}.")


def _finding(message: str, filepath: str, symbol: Dict[str, Any]) -> Finding:
    return Finding(
        message=message,
        level=FindingLevel.WARNING,
        file=filepath,
        line=symbol.get("line"),
        column=symbol.get("col"),
    )
