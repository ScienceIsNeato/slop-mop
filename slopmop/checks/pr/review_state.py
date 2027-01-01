"""PR-level review verdicts, which inline threads do not cover (#386).

``reviewThreads`` returns inline comments only. A reviewer can also request
changes with the findings written in the review *body*, which has no thread and
no thread id — and GitHub holds a CHANGES_REQUESTED verdict until a new review
lands or someone dismisses it, so resolving every thread does not clear it. A
PR could therefore sit unmergeable while the feedback gate reported no
unresolved threads and passed.

This module is the review-verdict half of that gate: one query, the parsing,
and the human-readable explanation. It lives apart from ``comments.py`` because
that file holds the thread protocol and is already at the file-length limit.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any, Dict, List, Tuple, cast

from slopmop.checks.pr.review_bodies import (
    body_findings_as_findings,
    describe_body_findings,
    open_body_findings,
)
from slopmop.checks.timeouts import QUICK_COMMAND_TIMEOUT
from slopmop.core.result import CheckResult, CheckStatus, Finding, FindingLevel

_VERDICT_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED"})
from slopmop.core.run_context import current_run_level

_REVIEW_STATE_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewDecision
      headRefOid
      reviews(last: 30, states: [CHANGES_REQUESTED, APPROVED]) {
        nodes {
          state
          body
          submittedAt
          author { login }
          commit { oid }
        }
      }
      withText: reviews(
        last: 50, states: [COMMENTED, CHANGES_REQUESTED, APPROVED]
      ) {
        nodes {
          id
          url
          state
          body
          isMinimized
          author { login }
          comments { totalCount }
        }
      }
    }
  }
}
"""


def fetch_blocking_review_state(
    project_root: str, pr_number: int, owner: str, repo: str
) -> Dict[str, Any]:
    """Return the PR's review verdict and the reviews that block merging.

    Each blocking review is marked ``is_stale`` when it was submitted against
    an older commit. Stale matters: the code has moved since the verdict, so
    the fix may already be in and what is needed is a re-review rather than
    more code.

    ``available`` is False when the lookup failed. Nothing else in the payload
    is meaningful then: "I could not find out" is not "there is nothing to
    find", and collapsing the two is how a gate ends up reporting a clearance
    it never read. Callers must branch on it before reading ``reviews``.
    """
    try:
        result = subprocess.run(
            [
                "gh",
                "api",
                "graphql",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={repo}",
                "-F",
                f"number={pr_number}",
                "-f",
                f"query={_REVIEW_STATE_QUERY}",
            ],
            capture_output=True,
            text=True,
            timeout=QUICK_COMMAND_TIMEOUT,
            cwd=project_root,
        )
        if result.returncode != 0:
            return _unavailable()
        pull_request = (
            json.loads(result.stdout)
            .get("data", {})
            .get("repository", {})
            .get("pullRequest", {})
        )
    except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError):
        return _unavailable()

    if not pull_request:
        return _unavailable()

    pr_data: Dict[str, Any] = cast(Dict[str, Any], pull_request)
    head_oid = str(pr_data.get("headRefOid") or "")
    reviews_block: Dict[str, Any] = cast(Dict[str, Any], pr_data.get("reviews") or {})
    review_nodes: List[Dict[str, Any]] = cast(
        List[Dict[str, Any]], reviews_block.get("nodes") or []
    )

    # Only an author's latest *verdict* states their position. A later
    # APPROVED clears an earlier change request; a COMMENTED note does not,
    # because GitHub still holds the PR. Taking "latest review" literally let
    # an informational follow-up silently clear a blocker.
    latest_by_author: Dict[str, Dict[str, Any]] = {}
    for node in review_nodes:
        if node.get("state") not in _VERDICT_STATES:
            continue
        author_block: Dict[str, Any] = cast(Dict[str, Any], node.get("author") or {})
        latest_by_author[str(author_block.get("login") or "unknown")] = node

    blocking: List[Dict[str, Any]] = []
    for author, node in latest_by_author.items():
        if node.get("state") != "CHANGES_REQUESTED":
            continue
        commit_block: Dict[str, Any] = cast(Dict[str, Any], node.get("commit") or {})
        review_oid = str(commit_block.get("oid") or "")
        blocking.append(
            {
                "author": author,
                "body": str(node.get("body") or ""),
                "submitted_at": node.get("submittedAt"),
                "commit": review_oid,
                "is_stale": bool(head_oid and review_oid and review_oid != head_oid),
            }
        )

    return {
        "available": True,
        "decision": str(pr_data.get("reviewDecision") or ""),
        "head_oid": head_oid,
        "reviews": blocking,
        "body_findings": open_body_findings(
            cast(
                List[Dict[str, Any]],
                cast(Dict[str, Any], pr_data.get("withText") or {}).get("nodes") or [],
            )
        ),
    }


