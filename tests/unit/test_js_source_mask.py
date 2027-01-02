"""The JavaScript source mask, and the bogus-tests gate that reads it (#379)."""

from pathlib import Path

import pytest

from slopmop.checks.javascript.bogus_tests import JavaScriptBogusTestsCheck
from slopmop.checks.javascript.source_mask import mask_source
from slopmop.core.result import CheckStatus


def _code(source: str) -> str:
    masked = mask_source(source)
    assert len(masked.code_only) == len(source)
    assert len(masked.without_comments) == len(source)
    assert masked.code_only.count("\n") == source.count("\n")
    return masked.code_only


@pytest.mark.parametrize(
    "source",
    [
        r"x = s.replace(/\/\*[\s\S]*?\*\//g, ' '); KEEP();",
        r"x = s.matchAll(/\{([^{}]*)\}/g); KEEP();",
        r"const r = /[/'\"`{]/; KEEP();",
        r"return /}/.test(s) || KEEP();",
        "xs.map(x => /}/.test(x)); KEEP();",
        "const s = 'it\\'s }'; KEEP();",
        'const u = "http://x/}"; KEEP();',
        "const t = `a } ${b} {`; KEEP();",
        "const t = `a ${b ? `}` : '}'} }`; KEEP();",
        "/* } */ KEEP(); // }",
        "if (ready) /`}/.test(s); KEEP();",
        "while (next(a, (b))) /[`{]/.exec(s); KEEP();",
        "import'a}';export*from'b}';KEEP();",
    ],
)
def test_literals_and_comments_hide_their_braces(source: str) -> None:
    code = _code(source)
    assert "KEEP()" in code
    assert "{" not in code and "}" not in code


@pytest.mark.parametrize(
    "source",
    [
        "const half = total / 2; KEEP(); const q = a / b;",
        "const r = (a + b) / 2; KEEP(); x = y / z;",
        "const r = xs[0] / 2; KEEP(); x = y / z;",
        "const el = <p>Don't</p>\nKEEP();",
        "const el = <br />; KEEP(); const b = <br />;",
        "const el = <A b={c} />; KEEP(); const d = <A b={c} />;",
        "const el = <a></a>; KEEP(); const b = <b></b>;",
        "const n = x++ / 2; KEEP(); const q = x / 2;",
        "const n = of / 2; KEEP(); const q = of / 2;",
        "render(<p>Don't stop</p>); KEEP(); log('x');",
        "render(<p>The dogs' toys</p>); KEEP();",
    ],
)
def test_a_slash_that_is_not_a_regex_hides_nothing(source: str) -> None:
    assert "KEEP()" in _code(source)


def test_code_inside_a_template_stays_visible() -> None:
    assert "expect(x)" in _code("log(`${xs.map(() => { expect(x) })}`)")


@pytest.mark.parametrize(
    ("source", "code"),
    [
        # A plain string ends with its line; a template or comment does not.
        ("'abc\nKEEP()", "    \nKEEP()"),
        ("`abc\nKEEP()", "    \n      "),
        ("/* abc\nKEEP()", "      \n      "),
        ("`a\\\nKEEP()", "   \n      "),
        # What a template inserts is code, and a lone slash is a division.
        ("`a ${b\nKEEP()", "     b\nKEEP()"),
        ("x = /abc\nKEEP()", "x = /abc\nKEEP()"),
    ],
)
def test_an_unfinished_literal_hides_only_what_belongs_to_it(
    source: str, code: str
) -> None:
    assert _code(source) == code
    first_line = source.split("\n")[0]
    assert _code(first_line) == code.split("\n")[0]


def _bogus_js_status(tmp_path: Path, body: str) -> CheckStatus:
    (tmp_path / "package.json").write_text("{}", encoding="utf-8")
    (tmp_path / "a.test.ts").write_text(body, encoding="utf-8")
    return JavaScriptBogusTestsCheck({}).run(str(tmp_path)).status


def test_an_assertion_after_a_regex_holding_slashes_is_found(tmp_path: Path) -> None:
    # The shape of the file in the report: the first loop's regex ends in
    # `\//g`, which read as a comment and hid that loop's opening brace.
    status = _bogus_js_status(
        tmp_path,
        r"""
it("names no colour of its own", () => {
  const literals: string[] = [];
  for (const [, body] of app.replace(/\/\*[\s\S]*?\*\//g, " ").matchAll(/\{([^{}]*)\}/g)) {
    for (const [hit] of body.matchAll(
      // The lookahead keeps white-space out.
      /#[0-9a-fA-F]{3,8}\b|\b(?:rgba?|hsla?)\(/g,
    )) {
      literals.push(`${hit} in { ${body.trim()} }`);
    }
  }
  expect(literals).toEqual([]);
});
""",
    )
    assert status is CheckStatus.PASSED


def test_an_assertion_on_the_same_line_as_a_url_is_found(tmp_path: Path) -> None:
    status = _bogus_js_status(
        tmp_path, 'it("a", () => { go("http://x"); expect(y).toBe(1); });\n'
    )
    assert status is CheckStatus.PASSED


@pytest.mark.parametrize(
    "body",
    [
        "run(/a{2}/);",
        'log("expect(x)");',
        "run(); // expect(x).toBe(1)",
        "// nothing here",
        "expect(true).toBe(true);",
    ],
)
def test_bogus_tests_are_still_caught(tmp_path: Path, body: str) -> None:
    source = (
        f'it("a", () => {{\n  {body}\n}});\nit("b", () => {{ expect(y).toBe(1); }});\n'
    )
    assert _bogus_js_status(tmp_path, source) is CheckStatus.FAILED


def test_a_commented_out_test_is_not_a_test(tmp_path: Path) -> None:
    assert (
        _bogus_js_status(
            tmp_path,
            '// it("a", () => {});\nit("b", () => { expect(y).toBe(1); });\n',
        )
        is CheckStatus.PASSED
    )
