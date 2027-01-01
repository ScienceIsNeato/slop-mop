"""The configurable time limit on gates that run a project's whole test suite."""

from __future__ import annotations

from typing import Any, Dict

from slopmop.checks.base import ConfigField
from slopmop.checks.timeouts import HEAVY_TASK_TIMEOUT
from slopmop.subprocess.runner import SubprocessRunner


def suite_timeout_field() -> ConfigField:
    """The ``timeout`` setting, described the same way by every suite gate."""
    return ConfigField(
        name="timeout",
        field_type="integer",
        default=HEAVY_TASK_TIMEOUT,
        description=(
            "Seconds the test suite may run before it is stopped and the gate "
            "fails. Clamped to the subprocess runner's ceiling "
            f"({SubprocessRunner.MAX_TIMEOUT}s); a value that is not a positive "
            f"integer falls back to {HEAVY_TASK_TIMEOUT}s."
        ),
    )


def suite_timeout(config: Dict[str, Any]) -> int:
    """Seconds the suite may run, per the gate's ``timeout`` setting.

    Clamped to the runner's ceiling, which would clamp it anyway, so the number
    passed down and the number quoted when the suite is stopped are the number
    actually enforced.
    """
    configured = config.get("timeout", HEAVY_TASK_TIMEOUT)
    # Whole seconds only. int() would take True as a 1s budget, round 450.9
    # down without a word, and raise OverflowError on inf, which the executor
    # reports as a gate ERROR instead of the default.
    if isinstance(configured, str):
        try:
            configured = int(configured)
        except ValueError:
            return HEAVY_TASK_TIMEOUT
    if isinstance(configured, bool) or not isinstance(configured, int):
        return HEAVY_TASK_TIMEOUT
    if configured <= 0:
        return HEAVY_TASK_TIMEOUT
    return min(configured, SubprocessRunner.MAX_TIMEOUT)


def suite_timed_out_message(budget: int) -> str:
    """Names the limit in force: "5 minutes" under a configured 600s sends
    people hunting for a hang that isn't there."""
    return (
        f"Tests timed out after {budget}s and were stopped — the suite did not "
        "finish, so nothing here was verified"
    )


SUITE_TIMED_OUT_FIX = (
    "Check for infinite loops, missing mocks on network calls, or slow "
    "fixtures. If the suite is simply that long on this machine (a slow CI "
    "runner), raise this gate's `timeout` — the runner allows up to "
    f"{SubprocessRunner.MAX_TIMEOUT}s."
)