def _unavailable() -> Dict[str, Any]:
    """A lookup that did not happen. Never confusable with a clean one."""
    return {"available": False, "decision": "", "head_oid": "", "reviews": []}


def is_available(review_state: Dict[str, Any]) -> bool:
    """Whether the verdict was actually read."""
    return bool(review_state.get("available"))


def is_blocked(review_state: Dict[str, Any]) -> bool:
    """Whether GitHub is holding the PR, however little we can attribute.

    The reviews window is finite, so a CHANGES_REQUESTED decision can arrive
    with no review we can name. The decision is the authority; the reviews are
    only the explanation. Trusting the explanation over the authority is what
    let a blocked PR report clean.
    """
    return bool(
        blocking_reviews(review_state)
        or review_state.get("decision") == "CHANGES_REQUESTED"
    )


def blocking_reviews(review_state: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The change-requesting reviews in a state payload."""
    return cast(List[Dict[str, Any]], review_state.get("reviews") or [])


def all_stale(reviews: List[Dict[str, Any]]) -> bool:
    return bool(reviews) and all(review.get("is_stale") for review in reviews)


def describe_blocking_reviews(pr_number: int, review_state: Dict[str, Any]) -> str:
    """Explain a blocking verdict and what will actually clear it."""
    head = str(review_state.get("head_oid") or "")[:7]
    lines = [
        f"PR #{pr_number} is at CHANGES_REQUESTED and cannot merge.",
        "",
        "Resolving threads does not clear this: GitHub holds the verdict",
        "until a new review lands or this one is dismissed.",
        "",
    ]
    reviews = blocking_reviews(review_state)
    if not reviews:
        lines.append(
            "  • GitHub reports changes requested, but no matching review "
            "was returned."
        )
        lines.append(
            "    The reviews window is finite; open the PR on GitHub to see "
            "who is holding it."
        )
        return "\n".join(lines).rstrip()
    for review in reviews:
        commit = str(review.get("commit") or "")[:7]
        author = review.get("author")
        if review.get("is_stale"):
            lines.append(
                f"  • @{author} requested changes on {commit}, but HEAD is "
                f"now {head} — STALE."
            )
            lines.append(
                "    The code moved since this verdict, so the fix may "
                "already be in."
            )
            lines.append("    Needs a re-review or a dismissal, not more code.")
        else:
            lines.append(
                f"  • @{author} requested changes on {commit} (current HEAD) — live."
            )
        body = str(review.get("body") or "").strip()
        if body:
            lines.append(f"    Review body: {' '.join(body.split())[:300]}")
        lines.append("")
    return "\n".join(lines).rstrip()


def review_findings(pr_number: int, review_state: Dict[str, Any]) -> List[Finding]:
    """Location-less findings: a verdict belongs to the PR, not to a file.

    Emitting them keeps the blocker visible in Code Scanning rather than only
    in console output. SARIF permits location-less results.
    """
    reviews = blocking_reviews(review_state)
    if not reviews:
        # Blocked on the decision alone: still a blocker, just unattributable.
        return [
            Finding(
                message=(
                    f"PR #{pr_number} is at CHANGES_REQUESTED and cannot "
                    "merge; no matching review was returned."
                ),
                level=FindingLevel.ERROR,
            )
        ]
    stale_only = all_stale(reviews)
    findings: List[Finding] = []
    for review in reviews:
        stale_note = (
            f" (stale: reviewed {str(review.get('commit') or '')[:7]})"
            if review.get("is_stale")
            else ""
        )
        findings.append(
            Finding(
                message=(
                    f"@{review.get('author')} requested changes{stale_note} — "
                    f"PR #{pr_number} cannot merge until a new review lands "
                    "or this one is dismissed."
                ),
                level=FindingLevel.WARNING if stale_only else FindingLevel.ERROR,
            )
        )
    return findings


def remediation(reviews: List[Dict[str, Any]]) -> str:
    """What to actually do, which differs for a stale verdict."""
    if not reviews:
        return (
            "Open the PR on GitHub to see who requested changes, then get a "
            "re-review or have the verdict dismissed."
        )
    if all_stale(reviews):
        return (
            "Ask the reviewer to re-review, or dismiss the stale review on "
            "GitHub. Resolving threads will not clear the verdict."
        )
    return (
        "Address the review body findings above, then get a re-review. "
        "Resolving threads will not clear the verdict."
    )


def _severity(check: Any, when_blocking: str) -> Tuple[CheckStatus, str]:
    """Advisory on swab, blocking before the PR, as for unresolved threads."""
    if not check.config.get("fail_on_unresolved", True):
        return CheckStatus.WARNED, "fail_on_unresolved is off"
    if current_run_level() == "swab":
        return CheckStatus.WARNED, "warning now, failure on scour"
    return CheckStatus.FAILED, when_blocking


def no_threads_result(
    check: Any,
    project_root: str,
    pr_number: int,
    owner: str,
    repo: str,
    duration: float,
) -> CheckResult:
    """Decide the verdict when no inline thread is unresolved.

    No threads is not the same as nothing outstanding, which is the whole of
    #386: a reviewer can request changes with the findings in the review body,
    and that verdict outlives thread resolution. Returning a pass here told
    people a PR was clear while GitHub refused to merge it.

    Severity follows the rule the thread path already uses: advisory on swab,
    blocking before the PR. A stale verdict still counts — the PR still cannot
    merge — but the guidance says so, since the answer there is a re-review
    rather than another commit.
    """
    review_state = check._get_blocking_review_state(
        project_root, pr_number, owner, repo
    )

    if not is_available(review_state):
        # The one thing this gate must never do is report a clearance it did
        # not read. A failed lookup is reported as a failed lookup.
        return check._create_result(
            status=CheckStatus.WARNED,
            duration=duration,
            output=(
                f"PR #{pr_number}: no unresolved threads, but the review "
                "verdict could not be read — this is not a clean result"
            ),
            fix_suggestion=(
                "Check `gh auth status` and network access, then re-run. "
                "Until the verdict is readable, the PR may still be blocked."
            ),
            findings=[
                Finding(
                    message=(
                        f"Could not read the review verdict for PR "
                        f"#{pr_number}; the PR may be blocked."
                    ),
                    level=FindingLevel.WARNING,
                )
            ],
        )

    in_text = cast(List[Dict[str, Any]], review_state.get("body_findings") or [])
    if not is_blocked(review_state) and in_text:
        status, suffix = _severity(check, "open until dealt with")
        return check._create_result(
            status=status,
            duration=duration,
            output=(
                f"PR #{pr_number}: findings in review text — {suffix}\n\n"
                f"{describe_body_findings(pr_number, in_text)}"
            ),
            error="Findings in the text of a review are still open",
            fix_suggestion=(
                "Deal with each finding, then run the `sm buff resolve` command "
                "listed above. It hides the review on GitHub as resolved."
            ),
            status_detail=f"{sum(int(r['count']) for r in in_text)} in review text",
            findings=body_findings_as_findings(pr_number, in_text),
        )

    if not is_blocked(review_state):
        return check._create_result(
            status=CheckStatus.PASSED,
            duration=duration,
            output=f"✅ PR #{pr_number} has no unresolved comment threads",
        )

    reviews = blocking_reviews(review_state)
    stale_only = all_stale(reviews)
    status, suffix = _severity(check, "the PR cannot merge in this state")

    headline = (
        f"PR #{pr_number}: changes requested"
        f"{' (stale)' if stale_only else ''} — {suffix}"
    )
    return check._create_result(
        status=status,
        duration=duration,
        output=f"{headline}\n\n{describe_blocking_reviews(pr_number, review_state)}",
        fix_suggestion=remediation(reviews),
        findings=review_findings(pr_number, review_state),
    )
