"""Tests for CLI helper functions."""

import json

from slopmop.cli.config import _deep_merge, _normalize_flat_keys


class TestDeepMerge:
    """Tests for _deep_merge helper function."""

    def test_simple_merge_adds_new_keys(self):
        """New keys from updates are added to base."""
        result = _deep_merge({"a": 1}, {"b": 2})
        assert result == {"a": 1, "b": 2}

    def test_simple_merge_overwrites_existing(self):
        """Existing keys are overwritten by updates."""
        result = _deep_merge({"a": 1}, {"a": 2})
        assert result == {"a": 2}

    def test_nested_dict_merge(self):
        """Nested dicts are merged recursively."""
        result = _deep_merge(
            {"outer": {"a": 1, "b": 2}},
            {"outer": {"b": 3, "c": 4}},
        )
        assert result == {"outer": {"a": 1, "b": 3, "c": 4}}

    def test_deeply_nested_merge(self):
        """Works for deeply nested structures."""
        result = _deep_merge(
            {"l1": {"l2": {"l3": {"a": 1}}}},
            {"l1": {"l2": {"l3": {"b": 2}}}},
        )
        assert result == {"l1": {"l2": {"l3": {"a": 1, "b": 2}}}}

    def test_non_dict_overwrites_dict(self):
        """Non-dict updates overwrite dict base values."""
        result = _deep_merge({"a": {"nested": 1}}, {"a": "string"})
        assert result == {"a": "string"}

    def test_dict_overwrites_non_dict(self):
        """Dict updates overwrite non-dict base values."""
        result = _deep_merge({"a": "string"}, {"a": {"nested": 1}})
        assert result == {"a": {"nested": 1}}

    def test_empty_updates_leaves_base_unchanged(self):
        """Empty updates dict leaves base unchanged."""
        base = {"a": 1, "b": {"c": 2}}
        result = _deep_merge(base, {})
        assert result == {"a": 1, "b": {"c": 2}}
        assert base == {"a": 1, "b": {"c": 2}}  # not mutated

    def test_does_not_mutate_inputs(self):
        """_deep_merge returns a new dict without mutating inputs."""
        base = {"a": 1, "b": {"c": 2}}
        overlay = {"b": {"d": 3}, "e": 4}
        result = _deep_merge(base, overlay)
        assert result == {"a": 1, "b": {"c": 2, "d": 3}, "e": 4}
        assert base == {"a": 1, "b": {"c": 2}}
        assert overlay == {"b": {"d": 3}, "e": 4}

    def test_config_like_structure(self):
        """Works with slopmop config-like structures."""
        base = {
            "version": "1.0",
            "overconfidence": {
                "enabled": False,
                "gates": {
                    "untested-code.py": {"enabled": True},
                    "type-blindness.py": {"enabled": True},
                },
            },
        }
        updates = {
            "overconfidence": {
                "enabled": True,
                "gates": {
                    "untested-code.py": {"test_dirs": ["tests", "spec"]},
                    "missing-annotations.py": {"enabled": True, "threshold": 80},
                },
            }
        }
        result = _deep_merge(base, updates)

        assert result["version"] == "1.0"
        assert result["overconfidence"]["enabled"] is True
        assert result["overconfidence"]["gates"]["type-blindness.py"] == {
            "enabled": True
        }
        assert result["overconfidence"]["gates"]["untested-code.py"] == {
            "enabled": True,
            "test_dirs": ["tests", "spec"],
        }
        assert result["overconfidence"]["gates"]["missing-annotations.py"] == {
            "enabled": True,
            "threshold": 80,
        }


