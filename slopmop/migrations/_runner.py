"""Run built-in config migrations in a fresh process.

``sm upgrade`` binds ``run_upgrade_migrations`` at import time, then installs a
new package and calls it — but reinstalling a package on disk does not reload a
module already in ``sys.modules``, so that call executes the *outgoing*
version's migration list. A migration introduced by the incoming version is
therefore invisible to the upgrade that delivers it, and the version window
(``current_version < max_version``) excludes it from every later upgrade too. A
newly added migration could never run.

This entry point exists so the upgrade can hand migration work to the code it
just installed, the same way it already hands post-install validation to a
fresh ``sm`` process. It is internal: invoked as
``python -m slopmop.migrations``, not registered as an ``sm`` verb.

Prints ``{"applied": [...]}`` on stdout so the caller can report which
migrations ran.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from slopmop.migrations import run_upgrade_migrations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m slopmop.migrations",
        description="Run built-in slop-mop config migrations.",
    )
    parser.add_argument("--project-root", required=True)
    parser.add_argument("--from-version", required=True)
    parser.add_argument("--to-version", required=True)
    args = parser.parse_args(argv)

    try:
        applied = run_upgrade_migrations(
            Path(args.project_root), args.from_version, args.to_version
        )
    except Exception as exc:  # noqa: BLE001 - surface any failure to the caller
        print(f"migration failed: {exc}", file=sys.stderr)
        return 1

    print(json.dumps({"applied": applied}))
    return 0


