"""A migration must run under the version that defined it.

``sm upgrade`` binds ``run_upgrade_migrations`` at import time, installs a new
package, then calls it. Reinstalling a package on disk does not reload a module
already in ``sys.modules``, so that call used to execute the *outgoing*
version's migration list. A migration shipped by the incoming version was
invisible to the upgrade that delivered it, and the version window
(``current_version < max_version``) excluded it from every later upgrade too —
so a newly added migration could never run at all. It passed its unit tests and
did nothing to any real config.

The upgrade now hands migration work to a fresh process, the way it already
hands post-install validation to a fresh ``sm``. These tests hold that line:
the command must target the installed package, and a failure must be reported
rather than swallowed.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, List
from unittest.mock import patch

import pytest

from slopmop.cli.upgrade import UpgradeError, _run_migrations_fresh
from slopmop.core.config import CONFIG_FILE
from slopmop.migrations._runner import main as migrations_main


def _completed(
    returncode: int = 0, stdout: str = "", stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


class TestMigrationsRunInAFreshProcess:
    def test_command_targets_the_installed_package(self, tmp_path: Path) -> None:
        """The whole point: a new interpreter, loading the new code."""
        with patch(
            "slopmop.cli.upgrade.bounded_run",
            return_value=_completed(stdout=json.dumps({"applied": ["m1"]})),
        ) as run:
            applied = _run_migrations_fresh(tmp_path, "2.19.0", "2.20.0")

        assert applied == ["m1"]
        command: List[Any] = run.call_args.args[0]
        assert command[0] == sys.executable, "must be a new interpreter"
        assert command[1:4] == ["-I", "-m", "slopmop.migrations"], (
            "the child must be isolated from the working directory: without "
            "-I, running the upgrade inside a checkout that has slopmop/ on "
            "disk lets `-m` import the checkout instead of the package that "
            "was just installed, which is the mismatch this exists to avoid"
        )
        assert "--from-version" in command and "2.19.0" in command
        assert "--to-version" in command and "2.20.0" in command

    def test_no_applied_list_is_reported_as_none_applied(self, tmp_path: Path) -> None:
        with patch(
            "slopmop.cli.upgrade.bounded_run", return_value=_completed(stdout="{}")
        ):
            assert _run_migrations_fresh(tmp_path, "2.19.0", "2.20.0") == []

    def test_failure_is_raised_not_swallowed(self, tmp_path: Path) -> None:
        """A silent pass here would hide an unmigrated config."""
        with patch(
            "slopmop.cli.upgrade.bounded_run",
            return_value=_completed(returncode=1, stderr="boom"),
        ):
            with pytest.raises(UpgradeError, match="boom"):
                _run_migrations_fresh(tmp_path, "2.19.0", "2.20.0")

    def test_unreadable_output_is_raised_not_treated_as_empty(
        self, tmp_path: Path
    ) -> None:
        with patch(
            "slopmop.cli.upgrade.bounded_run",
            return_value=_completed(stdout="not json"),
        ):
            with pytest.raises(UpgradeError, match="unreadable"):
                _run_migrations_fresh(tmp_path, "2.19.0", "2.20.0")


class TestMigrationsModuleEntryPoint:
    def test_it_applies_migrations_and_reports_them(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """End to end: the entry point actually strips a shadowing default."""
        (tmp_path / CONFIG_FILE).write_text(
            json.dumps(
                {
                    "overconfidence": {
                        "include_dirs": ["mypkg"],
                        "gates": {"untested-code.py": {"include_dirs": []}},
                    }
                }
            )
            + "\n",
            encoding="utf-8",
        )

        code = migrations_main(
            [
                "--project-root",
                str(tmp_path),
                "--from-version",
                "2.19.0",
                "--to-version",
                "2.20.0",
            ]
        )

        assert code == 0
        payload = json.loads(capsys.readouterr().out)
        assert "strip-shadowing-inheritable-defaults" in payload["applied"]

        config = json.loads((tmp_path / CONFIG_FILE).read_text(encoding="utf-8"))
        gate = config["overconfidence"]["gates"]["untested-code.py"]
        assert "include_dirs" not in gate, "the shadowing default survived"

    def test_failure_exits_non_zero(self, tmp_path: Path) -> None:
        with patch(
            "slopmop.migrations._runner.run_upgrade_migrations",
            side_effect=RuntimeError("nope"),
        ):
            code = migrations_main(
                [
                    "--project-root",
                    str(tmp_path),
                    "--from-version",
                    "2.19.0",
                    "--to-version",
                    "2.20.0",
                ]
            )
        assert code == 1