class TestNormalizeFlatKeys:
    """Tests for _normalize_flat_keys which converts flat 'category:gate' keys.

    Regression tests for: https://github.com/ScienceIsNeato/slop-mop/issues/50
    """

    def test_flat_key_normalized_to_hierarchical(self):
        """Flat 'category:gate' becomes nested {category: {gates: {gate: ...}}}."""
        flat = {"laziness:dead-code.py": {"whitelist_file": "w.py"}}
        result = _normalize_flat_keys(flat)
        assert result == {
            "laziness": {"gates": {"dead-code.py": {"whitelist_file": "w.py"}}}
        }

    def test_multiple_flat_keys_same_category(self):
        """Multiple gates in the same category merge correctly."""
        flat = {
            "myopia:source-duplication": {"threshold": 6},
            "myopia:string-duplication.py": {"threshold": 3},
        }
        result = _normalize_flat_keys(flat)
        assert result == {
            "myopia": {
                "gates": {
                    "source-duplication": {"threshold": 6},
                    "string-duplication.py": {"threshold": 3},
                }
            }
        }

    def test_mixed_flat_and_hierarchical(self):
        """Non-flat keys pass through alongside normalized flat keys."""
        data = {
            "version": "1.0",
            "laziness:complexity-creep.py": {"max_rank": "D"},
        }
        result = _normalize_flat_keys(data)
        assert result["version"] == "1.0"
        assert result["laziness"]["gates"]["complexity-creep.py"]["max_rank"] == "D"

    def test_already_hierarchical_passes_through(self):
        """Already-hierarchical config passes through unchanged."""
        hierarchical = {
            "version": "1.0",
            "laziness": {"gates": {"dead-code.py": {"whitelist_file": "w.py"}}},
        }
        result = _normalize_flat_keys(hierarchical)
        assert result == hierarchical

    def test_unknown_category_colon_key_passes_through(self):
        """Colon key with unrecognized category passes through unchanged."""
        data = {"foo:bar": {"value": 1}}
        result = _normalize_flat_keys(data)
        assert result == {"foo:bar": {"value": 1}}

    def test_empty_dict(self):
        """Empty dict produces empty dict."""
        assert _normalize_flat_keys({}) == {}

    def test_flat_and_hierarchical_same_category_merges(self):
        """Flat key + hierarchical key for same category deep-merges.

        Regression: Bugbot flagged that a non-flat key with the same category
        overwrote previously accumulated flat-key data instead of merging.
        """
        data = {
            "laziness:dead-code.py": {"whitelist_file": "w.py"},
            "laziness": {"enabled": True},
        }
        result = _normalize_flat_keys(data)
        # Both the gate config AND the top-level category key must survive
        assert result["laziness"]["gates"]["dead-code.py"]["whitelist_file"] == "w.py"
        assert result["laziness"]["enabled"] is True


