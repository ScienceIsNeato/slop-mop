"""Init command for slop-mop CLI.

Handles interactive and non-interactive project setup.
"""

import argparse
import copy
import json
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, cast

from slopmop import __version__
from slopmop.checks.base import (
    SCOPE_EXCLUDED_DIRS,
    SOURCE_EXTENSIONS,
    git_project_files,
    normalized_named_dirs,
)
from slopmop.cli.config import _as_dict, _deep_merge
from slopmop.cli.detection import detect_project_type
from slopmop.core.cache import named_dirs_in
from slopmop.core.gate_config import GateRef, is_gate_enabled
from slopmop.doctor.sm_env import load_repo_config

# Of the folders skipped by default, the ones people also keep source in.
_MAYBE_SOURCE_DIRS = frozenset({"dist", "build", "logs"})


def _as_list(value: Any) -> list[Any]:
    if isinstance(value, list):
        return cast(list[Any], value)
    return []


def prompt_user(question: str, default: str = "") -> str:
    """Prompt user for input with optional default."""
    if default:
        prompt = f"{question} [{default}]: "
    else:
        prompt = f"{question}: "
    response = input(prompt).strip()
    return response if response else default


def prompt_yes_no(question: str, default: bool = True) -> bool:
    """Prompt user for yes/no with default."""
    default_str = "Y/n" if default else "y/N"
    response = input(f"{question} [{default_str}]: ").strip().lower()
    if not response:
        return default
    return response in ("y", "yes", "1", "true")


def _print_detection_results(detected: Dict[str, Any]) -> None:
    """Print project detection results."""
    detected_languages = [
        label
        for label, enabled in [
            ("Python", detected["has_python"]),
            ("JavaScript", detected["has_javascript"]),
            ("Dart/Flutter", detected.get("has_dart", False)),
            ("Go", detected.get("has_go", False)),
            ("Rust", detected.get("has_rust", False)),
            ("C/C++", detected.get("has_c_cpp", False)),
        ]
        if enabled
    ]

    print()
    print("📊 Detection Results:")
    print("-" * 40)
    print(f"  Python project:      {'✅' if detected['has_python'] else '❌'}")
    print(f"  JavaScript project:  {'✅' if detected['has_javascript'] else '❌'}")
    if detected.get("has_go"):
        print("  Go project:          ✅")
    if detected.get("has_rust"):
        print("  Rust project:        ✅")
    if detected.get("has_c_cpp"):
        print("  C/C++ project:       ✅")
    if detected.get("has_dart"):
        print("  Dart/Flutter project: ✅")
    if detected.get("package_manager") and detected.get("package_manager") != "npm":
        print(f"  Package manager:     {detected['package_manager']}")
    print(f"  Has test directory:  {'✅' if detected['has_tests_dir'] else '❌'}")
    if detected["test_dirs"]:
        print(f"  Test directories:    {', '.join(detected['test_dirs'])}")
    print(f"  Pytest detected:     {'✅' if detected['has_pytest'] else '❌'}")
    print(f"  Jest detected:       {'✅' if detected['has_jest'] else '❌'}")
    if detected.get("language_detector") == "scc":
        print("  Language detector:   scc")
    print()

    # Show tool availability
    if detected.get("missing_tools"):
        print("⚠️  Missing Tools (checks will be disabled):")
        for tool_name, check_name, install_cmd in detected["missing_tools"]:
            print(f"     • {tool_name} → {check_name}")
            print(f"       Install: {install_cmd}")
        print()
        print("   💡 Install everything at once: pipx install slopmop[all]")
        print("   After installing, re-run: sm init")
        print()

    if detected["recommended_gates"]:
        print(f"  Recommended gates:   {', '.join(detected['recommended_gates'])}")
    if len(detected_languages) > 1:
        print()
        print(
            "  Mixed repo note: built-in gates run from the repo root. "
            "If one service needs its own venv, compose stack, or bootstrap "
            "wrapper, keep that setup in a custom gate or repo script."
        )
    print()


