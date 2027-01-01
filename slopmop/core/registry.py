"""Check registry for discovering and managing quality gate checks.

The registry maintains a catalog of available checks, enabling dynamic
check discovery and configuration-based selection.
"""

import logging
from functools import lru_cache
from typing import Any, Dict, FrozenSet, List, Optional, Tuple, Type, cast

from slopmop.checks.base import BaseCheck, GateLevel, RemediationChurn
from slopmop.checks.metadata import builtin_reasoning_for_check_class
from slopmop.core.gate_config import GateRef
from slopmop.core.result import CheckDefinition
from slopmop.utils import as_str_list, dedupe_str_list, normalize_path_filter

logger = logging.getLogger(__name__)


@lru_cache(maxsize=None)
def _cached_check_schema_fields(check_class: Type[BaseCheck]) -> Tuple[Any, ...]:
    """Cache the full config schema per check class (schema is static per class)."""
    return tuple(check_class({}).get_full_config_schema())


def _simple_path_filters(values: List[str]) -> List[str]:
    """Return filters that can safely flow into exclude_dirs-style fields."""
    simple: List[str] = []
    for value in values:
        if any(ch in value for ch in "*?[]"):
            continue
        if "/" in value:
            # Nested paths like "vendor/generated" cannot safely flow into
            # exclude_dirs-style fields on checks that use the old
            # `part in excluded_set` pattern (splits on path components).
            continue
        simple.append(value)
    return simple


def _path_pattern_variants(value: str) -> List[str]:
    """Expand one repo-relative filter into ignore-pattern variants."""
    if any(ch in value for ch in "*?[]"):
        return [value]

    variants = [value]
    if "/" in value:
        variants.append(f"{value}/**")
    else:
        variants.extend(
            [
                f"**/{value}",
                f"{value}/**",
                f"**/{value}/**",
            ]
        )
    return dedupe_str_list(variants)


# Settings a category may declare once for every gate beneath it. Scope only:
# a category-wide `threshold` or `enabled` would silently redefine unrelated
# gates, whereas "look at these directories" means the same thing to all of
# them. A gate that names the key itself still wins.
_CATEGORY_INHERITED_KEYS = frozenset(
    {
        "include_dirs",
        "src_dirs",
        "exclude_dirs",
        "extra_exclude_paths",
        "include_paths",
        "test_dirs",
    }
)

# Settings a project may declare once at the top level, for every gate beneath
# every category. Same scoping rule as _CATEGORY_INHERITED_KEYS, one level up:
# only keys that mean the same thing to every gate that reads them.
#
# `test_dirs` is the canonical case — where a repo keeps its tests is a fact
# about the repo, not about a gate. Four gates ask for it and each falls back
# to ["tests"] independently (untested-code.py, coverage-gaps.py,
# just-this-once.py, bogus-tests.py), while `sm init` only ever wrote the
# detected value into untested-code.py. A repo laid out with `test/` therefore
# had the other three look in a directory that does not exist, find nothing,
# skip, and report a pass — the project-level sibling of #357, and the reason
# a gate can be green on a repo it never examined (#383).
_PROJECT_INHERITED_KEYS = frozenset({"test_dirs"})

# Every key that some level above a gate may supply. Config generation must not
# materialize these into a gate's own section: inheritance fills a key only when
# the gate has not named it, so writing the schema default turns "unset" into
# "explicitly set" and no category or project value can ever reach the gate.
# That is how the #357 fix came to pass its tests while doing nothing for any
# repo whose config `sm init` had generated (#388).
INHERITABLE_CONFIG_KEYS = _CATEGORY_INHERITED_KEYS | _PROJECT_INHERITED_KEYS