class TestCmdInitNonInteractiveDetection:
    """Tests for automatic non-interactive terminal detection in sm init."""

    def _make_args(self, tmp_path, non_interactive=False):
        """Create an argparse Namespace mimicking sm init."""
        import argparse

        return argparse.Namespace(
            project_root=str(tmp_path),
            config=None,
            non_interactive=non_interactive,
        )

    def test_falls_back_when_stdin_not_tty(self, tmp_path, capsys):
        """cmd_init auto-detects non-interactive terminal and uses defaults."""
        from unittest.mock import patch

        # Ensure there's a detectable project file
        (tmp_path / "setup.py").write_text("")

        args = self._make_args(tmp_path, non_interactive=False)

        with (
            patch("slopmop.cli.init.sys") as mock_sys,
            patch("slopmop.cli.status.run_status", return_value=0),
        ):
            mock_sys.stdin.isatty.return_value = False
            from slopmop.cli.init import cmd_init

            result = cmd_init(args)

        assert result == 0
        out = capsys.readouterr().out
        assert "Non-interactive terminal detected" in out
        assert "auto-detected defaults" in out

    def test_no_fallback_when_stdin_is_tty(self, tmp_path, capsys):
        """cmd_init does not auto-fallback when stdin is a TTY.

        We simulate a TTY by forcing sys.stdin.isatty() to return True and
        stub input() so the interactive path does not block, then verify the
        auto-detection message does NOT appear.
        """
        from unittest.mock import patch

        (tmp_path / "setup.py").write_text("")

        # Do not set --non-interactive so that TTY auto-detection is used
        args = self._make_args(tmp_path, non_interactive=False)

        with (
            patch("slopmop.cli.init.sys") as mock_sys,
            patch("slopmop.cli.init.input", return_value=""),
            patch("slopmop.cli.init.prompt_yes_no", return_value=True),
            patch("slopmop.cli.status.run_status", return_value=0),
        ):
            mock_sys.stdin.isatty.return_value = True
            from slopmop.cli.init import cmd_init

            result = cmd_init(args)

        assert result == 0
        out = capsys.readouterr().out
        # When stdin is a TTY and --non-interactive is not set, the
        # auto-detection fallback message should NOT appear.
        assert "Non-interactive terminal detected" not in out

    def test_explicit_non_interactive_flag_skips_tty_check(self, tmp_path, capsys):
        """--non-interactive flag works regardless of TTY status."""
        from unittest.mock import patch

        (tmp_path / "setup.py").write_text("")
        args = self._make_args(tmp_path, non_interactive=True)

        with (
            patch("slopmop.cli.init.sys") as mock_sys,
            patch("slopmop.cli.status.run_status", return_value=0),
        ):
            # Even with a TTY, --non-interactive should skip prompts
            mock_sys.stdin.isatty.return_value = True
            from slopmop.cli.init import cmd_init

            result = cmd_init(args)

        assert result == 0
        out = capsys.readouterr().out
        assert "Non-interactive mode: using detected defaults" in out

    def test_cmd_init_applies_gate_owned_init_config(self, tmp_path):
        """sm init delegates repo-specific config discovery to the gate."""
        import json
        from unittest.mock import patch

        (tmp_path / "setup.py").write_text("")
        (tmp_path / ".secrets.baseline").write_text("{}")
        args = self._make_args(tmp_path, non_interactive=True)

        # init leaves out a gate whose tool is missing, and semgrep often is.
        with (
            patch("slopmop.cli.status.run_status", return_value=0),
            patch("slopmop.cli.detection.find_tool", return_value="/bin/tool"),
        ):
            from slopmop.cli.init import cmd_init

            result = cmd_init(args)

        assert result == 0
        config = json.loads((tmp_path / ".sb_config.json").read_text())
        gate = config["myopia"]["gates"]["vulnerability-blindness.py"]
        assert gate["config_file_path"] == ".secrets.baseline"

    def test_cmd_init_applies_type_gate_init_config(self, tmp_path):
        """sm init should persist gate-owned typing config discovery too."""
        import json
        from unittest.mock import patch

        (tmp_path / "package.json").write_text('{"name": "test"}')
        (tmp_path / "index.ts").write_text("export const x: number = 1;\n")
        (tmp_path / "tsconfig.ci.json").write_text('{"compilerOptions": {}}')
        args = self._make_args(tmp_path, non_interactive=True)

        with patch("slopmop.cli.status.run_status", return_value=0):
            from slopmop.cli.init import cmd_init

            result = cmd_init(args)

        assert result == 0
        config = json.loads((tmp_path / ".sb_config.json").read_text())
        gate = config["overconfidence"]["gates"]["type-blindness.js"]
        assert gate["tsconfig"] == "tsconfig.ci.json"

    def test_cmd_init_applies_supabase_deno_js_gate_config(self, tmp_path):
        """sm init should persist strong-evidence hybrid Deno JS defaults."""
        import json
        from unittest.mock import patch

        (tmp_path / "package.json").write_text('{"name": "test"}')
        (tmp_path / "deno.json").write_text("{}")
        deno_test = (
            tmp_path / "supabase" / "functions" / "teams" / "validation.unit.test.ts"
        )
        deno_test.parent.mkdir(parents=True)
        deno_test.write_text("Deno.test('ok', () => {})")
        args = self._make_args(tmp_path, non_interactive=True)

        with patch("slopmop.cli.status.run_status", return_value=0):
            from slopmop.cli.init import cmd_init

            result = cmd_init(args)

        assert result == 0
        config = json.loads((tmp_path / ".sb_config.json").read_text())
        tests_gate = config["overconfidence"]["gates"]["untested-code.js"]
        coverage_gate = config["overconfidence"]["gates"]["coverage-gaps.js"]
        assert (
            tests_gate["test_command"] == "deno test --allow-all --no-check "
            "supabase/functions/**/*.unit.test.ts"
        )
        assert (
            coverage_gate["coverage_command"] == "deno test --allow-all --no-check "
            "--coverage=coverage/raw supabase/functions/**/*.unit.test.ts"
        )
        assert coverage_gate["coverage_report_path"] == "coverage/raw"
        assert coverage_gate["coverage_format"] == "deno"


class TestPrintNextSteps:
    """Tests for _print_next_steps output."""

    def test_uses_sm_not_scripts_sm(self, capsys):
        """Next steps should reference 'sm', not './scripts/sm'."""
        from slopmop.cli.init import _print_next_steps

        _print_next_steps({})
        out = capsys.readouterr().out
        assert "./scripts/sm" not in out
        assert "sm swab" in out
        assert "sm config --disable" in out
        assert "sm status" in out
        assert "sm config --show" in out


class TestPrintDetectionResults:
    """Tests for init detection summary output."""

    def test_mixed_repo_note_is_printed(self, capsys):
        from slopmop.cli.init import _print_detection_results

        _print_detection_results(
            {
                "has_python": True,
                "has_javascript": False,
                "has_typescript": False,
                "has_go": False,
                "has_rust": False,
                "has_c_cpp": False,
                "has_dart": True,
                "has_tests_dir": True,
                "test_dirs": ["client/test", "server/tests"],
                "has_pytest": True,
                "has_jest": False,
                "language_detector": "manifest",
                "missing_tools": [],
                "recommended_gates": ["overconfidence:missing-annotations.dart"],
                "package_manager": "npm",
            }
        )
        out = capsys.readouterr().out
        assert "Mixed repo note" in out
        assert "repo root" in out