def _build_non_interactive_config(
    detected: Dict[str, Any], preconfig: Dict[str, Any]
) -> Dict[str, Any]:
    """Build config using detected defaults and preconfig."""
    config: Dict[str, Any] = {
        "project_type": (
            "python"
            if detected["has_python"]
            else (
                "javascript"
                if detected["has_javascript"]
                else "dart" if detected.get("has_dart") else "mixed"
            )
        ),
        "test_dirs": preconfig.get("test_dirs", detected["test_dirs"]),
        "disabled_gates": preconfig.get("disabled_gates", []),
        "enabled_gates": preconfig.get("enabled_gates", detected["recommended_gates"]),
    }
    print("🤖 Non-interactive mode: using detected defaults")
    return config


def _build_interactive_config(
    detected: Dict[str, Any], preconfig: Dict[str, Any]
) -> Dict[str, Any]:
    """Build config via interactive prompts."""
    print("📝 Configuration (press Enter for defaults)")
    print("-" * 40)

    config: Dict[str, Any] = {}

    # Test directories
    default_test_dirs = preconfig.get("test_dirs", detected["test_dirs"])
    test_dirs_str = prompt_user(
        "Test directories (comma-separated)",
        ",".join(default_test_dirs) if default_test_dirs else "tests",
    )
    config["test_dirs"] = [d.strip() for d in test_dirs_str.split(",") if d.strip()]

    # Ask about specific gates to disable
    config["disabled_gates"] = preconfig.get("disabled_gates", [])

    if detected["has_python"]:
        if not prompt_yes_no("Enable Python security scanning", True):
            config["disabled_gates"].extend(
                ["myopia:vulnerability-blindness.py", "myopia:dependency-risk.py"]
            )
        if not prompt_yes_no("Enable code complexity checks", True):
            config["disabled_gates"].append("laziness:complexity-creep.py")

    if detected["has_javascript"]:
        if not prompt_yes_no("Enable JavaScript linting", True):
            config["disabled_gates"].append("laziness:sloppy-formatting.js")

    # Coverage threshold
    default_threshold = preconfig.get("coverage_threshold", 80)
    threshold_str = prompt_user(
        "Minimum coverage threshold (%)", str(default_threshold)
    )
    try:
        config["coverage_threshold"] = int(threshold_str)
    except ValueError:
        config["coverage_threshold"] = 80

    print()
    return config


def _disable_non_applicable(
    base_config: Dict[str, Any], detected: Dict[str, Any]
) -> None:
    """Disable gates that don't apply to this project.

    The config is organized by flaw category (overconfidence, laziness, etc.),
    not by language. When a project doesn't have Python or JavaScript, we
    disable the language-specific gates within each category rather than
    disabling whole categories.

    Gate names use a suffix convention to indicate language specificity:
      .py  → Python-specific gate
      .js  → JavaScript-specific gate
      .dart → Dart-specific gate

    Cross-cutting gates (e.g. security scanners that check multiple
    languages) are excluded from suffix-based disabling — they rely
    on their own ``is_applicable`` to determine relevance at runtime.
    """
    # Gate-name suffixes that indicate language specificity
    py_suffix = ".py"
    js_suffix = ".js"
    dart_suffix = ".dart"

    # Cross-cutting gates whose is_applicable checks for Python *or* JS/TS.
    # These must NOT be disabled by suffix alone — a JS-only project still
    # benefits from semgrep, detect-secrets, and bandit JS rules.
    cross_cutting_gates = {
        "vulnerability-blindness.py",
        "dependency-risk.py",
    }

    for category_key in list(base_config.keys()):
        section = base_config.get(category_key)
        if not isinstance(section, dict) or "gates" not in section:
            continue

        section = cast(Dict[str, Any], section)
        gates_any = section.get("gates", {})
        if not isinstance(gates_any, dict):
            continue
        gates = cast(Dict[str, Any], gates_any)
        for gate_name, gate_config in gates.items():
            if not isinstance(gate_config, dict):
                continue

            # Skip cross-cutting gates — they handle applicability themselves
            if gate_name in cross_cutting_gates:
                continue

            # Disable Python-specific gates if no Python detected
            if not detected["has_python"] and gate_name.endswith(py_suffix):
                gate_config["enabled"] = False

            # Disable JavaScript-specific gates if no JavaScript detected
            if not detected["has_javascript"] and gate_name.endswith(js_suffix):
                gate_config["enabled"] = False

            # Disable Dart-specific gates if no Dart detected
            if not detected.get("has_dart") and gate_name.endswith(dart_suffix):
                gate_config["enabled"] = False

    # Record the detected test dirs once, at the project level, where every
    # gate that reads test_dirs inherits it (_PROJECT_INHERITED_KEYS in
    # core/registry.py). This used to write only into untested-code.py, which
    # left coverage-gaps.py, just-this-once.py and bogus-tests.py falling back
    # to their own ["tests"] default: on a repo laid out with test/ those three
    # searched a directory that does not exist, found nothing, skipped, and
    # reported a pass (#383). Writing it per-gate would also have to be
    # repeated for every future gate that reads the key, so it goes at the top.
    if detected["has_python"] and detected["test_dirs"]:
        base_config["test_dirs"] = detected["test_dirs"]


