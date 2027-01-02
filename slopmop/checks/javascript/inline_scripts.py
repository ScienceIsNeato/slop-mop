"""Find JavaScript the JS test gates cannot see: inline ``<script>`` blocks.

Test runners import files, so code written inside an HTML page is never run or
measured, and a gate pointed at that page passed without having looked (#381).
It is flagged rather than measured: only moving it to a file makes it testable.
"""

from __future__ import annotations

import hashlib
import json
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Optional, Tuple

from slopmop.checks.base import BaseCheck, iter_project_files
from slopmop.core.result import CheckResult, CheckStatus, Finding, FindingLevel
from slopmop.utils import as_str_list, path_in_scope

_HTML_EXTENSIONS = {".html", ".htm"}
_SCRIPT_TYPES = {"", "module", "text/javascript", "application/javascript"}

#: Analytics tags and theme switches are shorter than this and have to be inline.
_MIN_LINES = 15


class _InlineScripts(HTMLParser):
    """Counts the lines of JavaScript written directly in a page."""

    def __init__(self) -> None:
        super().__init__()
        self.lines = 0
        self.first_line: Optional[int] = None
        self._inside = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if tag == "script":
            given = dict(attrs)
            kind = (given.get("type") or "").strip().lower()
            self._inside = "src" not in given and kind in _SCRIPT_TYPES

    def handle_endtag(self, tag: str) -> None:
        if tag == "script":
            self._inside = False

    def handle_data(self, data: str) -> None:
        written = sum(1 for line in data.splitlines() if line.strip())
        if self._inside and written:
            self.lines += written
            if self.first_line is None:
                self.first_line = self.getpos()[0]


def _read(page: Path) -> Optional[str]:
    """The page's text, or None when it cannot be read."""
    try:
        return page.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _scope(check: BaseCheck) -> List[str]:
    return as_str_list(check.config.get("include_paths"))


def _pages(check: BaseCheck, project_root: str) -> List[Tuple[str, Path]]:
    """The HTML pages the gate is pointed at, by repo-relative name."""
    scope = _scope(check)
    found = iter_project_files(
        project_root,
        extensions=_HTML_EXTENSIONS,
        exclude_dirs=set(as_str_list(check.config.get("exclude_dirs"))),
        named_dirs=scope,
    )
    named = ((page.relative_to(project_root).as_posix(), page) for page in found)
    return sorted((name, page) for name, page in named if path_in_scope(name, scope))


def inline_script_cache_inputs(check: BaseCheck, project_root: str) -> Optional[str]:
    """The project-wide fingerprint plus the pages, which that one skips."""
    from slopmop.core.cache import compute_fingerprint

    if not _scope(check):
        return None
    # The gate's own settings, wherever they came from, name what it reads.
    fingerprint = compute_fingerprint(project_root, check.config)
    hasher = hashlib.sha256(fingerprint.encode())
    hasher.update(json.dumps(check.config, sort_keys=True, default=str).encode())
    for name, page in _pages(check, project_root):
        hasher.update(f"page:{name}\n".encode())
        text = _read(page)
        hasher.update(b"unreadable" if text is None else b"text:" + text.encode())
    return hasher.hexdigest()


def flag_inline_scripts(
    check: BaseCheck, project_root: str, result: CheckResult
) -> CheckResult:
    """Turn a pass into a warning when pages in scope hold unmeasured code.

    Only for a gate pointed at a path: that is what makes a pass read as "this
    code was checked". A failure is left alone; it already needs attention.
    """
    if not _scope(check) or result.status is not CheckStatus.PASSED:
        return result
    findings: List[Finding] = []
    for name, page in _pages(check, project_root):
        text = _read(page)
        if text is None:
            findings.append(
                Finding(
                    message="could not be read, so it was not checked",
                    level=FindingLevel.WARNING,
                    file=name,
                )
            )
            continue
        scripts = _InlineScripts()
        scripts.feed(text)
        if scripts.lines >= _MIN_LINES:
            findings.append(
                Finding(
                    message=(
                        f"{scripts.lines} lines of inline <script> are invisible "
                        "to this gate"
                    ),
                    level=FindingLevel.WARNING,
                    file=name,
                    line=scripts.first_line,
                )
            )
    if not findings:
        return result
    result.status = CheckStatus.WARNED
    result.findings = [*result.findings, *findings]
    result.output = "\n".join(
        [
            result.output,
            *(
                f"{f.file}{f':{f.line}' if f.line else ''} - {f.message}"
                for f in findings
            ),
        ]
    ).strip()
    result.fix_suggestion = (
        "Move inline scripts into a .js file the page loads with <script src>, so "
        "tests can import it. Make a page that could not be read readable."
    )
    return result
