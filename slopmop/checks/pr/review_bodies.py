"""Findings a reviewer could only put in the text of a review.

GitHub refuses inline comments on lines outside the diff, so CodeRabbit lists
those in the review body. They have no thread, and counting threads called a PR
resolved with such findings still open (#386).

With no thread to resolve, hiding the review on GitHub as resolved is what
clears them: ``sm buff resolve`` does that when given the review's id.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, cast

from slopmop.core.result import Finding, FindingLevel

_OUTSIDE_DIFF = re.compile(r"outside diff range comments?\s*\((\d+)\)", re.IGNORECASE)
_POSTED = re.compile(r"actionable comments posted:\s*(\d+)", re.IGNORECASE)


def _count_without_thread(review: Dict[str, Any]) -> int:
    """How many of the review's findings exist only in its text.

    The outside-diff heading says so directly. Otherwise, more findings
    announced than inline comments made means the rest are in the text.
    """
    body = str(review.get("body") or "")
    outside = sum(int(n) for n in _OUTSIDE_DIFF.findall(body))
    posted = _POSTED.search(body)
    comments = cast(Dict[str, Any], review.get("comments") or {})
    inline = comments.get("totalCount")
    unplaced = int(posted.group(1)) - inline if posted and inline is not None else 0
    return max(outside, unplaced, 0)


def open_body_findings(review_nodes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Reviews, oldest first, whose text holds findings nobody has cleared.

    Hiding a review clears it, and so does a later approval by its author.
    """
    open_reviews: List[Dict[str, Any]] = []
    for node in review_nodes:
        author_block = cast(Dict[str, Any], node.get("author") or {})
        author = str(author_block.get("login") or "unknown")
        if node.get("state") == "APPROVED":
            open_reviews = [r for r in open_reviews if r["author"] != author]
        if node.get("isMinimized"):
            continue
        count = _count_without_thread(node)
        if count:
            open_reviews.append(
                {
                    "id": str(node.get("id") or ""),
                    "author": author,
                    "count": count,
                    "url": str(node.get("url") or ""),
                }
            )
    return open_reviews


def describe_body_findings(pr_number: int, reviews: List[Dict[str, Any]]) -> str:
    total = sum(int(review["count"]) for review in reviews)
    lines = [
        f"PR #{pr_number} has {total} finding(s) written in a review's text.",
        "They have no thread, so they do not count as unresolved comments.",
        "",
    ]
    for review in reviews:
        lines.append(f"  • @{review['author']}: {review['count']}  {review['url']}")
        lines.append(
            f"    once dealt with: sm buff resolve {pr_number} {review['id']} "
            '--scenario fixed_in_code --message "..."'
        )
    return "\n".join(lines)


def body_findings_as_findings(
    pr_number: int, reviews: List[Dict[str, Any]]
) -> List[Finding]:
    return [
        Finding(
            message=(
                f"@{review['author']} left {review['count']} finding(s) in the text "
                f"of a review on PR #{pr_number}, outside any thread."
            ),
            level=FindingLevel.ERROR,
        )
        for review in reviews
    ]
