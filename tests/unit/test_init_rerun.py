"""Which gates ``sm init`` switches off, and which it may switch back on.

Init used to ask "does this gate apply?" before it had written the config file
some gates look for, and on a re-run its own old answer beat the new one. Both
left gates off in repos where they could run, and nothing said so.

These run the whole command: each bug was in the order of the steps, which a
test of any single step cannot see.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, Optional
from unittest.mock import patch

import pytest

from slopmop.cli.init import cmd_init

TYPES = "overconfidence:type-blindness.js"
DEBUGGER = "laziness:debugger-artifacts"


def _run_init(root: Path, setup: Optional[Path] = None) -> Dict[str, Any]:
    args = argparse.Namespace(
        project_root=str(root),
        config=str(setup) if setup else None,
        non_interactive=True,
    )
    with patch("slopmop.cli.status.run_status", return_value=0):
        assert cmd_init(args) == 0
    return _load_saved_config(root)


def _load_saved_config(root: Path) -> Dict[str, Any]:
    return json.loads((root / ".sb_config.json").read_text())


def _save_config(root: Path, config: Dict[str, Any]) -> None:
    (root / ".sb_config.json").write_text(json.dumps(config))


def _gate_entry(config: Dict[str, Any], full_name: str) -> Dict[str, Any]:
    category, gate = full_name.split(":")
    return config[category]["gates"][gate]


@pytest.fixture
def js_repo(tmp_path: Path) -> Path:
    """A JavaScript project with nothing to type-check yet."""
    (tmp_path / ".git").mkdir()
    (tmp_path / "package.json").write_text('{"name": "x", "version": "1.0.0"}')
    (tmp_path / "a.js").write_text("const a = 1;\n")
    return tmp_path


def _add_tsconfig(root: Path) -> None:
    (root / "tsconfig.json").write_text('{"compilerOptions": {"strict": true}}')


class TestFreshInit:
    @pytest.mark.parametrize(
        "gate", ["laziness:silenced-gates", "deceptiveness:gate-dodging"]
    )
    def test_gates_that_need_a_config_file_start_on(self, js_repo: Path, gate: str):
        """Init writes that file, so its absence beforehand means nothing."""
        cfg = _gate_entry(_run_init(js_repo), gate)
        assert cfg["enabled"] is True
        assert "disabled_by" not in cfg

    def test_gates_that_cannot_run_still_start_off(self, js_repo: Path):
        cfg = _gate_entry(_run_init(js_repo), TYPES)
        assert cfg["enabled"] is False
        assert cfg["disabled_by"] == "init"


class TestRerunRevisitsInitsOwnDisables:
    def test_newly_applicable_gate_turns_on_and_is_named(self, js_repo: Path, capsys):
        _run_init(js_repo)
        _add_tsconfig(js_repo)
        capsys.readouterr()

        cfg = _gate_entry(_run_init(js_repo), TYPES)

        assert cfg["enabled"] is True
        assert "disabled_by" not in cfg
        assert f"• {TYPES}" in capsys.readouterr().out

    def test_rerun_with_nothing_new_changes_nothing(self, js_repo: Path, capsys):
        first = _run_init(js_repo)
        capsys.readouterr()
        assert _run_init(js_repo) == first
        assert "Turned on" not in capsys.readouterr().out

    def test_applicability_uses_the_settings_already_in_the_config(self, js_repo: Path):
        """A tsconfig in a subfolder is only found through the gate's setting."""
        config = _run_init(js_repo)
        (js_repo / "web").mkdir()
        _add_tsconfig(js_repo / "web")
        _gate_entry(config, TYPES)["tsconfig"] = "web/tsconfig.json"
        _save_config(js_repo, config)

        cfg = _gate_entry(_run_init(js_repo), TYPES)

        assert cfg["enabled"] is True
        assert cfg["tsconfig"] == "web/tsconfig.json"

    def test_gate_turns_on_once_its_tool_is_installed(self, js_repo: Path):
        from slopmop.cli.detection import detect_project_type

        detected = detect_project_type(js_repo)
        missing = {**detected, "missing_tools": [("tool", DEBUGGER, "install it")]}
        present = {**detected, "missing_tools": []}
        target = "slopmop.cli.init.detect_project_type"

        with patch(target, return_value=missing):
            assert _gate_entry(_run_init(js_repo), DEBUGGER)["disabled_by"] == "init"
        with patch(target, return_value=present):
            assert _gate_entry(_run_init(js_repo), DEBUGGER)["enabled"] is True


class TestRerunKeepsAPersonsChoice:
    """Two re-runs each: the first used to relabel the choice as init's own."""

    @pytest.mark.parametrize("marker", ["user", None])
    def test_hand_disabled_gate_stays_off(self, js_repo: Path, marker: Optional[str]):
        config = _run_init(js_repo)
        cfg = _gate_entry(config, DEBUGGER)
        cfg["enabled"] = False
        if marker:
            cfg["disabled_by"] = marker
        _save_config(js_repo, config)

        for _ in range(2):
            cfg = _gate_entry(_run_init(js_repo), DEBUGGER)
            assert cfg["enabled"] is False
            assert cfg.get("disabled_by") == marker

    def test_sm_config_disable_outranks_an_init_marker(self, js_repo: Path):
        """`sm config --disable` on a gate that still carries init's marker."""
        config = _run_init(js_repo)
        assert _gate_entry(config, TYPES)["disabled_by"] == "init"
        config["disabled_gates"] = [TYPES]
        _save_config(js_repo, config)
        _add_tsconfig(js_repo)

        for _ in range(2):
            result = _run_init(js_repo)
            assert _gate_entry(result, TYPES)["enabled"] is False
            assert _gate_entry(result, TYPES)["disabled_by"] == "user"
            assert result["disabled_gates"] == [TYPES]

    def test_setup_file_can_keep_a_reopened_gate_off(self, js_repo: Path):
        _run_init(js_repo)
        _add_tsconfig(js_repo)
        setup = js_repo / "setup.json"
        setup.write_text(json.dumps({"disabled_gates": [TYPES]}))

        _run_init(js_repo, setup)

        # Without the setup file this time: the choice has to have been saved.
        cfg = _gate_entry(_run_init(js_repo), TYPES)
        assert cfg["enabled"] is False
        assert cfg["disabled_by"] == "user"

    def test_disabled_category_is_left_alone(self, js_repo: Path, capsys):
        config = _run_init(js_repo)
        config["overconfidence"]["enabled"] = False
        _save_config(js_repo, config)
        _add_tsconfig(js_repo)
        capsys.readouterr()

        assert _run_init(js_repo)["overconfidence"]["enabled"] is False
        # Its gates still cannot run, so init must not claim to have started one.
        # Match the claim itself: without scc installed, init also names the
        # gate as recommended, because it goes by tsconfig.json alone.
        assert f"     • {TYPES}\n" not in capsys.readouterr().out
