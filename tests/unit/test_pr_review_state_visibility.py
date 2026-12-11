"""No unresolved threads is not the same as nothing outstanding (#386).

``reviewThreads`` covers inline comments only. A reviewer can request changes
with the findings written in the review *body*, which has no thread and no
thread id — and GitHub holds a CHANGES_REQUESTED verdict until a new review
lands or someone dismisses it, so resolving every thread does not clear it.

The gate used to report a pass in exactly that state, telling people a PR was
clear while GitHub refused to merge it. These tests hold the line: a blocking
verdict is visible, a stale one is labelled as stale, and a superseded one does
not block.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import patch

from slopmop.checks.pr.comments import PRCommentsCheck
from slopmop.core.result import CheckStatus

HEAD = "8d73e6aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
OLDER = "3ef757dbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


def _graphql_payload(reviews: List[Dict[str, Any]], head: str = HEAD) -> str:
    return json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewDecision": "CHANGES_REQUESTED",
                        "headRefOid": head,
                        "reviews": {"nodes": reviews},
                    }
                }
            }
        }
    )


def _review(
    *,
    author: str = "coderabbitai",
    state: str = "CHANGES_REQUESTED",
    body: str = "",
    commit: str = HEAD,
) -> Dict[str, Any]:
    return {
        "state": state,
        "body": body,
        "submittedAt": "2026-12-11T06:04:34Z",
        "author": {"login": author},
        "commit": {"oid": commit},
    }


def _run_with(
    tmp_path: Path, review_state: Dict[str, Any], config: Dict[str, Any] | None = None
):
    (tmp_path / ".git").mkdir(exist_ok=True)
    check = PRCommentsCheck(config or {})
    with (
        patch.object(check, "_detect_pr_number", return_value=389),
        patch.object(check, "_get_repo_info", return_value=("owner", "repo")),
        patch.object(check, "_get_unresolved_threads", return_value=[]),
        patch.object(check, "_get_blocking_review_state", return_value=review_state),
    ):
        return check.run(str(tmp_path))


class TestBlockingReviewIsNotReportedClean:
    def test_changes_requested_with_no_threads_does_not_pass(
        self, tmp_path: Path
    ) -> None:
        """The exact #386 failure: zero threads, PR cannot merge."""
        result = _run_with(
            tmp_path,
            {
                "decision": "CHANGES_REQUESTED",
                "head_oid": HEAD,
                "reviews": [
                    {
                        "author": "coderabbitai",
                        "body": "",
                        "commit": HEAD,
                        "is_stale": False,
                        "submitted_at": None,
                    }
                ],
            },
        )

        assert (
            result.status != CheckStatus.PASSED
        ), "reported a pass on a PR that GitHub will not merge"
        assert "changes requested" in result.output.lower()

    def test_review_body_findings_are_surfaced(self, tmp_path: Path) -> None:
        """A finding in the review body has no thread, so it was invisible."""
        body = "The migration is unreachable after package installation."
        result = _run_with(
            tmp_path,
            {
                "decision": "CHANGES_REQUESTED",
                "head_oid": HEAD,
                "reviews": [
                    {
                        "author": "coderabbitai",
                        "body": body,
                        "commit": HEAD,
                        "is_stale": False,
                        "submitted_at": None,
                    }
                ],
            },
        )

        assert "unreachable after package installation" in result.output

    def test_guidance_says_resolving_threads_will_not_help(
        self, tmp_path: Path
    ) -> None:
        """The trap worth naming: thread resolution does not clear a verdict."""
        result = _run_with(
            tmp_path,
            {
                "decision": "CHANGES_REQUESTED",
                "head_oid": HEAD,
                "reviews": [
                    {
                        "author": "coderabbitai",
                        "body": "",
                        "commit": HEAD,
                        "is_stale": False,
                        "submitted_at": None,
                    }
                ],
            },
        )
        combined = f"{result.output} {result.fix_suggestion or ''}".lower()
        assert "will not clear the verdict" in combined

    def test_stale_verdict_is_labelled_stale(self, tmp_path: Path) -> None:
        """A verdict against an older commit needs a re-review, not code."""
        result = _run_with(
            tmp_path,
            {
                "decision": "CHANGES_REQUESTED",
                "head_oid": HEAD,
                "reviews": [
                    {
                        "author": "coderabbitai",
                        "body": "",
                        "commit": OLDER,
                        "is_stale": True,
                        "submitted_at": None,
                    }
                ],
            },
        )

        assert result.status != CheckStatus.PASSED
        assert "stale" in result.output.lower()
        assert "re-review" in (result.fix_suggestion or "").lower()

    def test_clean_review_state_still_passes(self, tmp_path: Path) -> None:
        result = _run_with(
            tmp_path, {"decision": "APPROVED", "head_oid": HEAD, "reviews": []}
        )
        assert result.status == CheckStatus.PASSED

    def test_unavailable_review_state_still_passes(self, tmp_path: Path) -> None:
        """A failed query must not invent a blocker it cannot see."""
        result = _run_with(tmp_path, {})
        assert result.status == CheckStatus.PASSED


