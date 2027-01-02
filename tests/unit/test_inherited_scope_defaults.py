"""A scope key left at its default must not hide the levels above it.

``sm init`` used to write every schema default into each gate's own section.
Inheritance fills a key only when the gate has not set it, so an ``[]`` nobody
chose kept category and project scope from ever reaching the gate (#388).
Configs like that are still on disk, and no upgrade step reaches them all, so
the rule is applied whenever a config is read (#391).
"""

from __future__ import annotations

import copy
from typing import Any, Dict

import pytest

from slopmop.checks import ensure_checks_registered
from slopmop.core.registry import (
    INHERITABLE_CONFIG_KEYS,
    CheckRegistry,
    get_registry,
)

GATE = "overconfidence:untested-code.py"


@pytest.fixture
def registry() -> CheckRegistry:
    ensure_checks_registered()
    return get_registry()


def _config(gate: Dict[str, Any], **category: Any) -> Dict[str, Any]:
    return {"overconfidence": {**category, "gates": {"untested-code.py": gate}}}


def _as_old_init_wrote_it() -> Dict[str, Any]:
    return {
        "enabled": True,
        "include_paths": [],
        "extra_exclude_paths": [],
        "include_dirs": [],
        "test_dirs": ["tests"],
        "timeout": 300,
    }


def test_category_scope_reaches_a_gate_full_of_written_defaults(
    registry: CheckRegistry,
) -> None:
    config = _config(_as_old_init_wrote_it(), include_dirs=["mypkg"])
    assert registry._extract_gate_config(GATE, config)["include_dirs"] == ["mypkg"]


def test_project_test_dirs_reaches_a_gate_full_of_written_defaults(
    registry: CheckRegistry,
) -> None:
    config = {"test_dirs": ["test"], **_config(_as_old_init_wrote_it())}
    assert registry._extract_gate_config(GATE, config)["test_dirs"] == ["test"]


def test_the_category_still_beats_the_project(registry: CheckRegistry) -> None:
    config = {
        "test_dirs": ["test"],
        **_config(_as_old_init_wrote_it(), test_dirs=["integration"]),
    }
    assert registry._extract_gate_config(GATE, config)["test_dirs"] == ["integration"]


def test_a_value_someone_chose_still_wins(registry: CheckRegistry) -> None:
    config = _config({"include_dirs": ["chosen"]}, include_dirs=["mypkg"])
    assert registry._extract_gate_config(GATE, config)["include_dirs"] == ["chosen"]


def test_defaults_stand_when_nothing_above_sets_the_key(
    registry: CheckRegistry,
) -> None:
    written = _as_old_init_wrote_it()
    assert registry._extract_gate_config(GATE, _config(written)) == written


def test_only_scope_keys_are_treated_this_way(registry: CheckRegistry) -> None:
    config = _config(_as_old_init_wrote_it(), timeout=5, enabled=False)
    resolved = registry._extract_gate_config(GATE, config)
    assert resolved["timeout"] == 300
    assert resolved["enabled"] is True


def test_the_config_itself_is_not_changed(registry: CheckRegistry) -> None:
    config = _config(_as_old_init_wrote_it(), include_dirs=["mypkg"])
    before = copy.deepcopy(config)
    registry._extract_gate_config(GATE, config)
    assert config == before


def test_an_unknown_gate_keeps_what_it_says(registry: CheckRegistry) -> None:
    config = {
        "overconfidence": {
            "include_dirs": ["mypkg"],
            "gates": {"retired-gate": {"include_dirs": []}},
        }
    }
    resolved = registry._extract_gate_config("overconfidence:retired-gate", config)
    assert resolved["include_dirs"] == []


def test_every_gate_is_covered(registry: CheckRegistry) -> None:
    """No gate's own default can hide its category's scope."""
    for name, check_class in registry._check_classes.items():
        category, gate = name.split(":", 1)
        for field in check_class({}).get_full_config_schema():
            if field.name not in INHERITABLE_CONFIG_KEYS:
                continue
            config = {
                category: {
                    field.name: ["from-category"],
                    "gates": {gate: {field.name: field.default}},
                }
            }
            resolved = registry._extract_gate_config(name, config)
            assert resolved[field.name] == ["from-category"], (name, field.name)
