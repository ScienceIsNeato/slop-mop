"""Committing what a refit step changed."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Tuple

from slopmop.checks.timeouts import VALIDATION_RUN_TIMEOUT
from slopmop.utils.proc import (
    RUN_TIMED_OUT,
    bounded_run,
    validation_timed_out_line,
)


def commit_current_changes(project_root: Path, message: str) -> Tuple[int, str]:
    # Two-step add: first flush any tracked-file deletions/modifications,
    # then stage everything new while explicitly excluding .slopmop.
    # -c advice.addIgnoredFile=false suppresses the advisory warning that
    # fires on git ≥2.39 when a gitignored path is named in a negative
    # pathspec.  Genuine staging failures still propagate non-zero.
    for add_cmd in (
        ["git", "add", "-u"],
        [
            "git",
            "-c",
            "advice.addIgnoredFile=false",
            "add",
            "-A",
            "--",
            ".",
            ":!.slopmop",
        ],
    ):
        add_result = bounded_run(
            add_cmd,
            cwd=project_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if add_result.returncode != 0:
            detail = (add_result.stderr or add_result.stdout or "").strip()
            return add_result.returncode, detail or "git add failed"

    # The pre-commit hook runs `sm swab`, so this lasts as long as the gates do.
    try:
        commit_result = bounded_run(
            ["git", "commit", "-m", message],
            timeout=VALIDATION_RUN_TIMEOUT,
            cwd=project_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return RUN_TIMED_OUT, validation_timed_out_line("git commit")
    detail = (commit_result.stderr or commit_result.stdout or "").strip()
    return commit_result.returncode, detail