def _apply_user_config(base_config: Dict[str, Any], config: Dict[str, Any]) -> None:
    """Apply user config overrides to base config."""
    # Apply disabled gates — format is "category:gate" (e.g. "myopia:vulnerability-blindness.py")
    for gate_full_name in _as_list(config.get("disabled_gates", [])):
        if not isinstance(gate_full_name, str):
            continue
        if ":" in gate_full_name:
            _ref = GateRef.parse(gate_full_name)
            category, gate = _ref.category, _ref.gate
            section = _as_dict(base_config.get(category))
            if section is None:
                continue
            gates = _as_dict(section.get("gates"))
            if gates is None:
                continue
            gate_cfg = _as_dict(gates.get(gate))
            if gate_cfg is not None:
                gate_cfg["enabled"] = False

    # Apply coverage threshold across all categories that have coverage gates
    if "coverage_threshold" in config:
        for cat_key in base_config:
            section = _as_dict(base_config.get(cat_key))
            if section is None:
                continue
            cat_gates = _as_dict(section.get("gates"))
            if cat_gates is None:
                continue
            for gate_name, gate_config in cat_gates.items():
                gate_cfg = _as_dict(gate_config)
                if gate_cfg is not None and "coverage" in gate_name:
                    if "threshold" in gate_cfg:
                        gate_cfg["threshold"] = config["coverage_threshold"]


def _disable_checks_with_missing_tools(
    base_config: Dict[str, Any], detected: Dict[str, Any]
) -> None:
    """Disable checks whose required tools are missing.

    This prevents ERROR status from missing tools - if the tool isn't
    available, the check is disabled rather than failing.
    """
    empty_list: list[Any] = []
    missing_tools = _as_list(detected.get("missing_tools", empty_list))
    if not missing_tools:
        return

    for entry_any in missing_tools:
        check_name_raw: Any
        if isinstance(entry_any, list):
            entry_list = cast(list[Any], entry_any)
            if len(entry_list) != 3:
                continue
            check_name_raw = entry_list[1]
        elif isinstance(entry_any, tuple):
            entry_tuple = cast(tuple[Any, ...], entry_any)
            if len(entry_tuple) != 3:
                continue
            check_name_raw = entry_tuple[1]
        else:
            continue
        if not isinstance(check_name_raw, str):
            continue
        check_name: str = check_name_raw
        # Parse check name: "laziness:dead-code.py" -> category="laziness", gate="dead-code.py"
        if ":" not in check_name:
            continue
        _ref = GateRef.parse(check_name)
        category, gate = _ref.category, _ref.gate

        section = _as_dict(base_config.get(category))
        if section is None:
            continue
        gates = _as_dict(section.get("gates"))
        if gates is None:
            continue
        gate_cfg = _as_dict(gates.get(gate))
        if gate_cfg is not None:
            gate_cfg["enabled"] = False