class TestReviewStateParsing:
    def _state(self, payload: str, tmp_path: Path) -> Dict[str, Any]:
        check = PRCommentsCheck({})
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=payload, stderr=""
        )
        with patch("subprocess.run", return_value=completed):
            return check._get_blocking_review_state(str(tmp_path), 389, "owner", "repo")

    def test_stale_is_computed_from_the_review_commit(self, tmp_path: Path) -> None:
        state = self._state(_graphql_payload([_review(commit=OLDER)]), tmp_path)
        assert len(state["reviews"]) == 1
        assert state["reviews"][0]["is_stale"] is True

    def test_review_on_head_is_not_stale(self, tmp_path: Path) -> None:
        state = self._state(_graphql_payload([_review(commit=HEAD)]), tmp_path)
        assert state["reviews"][0]["is_stale"] is False

    def test_later_approval_supersedes_earlier_changes_requested(
        self, tmp_path: Path
    ) -> None:
        """Only an author's latest review counts as their position."""
        payload = _graphql_payload(
            [
                _review(state="CHANGES_REQUESTED", commit=OLDER),
                _review(state="APPROVED", commit=HEAD),
            ]
        )
        state = self._state(payload, tmp_path)
        assert state["reviews"] == [], "an approval after the request still blocked"

    def test_each_author_is_tracked_separately(self, tmp_path: Path) -> None:
        payload = _graphql_payload(
            [
                _review(author="alice", state="APPROVED"),
                _review(author="bob", state="CHANGES_REQUESTED"),
            ]
        )
        state = self._state(payload, tmp_path)
        assert [r["author"] for r in state["reviews"]] == ["bob"]

    def test_failed_query_returns_empty(self, tmp_path: Path) -> None:
        check = PRCommentsCheck({})
        completed = subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="boom"
        )
        with patch("subprocess.run", return_value=completed):
            assert check._get_blocking_review_state(str(tmp_path), 389, "o", "r") == {}

    def test_timeout_returns_empty(self, tmp_path: Path) -> None:
        check = PRCommentsCheck({})
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("gh", 1)):
            assert check._get_blocking_review_state(str(tmp_path), 389, "o", "r") == {}

    def test_malformed_json_returns_empty(self, tmp_path: Path) -> None:
        state = self._state("not json", tmp_path)
        assert state == {}


class TestSeverityFollowsRunLevel:
    """Advisory on swab, blocking before the PR — the documented rule.

    Blocking on swab would deadlock the normal order of work: you fix the
    code, try to commit, and the verdict is still standing on GitHub because
    you have not pushed yet.
    """

    _BLOCKING = {
        "decision": "CHANGES_REQUESTED",
        "head_oid": HEAD,
        "reviews": [
            {
                "author": "coderabbitai",
                "body": "",
                "commit": HEAD,
                "is_stale": False,
                "submitted_at": None,
            }
        ],
    }

    def test_swab_warns_rather_than_blocking_the_commit(self, tmp_path: Path) -> None:
        from slopmop.core.run_context import run_level

        with run_level("swab"):
            result = _run_with(tmp_path, self._BLOCKING)
        assert result.status == CheckStatus.WARNED
        assert "failure on scour" in result.output

    def test_targeted_run_takes_the_stricter_reading(self, tmp_path: Path) -> None:
        """A -g run declares no level, so it must not report more softly."""
        from slopmop.core.run_context import run_level

        with run_level(None):
            result = _run_with(tmp_path, self._BLOCKING)
        assert result.status == CheckStatus.FAILED

    def test_fail_on_unresolved_off_downgrades_to_a_warning(
        self, tmp_path: Path
    ) -> None:
        result = _run_with(
            tmp_path, self._BLOCKING, config={"fail_on_unresolved": False}
        )
        assert result.status == CheckStatus.WARNED
        assert "fail_on_unresolved is off" in result.output


class TestReviewStateEdgeCases:
    def test_missing_pull_request_returns_empty(self, tmp_path: Path) -> None:
        """A query that resolves to no PR must not claim a clean verdict."""
        from slopmop.checks.pr.review_state import fetch_blocking_review_state

        payload = json.dumps({"data": {"repository": {"pullRequest": None}}})
        completed = subprocess.CompletedProcess(
            args=[], returncode=0, stdout=payload, stderr=""
        )
        with patch("subprocess.run", return_value=completed):
            assert (
                fetch_blocking_review_state(str(tmp_path), 389, "o", "r") == {}
            )

    def test_module_entry_shim_imports(self) -> None:
        """python -m slopmop.migrations must resolve to the runner."""
        import slopmop.migrations.__main__ as shim
        from slopmop.migrations._runner import main

        assert shim.main is main
