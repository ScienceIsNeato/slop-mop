"""Hand-written source in a folder that is skipped by default (#393)."""

import subprocess

import pytest

from slopmop.checks.base import count_source_scope, iter_project_files
from slopmop.checks.quality.debugger_artifacts import DebuggerArtifactsCheck
from slopmop.checks.quality.duplication import RepeatedCodeCheck
from slopmop.checks.quality.loc_lock import LocLockCheck
from slopmop.cli.init import _print_default_skipped_source
from slopmop.core.cache import compute_fingerprint, hash_file_scope
from slopmop.core.result import CheckStatus

LONG = "".join(f"export const v{i} = {i};\n" for i in range(1100))


@pytest.fixture(params=["git", "no-git"])
def dist_project(request, tmp_path):
    """dist/ holds the app, plus a dependency nobody here wrote."""
    for name in ("dist/app.js", "dist/node_modules/dep/x.js", "packages/a/dist/y.js"):
        path = tmp_path / name
        path.parent.mkdir(parents=True)
        path.write_text(LONG)
    if request.param == "git":
        subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    return tmp_path


def _sprawling(dist_project, **config):
    result = LocLockCheck(config).run(str(dist_project))
    return sorted(f.file for f in result.findings)


def test_skipped_by_default(dist_project):
    assert _sprawling(dist_project) == []
    assert _sprawling(dist_project, include_dirs=["."]) == []


@pytest.mark.parametrize(
    "config",
    [
        {"include_dirs": ["dist"]},
        {"include_dirs": ["./dist/"]},
        {"include_paths": ["dist"]},
        {"include_paths": ["dist/**"]},
        {"include_dirs": [".", "dist"]},
        {"include_dirs": ["dist"], "include_paths": ["dist"]},
    ],
)
def test_naming_the_folder_scans_it_and_nothing_nested(dist_project, config):
    assert _sprawling(dist_project, **config) == ["dist/app.js"]


def test_naming_one_nested_folder_leaves_the_others_out(dist_project):
    named = {"include_paths": ["packages/a/dist"]}
    assert _sprawling(dist_project, **named) == ["packages/a/dist/y.js"]


def test_what_the_project_excludes_still_wins(dist_project):
    config = {"include_paths": ["dist"], "exclude_dirs": ["dist"]}
    assert _sprawling(dist_project, **config) == []


def test_reported_scope_matches_what_was_scanned(dist_project):
    scope = LocLockCheck({"include_dirs": ["dist"]}).measure_scope(str(dist_project))
    assert scope is not None and scope.files == 1
    assert count_source_scope(str(dist_project)).files == 0


def test_other_gates_follow_the_same_rule(dist_project):
    (dist_project / "dist" / "app.js").write_text("debugger;\n")
    assert (
        DebuggerArtifactsCheck({}).run(str(dist_project)).status == CheckStatus.PASSED
    )
    named = DebuggerArtifactsCheck({"include_paths": ["dist"]}).run(str(dist_project))
    assert [f.file for f in named.findings] == ["dist/app.js"]

    assert not RepeatedCodeCheck({}).is_applicable(str(dist_project))
    repeated = RepeatedCodeCheck({"include_dirs": ["dist"]})
    assert repeated.is_applicable(str(dist_project))
    command = repeated._build_jscpd_command("out", ["dist"], 50, 5)
    ignored = command[command.index("--ignore") + 1].split(",")
    assert "dist" not in ignored and "node_modules" in ignored


def test_an_edit_in_a_named_folder_is_not_served_from_cache(dist_project):
    config = '{"myopia": {"gates": {"code-sprawl": {"include_paths": ["dist"]}}}}'
    (dist_project / ".sb_config.json").write_text(config)
    scoped = {"include_dirs": ["dist"]}

    def prints():
        return (
            compute_fingerprint(str(dist_project)),
            hash_file_scope(str(dist_project), ["dist"], {".js"}, scoped),
        )

    before = prints()
    (dist_project / "dist" / "app.js").write_text("changed();\n")
    after = prints()
    assert before[0] != after[0] and before[1] != after[1]


def test_folders_named_outside_sb_config_are_fingerprinted_too(dist_project):
    """pyproject.toml and SB_CONFIG_FILE can name them as well."""
    resolved = {"myopia": {"gates": {"code-sprawl": {"include_paths": ["dist"]}}}}
    before = compute_fingerprint(str(dist_project), resolved)
    (dist_project / "dist" / "app.js").write_text("changed();\n")
    assert compute_fingerprint(str(dist_project), resolved) != before


def test_clones_outside_the_named_folder_are_not_reported(dist_project):
    """jscpd ignores by bare name, so freeing one dist/ frees them all."""
    (dist_project / "dist" / "b.js").write_text(LONG)
    check = RepeatedCodeCheck({"include_dirs": [".", "dist"], "threshold": 0})

    def clone(first, second):
        ends = {"startLoc": {"line": 1}, "endLoc": {"line": 9}}
        return {
            "lines": 10,
            "firstFile": {"name": first, **ends},
            "secondFile": {"name": second, **ends},
        }

    def files(*clones):
        report = {
            "duplicates": list(clones),
            "statistics": {"total": {"lines": 100, "percentage": 50}},
        }
        result = check._format_result(report, 0.1, str(dist_project))
        return [finding.file for finding in result.findings]

    absolute = str(dist_project / "dist" / "app.js")
    outside = clone("packages/a/dist/y.js", "dist/app.js")
    assert files(outside) == []
    assert files(outside, clone("dist/b.js", "dist/app.js")) == ["dist/b.js"]
    assert files(clone(absolute, "dist/b.js")) == [absolute]


def test_unreadable_config_still_fingerprints(tmp_path):
    (tmp_path / ".sb_config.json").write_text("{not json")
    assert compute_fingerprint(str(tmp_path))


def test_init_says_which_folder_was_skipped(tmp_path, capsys):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for name in ("dist/app.js", "build/out.js", "node_modules/d/i.js"):
        (tmp_path / name).parent.mkdir(parents=True)
        (tmp_path / name).write_text("x\n")
    (tmp_path / ".gitignore").write_text("build/\n")

    _print_default_skipped_source(tmp_path)
    out = capsys.readouterr().out
    assert "dist/ skipped: 1 source file(s)" in out
    assert "build" not in out.replace("build output", "")
    assert "node_modules" not in out

    (tmp_path / ".sb_config.json").write_text('{"myopia":{"include_paths":["dist"]}}')
    _print_default_skipped_source(tmp_path)
    assert capsys.readouterr().out == ""


def test_exclude_dirs_alone_behaves_as_before(dist_project):
    found = iter_project_files(str(dist_project), {".js"}, exclude_dirs=["dist"])
    assert found == []