def _set_bogus_tests_defaults(
    base_config: Dict[str, Any], detected: Dict[str, Any]
) -> None:
    """Set sensible defaults for the bogus-tests.py gate.

    Defaults ``min_test_statements`` to 1 — catches only the most
    egregious stubs (single return/print statement, no assertions)
    while avoiding false positives in short tests that rely on
    framework-level assertion mechanisms (for example Playwright
    ``expect()`` or ``pytest.raises``) rather than explicit ``assert``
    statements.
    """
    if not detected["has_python"]:
        return

    deceptiveness = _as_dict(base_config.get("deceptiveness"))
    if deceptiveness is None:
        return
    gates = _as_dict(deceptiveness.get("gates"))
    if gates is None:
        return
    bogus_cfg = _as_dict(gates.get("bogus-tests.py"))
    if bogus_cfg is None or not bool(bogus_cfg.get("enabled", False)):
        return

    bogus_cfg["min_test_statements"] = 1


def _disable_non_applicable_by_applicability(
    base_config: Dict[str, Any], project_root: Path
) -> None:
    """Disable any built-in gate that is not applicable to this repo.

    This is the final applicability guard after suffix-based language pruning.
    It keeps init defaults aligned with "only enable checks that can run now."
    """
    from slopmop.checks import ensure_checks_registered
    from slopmop.core.registry import get_registry

    ensure_checks_registered()
    registry = get_registry()

    check_names: list[str] = []
    for full_name_any in registry.list_checks():
        if isinstance(full_name_any, str):
            check_names.append(full_name_any)

    for full_name in check_names:
        check = registry.get_check(full_name, base_config)
        if check is None:
            continue
        if check.is_applicable(str(project_root)):
            continue
        if ":" not in full_name:
            continue
        _ref = GateRef.parse(full_name)
        category, gate_name = _ref.category, _ref.gate
        section = _as_dict(base_config.get(category))
        if section is None:
            continue
        gates = _as_dict(section.get("gates"))
        if gates is None:
            continue
        gate_cfg = _as_dict(gates.get(gate_name))
        if gate_cfg is not None:
            gate_cfg["enabled"] = False


def _is_unset_config_value(value: Any) -> bool:
    """Return True when a discovered init value should fill this slot."""
    return value is None or value == "" or value == []


def _detect_exclude_paths(project_root: Path) -> List[str]:
    """Detect project-specific directories that should be excluded from all gates."""
    exclude: List[str] = []

    candidates = [
        ("Pods", [project_root / "Podfile", project_root / "Pods"]),
        ("vendor", [project_root / "go.mod", project_root / "vendor"]),
        ("target", [project_root / "Cargo.toml", project_root / "target"]),
        ("local", [project_root / "local"]),
    ]

    for dir_name, signals in candidates:
        if dir_name in SCOPE_EXCLUDED_DIRS:
            continue
        if any(p.exists() for p in signals):
            exclude.append(dir_name)

    return exclude


def _field_default(check: Any, key: str) -> Any:
    """Return the declared default for a gate config field, if any."""
    for field in check.get_full_config_schema():
        if field.name == key:
            return field.default
    return None