def _merge_runtime_path_filters(
    check_class: Type[BaseCheck],
    gate_config: Dict[str, Any],
    full_config: Dict[str, Any],
) -> Dict[str, Any]:
    """Merge repo-wide and gate-local runtime excludes into one gate config."""
    merged = gate_config.copy()

    global_paths = as_str_list(full_config.get("_global_exclude_paths"))
    if not global_paths:
        global_paths = as_str_list(full_config.get("exclude_paths"))

    gate_extra = as_str_list(merged.get("extra_exclude_paths"))
    gate_includes = {
        normalize_path_filter(value)
        for value in as_str_list(merged.get("include_paths"))
    }

    effective_paths = [
        normalized
        for normalized in (
            normalize_path_filter(value) for value in global_paths + gate_extra
        )
        if normalized and normalized not in gate_includes
    ]
    effective_paths = dedupe_str_list(effective_paths)
    if not effective_paths:
        return merged

    schema_fields = _cached_check_schema_fields(check_class)
    schema_names = {field.name for field in schema_fields}
    schema_defaults = {field.name: field.default for field in schema_fields}

    def _list_setting(field_name: str) -> List[str]:
        if field_name in merged:
            return as_str_list(merged.get(field_name))
        return as_str_list(schema_defaults.get(field_name))

    if "exclude_dirs" in schema_names:
        merged["exclude_dirs"] = dedupe_str_list(
            _list_setting("exclude_dirs") + _simple_path_filters(effective_paths)
        )

    pattern_values: List[str] = []
    for value in effective_paths:
        pattern_values.extend(_path_pattern_variants(value))
    pattern_values = dedupe_str_list(pattern_values)

    for field_name in ("ignore_patterns", "exclude_patterns"):
        if field_name in schema_names:
            merged[field_name] = dedupe_str_list(
                _list_setting(field_name) + pattern_values
            )

    if "exclude_paths" in schema_names:
        merged["exclude_paths"] = dedupe_str_list(
            _list_setting("exclude_paths") + effective_paths
        )

    return merged


# Built-in remediation order.
# Lower positions are fixed first. This list is the single source of truth for
# intentional built-in ordering; anything omitted falls back to explicit
# per-check priority, then to the churn-band defaults below.
#
# Ordering principle:
# 1. Remove high-risk/security hazards first.
# 2. Fix structural churn before proving correctness on shifting sand.
# 3. Repair deceptive tests before trusting test-derived signals.
# 4. Re-establish correctness proofs (types/tests/coverage).
# 5. Leave polish and low-churn cleanup for the end.
@lru_cache(maxsize=1)
def curated_remediation_order_classes() -> Tuple[Type[BaseCheck], ...]:
    """Return the curated remediation order keyed by check classes."""
    from slopmop.checks.dart import (
        DartBogusTestsCheck,
        DartCoverageCheck,
        DartFormatCheck,
        DartGeneratedArtifactsCheck,
        FlutterAnalyzeCheck,
        FlutterTestsCheck,
    )
    from slopmop.checks.general.interactive_assumptions import (
        InteractiveAssumptionsCheck,
    )
    from slopmop.checks.general.jinja2_templates import TemplateValidationCheck
    from slopmop.checks.javascript.bogus_tests import JavaScriptBogusTestsCheck
    from slopmop.checks.javascript.coverage import JavaScriptCoverageCheck
    from slopmop.checks.javascript.eslint_expect import JavaScriptExpectCheck
    from slopmop.checks.javascript.eslint_quick import FrontendCheck
    from slopmop.checks.javascript.lint_format import JavaScriptLintFormatCheck
    from slopmop.checks.javascript.tests import JavaScriptTestsCheck
    from slopmop.checks.javascript.types import JavaScriptTypesCheck
    from slopmop.checks.pr.comments import PRCommentsCheck
    from slopmop.checks.python.coverage import (
        PythonCoverageCheck,
        PythonDiffCoverageCheck,
    )
    from slopmop.checks.python.lint_format import PythonLintFormatCheck
    from slopmop.checks.python.static_analysis import PythonStaticAnalysisCheck
    from slopmop.checks.python.tests import PythonTestsCheck
    from slopmop.checks.python.type_checking import PythonTypeCheckingCheck
    from slopmop.checks.quality import (
        AmbiguityMinesCheck,
        BogusTestsCheck,
        ComplexityCheck,
        ConfigDebtCheck,
        DeadCodeCheck,
        DebuggerArtifactsCheck,
        GateDodgingCheck,
        LocLockCheck,
        RepeatedCodeCheck,
        StringDuplicationCheck,
    )
    from slopmop.checks.security import SecurityCheck, SecurityLocalCheck

    return (
        SecurityCheck,
        SecurityLocalCheck,
        InteractiveAssumptionsCheck,
        RepeatedCodeCheck,
        AmbiguityMinesCheck,
        DeadCodeCheck,
        StringDuplicationCheck,
        GateDodgingCheck,
        BogusTestsCheck,
        JavaScriptBogusTestsCheck,
        DartBogusTestsCheck,
        JavaScriptExpectCheck,
        PythonStaticAnalysisCheck,
        FlutterAnalyzeCheck,
        PythonTypeCheckingCheck,
        JavaScriptTypesCheck,
        LocLockCheck,
        ComplexityCheck,
        PythonTestsCheck,
        JavaScriptTestsCheck,
        FlutterTestsCheck,
        PythonCoverageCheck,
        JavaScriptCoverageCheck,
        DartCoverageCheck,
        PythonDiffCoverageCheck,
        ConfigDebtCheck,
        PRCommentsCheck,
        FrontendCheck,
        TemplateValidationCheck,
        PythonLintFormatCheck,
        JavaScriptLintFormatCheck,
        DartFormatCheck,
        DartGeneratedArtifactsCheck,
        DebuggerArtifactsCheck,
    )


