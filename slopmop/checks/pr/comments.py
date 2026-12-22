"""PR comments check - fails if unresolved PR comments exist.

This check is designed to help AI agents systematically address PR feedback
before pushing or completing a PR. When unresolved comments exist, it provides
clear guidance on the strategic process for addressing them.
"""

import json
import os
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from slopmop.checks.base import (
    BaseCheck,
    CheckRole,
    ConfigField,
    Flaw,
    GateCategory,
    GateLevel,
)
from slopmop.checks.pr.review_state import (
    fetch_blocking_review_state,
    no_threads_result,
)
from slopmop.checks.timeouts import PROBE_TIMEOUT, QUICK_COMMAND_TIMEOUT
from slopmop.constants import NOT_A_GIT_REPO, action_buff_inspect_pr
from slopmop.core.result import CheckResult, CheckStatus, Finding
from slopmop.core.run_context import current_run_level


class _PendingReviewsError(Exception):
    """Raised when CI checks are still pending/queued for the PR HEAD commit."""


class PRCommentsCheck(BaseCheck):
    """PR comment resolution enforcement.

    Wraps the GitHub CLI (gh) to detect unresolved PR review
    threads. Fails if any threads are still open, ensuring all
    reviewer feedback is addressed before merge.

    Level: scour (PR readiness context required)

    Configuration:
      fail_on_unresolved: False (default) — warn when unresolved
          comments exist. Set to True to fail the gate instead.

    Common failures:
      Unresolved comments: Address each comment thread, then
          resolve it via the GitHub UI or gh CLI. Follow the
          PR closing protocol for systematic resolution.
      No PR context: This gate only runs on PR branches. If
          you're on main or a non-PR branch, it skips.
      gh CLI not available: Install GitHub CLI:
          https://cli.github.com/

    Re-check:
      sm scour -g myopia:ignored-feedback --verbose
    """

    level = GateLevel.SWAB
    role = CheckRole.DIAGNOSTIC

    PROTOCOL_VERSION = "pr-feedback-v1"
    RESOLUTION_REASON_PRIORITY = [
        "fixed_in_code",
        "invalid_with_explanation",
        "no_longer_applicable",
        "out_of_scope_ticketed",
        "needs_human_feedback",
    ]
    CATEGORY_IMPACT_SCORES = {
        "🔐 Security": (95, 90),
        "🐛 Logic/Correctness": (90, 95),
        "🏗️ Architecture": (88, 92),
        "⚡ Performance": (80, 78),
        "🧪 Testing": (70, 72),
        "📚 Documentation": (35, 25),
        "🎨 Style": (20, 15),
        "❓ Question": (50, 55),
        "💭 General": (45, 45),
    }

    @property
    def name(self) -> str:
        return "ignored-feedback"

    @property
    def display_name(self) -> str:
        return "💬 Unresolved PR Comments"

    @property
    def gate_description(self) -> str:
        return "💬 Checks for unresolved PR review threads"

    @property
    def category(self) -> GateCategory:
        return GateCategory.MYOPIA

    @property
    def flaw(self) -> Flaw:
        return Flaw.LAZINESS

    @property
    def config_schema(self) -> List[ConfigField]:
        return [
            ConfigField(
                name="fail_on_unresolved",
                field_type="bool",
                default=True,
                description=(
                    "Fail when unresolved PR comments exist. A warning is easy "
                    "for an agent optimising for a green board to walk past, "
                    "which is exactly the behaviour this gate exists to stop."
                ),
                permissiveness="true_is_stricter",
            ),
        ]

    def is_applicable(self, project_root: str) -> bool:
        """Check is applicable if we can detect a PR context."""
        # Check if we're in a git repo
        git_dir = os.path.join(project_root, ".git")
        if not os.path.isdir(git_dir):
            return False

        # Check if gh CLI is available
        try:
            result = subprocess.run(
                ["gh", "--version"],
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT,
                cwd=project_root,
            )
            if result.returncode != 0:
                return False
        except (subprocess.TimeoutExpired, FileNotFoundError):
            return False

        # Try to detect if we're in a PR context
        pr_number = self._detect_pr_number(project_root)
        return pr_number is not None

    def skip_reason(self, project_root: str) -> str:
        """Return skip reason when git or PR context is unavailable."""
        git_dir = os.path.join(project_root, ".git")
        if not os.path.isdir(git_dir):
            return NOT_A_GIT_REPO

        try:
            result = subprocess.run(
                ["gh", "--version"],
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT,
                cwd=project_root,
            )
            if result.returncode != 0:
                return "GitHub CLI (gh) not available"
        except FileNotFoundError:
            return "GitHub CLI (gh) not installed"
        except subprocess.TimeoutExpired:
            return "GitHub CLI check timed out"

        pr_number = self._detect_pr_number(project_root)
        if pr_number is None:
            return "No PR context detected (not on a PR branch)"

        return "PR comments check not applicable"

    def _detect_pr_number(self, project_root: str) -> Optional[int]:
        """Detect PR number from current context.

        Checks:
        1. Environment variable (CI context)
        2. GitHub Actions GITHUB_REF (refs/pull/N/merge format)
        3. GitHub event payload file (GITHUB_EVENT_PATH)
        4. Current branch has an open PR (via gh pr list --head <branch>)
        """
        # Check explicit CI environment variables first
        for env_var in [
            "GITHUB_PR_NUMBER",
            "PR_NUMBER",
            "PULL_REQUEST_NUMBER",
        ]:
            pr_num = os.environ.get(env_var)
            if pr_num:
                try:
                    return int(pr_num)
                except ValueError:
                    pass

        # Check GitHub Actions GITHUB_REF (format: refs/pull/N/merge)
        github_ref = os.environ.get("GITHUB_REF", "")
        if github_ref.startswith("refs/pull/"):
            try:
                # Extract number from refs/pull/N/merge
                parts = github_ref.split("/")
                if len(parts) >= 3:
                    return int(parts[2])
            except (ValueError, IndexError):
                pass

        # Check GitHub Actions event payload
        event_path = os.environ.get("GITHUB_EVENT_PATH")
        if event_path and os.path.exists(event_path):
            try:
                with open(event_path) as f:
                    event_data = json.load(f)
                    # pull_request event
                    if "pull_request" in event_data:
                        return event_data["pull_request"].get("number")
                    # issue_comment on a PR
                    if "issue" in event_data and event_data.get("issue", {}).get(
                        "pull_request"
                    ):
                        return event_data["issue"].get("number")
            except (json.JSONDecodeError, IOError, KeyError):
                pass

        # Try to detect from current branch using gh CLI
        try:
            # First, get the current branch name
            branch_result = subprocess.run(
                ["git", "branch", "--show-current"],
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT,
                cwd=project_root,
            )
            if branch_result.returncode != 0 or not branch_result.stdout.strip():
                return None

            current_branch = branch_result.stdout.strip()

            # Use gh pr list --head to find the PR for THIS specific branch
            # (gh pr view can return PRs from other branches)
            result = subprocess.run(
                [
                    "gh",
                    "pr",
                    "list",
                    "--head",
                    current_branch,
                    "--json",
                    "number",
                    "--limit",
                    "1",
                ],
                capture_output=True,
                text=True,
                timeout=10,
                cwd=project_root,
            )
            if result.returncode == 0:
                data = json.loads(result.stdout)
                if data and len(data) > 0:
                    return data[0].get("number")
        except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError):
            pass

        return None

    def _get_repo_info(self, project_root: str) -> Tuple[str, str]:
        """Get repository owner and name.

        Checks (in order):
        1. GITHUB_REPOSITORY env var (always set in GitHub Actions, no auth needed)
        2. gh repo view CLI (requires gh auth, works locally)
        3. Git remote URL parsing (works for any cloned repo, no auth needed)
        """
        # Check GITHUB_REPOSITORY env var first (format: "owner/repo")
        github_repo = os.environ.get("GITHUB_REPOSITORY", "")
        if "/" in github_repo:
            parts = github_repo.split("/", 1)
            if len(parts) == 2 and parts[0] and parts[1]:
                return parts[0], parts[1]

        # Try gh CLI (works when user has gh auth configured)
        try:
            result = subprocess.run(
                ["gh", "repo", "view", "--json", "owner,name"],
                capture_output=True,
                text=True,
                timeout=10,
                cwd=project_root,
            )
            if result.returncode == 0:
                data = json.loads(result.stdout)
                owner = data.get("owner", {}).get("login", "")
                name = data.get("name", "")
                if owner and name:
                    return owner, name
        except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError):
            pass

        # Fall back to parsing git remote URL (works for public repos, no auth)
        return self._parse_repo_from_git_remote(project_root)

    @staticmethod
    def _parse_repo_from_git_remote(project_root: str) -> Tuple[str, str]:
        """Extract owner/repo from the git remote 'origin' URL.

        Handles both HTTPS and SSH formats:
          https://github.com/owner/repo.git
          git@github.com:owner/repo.git
        """
        try:
            result = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT,
                cwd=project_root,
            )
            if result.returncode != 0:
                return "", ""

            url = result.stdout.strip()
            # Match HTTPS: https://github.com/owner/repo(.git)
            # Match SSH:   git@github.com:owner/repo(.git)
            match = re.search(r"github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$", url)
            if match:
                return match.group(1), match.group(2)
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass
        return "", ""

    def _detect_pending_reviews(
        self, project_root: str, pr_number: int, owner: str, repo: str
    ) -> Optional[str]:
        """Check if any reviews are pending or in progress (e.g., Cursor Bugbot).

        Returns a message if pending reviews are detected, None otherwise.
        """
        check_run_query = """
        query($owner: String!, $name: String!, $number: Int!) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              commits(last: 1) {
                nodes {
                  commit {
                    checkSuites(first: 10) {
                      nodes {
                        checkRuns(first: 10) {
                          nodes {
                            name
                            status
                            conclusion
                          }
                        }
                      }
                    }
                  }
                }
              }
            }
          }
        }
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
                    f"query={check_run_query}",
                ],
                capture_output=True,
                text=True,
                timeout=QUICK_COMMAND_TIMEOUT,
                cwd=project_root,
            )

            if result.returncode == 0:
                parsed: Dict[str, Any] = json.loads(result.stdout)
                data_root: Dict[str, Any] = parsed.get("data") or {}
                commits: List[Dict[str, Any]] = (
                    data_root.get("repository", {})
                    .get("pullRequest", {})
                    .get("commits", {})
                    .get("nodes", [])
                )

                # Only care about review bots — not general CI jobs.
                # General CI jobs (unit tests, docker, etc.) are expected to
                # be running alongside this check; flagging them would cause
                # the gate to fail inside CI itself.
                _REVIEW_BOT_NAMES = {"cursor bugbot"}

                # Check for in-progress review bots by iterating through check suites
                pending_checks: List[str] = []
                for commit_node in commits:
                    commit: Dict[str, Any] = commit_node.get("commit", {})
                    check_suites: List[Dict[str, Any]] = commit.get(
                        "checkSuites", {}
                    ).get("nodes", [])
                    for suite in check_suites:
                        check_runs: List[Dict[str, Any]] = suite.get(
                            "checkRuns", {}
                        ).get("nodes", [])
                        for run in check_runs:
                            name: str = run.get("name", "")
                            status: str = run.get("status", "")
                            if (
                                name.strip().lower() in _REVIEW_BOT_NAMES
                                and status != "COMPLETED"
                            ):
                                pending_checks.append(name)

                if pending_checks:
                    checks_str = ", ".join(f"'{c}'" for c in pending_checks)
                    return (
                        f"Pending reviews detected: {checks_str} are still in progress. "
                        "Assuming more feedback incoming. Rerun after all reviews complete."
                    )
        except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError):
            pass

        return None

    def _get_unresolved_threads(
        self, project_root: str, pr_number: int, owner: str, repo: str
    ) -> List[Dict[str, Any]]:
        """Fetch unresolved comment threads from GitHub."""
        # Check for pending reviews first (e.g., Cursor Bugbot in progress)
        pending_msg = self._detect_pending_reviews(project_root, pr_number, owner, repo)
        if pending_msg:
            raise _PendingReviewsError(pending_msg)

        graphql_query = """
        query($owner: String!, $name: String!, $number: Int!) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              reviewThreads(first: 100) {
                nodes {
                  id
                  isResolved
                  isOutdated
                  comments(first: 5) {
                    nodes {
                      body
                      path
                      line
                      author { login }
                      createdAt
                    }
                  }
                }
              }
            }
          }
        }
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
                    f"query={graphql_query}",
                ],
                capture_output=True,
                text=True,
                timeout=QUICK_COMMAND_TIMEOUT,
                cwd=project_root,
            )

            if result.returncode != 0:
                return []

            data = json.loads(result.stdout)
            threads = (
                data.get("data", {})
                .get("repository", {})
                .get("pullRequest", {})
                .get("reviewThreads", {})
                .get("nodes", [])
            )

            # Filter to unresolved threads
            unresolved: List[Dict[str, Any]] = []
            for thread in threads:
                if not thread.get("isResolved", True):
                    comments = thread.get("comments", {}).get("nodes", [])
                    if comments:
                        first_comment = comments[0]
                        author = first_comment.get("author", {}).get("login", "unknown")
                        # github-advanced-security threads are Code
                        # Scanning alerts surfaced as PR comments.  Those
                        # are already tracked in the Security tab — and
                        # when slop-mop's own SARIF output is the source,
                        # re-flagging them here creates a feedback loop:
                        # we flag the comment → new SARIF alert → new
                        # gh-adv-sec comment → next run flags that.
                        if author == "github-advanced-security":
                            continue
                        unresolved.append(
                            {
                                "thread_id": thread.get("id"),
                                "is_outdated": thread.get("isOutdated", False),
                                "body": first_comment.get("body", ""),
                                "author": author,
                                "path": first_comment.get("path"),
                                "line": first_comment.get("line"),
                                "created_at": first_comment.get("createdAt"),
                            }
                        )

            return unresolved

        except (subprocess.TimeoutExpired, json.JSONDecodeError, FileNotFoundError):
            return []

    def _get_blocking_review_state(
        self, project_root: str, pr_number: int, owner: str, repo: str
    ) -> Dict[str, Any]:
        """Review verdict and blocking reviews — see ``review_state``.

        Kept as a method so callers and tests have one seam for the whole
        review-verdict lookup.
        """
        return fetch_blocking_review_state(project_root, pr_number, owner, repo)

    # Category keyword mappings for comment classification
    _COMMENT_CATEGORIES = [
        (
            "🔐 Security",
            [
                "security",
                "vulnerability",
                "injection",
                "xss",
                "auth",
                "password",
                "secret",
                "credential",
                "permission",
                "sanitize",
                "escape",
                "unsafe",
            ],
        ),
        (
            "🐛 Logic/Correctness",
            [
                "bug",
                "incorrect",
                "wrong",
                "error",
                "fix",
                "broken",
                "fail",
                "crash",
                "exception",
                "null",
                "undefined",
                "race condition",
                "deadlock",
            ],
        ),
        (
            "🏗️ Architecture",
            [
                "architecture",
                "design",
                "pattern",
                "refactor",
                "abstract",
                "interface",
                "coupling",
                "dependency",
                "solid",
                "separation",
            ],
        ),
        (
            "🧪 Testing",
            ["test", "coverage", "mock", "assert", "spec", "edge case"],
        ),
        (
            "📚 Documentation",
            ["document", "comment", "docstring", "readme", "explain", "clarify"],
        ),
        (
            "🎨 Style",
            ["style", "format", "naming", "convention", "lint", "whitespace", "indent"],
        ),
        (
            "⚡ Performance",
            [
                "performance",
                "slow",
                "optimize",
                "cache",
                "memory",
                "efficient",
                "complexity",
                "o(n)",
            ],
        ),
    ]

    def _categorize_comment(self, body: str) -> str:
        """Categorize a comment by its likely type."""
        body_lower = body.lower()

        # Check against keyword categories
        for category, keywords in self._COMMENT_CATEGORIES:
            if any(kw in body_lower for kw in keywords):
                return category

        # Questions/clarifications
        question_keywords = ["why", "what", "how", "could you", "can you"]
        if "?" in body or any(kw in body_lower for kw in question_keywords):
            return "❓ Question"

        return "💭 General"

    def _detect_thread_signals(
        self, thread: Dict[str, Any]
    ) -> Tuple[List[str], List[str]]:
        """Detect semantic signals in a thread to aid agent investigation.

        Returns (signals, anti_pattern_flags).  Signals are observations
        about thread content — the resolving agent uses them as context
        when *choosing* a resolution scenario, NOT as a predetermined
        verdict.
        """
        body = str(thread.get("body", ""))
        body_lower = body.lower()
        is_outdated = bool(thread.get("is_outdated", False))

        signals: List[str] = []
        anti_pattern_flags: List[str] = []

        # Anti-pattern flags (always detected)
        if "wont_resolve" in body_lower or "won't resolve" in body_lower:
            anti_pattern_flags.append("contains_wont_resolve_marker")
        if "just ignore" in body_lower or "ignore this" in body_lower:
            anti_pattern_flags.append("contains_ignore_language")

        # Semantic signals (observations, not verdicts)
        if is_outdated:
            signals.append("thread_marked_outdated")
        if "outdated" in body_lower:
            signals.append("body_mentions_outdated")

        if any(
            token in body_lower
            for token in ["already fixed", "resolved by", "fixed in", "addressed in"]
        ):
            signals.append("body_references_prior_fix")

        if any(
            token in body_lower
            for token in [
                "false positive",
                "not accurate",
                "incorrect",
                "invalid",
                "not applicable",
            ]
        ):
            signals.append("body_challenges_validity")

        if any(
            token in body_lower
            for token in [
                "out of scope",
                "separate issue",
                "follow-up",
                "follow up",
                "file an issue",
            ]
        ):
            signals.append("body_references_scope_boundary")

        if "?" in body or any(
            token in body_lower
            for token in ["clarify", "can you", "could you", "why", "what", "how"]
        ):
            signals.append("contains_question_or_request")

        return signals, anti_pattern_flags

    def _classify_and_order_threads(
        self, threads: List[Dict[str, Any]]
    ) -> List[Dict[str, Any]]:
        """Attach category/impact metadata and order by impact for investigation.

        Threads are NOT pre-assigned a resolution scenario.  The resolving
        agent chooses the scenario after investigating each thread.
        """
        classified: List[Dict[str, Any]] = []

        for thread in threads:
            category = self._categorize_comment(str(thread.get("body", "")))
            blast_radius_score, dependency_impact_score = (
                self.CATEGORY_IMPACT_SCORES.get(category, (40, 40))
            )
            signals, anti_pattern_flags = self._detect_thread_signals(thread)
            impact_score = max(blast_radius_score, dependency_impact_score)

            classified.append(
                {
                    **thread,
                    "category": category,
                    "blast_radius_score": blast_radius_score,
                    "dependency_impact_score": dependency_impact_score,
                    "impact_score": impact_score,
                    "signals": signals,
                    "anti_pattern_flags": anti_pattern_flags,
                }
            )

        # Sort by impact descending, then category, then thread_id for stability
        sorted_threads = sorted(
            classified,
            key=lambda t: (
                -int(t["impact_score"]),
                str(t.get("category", "")),
                str(t.get("thread_id", "")),
            ),
        )

        # Assign priority ranks by category for iterate batching —
        # threads in the same category share a rank (highest-impact
        # category = rank 1).
        category_ranks: Dict[str, int] = {}
        for thread in sorted_threads:
            cat = str(thread["category"])
            if cat not in category_ranks:
                category_ranks[cat] = len(category_ranks) + 1

        for thread in sorted_threads:
            thread["resolution_priority_rank"] = category_ranks[thread["category"]]

        return sorted_threads

    def _next_protocol_loop_dir(self, project_root: str, pr_number: int) -> Path:
        """Create and return the next persistent protocol loop directory."""
        root = (
            Path(project_root)
            / ".slopmop"
            / "buff-persistent-memory"
            / f"pr-{pr_number}"
        )
        root.mkdir(parents=True, exist_ok=True)

        max_loop = 0
        for child in root.iterdir():
            if not child.is_dir():
                continue
            match = re.fullmatch(r"loop-(\d+)", child.name)
            if not match:
                continue
            max_loop = max(max_loop, int(match.group(1)))

        next_loop = max_loop + 1
        while True:
            loop_dir = root / f"loop-{next_loop:03d}"
            try:
                loop_dir.mkdir(parents=True, exist_ok=False)
                return loop_dir
            except FileExistsError:
                next_loop += 1

    def _build_commands_script(
        self,
        ordered_threads: List[Dict[str, Any]],
        pr_number: int,
        owner: str,
        repo: str,
    ) -> str:
        """Build command templates requiring agent to choose resolution scenario."""

        lines: List[str] = []
        lines.append("#!/usr/bin/env bash")
        lines.append("set -euo pipefail")
        lines.append("")
        lines.append(f"# Protocol: {self.PROTOCOL_VERSION}")
        lines.append(f"# PR: {pr_number}")
        lines.append("")
        lines.append("# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        lines.append("# SCENARIO MENU — choose one per thread after investigating")
        lines.append("# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")
        lines.append(
            "# fixed_in_code           "
            " — Code addresses the feedback. Cite the commit."
        )
        lines.append(
            "# invalid_with_explanation "
            " — Feedback is incorrect. Explain with evidence."
        )
        lines.append(
            "# no_longer_applicable    "
            " — Code changed since comment. Note what changed."
        )
        lines.append(
            "# out_of_scope_ticketed   "
            " — Valid but not this PR. File issue, link it."
        )
        lines.append(
            "# needs_human_feedback    "
            " — Intent unclear; ask for clarification. Uses --no-resolve."
        )
        lines.append("")

        for idx, thread in enumerate(ordered_threads, 1):
            thread_id = str(thread.get("thread_id", ""))
            category = str(thread.get("category", ""))
            impact = thread.get("impact_score", 0)
            signals = thread.get("signals", [])
            body_raw = " ".join(str(thread.get("body", "")).split())
            body = body_raw[:200] + ("..." if len(body_raw) > 200 else "")

            lines.append(f"# ── [{idx}] {thread_id} ──")
            lines.append(f"# Category: {category} (impact={impact})")
            if signals:
                lines.append(f"# Signals: {', '.join(signals)}")
            if thread.get("path"):
                location = str(thread["path"])
                if thread.get("line"):
                    location += f":{thread['line']}"
                lines.append(f"# Location: {location}")
            lines.append(f"# Comment: {body}")
            lines.append(
                "# >> Investigate this thread, choose a scenario, "
                "replace <SCENARIO> and <YOUR_EVIDENCE>:"
            )
            lines.append(
                f"sm buff resolve {pr_number} {thread_id} "
                f'--scenario <SCENARIO> --message "<YOUR_EVIDENCE>"'
            )
            lines.append("")

        lines.append("# Re-enter the post-PR rail after resolving this batch")
        lines.append(action_buff_inspect_pr(pr_number))
        return "\n".join(lines) + "\n"

    def _write_protocol_artifacts(
        self,
        project_root: str,
        pr_number: int,
        owner: str,
        repo: str,
        threads: List[Dict[str, Any]],
        ordered_threads: List[Dict[str, Any]],
        guidance: str,
    ) -> Dict[str, str]:
        """Write deterministic protocol artifacts for this PR loop."""
        loop_dir = self._next_protocol_loop_dir(project_root, pr_number)

        report_md = loop_dir / f"pr_{pr_number}_comments_report.md"
        protocol_json = loop_dir / "protocol.json"
        raw_threads_json = loop_dir / "threads_raw.json"
        classified_json = loop_dir / "classified_threads.json"
        commands_sh = loop_dir / "commands.sh"
        execution_log = loop_dir / "execution_log.md"
        outcomes_json = loop_dir / "outcomes.json"

        report_md.write_text(guidance, encoding="utf-8")
        raw_threads_json.write_text(json.dumps(threads, indent=2), encoding="utf-8")
        classified_json.write_text(
            json.dumps(ordered_threads, indent=2), encoding="utf-8"
        )
        commands_sh.write_text(
            self._build_commands_script(ordered_threads, pr_number, owner, repo),
            encoding="utf-8",
        )
        # The rule reads 0o700 as permissive and suggests 0o644, which is the
        # opposite: 0o644 is world-readable. This file holds PR resolution
        # commands, so owner-only is the point.
        # nosemgrep: python.lang.security.audit.insecure-file-permissions.insecure-file-permissions
        os.chmod(commands_sh, 0o700)
        execution_log.write_text(
            "# Buff Protocol Execution Log\n\n"
            f"- protocol_version: {self.PROTOCOL_VERSION}\n"
            f"- pr_number: {pr_number}\n"
            f"- loop_dir: {loop_dir}\n",
            encoding="utf-8",
        )
        outcomes_json.write_text(
            json.dumps(
                {
                    "protocol_version": self.PROTOCOL_VERSION,
                    "status": "in_progress",
                    "unresolved_threads": len(ordered_threads),
                    "created_at": datetime.now(timezone.utc).isoformat(),
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        protocol_json.write_text(
            json.dumps(
                {
                    "protocol_version": self.PROTOCOL_VERSION,
                    "pr_number": pr_number,
                    "owner": owner,
                    "repo": repo,
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "loop_dir": str(loop_dir),
                    "ordered_threads": ordered_threads,
                    "commands_file": str(commands_sh),
                    "report_file": str(report_md),
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        return {
            "loop_dir": str(loop_dir),
            "report_md": str(report_md),
            "protocol_json": str(protocol_json),
            "raw_threads_json": str(raw_threads_json),
            "classified_json": str(classified_json),
            "commands_sh": str(commands_sh),
            "execution_log": str(execution_log),
            "outcomes_json": str(outcomes_json),
        }

    def _format_guidance(
        self,
        threads: List[Dict[str, Any]],
        pr_number: int,
        owner: str,
        repo: str,
        ordered_threads: Optional[List[Dict[str, Any]]] = None,
        artifact_paths: Optional[Dict[str, str]] = None,
    ) -> str:
        """Format actionable guidance for resolving PR comments."""
        ordered = (
            ordered_threads
            if ordered_threads is not None
            else self._classify_and_order_threads(threads)
        )
        lines: List[str] = []
        lines.append("=" * 80)
        lines.append("🔀 PR COMMENT RESOLUTION PROTOCOL")
        lines.append("=" * 80)
        lines.append("")
        lines.append(f"Protocol Version: {self.PROTOCOL_VERSION}")
        lines.append(f"PR #{pr_number} has {len(threads)} unresolved comment(s).")
        lines.append(f"Repository: {owner}/{repo}")
        if artifact_paths:
            lines.append(f"Loop dir: {artifact_paths['loop_dir']}")
        lines.append("")

        lines.append("━" * 80)
        lines.append("📋 THREADS BY IMPACT (highest first)")
        lines.append("━" * 80)
        lines.append("")

        for idx, thread in enumerate(ordered, 1):
            body = " ".join(str(thread.get("body", "")).split())
            lines.append(
                f"[{idx}] {thread.get('thread_id')} :: {thread.get('category')}"
            )
            lines.append(
                "  - impact: "
                f"blast={thread.get('blast_radius_score')} "
                f"dependency={thread.get('dependency_impact_score')}"
            )
            if thread.get("path"):
                location = str(thread["path"])
                if thread.get("line"):
                    location += f":{thread['line']}"
                lines.append(f"  - location: {location}")
            if thread.get("signals"):
                signals_str = ", ".join(thread.get("signals", []))
                lines.append(f"  - signals: {signals_str}")
            if thread.get("anti_pattern_flags"):
                flags = ", ".join(thread.get("anti_pattern_flags", []))
                lines.append(f"  - anti_pattern_flags: {flags}")
            lines.append(f"  - comment: {body}")
            lines.append("")

        lines.append("")
        lines.append("━" * 80)
        lines.append("🤖 AI AGENT WORKFLOW")
        lines.append("━" * 80)
        lines.append("")
        lines.append("STEP 1: INVESTIGATE EACH THREAD")
        lines.append("─" * 40)
        lines.append("Read the comment, check the code context, and understand")
        lines.append("what the reviewer is asking or flagging. Higher-impact")
        lines.append("threads are listed first to reduce downstream churn.")
        lines.append("")
        lines.append("STEP 2: CHOOSE A SCENARIO")
        lines.append("─" * 40)
        lines.append("After investigating, pick the scenario that fits:")
        lines.append(
            "  fixed_in_code            "
            "— Code addresses the feedback. Cite the commit."
        )
        lines.append(
            "  invalid_with_explanation  "
            "— Feedback is incorrect. Explain with evidence."
        )
        lines.append(
            "  no_longer_applicable     "
            " — Code changed since comment. Note what changed."
        )
        lines.append(
            "  out_of_scope_ticketed    "
            " — Valid but not this PR. File issue, link it."
        )
        lines.append(
            "  needs_human_feedback     "
            " — Intent unclear; ask for clarification. Uses --no-resolve."
        )
        lines.append(
            "    Use this when acting would mean guessing about reviewer or "
            "human intent; do not use it to defer clear fixes."
        )
        lines.append("")
        lines.append("STEP 3: RESOLVE WITH EVIDENCE")
        lines.append("─" * 40)
        lines.append(
            "sm buff resolve <PR> <THREAD_ID> "
            '--scenario <CHOSEN> --message "<EVIDENCE>"'
        )
        lines.append("")
        if artifact_paths:
            lines.append(f"Command templates: {artifact_paths['commands_sh']}")
            lines.append(f"Classified threads: {artifact_paths['classified_json']}")
            lines.append(f"Protocol record: {artifact_paths['protocol_json']}")
            lines.append("")

        lines.append("━" * 80)
        lines.append("📊 VERIFY ALL RESOLVED")
        lines.append("━" * 80)
        lines.append("")
        lines.append("# Re-run the post-PR inspection rail:")
        lines.append(action_buff_inspect_pr(pr_number))
        lines.append("")
        lines.append("# Thread-only probe if you need the narrow check:")
        lines.append(f"sm buff verify {pr_number}")
        lines.append("")
        lines.append("# Re-run this check:")
        lines.append("sm scour -g myopia:ignored-feedback")
        lines.append("")
        lines.append("━" * 80)
        lines.append(
            "⚠️  DO NOT push until all comments are resolved, marked WONT_RESOLVE, "
            "or explicitly awaiting human feedback."
        )
        lines.append(
            "    Awaiting human feedback is valid when intent is unclear; leave the "
            "thread open with --no-resolve and a concrete clarification request."
        )
        lines.append("━" * 80)

        return "\n".join(lines)

    def run(self, project_root: str) -> CheckResult:
        """Run the PR comments check."""
        start_time = time.time()

        # Detect PR number
        pr_number = self._detect_pr_number(project_root)
        if not pr_number:
            duration = time.time() - start_time
            return self._create_result(
                status=CheckStatus.SKIPPED,
                duration=duration,
                output="No PR context detected (not on a PR branch)",
            )

        # Get repo info
        owner, repo = self._get_repo_info(project_root)
        if not owner or not repo:
            duration = time.time() - start_time
            return self._create_result(
                status=CheckStatus.ERROR,
                duration=duration,
                error="Could not determine repository owner/name",
            )

        # Fetch unresolved threads
        try:
            threads = self._get_unresolved_threads(project_root, pr_number, owner, repo)
        except _PendingReviewsError as exc:
            duration = time.time() - start_time
            return self._create_result(
                status=CheckStatus.FAILED,
                duration=duration,
                error=str(exc),
            )
        duration = time.time() - start_time

        if not threads:
            return no_threads_result(
                self, project_root, pr_number, owner, repo, duration
            )

        return self._result_with_unresolved_threads(
            project_root=project_root,
            pr_number=pr_number,
            owner=owner,
            repo=repo,
            threads=threads,
            duration=duration,
        )

    def _result_with_unresolved_threads(
        self,
        project_root: str,
        pr_number: int,
        owner: str,
        repo: str,
        threads: List[Dict[str, Any]],
        duration: float,
    ) -> CheckResult:
        """Build check result when unresolved PR threads exist."""

        # We have unresolved threads - classify/order by locked protocol
        fail_on_unresolved = self.config.get("fail_on_unresolved", True)
        # Blocking on swab would deadlock the normal order of work: you fix
        # the code, try to commit the fix, and the thread is still open on
        # GitHub because you have not pushed it yet. Warn on every commit so
        # it cannot be forgotten; block before the PR, where it matters.
        if fail_on_unresolved and current_run_level() == "swab":
            fail_on_unresolved = False
            swab_advisory = True
        else:
            swab_advisory = False
        try:
            ordered_threads = self._classify_and_order_threads(threads)
        except ValueError as exc:
            return self._create_result(
                status=CheckStatus.ERROR,
                duration=duration,
                error=str(exc),
                output="UNCLASSIFIED_THREAD_PROTOCOL_BLOCK: this should never happen; fix classifier mapping.",
            )

        # Build report once, write persistent artifacts, then rebuild with paths
        bootstrap_report = self._format_guidance(
            threads,
            pr_number,
            owner,
            repo,
            ordered_threads=ordered_threads,
            artifact_paths=None,
        )
        artifact_paths = self._write_protocol_artifacts(
            project_root,
            pr_number,
            owner,
            repo,
            threads,
            ordered_threads,
            bootstrap_report,
        )
        full_report = self._format_guidance(
            threads,
            pr_number,
            owner,
            repo,
            ordered_threads=ordered_threads,
            artifact_paths=artifact_paths,
        )
        report_file = artifact_paths["report_md"]
        Path(report_file).write_text(full_report, encoding="utf-8")

        # Create concise summary for gate output
        summary = self._format_summary(
            ordered_threads,
            pr_number,
            report_file,
            commands_file=artifact_paths["commands_sh"],
            protocol_file=artifact_paths["protocol_json"],
        )

        count = len(threads)
        detail = f"{count} unresolved"

        # One SARIF finding per unresolved thread — anchored at the
        # file/line the reviewer commented on (when the GraphQL API
        # returned one; issue-level comments have neither).
        structured: List[Finding] = []
        for t in ordered_threads:
            body = " ".join(str(t.get("body", "")).split())[:200]
            structured.append(
                Finding(
                    message=f"unresolved comment from @{t.get('author', '?')}: {body}",
                    file=t.get("path") or None,
                    line=t.get("line") if isinstance(t.get("line"), int) else None,
                )
            )

        if fail_on_unresolved:
            return self._create_result(
                status=CheckStatus.FAILED,
                duration=duration,
                output=summary,
                error=f"{count} unresolved PR comment(s)",
                fix_suggestion=(
                    f"Work the threads with: sm buff {pr_number}. Each one is "
                    "resolved by fixing it, or by replying with why it does "
                    "not apply — both count, ignoring it does not. Full "
                    f"report: {report_file}"
                ),
                status_detail=detail,
                findings=structured,
            )
        else:
            if swab_advisory:
                headline = (
                    f"⚠️  OUTSTANDING PR COMMENTARY — {count} unresolved "
                    f"thread(s) on PR #{pr_number} for this branch.\n"
                    "This is a WARNING now and will FAIL on scour, so the PR "
                    "cannot go out until it is handled.\n"
                    "Address this commentary as part of your NEXT COMMIT. A "
                    "thread is resolved by fixing it, or by replying with why "
                    "it does not apply — both count; ignoring it does not.\n"
                    f"Work them with: sm buff {pr_number}\n"
                    f"Full triage report: {report_file}\n"
                )
            else:
                headline = (
                    f"⚠️ {count} unresolved comment(s) — "
                    "set fail_on_unresolved: true to block on this\n"
                )
            return self._create_result(
                status=CheckStatus.WARNED,
                duration=duration,
                output=headline + "\n" + summary,
                error=(
                    (
                        f"{count} unresolved PR comment(s) — warning now, "
                        "failure on scour"
                    )
                    if swab_advisory
                    else None
                ),
                fix_suggestion=(
                    (
                        f"Run: sm buff {pr_number} and work each thread to a "
                        "resolution before your next commit."
                    )
                    if swab_advisory
                    else None
                ),
                status_detail=detail,
                findings=structured,
            )

    def _format_summary(
        self,
        threads: List[Dict[str, Any]],
        pr_number: int,
        report_file: str,
        commands_file: Optional[str] = None,
        protocol_file: Optional[str] = None,
    ) -> str:
        """Format a concise summary for gate output.

        Args:
            threads: List of unresolved thread data
            pr_number: PR number
            report_file: Path to full report file

        Returns:
            Concise summary string
        """
        # Group by category
        grouped = self._group_threads_by_category(threads)

        lines: List[str] = []
        lines.append(f"PR #{pr_number}: {len(threads)} unresolved comment(s)")
        lines.append("")
        lines.append("By category:")
        for category, cat_threads in grouped.items():
            lines.append(f"  • {category}: {len(cat_threads)}")
        lines.append("")
        lines.append(f"📄 Full report with commands: {report_file}")
        if commands_file:
            lines.append(f"🧪 Command pack: {commands_file}")
        if protocol_file:
            lines.append(f"🧠 Protocol state: {protocol_file}")
        lines.append("")
        lines.append("To view: cat " + report_file)
        lines.append("")
        lines.append("Quick start:")
        lines.append("  1. Read the full report above")
        if commands_file:
            lines.append(f"  2. Execute protocol commands: bash {commands_file}")
            lines.append("  3. Re-run: sm scour -g myopia:ignored-feedback")
        else:
            lines.append("  2. Address comments by category (most complex first)")
            lines.append("  3. Use provided commands to resolve each thread")
            lines.append("  4. Re-run: sm scour -g myopia:ignored-feedback")

        return "\n".join(lines)

    def _group_threads_by_category(
        self, threads: List[Dict[str, Any]]
    ) -> Dict[str, List[Dict[str, Any]]]:
        """Group threads by their category.

        Args:
            threads: List of thread data

        Returns:
            Dict mapping category name to list of threads
        """
        grouped: Dict[str, List[Dict[str, Any]]] = {}

        for thread in threads:
            category = str(
                thread.get("category")
                or self._categorize_comment(thread.get("body", ""))
            )
            if category not in grouped:
                grouped[category] = []
            grouped[category].append(thread)

        # Sort by priority (security first, then logic, etc.)
        priority_order = [
            "🔐 Security",
            "🐛 Logic/Correctness",
            "🏗️ Architecture",
            "⚡ Performance",
            "🧪 Testing",
            "📚 Documentation",
            "🎨 Style",
            "❓ Question",
            "💭 General",
        ]

        sorted_grouped: Dict[str, List[Dict[str, Any]]] = {}
        for category in priority_order:
            if category in grouped:
                sorted_grouped[category] = grouped[category]

        # Add any categories not in priority order
        for category in grouped:
            if category not in sorted_grouped:
                sorted_grouped[category] = grouped[category]

        return sorted_grouped