def _apply_gate_init_config(base_config: Dict[str, Any], project_root: Path) -> None:
    """Let each gate contribute its own init-time config discovery.

    `sm init` orchestrates; gates own the file lookup details they understand.
    Discovered values are defaults only — existing non-empty values win.
    """
    from slopmop.checks import ensure_checks_registered
    from slopmop.core.registry import get_registry

    ensure_checks_registered()
    registry = get_registry()

    for full_name_any in registry.list_checks():
        if not isinstance(full_name_any, str) or ":" not in full_name_any:
            continue
        full_name = full_name_any
        _ref = GateRef.parse(full_name)
        category, gate_name = _ref.category, _ref.gate

        section = _as_dict(base_config.get(category))
        if section is None:
            continue
        gates = _as_dict(section.get("gates"))
        if gates is None:
            continue
        gate_cfg = _as_dict(gates.get(gate_name))
        if gate_cfg is None or not bool(gate_cfg.get("enabled", False)):
            continue

        check = registry.get_check(full_name, base_config)
        if check is None:
            continue

        discovered = check.init_config(str(project_root))
        for key, value in discovered.items():
            current_value = gate_cfg.get(key)
            default_value = _field_default(check, key)
            if (
                key not in gate_cfg
                or _is_unset_config_value(current_value)
                or current_value == default_value
            ):
                gate_cfg[key] = value
                if value == "":
                    print(
                        f"ℹ️  {full_name}: {key} left unset, because this "
                        "project's runner has no command that can be guessed. Set "
                        f"it with: sm config --set {full_name} {key} '<command>'"
                    )


def _print_default_skipped_source(project_root: Path) -> None:
    """Say so when a folder every gate skips by default holds the repo's code.

    ``dist`` is assumed to be build output. When someone keeps hand-written
    source there, every gate passed without reading it and nothing said why
    (#393). git's view is used, so ignored build output is never mentioned.
    """
    named = normalized_named_dirs(named_dirs_in(load_repo_config(project_root)))
    counts: Dict[str, int] = {}
    for name in git_project_files(str(project_root), set(SOURCE_EXTENSIONS)) or []:
        parts = Path(name).parts[:-1]
        for index, part in enumerate(parts):
            if part in SCOPE_EXCLUDED_DIRS:
                if part in _MAYBE_SOURCE_DIRS:
                    folder = "/".join(parts[: index + 1])
                    counts[folder] = counts.get(folder, 0) + 1
                break
    for folder, count in sorted(counts.items()):
        if folder in named:
            continue
        print(
            f"⚠️  {folder}/ skipped: {count} source file(s) in git. Gates assume it "
            "is build output. If you write that code by hand, add "
            f'"include_paths": ["{folder}"] to a category in .sb_config.json.'
        )


def _print_next_steps(config: Dict[str, Any]) -> None:
    """Print next steps after setup completion."""
    print()
    print("🚀 Setup Complete!")
    print("=" * 60)
    print()
    print("Next steps:")
    print("  1. Review the report card below to see where the repo stands")
    print("  2. Disable any gates you're not ready for: sm config --disable <gate>")
    print("  3. Run 'sm swab' and fix what fails")
    print("  4. Gradually enable more gates and tighten thresholds over time")
    print(
        "  5. If you add a new language later, re-run 'sm init' to enable newly applicable gates"
    )
    print()
    print("Quick reference:")
    print("  sm swab              # Fast pre-commit validation")
    print("  sm scour             # Full PR validation")
    print("  sm status            # Full report card (no fail-fast)")
    print("  sm config --show     # View current gate settings")
    print()


def _strip_unknown_gates(config: Dict[str, Any]) -> Dict[str, Any]:
    """Remove gate keys from existing config that are not in the current registry.

    Stale gate names survive version upgrades because _deep_merge is overlay-wins.
    Filtering them out before the merge lets the fresh template win for removed gates.

    Three locations are cleaned:
    - Nested  {category: {gates: {gate_name: ...}}}  sections
    - Flat top-level  "category:gate"  keys
    - Entries in the  disabled_gates  list
    """
    from slopmop.checks import ensure_checks_registered
    from slopmop.core.registry import get_registry

    ensure_checks_registered()
    known_names = set(get_registry().list_checks())

    # Also preserve custom gate names defined in this config so user-disabled
    # custom gates aren't silently re-enabled.
    custom_gates_raw = config.get("custom_gates", [])
    if isinstance(custom_gates_raw, list):
        for gate_def_raw in cast(list[Any], custom_gates_raw):
            gate_def = cast(Dict[str, Any], gate_def_raw)
            if isinstance(gate_def_raw, dict) and isinstance(gate_def.get("name"), str):
                known_names.add(str(gate_def["name"]))

    result: Dict[str, Any] = {}
    for section_key, section_val in config.items():
        # Flat top-level "category:gate" keys — drop if not in registry
        if ":" in section_key and section_key not in known_names:
            continue

        # disabled_gates list — drop entries not in registry
        if section_key == "disabled_gates" and isinstance(section_val, list):
            result[section_key] = [
                entry
                for entry in cast(list[Any], section_val)
                if not isinstance(entry, str) or entry in known_names
            ]
            continue

        # Nested category section with gates dict
        if isinstance(section_val, dict) and "gates" in section_val:
            section_dict = cast(Dict[str, Any], section_val)
            gates = cast(Dict[str, Any], section_dict.get("gates", {}))
            if isinstance(gates, dict):
                filtered_gates: Dict[str, Any] = {
                    str(gate_name): gate_cfg
                    for gate_name, gate_cfg in gates.items()
                    if f"{section_key}:{gate_name}" in known_names
                }
                result[section_key] = {**section_dict, "gates": filtered_gates}
                continue

        result[section_key] = section_val
    return result