@lru_cache(maxsize=1)
def curated_remediation_order_names() -> Tuple[str, ...]:
    """Return curated remediation gate names derived from the class order."""
    return tuple(
        check_class({}).full_name for check_class in curated_remediation_order_classes()
    )


@lru_cache(maxsize=1)
def _curated_remediation_priority() -> Dict[Type[BaseCheck], int]:
    return {
        check_class: (index + 1) * 10
        for index, check_class in enumerate(curated_remediation_order_classes())
    }


_DEFAULT_REMEDIATION_PRIORITY_BY_CHURN: Dict[RemediationChurn, int] = {
    RemediationChurn.DOWNSTREAM_CHANGES_VERY_LIKELY: 100,
    RemediationChurn.DOWNSTREAM_CHANGES_LIKELY: 200,
    RemediationChurn.DOWNSTREAM_CHANGES_UNLIKELY: 300,
    RemediationChurn.DOWNSTREAM_CHANGES_VERY_UNLIKELY: 400,
}


class CheckRegistry:
    """Registry for quality gate checks.

    The registry provides:
    - Registration of check classes
    - Check discovery and instantiation
    - Configuration-based filtering
    """

    def __init__(self) -> None:
        """Initialize an empty registry."""
        self._check_classes: Dict[str, Type[BaseCheck]] = {}
        self._definitions: Dict[str, CheckDefinition] = {}

    def register(
        self,
        check_class: Type[BaseCheck],
        definition: Optional[CheckDefinition] = None,
    ) -> None:
        """Register a check class.

        Args:
            check_class: The check class to register
            definition: Optional check definition with metadata
        """
        # Create temporary instance to get name
        temp_instance = check_class({})
        # Use full_name (category:name) for unique registration
        name = temp_instance.full_name

        # Re-registration is expected (idempotent), no warning needed
        self._check_classes[name] = check_class

        if getattr(check_class, "REASONING", None) is None:
            reasoning = builtin_reasoning_for_check_class(check_class)
            if reasoning is not None:
                check_class.REASONING = reasoning

        # Create definition if not provided
        if definition is None:
            definition = CheckDefinition(
                flag=name,
                name=temp_instance.display_name,
                depends_on=temp_instance.depends_on,
                auto_fix=temp_instance.can_auto_fix(),
            )
        self._definitions[name] = definition

        logger.debug(f"Registered check: {name}")

    def get_check(self, name: str, config: Dict[str, Any]) -> Optional[BaseCheck]:
        """Get a single check instance by name.

        Args:
            name: Check name (format: 'category:check-name')
            config: Full configuration dictionary

        Returns:
            Check instance or None if not found
        """
        check_class = self._check_classes.get(name)
        if check_class is None:
            return None

        # Extract gate-specific config from full config
        # Config structure: { "category": { "gates": { "check-name": {...} } } }
        gate_config = self._extract_gate_config(name, config)
        gate_config = _merge_runtime_path_filters(check_class, gate_config, config)
        return check_class(gate_config)

    def _extract_gate_config(
        self, name: str, full_config: Dict[str, Any]
    ) -> Dict[str, Any]:
        """Extract gate-specific config, inheriting category-level scope keys.

        This used to return ``[category]["gates"][gate]`` alone. Anything set
        beside ``gates`` — ``laziness: {include_dirs: [...], gates: {...}}`` —
        was read by nobody and reported by nobody: a silent no-op that looked
        exactly like a working setting. A repo scoping all five categories to
        one package had its whole tree formatted and committed anyway, because
        not one of those five settings reached a gate (#357).

        Project-level values are the same idea one level up (#383): a key in
        ``_PROJECT_INHERITED_KEYS`` set at the top of the config reaches every
        gate that reads it. Resolution runs gate -> category -> project, each
        filling only what the level above left unset, with the gate's own
        hardcoded default last.

        Category and project values are defaults; anything the gate sets wins.
        A scope key that only repeats the gate's built-in default does not
        count as set: ``sm init`` used to write all of them out, and those
        copies hid every value above them (#388). Reading them as unset mends
        every such config at once, with no file rewritten (#391). The cost is
        that a gate cannot opt out of its category's scope with an empty list.

        Args:
            name: Check name in format 'category:check-name'
            full_config: Full configuration dictionary

        Returns:
            Configuration dictionary for the specific gate
        """
        ref = GateRef.parse(name)
        if not ref.is_qualified:
            return {}

        category, gate_name = ref.category, ref.gate

        # Get category config (e.g., python, javascript, security)
        cat_config = full_config.get(category, {})

        # Get gates config
        gates = cat_config.get("gates", {})

        # Get specific gate config
        gate_config = cast(Dict[str, Any], gates.get(gate_name, {})).copy()

        unset = self._inheritable_keys_left_unset(name, gate_config)
        inherited = {
            key: value
            for key, value in cast(Dict[str, Any], cat_config).items()
            if key in _CATEGORY_INHERITED_KEYS & unset
        }
        gate_config.update(inherited)

        # Project level fills what neither the gate nor its category named,
        # so the chain reads gate -> category -> project -> gate's own default.
        project_inherited = {
            key: value
            for key, value in full_config.items()
            if key in _PROJECT_INHERITED_KEYS & unset and key not in inherited
        }
        gate_config.update(project_inherited)

        return gate_config

    def _inheritable_keys_left_unset(
        self, name: str, gate_config: Dict[str, Any]
    ) -> FrozenSet[str]:
        """Scope keys the gate does not name, or names at its own default."""
        check_class = self._check_classes.get(name)
        defaults: Dict[str, Any] = (
            {f.name: f.default for f in _cached_check_schema_fields(check_class)}
            if check_class is not None
            else {}
        )
        return frozenset(
            key
            for key in INHERITABLE_CONFIG_KEYS
            if key not in gate_config
            or (key in defaults and gate_config[key] == defaults[key])
        )

    def get_checks(self, names: List[str], config: Dict[str, Any]) -> List[BaseCheck]:
        """Get check instances by name.

        Args:
            names: List of check names
            config: Configuration dictionary

        Returns:
            List of check instances
        """
        # Remove duplicates while preserving order
        seen: set[str] = set()
        unique_names: List[str] = []
        for name in names:
            if name not in seen:
                seen.add(name)
                unique_names.append(name)

        # Create check instances
        checks: List[BaseCheck] = []
        for name in unique_names:
            check = self.get_check(name, config)
            if check is not None:
                checks.append(check)
            else:
                logger.warning(f"Unknown check: {name}")

        return checks

    def get_definition(self, name: str) -> Optional[CheckDefinition]:
        """Get the definition for a check.

        Args:
            name: Check name

        Returns:
            CheckDefinition or None if not found
        """
        return self._definitions.get(name)

    def list_checks(self) -> List[str]:
        """List all registered check names."""
        return list(self._check_classes.keys())

    @staticmethod
    def _resolved_level(
        check_class: Type[BaseCheck],
        gate_config: Optional[Dict[str, Any]] = None,
    ) -> GateLevel:
        """Return the effective run level after applying config overrides."""
        run_on = (gate_config or {}).get("run_on")
        if isinstance(run_on, str):
            try:
                return GateLevel(run_on)
            except ValueError:
                pass
        return check_class.level

    def get_gate_names_for_level(
        self,
        level: GateLevel,
        config: Optional[Dict[str, Any]] = None,
    ) -> List[str]:
        """Get all registered gate names appropriate for a given level.

        Swab returns only SWAB-level gates.
        Scour returns ALL gates (SWAB + SCOUR) since scour is a superset.

        Args:
            level: The gate level to filter by

        Returns:
            List of gate names (category:check-name format)
        """
        names: List[str] = []
        for name, check_class in self._check_classes.items():
            gate_config = self._extract_gate_config(name, config or {})
            resolved_level = self._resolved_level(check_class, gate_config)
            if level == GateLevel.SCOUR or resolved_level == GateLevel.SWAB:
                names.append(name)
        return names

    def get_applicable_checks(
        self, project_root: str, config: Dict[str, Any]
    ) -> List[BaseCheck]:
        """Get all checks that are applicable to a project.

        Args:
            project_root: Path to project root
            config: Configuration dictionary

        Returns:
            List of applicable check instances
        """
        applicable: List[BaseCheck] = []
        for name, check_class in self._check_classes.items():
            check = check_class(config)
            if check.is_applicable(project_root):
                applicable.append(check)
        return applicable

    def remediation_priority_for_check(self, check: BaseCheck) -> int:
        """Return the fine-grained remediation priority for a check.

        Explicit ``check.remediation_priority`` wins. Otherwise we derive a
        default band from ``check.remediation_churn`` with intentional gaps so
        new explicit priorities can be inserted cleanly.
        """
        curated = _curated_remediation_priority().get(type(check))
        if curated is not None:
            return curated
        explicit = getattr(check, "remediation_priority", None)
        if explicit is not None:
            return int(explicit)
        return _DEFAULT_REMEDIATION_PRIORITY_BY_CHURN[check.remediation_churn]

    def remediation_priority_source_for_check(self, check: BaseCheck) -> str:
        """Return where a check's remediation priority came from."""
        if type(check) in _curated_remediation_priority():
            return "curated"
        if getattr(check, "remediation_priority", None) is not None:
            return "explicit"
        return "churn-default"

    def remediation_sort_key(self, check: BaseCheck) -> Tuple[int, int, str]:
        """Return the canonical remediation ordering key for a check."""
        return (
            1 if getattr(check, "terminal", False) else 0,
            self.remediation_priority_for_check(check),
            check.full_name,
        )

    def remediation_sort_key_for_name(
        self, name: str
    ) -> Optional[Tuple[int, int, str]]:
        """Return remediation ordering for a registered gate name.

        Unknown names return ``None`` so callers can preserve original order for
        non-gate rows instead of inventing a fake priority.
        """
        check_class = self._check_classes.get(name)
        if check_class is None:
            return None
        return self.remediation_sort_key(check_class({}))

    def sort_checks_for_remediation(self, checks: List[BaseCheck]) -> List[BaseCheck]:
        """Sort instantiated checks in canonical remediation order."""
        return sorted(checks, key=self.remediation_sort_key)


# Default registry instance
_default_registry: Optional[CheckRegistry] = None


def get_registry() -> CheckRegistry:
    """Get the default check registry singleton."""
    global _default_registry
    if _default_registry is None:
        _default_registry = CheckRegistry()
    return _default_registry


def register_check(check_class: Type[BaseCheck]) -> Type[BaseCheck]:
    """Decorator to register a check class with the default registry.

    Usage:
        @register_check
        class MyCheck(BaseCheck):
            ...
    """
    get_registry().register(check_class)
    return check_class
