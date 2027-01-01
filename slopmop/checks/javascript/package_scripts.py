"""What a project's package.json says about how its tests are run."""

from __future__ import annotations

import json
import re
import shlex
from pathlib import Path
from typing import Any, Dict, Optional, cast

SHELL_OPERATORS = frozenset({"&&", "||", ";", "|"})
_SHELL_SYNTAX = frozenset("&|;<>$`")

# What `npm init` writes when nobody has chosen a test runner.
_NPM_PLACEHOLDER = "no test specified"

# react-scripts bundles jest without the project ever listing it.
_RUNS_JEST = re.compile(r"\b(jest|react-scripts)\b")


def load_package_json(project_root: str) -> Dict[str, Any]:
    """Parsed package.json, or ``{}`` when absent or unusable."""
    try:
        raw = (Path(project_root) / "package.json").read_text(encoding="utf-8")
        package = json.loads(raw)
    except (OSError, ValueError):
        return {}
    return cast(Dict[str, Any], package) if isinstance(package, dict) else {}


def load_package_scripts(project_root: str) -> Dict[str, str]:
    """The ``scripts`` table, keeping only well-formed entries."""
    scripts = load_package_json(project_root).get("scripts")
    if not isinstance(scripts, dict):
        return {}
    return {
        name: command
        for name, command in cast(Dict[Any, Any], scripts).items()
        if isinstance(name, str) and isinstance(command, str)
    }


def _uses_jest(project_root: str) -> bool:
    package = load_package_json(project_root)
    if "jest" in package or any(Path(project_root).glob("jest.config.*")):
        return True
    for table in ("dependencies", "devDependencies"):
        listed = package.get(table)
        if isinstance(listed, dict) and "jest" in listed:
            return True
    return False


def non_jest_test_script(project_root: str) -> Optional[str]:
    """The project's own ``test`` script, when it runs something but jest.

    ``None`` means the jest default is as good a guess as any: there is no test
    script, or jest is what it runs.
    """
    script = load_package_scripts(project_root).get("test", "").strip()
    if not script or _NPM_PLACEHOLDER in script:
        return None
    if _RUNS_JEST.search(script) or _uses_jest(project_root):
        return None
    return script


def node_coverage_command(script: str, report_path: str) -> Optional[str]:
    """*script* rewritten to write lcov coverage, if it is a plain `node --test`.

    Node's own runner can report coverage with flags alone. Any other runner has
    its own way of asking, which cannot be guessed from here.
    """
    try:
        tokens = shlex.split(script)
    except ValueError:
        return None
    if tokens[:1] != ["node"] or "--test" not in tokens:
        return None
    if any(token.startswith("--test-reporter") for token in tokens):
        return None
    # Commands run without a shell, so redirection, pipes, expansions and the
    # like cannot be carried over.
    if _SHELL_SYNTAX & set(script):
        return None
    return shlex.join(
        [
            "node",
            "--experimental-test-coverage",
            "--test-reporter=lcov",
            f"--test-reporter-destination={report_path}",
            *tokens[1:],
        ]
    )