def _write_config(
    config_file: Path,
    project_root: Path,
    base_config: Dict[str, Any],
    detected: Dict[str, Any],
    config: Dict[str, Any],
) -> None:
    """Build final config, merge with existing, and write to disk."""
    from slopmop.utils.generate_base_config import backup_config

    def _refresh_suggested_custom_gates(
        merged: Dict[str, Any], suggested: list[dict[str, Any]]
    ) -> None:
        """Refresh auto-suggested custom gates while preserving user custom gates.

        Suggested gates are matched by ``name`` and overwritten with the latest
        generated definition. Existing non-suggested custom gates are preserved.
        """
        if not suggested:
            return

        existing = _as_list(merged.get("custom_gates", []))

        suggested_names = {
            str(g.get("name"))
            for g in suggested
            if isinstance(g, dict) and str(g.get("name", "")).strip()
        }
        refreshed: list[Any] = list(suggested)

        for gate in existing:
            if not isinstance(gate, dict):
                refreshed.append(gate)
                continue
            gate_dict = cast(dict[str, Any], gate)
            name = str(gate_dict.get("name", "")).strip()
            if not name or name not in suggested_names:
                refreshed.append(gate)

        merged["custom_gates"] = refreshed

    # Add suggested custom gates for non-Python/JS languages
    suggested_any = detected.get("suggested_custom_gates", cast(list[Any], []))
    suggested_custom: list[dict[str, Any]] = []
    if isinstance(suggested_any, list):
        suggested_entries = cast(list[Any], suggested_any)
        for gate_any in suggested_entries:
            if isinstance(gate_any, dict):
                suggested_custom.append(cast(dict[str, Any], gate_any))
    if suggested_custom:
        base_config["custom_gates"] = suggested_custom
        print(
            f"🔧 Added {len(suggested_custom)} custom gate(s) for detected language(s)"
        )

    # Merge with existing config if present. Kept in scope so provenance
    # stamping below can honour markers the operator already owns.
    existing_config: Optional[Dict[str, Any]] = None
    reopened: List[str] = []
    if config_file.exists():
        try:
            existing = cast(Dict[str, Any], json.loads(config_file.read_text()))
            # A copy: the merge below shares and edits these nested dicts.
            existing_config = copy.deepcopy(existing)
            backup_path = backup_config(config_file)
            if backup_path:
                print(f"📦 Backed up existing config to: {backup_path}")
            existing_filtered = _strip_unknown_gates(existing)
            reopened = _reopen_init_disables(existing_filtered)
            base_config = _deep_merge(base_config, existing_filtered)
        except json.JSONDecodeError:
            pass

    base_config["slopmop_version"] = __version__

    # Re-apply suggested gates after merge so rerunning init refreshes gate
    # definitions (and still keeps user-defined custom gates intact).
    _refresh_suggested_custom_gates(base_config, suggested_custom)

    # Let gates populate their own init-time config defaults (native config
    # files, baselines, etc.) without centralizing per-gate file hunts here.
    _apply_gate_init_config(base_config, project_root)

    # Some gates apply whenever there is a config file, and init is about to
    # write one. Asked before it existed they said no, so every new repo started
    # with silenced-gates and gate-dodging switched off.
    if not config_file.exists():
        config_file.write_text(json.dumps(base_config, indent=2) + "\n")

    # Decide against the merged config, not the fresh template: whether a gate
    # applies can depend on settings in it, such as a custom tsconfig path.
    _disable_checks_with_missing_tools(base_config, detected)
    _disable_non_applicable_by_applicability(base_config, project_root)

    # Stamp provenance on every gate init turned off, so later tooling can
    # tell "the tool made this call" from "a human made this call". Without
    # it, `sm refit --start` demanded the user justify — with a bug reference
    # — disables that init itself had just written.
    _stamp_auto_disabled_provenance(base_config, config, existing_config)

    config_file.write_text(json.dumps(base_config, indent=2) + "\n")
    print(f"✅ Configuration saved to: {config_file}")
    _print_turned_on([g for g in reopened if is_gate_enabled(base_config, g)])
    _print_next_steps(config)


