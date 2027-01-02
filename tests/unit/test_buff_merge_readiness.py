"""buff's "clean" has to mean the PR can merge (#386)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import Mock

import pytest

from slopmop.checks.pr import comments as comments_mod
from slopmop.checks.pr import review_state
from slopmop.checks.pr.comments import PRCommentsCheck
from slopmop.checks.pr.review_bodies import open_body_findings
from slopmop.cli import _buff_mergeability as merge_mod
from slopmop.cli import _buff_status as status_mod
from slopmop.cli import buff as buff_mod
from slopmop.cli._buff_mergeability import Mergeability, fetch_mergeability
from slopmop.cli.buff_narration import print_inspect_state_summary
from slopmop.core.result import CheckStatus
from tests.conftest import make_feedback_result

OUTSIDE = (
    "**Actionable comments posted: 3**\n\n> [!CAUTION]\n"
    "> Some comments are outside the diff\n>\n"
    "> **⚠️ Outside diff range comments (1)**\n"
)
APPROVAL_RULE = [
    {"type": "deletion", "parameters": None},
    {
        "type": "pull_request",
        "parameters": {
            "required_approving_review_count": 0,
            "require_extra_approval_for_unattributed_changes": True,
        },
    },
]


def _gh(monkeypatch: pytest.MonkeyPatch, rules: Any = None, *states: str) -> None:
    """Answer ``gh pr view`` with each state in turn, and the rules call."""
    remaining = list(states)

    def answer(_root: str, *args: str) -> Any:
        if args[0] == "api":
            assert args[1] == "repos/o/r/rules/branches/main"
            return rules
        state = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return {"mergeStateStatus": state, "baseRefName": "main"}

    monkeypatch.setattr(merge_mod, "_gh_json", answer)
    monkeypatch.setattr(merge_mod.time, "sleep", lambda _s: None)


class TestReadingMergeability:
    @pytest.mark.parametrize("state", ["CLEAN", "HAS_HOOKS", "UNSTABLE"])
    def test_mergeable(self, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
        _gh(monkeypatch, None, state)
        assert fetch_mergeability("/r", "o/r", 1).can_merge is True

    def test_a_block_names_the_branch_rule(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gh(monkeypatch, APPROVAL_RULE, "BLOCKED")
        merge = fetch_mergeability("/r", "o/r", 1)
        assert merge.can_merge is False
        assert not merge.needs_work
        assert "extra approval" in merge.describe()

    @pytest.mark.parametrize("state", ["CLEAN", "BLOCKED", "DIRTY"])
    def test_a_draft_cannot_merge(
        self, monkeypatch: pytest.MonkeyPatch, state: str
    ) -> None:
        view = {"mergeStateStatus": state, "isDraft": True, "baseRefName": "main"}
        monkeypatch.setattr(
            merge_mod, "_gh_json", lambda _r, *a: None if a[0] == "api" else view
        )
        merge = fetch_mergeability("/r", "o/r", 1)
        assert merge.can_merge is False
        assert "it is a draft" in merge.describe()
        assert merge.needs_work is (state == "DIRTY")

    def test_conflicts_and_a_stale_base_need_work(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gh(monkeypatch, None, "DIRTY")
        merge = fetch_mergeability("/r", "o/r", 1)
        assert merge.needs_work and "conflicts" in merge.describe()
        _gh(monkeypatch, None, "BEHIND")
        merge = fetch_mergeability("/r", "o/r", 1)
        assert merge.needs_work and "behind" in merge.describe()

    def test_it_waits_while_github_is_still_working_it_out(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _gh(monkeypatch, None, "UNKNOWN", "CLEAN")
        assert fetch_mergeability("/r", "o/r", 1).can_merge is True
        _gh(monkeypatch, None, "UNKNOWN")
        assert fetch_mergeability("/r", "o/r", 1).can_merge is None

    def test_a_failed_lookup_is_not_an_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(merge_mod, "bounded_run", Mock(side_effect=OSError))
        merge = fetch_mergeability("/r", "o/r", 1)
        assert merge.can_merge is None
        assert "unknown" in merge.describe()


BLOCKED = Mergeability("BLOCKED", False, ("it still needs an approving review",))
CONFLICT = Mergeability("DIRTY", False, ("it conflicts with the base branch",))
BEHIND = Mergeability("BEHIND", False, ("the branch is behind its base",))
UNKNOWN = Mergeability("UNKNOWN", None)
GREEN = [{"name": "ci", "state": "SUCCESS", "bucket": "pass"}]


@pytest.mark.parametrize(
    ("merge", "checks", "state", "exit_code"),
    [
        (Mergeability("CLEAN", True), GREEN, "clean", 0),
        (BLOCKED, GREEN, "merge_blocked", 0),
        (CONFLICT, GREEN, "merge_blocked", 1),
        (BEHIND, GREEN, "merge_blocked", 1),
        (UNKNOWN, GREEN, "merge_unknown", 0),
        # Conflicts keep GitHub from starting CI at all.
        (CONFLICT, [], "merge_blocked", 1),
        (BLOCKED, [], "no_checks_feedback_resolved", 0),
    ],
)
def test_status_reports_what_github_says(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    merge: Mergeability,
    checks: List[Dict[str, Any]],
    state: str,
    exit_code: int,
) -> None:
    for name, value in {
        "_get_repo_slug": "o/r",
        "resolve_pr_number_with_source": (84, "explicit"),
        "_fetch_checks": (checks, ""),
        "_run_pr_feedback_gate": make_feedback_result(CheckStatus.PASSED),
        "_fetch_mergeability": merge,
        "_fire_buff_hook": None,
        "print_pr_selection_trace": None,
    }.items():
        monkeypatch.setattr(status_mod, name, Mock(return_value=value))
    monkeypatch.setattr(buff_mod, "_warn_if_pr_worktree_mismatch", Mock())

    assert status_mod.cmd_buff_status(84, False, 1, json_output=True) == exit_code
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["overall_state"] == state
    assert data["mergeability"] == merge.as_dict()

    status_mod.cmd_buff_status(84, False, 1)
    out = capsys.readouterr().out
    assert f"Merge: {merge.describe()}" in out
    assert ("Final PR state: clean" in out) is (state == "clean")


def test_inspect_does_not_call_a_blocked_pr_clean(
    capsys: pytest.CaptureFixture[str],
) -> None:
    payload = {"mergeability": {**BLOCKED.as_dict(), "detail": BLOCKED.describe()}}
    print_inspect_state_summary(
        scan_exit=0,
        payload=payload,
        feedback_result=make_feedback_result(CheckStatus.PASSED),
        json_output=False,
    )
    out = capsys.readouterr().out
    assert "Overall: not ready to merge" in out
    assert "Merge: blocked - it still needs an approving review" in out


@pytest.mark.parametrize(
    ("merge", "expected"), [(BLOCKED, 0), (CONFLICT, 1), (BEHIND, 1)]
)
def test_inspect_fails_when_the_branch_needs_work(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    merge: Mergeability,
    expected: int,
) -> None:
    monkeypatch.setattr(buff_mod, "_print_inspect_output", Mock())
    passed = make_feedback_result(CheckStatus.PASSED)
    payload = {"mergeability": {**merge.as_dict(), "detail": merge.describe()}}
    assert buff_mod._resolve_inspect_verdict(0, payload, passed)[0] == expected
    buff_mod._render_inspect_result(
        exit_code=expected,
        scan_unavailable=False,
        scan_kind="",
        scan_exit=0,
        payload=payload,
        feedback_result=passed,
    )
    out = capsys.readouterr().out
    assert (f"cannot merge yet - {merge.reasons[0]}" in out) is bool(expected)


def test_unread_feedback_is_an_error_that_says_what_to_do(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    unread = review_state.unread_result(
        PRCommentsCheck({}), 84, "the review threads", 0.1
    )
    monkeypatch.setattr(buff_mod, "_run_pr_feedback_gate", lambda *_a: unread)
    monkeypatch.setattr(buff_mod, "_get_repo_slug", lambda *_a: "o/r")
    monkeypatch.setattr(buff_mod, "resolve_pr_number", lambda *_a: 84)

    def inspect() -> int:
        exit_code = buff_mod._resolve_inspect_verdict(0, {}, unread)[0]
        buff_mod._render_inspect_failure(
            scan_exit=0,
            scan_unavailable=False,
            scan_kind="",
            feedback_result=unread,
            json_output=False,
        )
        return exit_code

    for command in (
        lambda: buff_mod._cmd_buff_verify(84),
        lambda: buff_mod._cmd_buff_iterate(84),
        lambda: status_mod._render_status_feedback_blocker(unread, no_checks=False),
        inspect,
    ):
        assert command() == 1
        out = capsys.readouterr().out
        assert "the review threads could not be read" in out
        assert "gh auth status" in out


def _review_holding(
    body: str = "",
    state: str = "COMMENTED",
    inline: Optional[int] = 2,
    hidden: bool = False,
    author: str = "coderabbitai",
) -> Dict[str, Any]:
    return {
        "id": "PRR_1",
        "url": "https://example.test/r1",
        "state": state,
        "body": body,
        "isMinimized": hidden,
        "author": {"login": author},
        "comments": {"totalCount": inline},
    }


class TestFindingsInReviewText:
    @pytest.mark.parametrize(
        ("reviews", "count"),
        [
            ([_review_holding(OUTSIDE)], 1),
            ([_review_holding("**Actionable comments posted: 3**", inline=1)], 2),
            # All of them are threads, which the gate already counts.
            ([_review_holding("**Actionable comments posted: 2**", inline=2)], 0),
            ([_review_holding("Looks good, 3 comments")], 0),
            ([_review_holding(OUTSIDE, hidden=True)], 0),
            ([_review_holding(OUTSIDE), _review_holding(state="APPROVED")], 0),
            (
                [
                    _review_holding(OUTSIDE),
                    _review_holding(state="APPROVED", author="other"),
                ],
                1,
            ),
            ([_review_holding(state="APPROVED"), _review_holding(OUTSIDE)], 1),
        ],
    )
    def test_what_is_still_open(
        self, reviews: List[Dict[str, Any]], count: int
    ) -> None:
        assert sum(r["count"] for r in open_body_findings(reviews)) == count

    def test_the_gate_fails_and_says_how_to_clear_it(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        pull_request = {
            "reviewDecision": None,
            "headRefOid": "abc",
            "reviews": {"nodes": []},
            "withText": {"nodes": [_review_holding(OUTSIDE)]},
        }
        reply = json.dumps({"data": {"repository": {"pullRequest": pull_request}}})
        monkeypatch.setattr(
            review_state.subprocess,
            "run",
            Mock(return_value=Mock(returncode=0, stdout=reply)),
        )
        check = PRCommentsCheck({})
        monkeypatch.setattr(check, "_detect_pr_number", lambda _root: 7)
        monkeypatch.setattr(check, "_get_repo_info", lambda _root: ("o", "r"))
        monkeypatch.setattr(check, "_get_unresolved_threads", lambda *_a: [])
        result = check.run(str(tmp_path))
        assert result.status is CheckStatus.FAILED
        assert "sm buff resolve 7 PRR_1" in result.output

    @pytest.mark.parametrize("blocker", ["verdict", "thread"])
    def test_it_is_listed_next_to_another_blocker(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, blocker: str
    ) -> None:
        check = PRCommentsCheck({})
        thread = {"thread_id": "PRRT_1", "body": "fix", "author": "a", "path": "a.py"}
        state: Dict[str, Any] = {
            "available": True,
            "decision": "CHANGES_REQUESTED" if blocker == "verdict" else "",
            "reviews": [],
            "body_findings": open_body_findings([_review_holding(OUTSIDE)]),
        }
        threads = [thread] if blocker == "thread" else []
        monkeypatch.setattr(check, "_detect_pr_number", lambda *_a: 7)
        monkeypatch.setattr(check, "_get_repo_info", lambda *_a: ("o", "r"))
        monkeypatch.setattr(check, "_get_unresolved_threads", lambda *_a: threads)
        monkeypatch.setattr(check, "_get_blocking_review_state", lambda *_a: state)
        result = check.run(str(tmp_path))
        assert result.status is CheckStatus.FAILED
        assert "sm buff resolve 7 PRR_1" in result.output
        assert "1 in review text" in str(result.status_detail)
        assert len(result.findings) == 2

        state["available"] = False
        if blocker == "thread":
            assert "reviews could not be read" in check.run(str(tmp_path)).output

    def _pages(
        self, monkeypatch: pytest.MonkeyPatch, older: Optional[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """The state read when the finding is on the second page back."""

        def reply(command: List[str], **_kwargs: Any) -> Any:
            block: Optional[Dict[str, Any]] = older
            if "before=cursor" not in command:
                info = {"hasPreviousPage": True, "startCursor": "cursor"}
                block = {"nodes": [_review_holding("thanks")], "pageInfo": info}
            pull_request = {"headRefOid": "abc", "withText": block}
            data = {"repository": {"pullRequest": pull_request}}
            return Mock(returncode=0 if block else 1, stdout=json.dumps({"data": data}))

        monkeypatch.setattr(review_state.subprocess, "run", reply)
        return review_state.fetch_blocking_review_state("/r", 7, "o", "r")

    def test_older_pages_are_read_too(self, monkeypatch: pytest.MonkeyPatch) -> None:
        state = self._pages(monkeypatch, {"nodes": [_review_holding(OUTSIDE)]})
        assert [r["count"] for r in state["body_findings"]] == [1]

    @pytest.mark.parametrize(
        "reply",
        [
            Mock(returncode=1, stdout=""),
            Mock(returncode=0, stdout='{"data": {"repository": null}}'),
            Mock(returncode=0, stdout="not json"),
        ],
    )
    def test_threads_that_cannot_be_read_are_not_no_threads(
        self, monkeypatch: pytest.MonkeyPatch, reply: Any
    ) -> None:
        check = PRCommentsCheck({})
        monkeypatch.setattr(check, "_detect_pr_number", lambda *_a: 7)
        monkeypatch.setattr(check, "_get_repo_info", lambda *_a: ("o", "r"))
        monkeypatch.setattr(check, "_detect_pending_reviews", lambda *_a: None)
        clear = {"available": True, "reviews": [], "body_findings": []}
        monkeypatch.setattr(check, "_get_blocking_review_state", lambda *_a: clear)
        monkeypatch.setattr(comments_mod.subprocess, "run", lambda *_a, **_k: reply)
        result = check.run("/r")
        assert result.status is CheckStatus.WARNED
        assert "threads could not be read" in result.output

    def test_a_page_that_cannot_be_read_is_not_an_answer(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        assert self._pages(monkeypatch, None)["available"] is False

    @pytest.mark.parametrize(
        ("target", "mutation"),
        [("PRR_1", "minimizeComment"), ("PRRT_1", "resolveReviewThread")],
    )
    def test_resolve_takes_either_kind_of_id(
        self, monkeypatch: pytest.MonkeyPatch, target: str, mutation: str
    ) -> None:
        run = Mock(return_value=Mock(returncode=0))
        monkeypatch.setattr(buff_mod.subprocess, "run", run)
        buff_mod._resolve_review_thread("/r", target)
        sent = " ".join(run.call_args.args[0])
        assert mutation in sent and f"threadId={target}" in sent
