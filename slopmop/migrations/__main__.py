"""Entry point so ``python -m slopmop.migrations`` runs config migrations.

The implementation lives in ``_runner`` so it can be imported and tested
without importing a ``__main__`` module. See that module for why the upgrade
needs a fresh process at all.
"""

from __future__ import annotations

from slopmop.migrations._runner import main

if __name__ == "__main__":  # pragma: no cover - process entry point
    raise SystemExit(main())