class TestInitSuggestedCustomGateRefresh:
    """Tests that rerunning init refreshes suggested custom gate definitions."""

    def test_refreshes_suggested_custom_gates_and_preserves_user_gates(self, tmp_path):
        """Suggested gate names should be updated while user custom gates remain."""
        import argparse
        from unittest.mock import patch

        (tmp_path / "client").mkdir()
        (tmp_path / "client" / "pubspec.yaml").write_text("name: app\n")
        (tmp_path / "client" / "main.dart").write_text("void main() {}\n")

        existing = {
            "custom_gates": [
                {
                    "name": "untested-code.dart",
                    "category": "overconfidence",
                    "command": "flutter test",
                },
                {
                    "name": "my-custom",
                    "category": "laziness",
                    "command": "echo hi",
                },
            ]
        }
        (tmp_path / ".sb_config.json").write_text(json.dumps(existing))

        args = argparse.Namespace(
            project_root=str(tmp_path),
            config=None,
            non_interactive=True,
        )

        detected = {
            "has_python": False,
            "has_javascript": False,
            "has_typescript": False,
            "has_go": False,
            "has_rust": False,
            "has_c_cpp": False,
            "has_dart": True,
            "has_tests_dir": False,
            "has_pytest": False,
            "has_jest": False,
            "test_dirs": [],
            "recommended_gates": [],
            "available_tools": ["flutter", "dart"],
            "missing_tools": [],
            "package_manager": "npm",
            "suggested_custom_gates": [
                {
                    "name": "untested-code.dart",
                    "category": "overconfidence",
                    "command": (
                        "sh -c 'set -e; "
                        'pubspecs=$(find . -name pubspec.yaml -not -path "*/.*/*"); '
                        '[ -n "$pubspecs" ] || { echo "No pubspec.yaml found"; exit 1; }; '
                        "ran=0; for pubspec in $pubspecs; do "
                        'dir=$(dirname "$pubspec"); '
                        'if [ -d "$dir/test" ]; then ran=1; (cd "$dir" && flutter test); fi; '
                        "done; "
                        '[ "$ran" -eq 1 ] || { echo "No Flutter test directories found"; exit 1; }'
                        "'"
                    ),
                }
            ],
            "language_detector": "manifest",
            "detected_languages": [],
        }

        with (
            patch("slopmop.cli.status.run_status", return_value=0),
            patch("slopmop.cli.init.detect_project_type", return_value=detected),
        ):
            from slopmop.cli.init import cmd_init

            assert cmd_init(args) == 0

        config = json.loads((tmp_path / ".sb_config.json").read_text())
        gates = {
            gate["name"]: gate
            for gate in config.get("custom_gates", [])
            if isinstance(gate, dict) and isinstance(gate.get("name"), str)
        }

        assert "untested-code.dart" in gates
        assert "find . -name pubspec.yaml" in gates["untested-code.dart"]["command"]
        assert "my-custom" in gates
        assert gates["my-custom"]["command"] == "echo hi"

    def test_merge_does_not_reenable_non_applicable_gates(self, tmp_path):
        """Rerunning init should keep tool-disabled gates disabled after merge."""
        import argparse
        from unittest.mock import patch

        (tmp_path / "main.py").write_text("print('hello')\n")
        # Existing config enables a gate that should be disabled by missing tools.
        (tmp_path / ".sb_config.json").write_text(
            json.dumps(
                {
                    "disabled_gates": [],
                    "myopia": {
                        "gates": {
                            "vulnerability-blindness.py": {
                                "enabled": True,
                            }
                        }
                    },
                }
            )
        )

        args = argparse.Namespace(
            project_root=str(tmp_path),
            config=None,
            non_interactive=True,
        )

        detected = {
            "has_python": True,
            "has_javascript": False,
            "has_typescript": False,
            "has_go": False,
            "has_rust": False,
            "has_c_cpp": False,
            "has_dart": False,
            "has_tests_dir": False,
            "has_pytest": False,
            "has_jest": False,
            "test_dirs": [],
            "recommended_gates": [
                "laziness:sloppy-formatting.py",
                "overconfidence:untested-code.py",
                "overconfidence:missing-annotations.py",
            ],
            "available_tools": [],
            "missing_tools": [
                (
                    "bandit",
                    "myopia:vulnerability-blindness.py",
                    "pipx install slopmop[security]",
                )
            ],
            "package_manager": "npm",
            "suggested_custom_gates": [],
            "language_detector": "manifest",
            "detected_languages": [],
        }

        with (
            patch("slopmop.cli.status.run_status", return_value=0),
            patch("slopmop.cli.init.detect_project_type", return_value=detected),
        ):
            from slopmop.cli.init import cmd_init

            assert cmd_init(args) == 0

        config = json.loads((tmp_path / ".sb_config.json").read_text())
        disabled_list = config.get("disabled_gates", [])
        nested_enabled = (
            config.get("myopia", {})
            .get("gates", {})
            .get("vulnerability-blindness.py", {})
            .get("enabled", True)
        )
        assert (
            "myopia:vulnerability-blindness.py" in disabled_list
            or nested_enabled is False
        )


