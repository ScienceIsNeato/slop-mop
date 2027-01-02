"""Tell a gate pointed at code it cannot check from one that is simply irrelevant.

A repo without Dart does not need to hear that the Dart gates did not run. But
when the config points a gate at ``web/`` and the gate finds nothing it can work
with, skipping it silently reads as "web/ was checked" (#381).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, cast

from slopmop.checks.base import NAMING_KEYS, BaseCheck, iter_project_files
from slopmop.core.gate_config import GateRef
from slopmop.core.result import CheckResult, CheckStatus, Finding, FindingLevel
from slopmop.utils import as_str_list, normalize_path_filter, path_in_scope

#: Path segments that leave nothing out. ``.*`` is not one: it is hidden files.
_EVERYTHING = {"", ".", "*", "**", "*.*"}


def _named_for_gate(
    check: BaseCheck, project_root: str, config: Mapping[str, Any]
) -> List[str]:
    """Existing paths the gate's own config entry points it at.

    Read from the raw config, because ``check.config`` also carries the scope of
    its category: that covers gates for every language, and says nothing about
    this one. A scope that includes the repo root is not pointing anywhere.
    """
    ref = GateRef.parse(check.full_name)
    entry: Any = config
    for key in (ref.category, "gates", ref.gate):
        entry = (
            cast(Dict[str, Any], entry).get(key) if isinstance(entry, dict) else None
        )
    if not isinstance(entry, dict):
        return []
    settings = cast(Dict[str, Any], entry)
    named = [
        normalize_path_filter(value)
        for key in NAMING_KEYS
        for value in as_str_list(settings.get(key))
    ]
    if any(set(path.split("/")) <= _EVERYTHING for path in named):
        return []
    return [path for path in named if _names_something(path, project_root)]


def _names_something(path: str, project_root: str) -> bool:
    if (Path(project_root) / path).exists():
        return True
    return any(ch in path for ch in "*?[") and any(
        path_in_scope(file.relative_to(project_root), [path])
        for file in iter_project_files(project_root, named_dirs=[path])
    )


def cannot_check_named_scope(
    check: BaseCheck, project_root: str, config: Mapping[str, Any], reason: str
) -> Optional[CheckResult]:
    """A failure for a gate aimed at code it cannot check, otherwise ``None``."""
    named = _named_for_gate(check, project_root, config)
    if not named:
        return None
    message = f"Enabled for {', '.join(named)}, but not applicable: {reason}"
    return CheckResult(
        name=check.full_name,
        status=CheckStatus.FAILED,
        duration=0,
        output=message,
        error=message,
        fix_suggestion=(
            "Give the gate what it is missing. If it should not cover this code, "
            f"remove its path setting or run: sm config --disable {check.full_name}"
        ),
        findings=[Finding(message=message, level=FindingLevel.ERROR)],
    )
