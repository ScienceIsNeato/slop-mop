"""Blank out the parts of JavaScript/TypeScript source that are not code.

Gates that read JS with regexes or by counting braces need to know which
characters are code. Handling comments and strings but not regex literals is
not enough: the ``//`` in ``/\\*\\//g`` then reads as a comment and takes the
rest of the line, and its braces, with it (#379).

Masked text keeps its length and its newlines, so an offset or a line number in
the mask is the same one in the source.

This is a scanner, not a parser. A ``/`` is a regex or a division depending on
what came before it, and that is decided from the previous token, plus whether
a ``)`` closed a condition. JSX text is not recognized as such; an apostrophe in
it is told from a string by the letter before it.
"""

import re
from typing import List, NamedTuple, Optional

# After one of these, a value is expected, so ``/`` starts a regex. ``<`` is
# left out for JSX closing tags, and ``}`` and ``)`` because division or a
# self-closing tag is the likelier reading.
_REGEX_MAY_FOLLOW = frozenset("(,=:[!&|?{;+-*%^~")
_REGEX_MAY_FOLLOW_WORD = re.compile(
    r"(?<![\w$.])(?:return|typeof|case|in|delete|void|throw|new|else|do"
    r"|yield|await|instanceof)$"
)
# ``if (ready) /x/.test(s)``: after these parentheses a statement begins.
_CONDITION_KEYWORD = re.compile(r"(?<![\w$.])(?:if|while|for|for\s+await|with)\s*$")
# Nothing but a keyword can touch the opening quote of a string, so in any other
# word the quote is an apostrophe in JSX text.
_WORD = re.compile(r"[\w$]+$")
_QUOTE_MAY_FOLLOW_WORD = frozenset(
    "return typeof case in of delete void throw new else do yield await instanceof "
    "from import export default extends as".split()
)
_REGEX_LITERAL = re.compile(
    r"/(?![/*])(?:\\[^\n]|\[(?:\\[^\n]|[^\]\\\n])*\]|[^/\\\[\n])+/[A-Za-z]*"
)
# A quoted string ends at the line break unless the break is escaped, so an
# apostrophe in JSX text costs one line and not the rest of the file.
_QUOTED = {
    "'": re.compile(r"'(?:\\[\s\S]|[^'\\\n])*'?"),
    '"': re.compile(r'"(?:\\[\s\S]|[^"\\\n])*"?'),
}
_COMMENT = re.compile(r"//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)")
_TEMPLATE_TEXT = re.compile(r"(?:\\[\s\S]|\$(?!\{)|[^`\\$])*")
_PLAIN_CODE = re.compile(r"[^'\"`{}()/]+")
_NOT_NEWLINE = re.compile(r"[^\n]")


class MaskedSource(NamedTuple):
    """Two same-length views of one source text."""

    #: Comments blanked; strings and regexes kept.
    without_comments: str
    #: Comments, string contents and regex literals blanked.
    code_only: str


def _blank(text: str) -> str:
    return _NOT_NEWLINE.sub(" ", text)


def _regex_can_start(code_before: str) -> bool:
    before = code_before.rstrip()
    if not before:
        return True
    if before.endswith(("++", "--")):
        return False  # ``x++ / 2``; a regex cannot be incremented.
    return (
        before[-1] in _REGEX_MAY_FOLLOW
        or before.endswith("=>")
        or bool(_REGEX_MAY_FOLLOW_WORD.search(before))
    )


class _Masker:
    """Single pass over the source, collecting both views."""

    def __init__(self, source: str) -> None:
        self.source = source
        self.pos = 0
        self.plain: List[str] = []
        self.code: List[str] = []
        # One entry per ``${`` still open: the braces opened inside it.
        self.template_braces: List[int] = []
        # One entry per open ``(``: whether it holds a condition.
        self.conditions: List[bool] = []
        # Recent code, enough to decide what a slash means.
        self.recent = ""

    def _emit(self, end: int, plain: Optional[str], code: str) -> None:
        self.plain.append(self.source[self.pos : end] if plain is None else plain)
        self.code.append(code)
        self.pos = end
        if code.strip():
            self.recent = (self.recent + code)[-24:]
        elif code and not self.recent.endswith(" "):
            self.recent += " "

    def _literal(self, end: int) -> None:
        """A string or regex: gone from the code view, a value to what follows."""
        text = self.source[self.pos : end]
        self._emit(end, None, _blank(text))
        # A slash after a literal is a division.
        self.recent = '"'

    def _template_text(self) -> None:
        """Consume template text up to the closing backtick or a ``${``."""
        match = _TEMPLATE_TEXT.match(self.source, self.pos)
        end = match.end() if match else self.pos
        if self.source.startswith("${", end):
            self._literal(end)
            self._emit(end + 2, None, "  ")
            self.template_braces.append(0)
            self.recent = "("
        else:
            self._literal(min(end + 1, len(self.source)))

    def _brace(self, char: str) -> None:
        if self.template_braces:
            if char == "}" and self.template_braces[-1] == 0:
                self.template_braces.pop()
                self._emit(self.pos + 1, None, " ")
                self._template_text()
                return
            self.template_braces[-1] += 1 if char == "{" else -1
        self._emit(self.pos + 1, None, char)

    def _paren(self, char: str) -> None:
        if char == "(":
            self.conditions.append(bool(_CONDITION_KEYWORD.search(self.recent)))
            self._emit(self.pos + 1, None, char)
            return
        ended_condition = self.conditions.pop() if self.conditions else False
        self._emit(self.pos + 1, None, char)
        if ended_condition:
            self.recent = ";"

    def _quote(self, char: str) -> None:
        word = _WORD.search(self.source[max(0, self.pos - 24) : self.pos])
        if word and word.group() not in _QUOTE_MAY_FOLLOW_WORD:
            self._emit(self.pos + 1, None, " ")
            return
        match = _QUOTED[char].match(self.source, self.pos)
        self._literal(match.end() if match else self.pos + 1)

    def run(self) -> MaskedSource:
        source = self.source
        while self.pos < len(source):
            char = source[self.pos]
            if char in _QUOTED:
                self._quote(char)
            elif char == "`":
                self._literal(self.pos + 1)
                self._template_text()
            elif char in "{}":
                self._brace(char)
            elif char in "()":
                self._paren(char)
            elif char == "/":
                self._slash()
            else:
                match = _PLAIN_CODE.match(source, self.pos)
                end = match.end() if match else self.pos + 1
                self._emit(end, None, source[self.pos : end])
        return MaskedSource("".join(self.plain), "".join(self.code))

    def _slash(self) -> None:
        comment = _COMMENT.match(self.source, self.pos)
        if comment:
            blank = _blank(comment.group())
            self._emit(comment.end(), blank, blank)
            return
        if _regex_can_start(self.recent):
            literal = _REGEX_LITERAL.match(self.source, self.pos)
            if literal:
                self._literal(literal.end())
                return
        self._emit(self.pos + 1, None, "/")


def mask_source(source: str) -> MaskedSource:
    """Return *source* with its non-code parts blanked, offsets unchanged."""
    return _Masker(source).run()
