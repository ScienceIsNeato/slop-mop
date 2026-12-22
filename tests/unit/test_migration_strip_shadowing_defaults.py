"""Existing configs must stop shadowing inherited scope keys (#388).

Config generation used to write every schema field into each gate's own
section, inheritable scope keys included. Inheritance fills a key only when the
gate has not named it, so those written defaults turned "unset" into
"explicitly set" and no category- or project-level value could reach the gate.
That is why the #357 fix passed its tests and changed nothing for any repo that
had run ``sm init``.

Generation no longer writes them, but configs already on disk still carry them.
These tests cover the migration that removes the stale keys, and assert the
thing that actually matters: after it runs, a category-level scope key reaches
the gate.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

from slopmop.core.config import CONFIG_FILE
from slopmop.core.registry import CheckRegistry
from slopmop.migrations import (
    _strip_shadowing_inheritable_defaults,
    planned_upgrade_migrations,
)

MIGRATION_KEY = "strip-shadowing-inheritable-defaults"
GATE = "untested-code.py"


def _write_generated_config(root: Path, data: Dict[str, Any]) -> Path:
    path = root / CONFIG_FILE
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return path


def _read_config(path: Path) -> Dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _generated_shape(**gate_overrides: Any) -> Dict[str, Any]:
    """A config shaped like one sm init produced: defaults materialized."""
    gate: Dict[str, Any] = {
        "enabled": True,
        "include_paths": [],
        "extra_exclude_paths": [],
        "include_dirs": [],
        "test_dirs": ["tests"],
        "timeout": 300,
    }
    gate.update(gate_overrides)
    return {"overconfidence": {"include_dirs": ["mypkg"], "gates": {GATE: gate}}}


class TestStripShadowingInheritableDefaults:
    def test_schema_defaults_are_removed(self, tmp_path: Path) -> None:
        path = _write_generated_config(tmp_path, _generated_shape())
        _strip_shadowing_inheritable_defaults(tmp_path)

        gate = _read_config(path)["overconfidence"]["gates"][GATE]
        for key in (
            "include_paths",
            "extra_exclude_paths",
            "include_dirs",
            "test_dirs",
        ):
            assert key not in gate, f"{key} still shadows the levels above it"

    def test_non_inheritable_keys_are_untouched(self, tmp_path: Path) -> None:
        path = _write_generated_config(tmp_path, _generated_shape())
        _strip_shadowing_inheritable_defaults(tmp_path)

        gate = _read_config(path)["overconfidence"]["gates"][GATE]
        assert gate["enabled"] is True
        assert gate["timeout"] == 300

    def test_user_set_values_are_preserved(self, tmp_path: Path) -> None:
        """Only values still equal to the schema default are removed."""
        path = _write_generated_config(
            tmp_path,
            _generated_shape(include_dirs=["chosen"], test_dirs=["acceptance"]),
        )
        _strip_shadowing_inheritable_defaults(tmp_path)

        gate = _read_config(path)["overconfidence"]["gates"][GATE]
        assert gate["include_dirs"] == ["chosen"]
        assert gate["test_dirs"] == ["acceptance"]

    def test_category_scope_reaches_the_gate_after_migration(
        self, tmp_path: Path
    ) -> None:
        """The #357 guarantee, on a config that previously defeated it."""
        path = _write_generated_config(tmp_path, _generated_shape())
        registry = CheckRegistry()

        before = registry._extract_gate_config(
            f"overconfidence:{GATE}", _read_config(path)
        )
        assert before["include_dirs"] == [], "precondition: the shadow is present"

        _strip_shadowing_inheritable_defaults(tmp_path)

        after = registry._extract_gate_config(
            f"overconfidence:{GATE}", _read_config(path)
        )
        assert after["include_dirs"] == ["mypkg"], (
            "category-level scope still does not reach the gate, so the repo is "
            "scanned outside the tree the user scoped it to"
        )

    def test_missing_config_is_a_no_op(self, tmp_path: Path) -> None:
        _strip_shadowing_inheritable_defaults(tmp_path)
        assert not (tmp_path / CONFIG_FILE).exists()

    def test_malformed_config_is_left_alone(self, tmp_path: Path) -> None:
        path = tmp_path / CONFIG_FILE
        path.write_text("{ not json", encoding="utf-8")
        _strip_shadowing_inheritable_defaults(tmp_path)
        assert path.read_text(encoding="utf-8") == "{ not json"

    def test_migration_is_scheduled_for_upgrades_from_current_versions(self) -> None:
        assert MIGRATION_KEY in planned_upgrade_migrations("2.19.0", "2.20.0")


class TestStripShadowingToleratesOddConfigs:
    """A config can hold anything; the migration must not crash on it.

    Config files are hand-edited, so every shape below is something a real one
    can contain. A migration that raises here would abort an upgrade.
    """

    def test_top_level_that_is_not_an_object_is_ignored(self, tmp_path: Path) -> None:
        path = tmp_path / CONFIG_FILE
        path.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
        _strip_shadowing_inheritable_defaults(tmp_path)
        assert json.loads(path.read_text(encoding="utf-8")) == ["not", "an", "object"]

    def test_scalar_sections_and_malformed_gates_are_skipped(
        self, tmp_path: Path
    ) -> None:
        original: Dict[str, Any] = {
            # scalar top-level entries, as every real config has
            "version": "1.0",
            "swabbing_timeout": 20,
            # a category whose gates block is not an object
            "laziness": {"gates": "not-an-object"},
            # a gate whose config is not an object
            "deceptiveness": {"gates": {"bogus-tests.py": "not-an-object"}},
            # a gate name no longer in the registry
            "myopia": {"gates": {"gate-that-no-longer-exists": {"include_paths": []}}},
            # and one real gate, to prove the pass still did its work
            "overconfidence": {"gates": {GATE: {"include_paths": [], "timeout": 300}}},
        }
        path = _write_generated_config(tmp_path, original)
        _strip_shadowing_inheritable_defaults(tmp_path)

        after = _read_config(path)
        assert after["version"] == "1.0"
        assert after["swabbing_timeout"] == 20
        assert after["laziness"]["gates"] == "not-an-object"
        assert after["deceptiveness"]["gates"]["bogus-tests.py"] == "not-an-object"
        unknown = after["myopia"]["gates"]["gate-that-no-longer-exists"]
        assert unknown == {"include_paths": []}, "unknown gates are left untouched"
        assert "include_paths" not in after["overconfidence"]["gates"][GATE]
        assert after["overconfidence"]["gates"][GATE]["timeout"] == 300