class TestInitDoesNotMutateProjectFiles:
    """sm init must be read-only with respect to existing project files.

    Regression guard: confirms sm init does not reformat, compact, or
    otherwise modify checked-in files such as tsconfig.json, package.json,
    README.md.  The only files sm init may create/modify are:
      - .sb_config.json
      - .sb_config.json.template
      - .gitignore  (may be extended with .slopmop/ entry)
    """

    def _make_args(self, tmp_path):
        import argparse

        return argparse.Namespace(
            project_root=str(tmp_path),
            config=None,
            non_interactive=True,
        )

    def test_init_leaves_project_files_unchanged(self, tmp_path):
        """Existing JS/TS project files are untouched by sm init."""
        from unittest.mock import patch

        # Multi-line JSON with arrays — exactly what prettier would compact
        tsconfig_content = json.dumps(
            {
                "compilerOptions": {"target": "es2020", "strict": True},
                "include": ["src/**/*"],
                "exclude": ["node_modules", "dist", "**/*.spec.ts"],
            },
            indent=2,
        )
        package_json_content = json.dumps(
            {
                "name": "test-project",
                "version": "1.0.0",
                "scripts": {"build": "tsc", "test": "jest"},
                "dependencies": {},
            },
            indent=2,
        )
        readme_content = "# Test\n\nA project.\n"
        settings_content = json.dumps(
            {"editor.formatOnSave": True, "editor.tabSize": 2}, indent=2
        )

        (tmp_path / "tsconfig.json").write_text(tsconfig_content)
        (tmp_path / "package.json").write_text(package_json_content)
        (tmp_path / "README.md").write_text(readme_content)
        vscode_dir = tmp_path / ".vscode"
        vscode_dir.mkdir()
        (vscode_dir / "settings.json").write_text(settings_content)
        src_dir = tmp_path / "src"
        src_dir.mkdir()
        (src_dir / "index.ts").write_text("export const x = 1;\n")

        args = self._make_args(tmp_path)

        with patch("slopmop.cli.status.run_status", return_value=0):
            from slopmop.cli.init import cmd_init

            result = cmd_init(args)

        assert result == 0
        # Existing project files must have identical content — no reformatting
        assert (
            tmp_path / "tsconfig.json"
        ).read_text() == tsconfig_content, (
            "sm init rewrote tsconfig.json (formatter ran in write mode)"
        )
        assert (
            tmp_path / "package.json"
        ).read_text() == package_json_content, "sm init rewrote package.json"
        assert (
            tmp_path / "README.md"
        ).read_text() == readme_content, "sm init modified README.md"
        assert (
            vscode_dir / "settings.json"
        ).read_text() == settings_content, "sm init reformatted .vscode/settings.json"
        assert (
            src_dir / "index.ts"
        ).read_text() == "export const x = 1;\n", "sm init modified src/index.ts"
        # sm init artifacts must be created
        assert (tmp_path / ".sb_config.json").exists()
        assert (tmp_path / ".sb_config.json.template").exists()


class TestInitMigrationBranch:
    """Cover the 'if migrated:' print branch in cmd_init."""

    def test_existing_config_triggers_migration_print(self, tmp_path, capsys):
        import argparse
        from unittest.mock import patch

        (tmp_path / ".sb_config.json").write_text(
            json.dumps({"swabbing_time": 30}), encoding="utf-8"
        )
        (tmp_path / "main.py").write_text("print('hi')\n")

        args = argparse.Namespace(
            project_root=str(tmp_path),
            config=None,
            non_interactive=True,
        )

        with (
            patch("slopmop.cli.status.run_status", return_value=0),
            patch(
                "slopmop.migrations.migrate_known_config_references",
                return_value=["known-gate-reference-migrations"],
            ) as mock_migrate,
        ):
            from slopmop.cli.init import cmd_init

            assert cmd_init(args) == 0

        mock_migrate.assert_called_once()
        captured = capsys.readouterr()
        assert "Migrated existing config" in captured.out
