"""Find JavaScript the JS test gates cannot see: inline ``<script>`` blocks.

Test runners import files, so code written inside an HTML page is never run or
measured, and a gate pointed at that page passed without having looked (#381).
It is flagged rather than measured: only moving it to a file makes it testable.
"""

from __future__ import annotations

from html.parser import HTMLParser
from pathlib import Path
from typing import List, Optional, Tuple

from slopmop.checks.base import SOURCE_EXTENSIONS, BaseCheck, iter_project_files
from slopmop.core.result import CheckResult, CheckStatus, Finding, FindingLevel
from slopmop.utils import as_str_list, normalize_path_filter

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


def _scope(check: BaseCheck) -> List[str]:
    """Paths the config points the gate at; a trailing glob means the folder."""
    return [
        normalize_path_filter(path).removesuffix("/**")
        for path in as_str_list(check.config.get("include_paths"))
    ]


def inline_script_cache_inputs(check: BaseCheck, project_root: str) -> Optional[str]:
    """A fingerprint that also covers pages, which the project-wide one skips."""
    from slopmop.core.cache import hash_file_scope

    if not _scope(check):
        return None
    return hash_file_scope(
        project_root, ["."], {*SOURCE_EXTENSIONS, *_HTML_EXTENSIONS}, check.config
    )


def flag_inline_scripts(
    check: BaseCheck, project_root: str, result: CheckResult
) -> CheckResult:
    """Turn a pass into a warning when pages in scope hold unmeasured code.

    Only for a gate pointed at a path: that is what makes a pass read as "this
    code was checked". A failure is left alone; it already needs attention.
    """
    scope = _scope(check)
    if not scope or result.status is not CheckStatus.PASSED:
        return result
    findings: List[Finding] = []
    for page in iter_project_files(
        project_root,
        extensions=_HTML_EXTENSIONS,
        exclude_dirs=set(as_str_list(check.config.get("exclude_dirs"))),
        include_dirs=scope,
        named_dirs=scope,
    ):
        scripts = _InlineScripts()
        scripts.feed(page.read_text(encoding="utf-8", errors="replace"))
        if scripts.lines >= _MIN_LINES:
            findings.append(
                Finding(
                    message=(
                        f"{scripts.lines} lines of inline <script> are invisible "
                        "to this gate"
                    ),
                    level=FindingLevel.WARNING,
                    file=Path(page).relative_to(project_root).as_posix(),
                    line=scripts.first_line,
                )
            )
    if not findings:
        return result
    result.status = CheckStatus.WARNED
    result.findings = [*result.findings, *findings]
    result.output = "\n".join(
        [result.output, *(f"{f.file}:{f.line} - {f.message}" for f in findings)]
    ).strip()
    result.fix_suggestion = (
        "Move the script into a .js file the page loads with <script src>, so "
        "tests can import it."
    )
    return result
