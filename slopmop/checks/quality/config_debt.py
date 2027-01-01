"""Config debt detection — surfaces stale or disabled config.

LLM agents commonly adjust configuration to make gates pass rather than
fixing the underlying issues, or run ``sm init`` once and never revisit
the config as the project evolves.  This check audits the current
``.sb_config.json`` for two classes of configuration debt:

1. **Stale applicability** — Language-specific gates (``*.py``, ``*.js``)
   are disabled but the project now contains markers for that language.
   This typically happens when ``sm init`` ran before the language was
   added.

2. **Disabled gates** — Gates explicitly turned off via
   ``sm config --disable`` (the top-level ``disabled_gates`` list).
   Disabling is legitimate short-term, but the intent should be to
   re-enable once the underlying debt is addressed.

The check always returns WARNED (never FAILED).  Its purpose is to
nudge toward addressing config debt over time, not to block work.
"""

import json
import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, cast

from slopmop.checks.base import (
    BaseCheck,
    CheckRole,
    Flaw,
    GateCategory,
    RemediationChurn,
    ToolContext,
)
from slopmop.checks.mixins import has_python_source_files
from slopmop.core.gate_config import is_gate_enabled
from slopmop.core.result import CheckResult, CheckStatus, Finding, FindingLevel

logger = logging.getLogger(__name__)
_PYTHON_CONFIG_DEBT_MAX_DEPTH = 4

CONFIG_FILE = ".sb_config.json"

# Gate-name suffixes that imply a specific language.
_LANGUAGE_SUFFIXES: Dict[str, str] = {
    ".py": "python",
    ".js": "javascript",
    ".dart": "dart",
}


def _has_python_markers(root: Path) -> bool:
    """Quick check for whether Python gates should matter in this repo."""
    for marker in ("setup.py", "pyproject.toml", "Pipfile"):
        if (root / marker).exists():
            return True
    if not (root / "requirements.txt").exists():
        return False
    return has_python_source_files(root, max_depth=_PYTHON_CONFIG_DEBT_MAX_DEPTH)


def _has_javascript_markers(root: Path) -> bool:
    """Quick check for JavaScript/TypeScript project markers."""
    for marker in ("package.json", "tsconfig.json"):
        if (root / marker).exists():
            return True
    return False


def _has_dart_markers(root: Path) -> bool:
    """Quick check for Dart/Flutter project markers."""
    return (root / "pubspec.yaml").exists()


_LANGUAGE_DETECTORS: Dict[str, Callable[[Path], bool]] = {
    "python": _has_python_markers,
    "javascript": _has_javascript_markers,
    "dart": _has_dart_markers,
}


# ── Public helpers (exposed for testing) ──────────────────────────────


def _would_run(full_name: str, config: Dict[str, Any], root: Path) -> bool:
    """Whether enabling the gate would make it check anything in this repo.

    Errs towards True: an unknown gate or a failed probe is still reported.
    """
    from slopmop.checks import ensure_checks_registered
    from slopmop.core.registry import get_registry

    ensure_checks_registered()
    try:
        check = get_registry().get_check(full_name, config)
        return check is None or check.is_applicable(str(root))
    except Exception:  # noqa: BLE001 — a broken probe must not hide the debt
        return True


def check_stale_applicability(
    root: Path,
    config: Dict[str, Any],
    explicitly_disabled: Set[str],
) -> List[str]:
    """Detect language gates disabled in config but applicable to project.

    Returns one finding per language, not per gate, to keep output
    concise.  Gates already in *explicitly_disabled* are skipped
    because they are reported separately.  So are gates that could not run
    here even if enabled: type-blindness.js without a tsconfig is off because
    there is nothing for it to read, which no setting can clear (#400).
    """
    # Detect which languages the project currently has
    detected: Set[str] = {
        lang for lang, detector in _LANGUAGE_DETECTORS.items() if detector(root)
    }
    if not detected:
        return []

    # Walk flaw-based categories in config
    flaw_keys = {cat.key for cat in GateCategory}
    stale_by_lang: Dict[str, List[str]] = {}
    categories_off: Set[str] = set()

    for cat_key in flaw_keys:
        cat_val_raw = config.get(cat_key)
        if not isinstance(cat_val_raw, dict):
            continue
        cat_val: Dict[str, Any] = cast(Dict[str, Any], cat_val_raw)

        cat_enabled = cat_val.get("enabled") is not False
        gates_raw = cat_val.get("gates", {})
        if not isinstance(gates_raw, dict):
            continue
        gates: Dict[str, Any] = cast(Dict[str, Any], gates_raw)

        for gate_name, gate_cfg_raw in gates.items():
            if not isinstance(gate_cfg_raw, dict):
                continue

            full_name = f"{cat_key}:{gate_name}"

            # Skip gates already in disabled_gates list (handled separately)
            if full_name in explicitly_disabled:
                continue

            # Ask the rule the executor uses. A second copy here read a missing
            # "enabled" as off, and warned about gates that were running.
            if is_gate_enabled(config, full_name):
                continue  # Gate is active — no debt

            # Does it match a language present in the project?
            for suffix, lang in _LANGUAGE_SUFFIXES.items():
                if (
                    gate_name.endswith(suffix)
                    and lang in detected
                    and _would_run(full_name, config, root)
                ):
                    stale_by_lang.setdefault(lang, []).append(full_name)
                    if not cat_enabled:
                        categories_off.add(cat_key)
                    break

    findings: List[str] = []
    for lang in sorted(stale_by_lang):
        lang_gates = stale_by_lang[lang]
        names = ", ".join(sorted(lang_gates))
        # A gate stays off while its category is, whatever its own flag says.
        off = sorted(categories_off & {g.split(":")[0] for g in lang_gates})
        first = f'set "enabled": true on {", ".join(off)}, then ' if off else ""
        findings.append(
            f"{len(lang_gates)} {lang} gate(s) disabled but {lang} "
            f"code detected — {first}turn on with: sm config --enable <gate> ({names})"
        )
    return findings