#: Marker written next to ``enabled: false`` recording who disabled a gate.
#: ``"init"`` means slop-mop's own detection turned it off (no Python found,
#: tool missing, gate not applicable). ``"user"`` means the operator asked for
#: it. No marker means nobody recorded who, which counts as a person. ``sm
#: refit`` only demands justification for a person's choice, and a re-run of
#: ``sm init`` only revisits its own.
DISABLED_BY_KEY = "disabled_by"


def _gate_configs(config: Dict[str, Any]) -> Iterator[tuple[str, Dict[str, Any]]]:
    """Yield ``(full_name, gate_config)`` for each well-formed nested gate."""
    for category, section_any in config.items():
        section = _as_dict(section_any) or {}
        for gate_name, gate_any in (_as_dict(section.get("gates")) or {}).items():
            gate_cfg = _as_dict(gate_any)
            if gate_cfg is not None:
                yield f"{category}:{gate_name}", gate_cfg


def _disabled_gate_names(config: Dict[str, Any]) -> set[str]:
    """Return the gates a person listed under ``disabled_gates``."""
    return {g for g in _as_list(config.get("disabled_gates")) if isinstance(g, str)}


def _reopen_init_disables(existing: Dict[str, Any]) -> List[str]:
    """Forget the disables init itself recorded, so this run decides afresh.

    The merge lets the existing config win, so init's old ``enabled: false``
    used to outlast the reason for it: a gate stayed off after its language or
    tool arrived. Only the ``"init"`` marker qualifies. A gate with any other
    marker, with none, or listed in ``disabled_gates`` was a person's choice.

    Edits ``existing`` in place and returns the names of the reopened gates.
    """
    listed = _disabled_gate_names(existing)
    reopened: List[str] = []
    for full_name, gate_cfg in _gate_configs(existing):
        if (
            gate_cfg.get("enabled") is False
            and gate_cfg.get(DISABLED_BY_KEY) == "init"
            and full_name not in listed
        ):
            del gate_cfg["enabled"]
            del gate_cfg[DISABLED_BY_KEY]
            reopened.append(full_name)
    return reopened


def _print_turned_on(gates: List[str]) -> None:
    """Name the gates this run switched on, and how to switch one back off."""
    if not gates:
        return
    print(f"🔓 Turned on {len(gates)} gate(s) that now apply:")
    for full_name in sorted(gates):
        print(f"     • {full_name}")
    print("   To keep one off: sm config --disable <gate>")


