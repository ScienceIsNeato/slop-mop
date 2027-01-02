"""Ask GitHub whether a PR can merge, and if not, why.

Green CI and resolved feedback are buff's own reading. GitHub applies rules buff
does not check, such as required approvals, so "clean" on that reading alone
described PRs that could not merge (#386).
"""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple, cast

from slopmop.utils.proc import bounded_run

#: GitHub computes mergeability on demand and answers UNKNOWN meanwhile.
_ATTEMPTS = 3
_RETRY_SECONDS = 2

#: Blocked by something in the branch, not by waiting for a person.
NEEDS_WORK_STATES = ("BEHIND", "DIRTY")
_STATE_REASONS = {
    "BEHIND": "the branch is behind its base and has to be updated",
    "DIRTY": "it conflicts with the base branch",
    "DRAFT": "it is a draft",
}
_RULE_REASONS = {
    "require_code_owner_review": "a code owner has to approve",
    "require_extra_approval_for_unattributed_changes": (
        "changes not attributed to a GitHub user need an extra approval"
    ),
    "require_last_push_approval": "someone else has to approve the last push",
    "required_review_thread_resolution": "every review thread has to be resolved",
}


@dataclass(frozen=True)
class Mergeability:
    """GitHub's answer. ``can_merge`` is None when it gave none."""

    state: str
    can_merge: Optional[bool]
    reasons: Tuple[str, ...] = ()

    @property
    def needs_work(self) -> bool:
        """Blocked by something in the branch, not by waiting for a person."""
        return self.state in NEEDS_WORK_STATES

    def as_dict(self) -> Dict[str, Any]:
        return {
            "state": self.state.lower(),
            "can_merge": self.can_merge,
            "reasons": list(self.reasons),
        }

    def describe(self) -> str:
        if self.can_merge:
            return "GitHub allows it"
        if self.can_merge is None:
            return "unknown - GitHub did not say whether this PR can merge"
        return f"blocked - {'; '.join(self.reasons)}"


def _gh_json(project_root: str, *args: str) -> Any:
    """Parsed output of a ``gh`` call, or None when it failed."""
    try:
        result = bounded_run(
            ["gh", *args], cwd=project_root, capture_output=True, text=True
        )
        return json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _rule_reasons(project_root: str, repo: str, base: str) -> List[str]:
    """What the base branch's rules ask for, as far as GitHub will tell.

    These are requirements, not proof of which one is unmet: GitHub reports only
    that the PR is blocked.
    """
    rules = _gh_json(project_root, "api", f"repos/{repo}/rules/branches/{base}")
    reasons: List[str] = []
    for rule in cast(List[Any], rules) if isinstance(rules, list) else []:
        if not isinstance(rule, dict):
            continue
        settings = cast(Dict[str, Any], rule).get("parameters")
        if not isinstance(settings, dict):
            continue
        asked = cast(Dict[str, Any], settings)
        approvals = asked.get("required_approving_review_count")
        if isinstance(approvals, int) and approvals > 0:
            reasons.append(f"{approvals} approving review(s) required")
        reasons.extend(why for key, why in _RULE_REASONS.items() if asked.get(key))
    return list(dict.fromkeys(reasons))


def fetch_mergeability(project_root: str, repo: str, pr_number: int) -> Mergeability:
    """Read whether GitHub would merge the PR now."""
    answer: Dict[str, Any] = {}
    for attempt in range(_ATTEMPTS):
        if attempt:
            time.sleep(_RETRY_SECONDS)
        raw = _gh_json(
            project_root,
            *("pr", "view", str(pr_number), "--repo", repo),
            *("--json", "mergeStateStatus,reviewDecision,isDraft,baseRefName"),
        )
        if not isinstance(raw, dict):
            return Mergeability("UNKNOWN", None)
        answer = cast(Dict[str, Any], raw)
        if answer.get("mergeStateStatus") not in (None, "", "UNKNOWN"):
            break

    state = str(answer.get("mergeStateStatus") or "UNKNOWN")
    # GitHub reports a draft in its own field, next to an otherwise clean state.
    if answer.get("isDraft") and state not in ("BLOCKED", "DIRTY", "BEHIND"):
        state = "DRAFT"
    if state == "UNKNOWN":
        return Mergeability(state, None)
    reasons: List[str] = []
    if state in _STATE_REASONS:
        reasons.append(_STATE_REASONS[state])
    if answer.get("isDraft") and state != "DRAFT":
        reasons.append(_STATE_REASONS["DRAFT"])
    decision = answer.get("reviewDecision")
    if decision == "CHANGES_REQUESTED":
        reasons.append("a reviewer requested changes")
    elif decision == "REVIEW_REQUIRED":
        reasons.append("it still needs an approving review")
    if state == "BLOCKED":
        asked = _rule_reasons(project_root, repo, str(answer.get("baseRefName")))
        if asked:
            reasons.append(f"branch rules: {', '.join(asked)}")
    if state in ("BLOCKED", *_STATE_REASONS):
        return Mergeability(
            state, False, tuple(reasons) or ("a branch rule is not met",)
        )
    # CLEAN, HAS_HOOKS and UNSTABLE: an optional check failing blocks nothing.
    return Mergeability(state, True)