def check_disabled_gates(explicitly_disabled: Set[str]) -> List[str]:
    """Report gates in the disabled_gates top-level list."""
    if not explicitly_disabled:
        return []
    return [
        f"{g}: explicitly disabled — consider re-enabling"
        for g in sorted(explicitly_disabled)
    ]


# ── Check class ───────────────────────────────────────────────────────


class ConfigDebtCheck(BaseCheck):
    """Config debt detection — surfaces stale or disabled config.

    Detects two forms of configuration debt:

    1. **Stale applicability** — Language-specific gates (``py-*``,
       ``js-*``) disabled but the project now has that language.
    2. **Disabled gates** — Gates in the ``disabled_gates`` top-level
       list (set via ``sm config --disable``).

    Always returns WARNED (never FAILED) — this is a nudge, not a
    blocker.

    Re-check:
      sm swab -g laziness:silenced-gates
    """

    role = CheckRole.DIAGNOSTIC
    tool_context = ToolContext.PURE
    remediation_churn = RemediationChurn.DOWNSTREAM_CHANGES_LIKELY

    @property
    def name(self) -> str:
        return "silenced-gates"

    @property
    def display_name(self) -> str:
        return "🧹 Config Debt"

    @property
    def gate_description(self) -> str:
        return "🔇 Detects disabled gates when language tooling exists"

    @property
    def category(self) -> GateCategory:
        return GateCategory.LAZINESS

    @property
    def flaw(self) -> Flaw:
        return Flaw.LAZINESS

    def is_applicable(self, project_root: str) -> bool:
        """Applicable whenever a config file exists."""
        return (Path(project_root) / CONFIG_FILE).exists()

    def skip_reason(self, project_root: str) -> str:
        return "No .sb_config.json found"

    def run(self, project_root: str) -> CheckResult:
        start = time.time()
        root = Path(project_root)

        config = _load_config_json(root)
        if config is None:
            return self._create_result(
                status=CheckStatus.PASSED,
                duration=time.time() - start,
                output="Could not parse config — skipping debt check",
            )

        # Collect disabled_gates first so stale-applicability can skip them
        disabled_val: object = config.get("disabled_gates")
        explicitly_disabled: Set[str] = (
            {str(item) for item in cast(List[object], disabled_val)}
            if isinstance(disabled_val, list)
            else set()
        )

        findings: List[str] = []
        findings.extend(check_stale_applicability(root, config, explicitly_disabled))
        findings.extend(check_disabled_gates(explicitly_disabled))

        duration = time.time() - start

        if not findings:
            return self._create_result(
                status=CheckStatus.PASSED,
                duration=duration,
                output="Config is healthy — no debt detected",
            )

        lines = [f"{len(findings)} config debt item(s):"]
        for f in findings:
            lines.append(f"  • {f}")

        return self._create_result(
            status=CheckStatus.WARNED,
            duration=duration,
            output="\n".join(lines),
            error=f"{len(findings)} config debt item(s)",
            findings=[
                Finding(
                    message=item,
                    file=CONFIG_FILE,
                    level=FindingLevel.WARNING,
                )
                for item in findings
            ],
        )


def _load_config_json(root: Path) -> Optional[Dict[str, Any]]:
    """Load .sb_config.json from project root."""
    try:
        return json.loads((root / CONFIG_FILE).read_text())
    except (json.JSONDecodeError, OSError):
        return None