def _stamp_auto_disabled_provenance(
    base_config: Dict[str, Any],
    user_config: Dict[str, Any],
    existing_config: Optional[Dict[str, Any]] = None,
) -> None:
    """Record whether init or the user disabled each disabled gate.

    ``existing_config`` is the config already on disk. A re-run may revisit
    any gate marked ``"init"``, so that marker must never land on a person's
    choice. A gate that was already off without a marker keeps having none:
    who switched it off is unknown, and unknown is treated as a person.
    """
    existing = existing_config or {}
    user_disabled = _disabled_gate_names(user_config) | _disabled_gate_names(existing)
    previously_off = {
        full_name: gate_cfg.get(DISABLED_BY_KEY)
        for full_name, gate_cfg in _gate_configs(existing)
        if gate_cfg.get("enabled") is False
    }

    for full_name, gate_cfg in _gate_configs(base_config):
        if gate_cfg.get("enabled") is not False:
            gate_cfg.pop(DISABLED_BY_KEY, None)
            continue
        marker = previously_off.get(full_name, "init")
        if full_name in user_disabled:
            marker = "user"
        if marker is None:
            gate_cfg.pop(DISABLED_BY_KEY, None)
        else:
            gate_cfg[DISABLED_BY_KEY] = marker


def cmd_init(args: argparse.Namespace) -> int:
    """Handle the init command - interactive project setup."""
    project_root = Path(args.project_root).resolve()

    if not project_root.is_dir():
        print(f"❌ Project root not found: {project_root}")
        return 1

    config_file = project_root / ".sb_config.json"
    setup_config_file = Path(args.config) if args.config else None

    if config_file.exists():
        from slopmop.migrations import migrate_known_config_references

        migrated = migrate_known_config_references(project_root)
        if migrated:
            print(f"🔄 Migrated existing config: {', '.join(migrated)}")

    from slopmop.reporting import print_project_header

    # Load pre-populated config if provided
    preconfig: Dict[str, Any] = {}
    if setup_config_file and setup_config_file.exists():
        try:
            preconfig = json.loads(setup_config_file.read_text())
            print(f"📋 Loaded config from: {setup_config_file}")
        except json.JSONDecodeError:
            print(f"⚠️  Invalid JSON in {setup_config_file}, ignoring")

    # Auto-detect project characteristics
    print("🔍 Detecting project type...")
    detected = detect_project_type(project_root)

    # Auto-detect non-interactive terminal (e.g. AI agent, piped stdin, CI).
    non_interactive = args.non_interactive
    if not non_interactive:
        from slopmop.utils.environment import is_agent_environment

        if not sys.stdin.isatty() or is_agent_environment():
            non_interactive = True
            print(
                "🤖 Non-interactive terminal detected — "
                "using auto-detected defaults.\n"
                "   (To force interactive mode, run from a TTY. "
                "To silence this message, pass --non-interactive.)"
            )

    if non_interactive:
        print("\n🪣 Slop-Mop Setup (non-interactive mode)")
    else:
        print("\n🪣 Slop-Mop Interactive Setup")
    print("=" * 60)
    print_project_header(str(project_root))
    print()
    _print_detection_results(detected)
    _print_default_skipped_source(project_root)

    if non_interactive:
        config = _build_non_interactive_config(detected, preconfig)
    else:
        config = _build_interactive_config(detected, preconfig)

    print("💾 Writing configuration...")

    from slopmop.utils.generate_base_config import (
        generate_template_config,
        write_template_config,
    )

    detected_excludes = _detect_exclude_paths(project_root)

    template_path = write_template_config(project_root, exclude_paths=detected_excludes)
    print(f"📄 Template saved to: {template_path}")

    base_config = generate_template_config(exclude_paths=detected_excludes)
    _disable_non_applicable(base_config, detected)
    _apply_user_config(base_config, config)
    _disable_checks_with_missing_tools(base_config, detected)
    _set_bogus_tests_defaults(base_config, detected)

    _write_config(config_file, project_root, base_config, detected, config)

    # Ensure .slopmop/ is gitignored so ephemeral state is never committed
    from slopmop.utils import ensure_slopmop_gitignored

    if ensure_slopmop_gitignored(project_root):
        print("📝 Added .slopmop/ to .gitignore")

    # Show project dashboard so the user sees current state
    print("─" * 60)

    from slopmop.cli.status import run_status

    run_status(project_root=str(project_root), json_output=False)

    return 0
