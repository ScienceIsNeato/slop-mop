"""Git commit hooks management for slop-mop CLI."""

import argparse
import re
import stat
import subprocess
from pathlib import Path
from typing import Any, Optional

from slopmop.utils.proc import bounded_run

# Hook markers
SB_HOOK_MARKER = "# MANAGED BY SLOP-MOP"
SB_HOOK_END_MARKER = "# END SLOP-MOP HOOK"

#: Suffix appended to the hook filename while a refit is in progress.
HOOK_PARK_SUFFIX = ".refit-parked"

#: In a repo's hooks folder during a refit: the machine-wide hook stands down.
#: Not the parked hook itself, which can outlive the refit.
REFIT_MARKER = "slopmop-refit-active"


def _global_hooks_dir() -> Path:
    """Machine-wide hooks dir wired in via ``git config --global core.hooksPath``."""
    return Path.home() / ".slopmop" / "git-hooks"


def _global_preamble(hook_name: str, *, capture_stdin: bool) -> str:
    """Preamble for a GLOBAL hook (one installed via ``core.hooksPath``).

    A global ``core.hooksPath`` makes git look ONLY at that dir, shadowing every
    repo's own ``.git/hooks``. Two things keep that non-destructive:

    1. Delegate to the repo's local hook (if any, and not one of ours) so other
       tools' hooks — husky, custom scripts — keep firing.
    2. Only run slop-mop where the repo is onboarded (``.sb_config.json`` or a
       ``[tool.slopmop]`` table); otherwise exit 0 so non-slop-mop repos are
       untouched.

    ``capture_stdin`` is for pre-push, which receives the pushed refs on stdin:
    we slurp them once so both the delegated hook and our own guard can read
    them.
    """
    grab_stdin = "_sm_stdin=$(cat)\n" if capture_stdin else ""
    delegate_run = (
        'printf \'%s\\n\' "$_sm_stdin" | "$_sm_local" "$@" || exit $?'
        if capture_stdin
        else '"$_sm_local" "$@" || exit $?'
    )
    # A refit commits while gates still fail, so its repo's own hook is parked.
    # This one serves every repo and stays put; it stands down in that repo.
    stand_down = (
        f"""# `sm refit` is under way here, and restores the gates when it finishes.
if [ -e "$_sm_common/hooks/{REFIT_MARKER}" ]; then
    exit 0
fi
"""
        if hook_name == "pre-commit"
        else ""
    )
    return f"""# --- slop-mop global hook (installed via core.hooksPath) ---
_sm_root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
{grab_stdin}# Run the repo's own {hook_name} too — a global hooksPath shadows
# .git/hooks, so we delegate to keep other tools' hooks working.
# The common dir, not --git-dir: a worktree's private git dir has no hooks.
_sm_common=$(git rev-parse --git-common-dir 2>/dev/null)
_sm_local="$_sm_common/hooks/{hook_name}"
if [ -x "$_sm_local" ] && ! grep -q "{SB_HOOK_MARKER}" "$_sm_local" 2>/dev/null; then
    {delegate_run}
fi
{stand_down}# Only act in onboarded repos so every other repo is left alone. A worktree
# lacks uncommitted config, so look in its main checkout as well.
_sm_has_config() {{
    [ -f "$1/.sb_config.json" ] \\
        || grep -q '^\\[tool\\.slopmop[].]' "$1/pyproject.toml" 2>/dev/null
}}
if ! _sm_has_config "$_sm_root" \\
    && ! {{ [ -f "$_sm_root/.git" ] && _sm_has_config "$_sm_common/.."; }}; then
    exit 0
fi
# --- end slop-mop global preamble ---
"""


# Client-side hooks that should get passthrough delegation when global hooks
# are installed. We exclude pre-commit and pre-push (managed by us) and all
# server-side hooks (post-receive, pre-receive, update, post-update).
_GLOBAL_PASSTHROUGH_HOOKS = [
    "applypatch-msg",
    "commit-msg",
    "post-applypatch",
    "post-checkout",
    "post-commit",
    "post-merge",
    "post-rewrite",
    "pre-applypatch",
    "pre-auto-gc",
    "pre-merge-commit",
    "pre-rebase",
    "prepare-commit-msg",
    "push-to-checkout",
]


def _generate_passthrough_hook(hook_name: str) -> str:
    """Generate a delegation-only hook for types we don't manage.

    When ``core.hooksPath`` is set git resolves ALL hook types from that
    directory, not each repo's ``.git/hooks``.  For the hook types we don't
    manage (commit-msg, post-checkout, …) we still need a script in the
    global dir — otherwise those hooks are silently skipped for every repo.
    This script simply forwards to the repo-local hook if one exists.
    """
    return f"""#!/bin/sh
{SB_HOOK_MARKER}
# Command: passthrough-delegation for {hook_name}
# Forwards to the repo's own {hook_name} hook so other tools keep working.
_sm_root=$(git rev-parse --show-toplevel 2>/dev/null) || exit 0
_sm_local="$(git rev-parse --git-common-dir 2>/dev/null)/hooks/{hook_name}"
if [ -x "$_sm_local" ]; then
    exec "$_sm_local" "$@"
fi
"""


def get_git_hooks_dir(project_root: Path) -> Optional[Path]:
    """Find the directory git reads a project's own hooks from.

    Linked worktrees share the main checkout's hooks. Git never looks in a
    worktree's private git dir for them, so a hook written there cannot run.
    """
    git_dir = project_root / ".git"
    if not git_dir.is_dir():
        # Check if it's a worktree (git file instead of dir)
        git_file = project_root / ".git"
        if git_file.is_file():
            content = git_file.read_text().strip()
            if content.startswith("gitdir:"):
                git_path = Path(content.split(":", 1)[1].strip())
                if not git_path.is_absolute():
                    git_path = project_root / git_path
                # Present in a worktree's git dir, absent in a submodule's.
                common = git_path / "commondir"
                if common.is_file():
                    git_path = (git_path / common.read_text().strip()).resolve()
                return git_path / "hooks"
        return None
    return git_dir / "hooks"


def _generate_merged_branch_guard() -> str:
    """POSIX-sh guard: refuse a commit on an already-merged/deleted branch.

    Embedded at the top of the pre-commit hook so the dead-branch case is
    caught at *commit* time — before a pile of work accumulates on a ref
    that's already closed out and would just have to be redone on a fresh
    branch.  slopmop already ships a pre-push guard for the merged-PR case;
    this catches it earlier and handles more states.

    Detection, strongest first (each fail-open if the network or tooling is
    unavailable, so offline commits are never blocked):

      1. A MERGED PR for this branch via ``gh`` — catches squash/rebase
         merges that leave no ancestor relationship.  Authoritative.
      2. The remote head is gone (``git ls-remote``) — the usual post-merge
         state once the branch has been deleted.
      3. HEAD is already fully contained in a moved-on default branch
         (ref math) — the non-squash merge case.

    Allowed without question: integration branches (main/master/develop),
    never-pushed branches (no upstream), base-tracking branches
    (``git checkout -b X origin/main``), and mid rebase/merge/cherry-pick.
    Override one commit with ``git commit --no-verify``.

    Adapted from the welcome-to-willville ``check-branch-not-merged`` guard.
    Because the guard runs *before* the swab step, "allowed" cases must
    fall through (``return 0``) rather than ``exit`` — only a real block
    exits non-zero.  Returns a plain shell string (no Python interpolation)
    so it embeds verbatim via a single f-string field.
    """
    return r"""# --- merged/deleted-branch guard (slop-mop) ---
export GIT_TERMINAL_PROMPT=0  # never hang on an auth prompt inside a hook

_sm_block() {
    echo "" >&2
    echo "  ⛔ Branch '$_sm_branch' $1." >&2
    echo "     You're committing onto a branch that's already closed out. Start fresh:" >&2
    echo "" >&2
    echo "         git fetch $_sm_remote --prune" >&2
    echo "         git checkout -b <new-branch> $_sm_default_ref" >&2
    echo "" >&2
    echo "     (Intentional? Override this one commit with: git commit --no-verify)" >&2
    echo "" >&2
    exit 1
}

_sm_merged_branch_guard() {
    _sm_git_dir=$(git rev-parse --git-dir 2>/dev/null || echo .git)
    if [ -d "$_sm_git_dir/rebase-merge" ] || [ -d "$_sm_git_dir/rebase-apply" ] || [ -f "$_sm_git_dir/MERGE_HEAD" ] || [ -f "$_sm_git_dir/CHERRY_PICK_HEAD" ]; then
        return 0  # mid rebase/merge/cherry-pick — HEAD is intentionally unusual
    fi
    _sm_branch=$(git symbolic-ref --short -q HEAD 2>/dev/null || true)
    [ -z "$_sm_branch" ] && return 0  # detached HEAD
    case "$_sm_branch" in
        main|master|develop) return 0 ;;  # integration branches are fine
    esac
    _sm_upstream=$(git rev-parse --abbrev-ref --symbolic-full-name '@{upstream}' 2>/dev/null || true)
    [ -z "$_sm_upstream" ] && return 0  # never pushed — no upstream to check
    _sm_remote=${_sm_upstream%%/*}
    _sm_remote_branch=${_sm_upstream#*/}
    _sm_default_branch=$(git symbolic-ref --quiet --short "refs/remotes/$_sm_remote/HEAD" 2>/dev/null | sed "s#^$_sm_remote/##")
    [ -z "$_sm_default_branch" ] && _sm_default_branch=main
    _sm_default_ref="$_sm_remote/$_sm_default_branch"

    # Skip ALL checks for a base-tracking branch — one tracking the DEFAULT
    # branch (git checkout -b X origin/main): it can't be "closed out", and
    # the ref checks would false-positive once the default moves ahead. This
    # must come before the gh check so a fresh base-tracking branch reusing an
    # old merged branch's name isn't false-blocked by that stale PR. Note:
    # tracking a NON-default remote ref (e.g. a renamed branch pushed with
    # `git push -u origin local:remote`) is NOT base-tracking — it has its own
    # remote branch that can be merged/deleted, so it still gets checked below
    # (against $_sm_remote_branch, the actual remote name).
    [ "$_sm_remote_branch" = "$_sm_default_branch" ] && return 0

    # 1) Authoritative: a MERGED PR for this branch (squash/rebase safe).
    #    Match on the remote branch name (the PR's head), and use `// empty`
    #    so "no merged PR" yields an empty string, not the literal "null" jq
    #    emits for an absent field (which would false-block as "PR #null").
    if command -v gh >/dev/null 2>&1; then
        _sm_merged_pr=$(gh pr list --head "$_sm_remote_branch" --state merged --json number --jq '.[0].number // empty' 2>/dev/null || true)
        [ -n "$_sm_merged_pr" ] && _sm_block "was merged via PR #$_sm_merged_pr"
    fi

    # 2) Remote head deleted (the usual post-merge state). Query the actual
    #    remote branch name, which can differ from the local one.
    if _sm_remote_heads=$(git ls-remote --heads "$_sm_remote" "$_sm_remote_branch" 2>/dev/null); then
        [ -z "$_sm_remote_heads" ] && _sm_block "no longer exists on '$_sm_remote' (deleted, typically after a merge)"
    fi

    # 3) HEAD already fully merged into the default branch (non-squash). Require
    #    the default to be strictly AHEAD so a fresh branch at the default tip
    #    isn't flagged.
    git fetch --quiet "$_sm_remote" "$_sm_default_branch" 2>/dev/null || true
    if git rev-parse --verify --quiet "$_sm_default_ref" >/dev/null; then
        _sm_ahead=$(git rev-list --count "HEAD..$_sm_default_ref" 2>/dev/null || echo 0)
        if [ "$_sm_ahead" -gt 0 ] && git merge-base --is-ancestor HEAD "$_sm_default_ref" 2>/dev/null; then
            _sm_block "is already fully merged into $_sm_default_ref"
        fi
    fi
    return 0
}

_sm_merged_branch_guard
# --- end merged/deleted-branch guard ---"""


def _generate_hook_script(verb: str, *, global_install: bool = False) -> str:
    """Generate the pre-commit hook script content.

    The hook assumes ``sm`` is on PATH — ``pipx install slopmop``
    puts the entrypoint there, and so does the legacy setup.sh.
    The old hook did 30 lines of submodule discovery and venv
    hunting that broke the moment a pipx user ran ``sm commit-hooks
    install`` (no ``slop-mop/`` directory to find).  If ``sm`` isn't
    on PATH the hook fails with ``sm: command not found``, which is
    the honest signal: fix your install.

    Note: The generated script uses a ``#!/bin/sh`` shebang and POSIX
    shell syntax.  On Windows this requires Git for Windows (Git Bash)
    or WSL — native ``cmd.exe`` / PowerShell won't run it.

    Args:
        verb: The validation command to run ("swab" or "scour").
        global_install: When True, prepend the global preamble (delegate to a
            repo-local hook, then act only in onboarded repos) so the hook is
            safe to fire in every repo via ``core.hooksPath``.
    """

    json_file = f".slopmop/last_{verb}.json"
    guard = _generate_merged_branch_guard()
    scope = " (global)" if global_install else ""
    preamble = (
        _global_preamble("pre-commit", capture_stdin=False) + "\n"
        if global_install
        else ""
    )
    return f"""#!/bin/sh
{SB_HOOK_MARKER}
#
# Pre-commit hook managed by slop-mop{scope}
# Command: sm {verb} --porcelain
# Guard: refuse commits on an already-merged or deleted branch
# To remove: sm commit-hooks uninstall
#

{preamble}{guard}

if ! command -v sm >/dev/null 2>&1; then
    echo "❌ sm not found on PATH"
    echo "   Install: pipx install slopmop"
    exit 1
fi

mkdir -p .slopmop
sm {verb} --porcelain --swabbing-timeout 0 --json-file {json_file}
result=$?

if [ $result -ne 0 ]; then
    echo ""
    echo "❌ Commit blocked by slop-mop quality gates"
    echo "   Structured results: {json_file}"
    echo ""
    exit 1
fi

exit 0
{SB_HOOK_END_MARKER}
"""


def _generate_pre_push_hook_script(*, global_install: bool = False) -> str:
    """Generate a pre-push hook: merged-branch guard, then a full scour.

    Two things run before a push is allowed:

    1. Merged-branch guard. Git feeds the refs actually being pushed on stdin
       (one line per ref: ``<local ref> <local sha> <remote ref> <remote
       sha>``). The guard reads those rather than ``HEAD`` so a push like
       ``git push origin merged-feature:merged-feature`` from another checkout
       is still inspected. For each pushed branch it asks GitHub whether that
       branch name has an already-merged PR; if yes, pushing it is almost
       always accidental follow-up on a branch that should have been retired.

    2. ``sm scour``. The thorough validation CI runs, executed locally so
       scour-only failures surface here instead of on a red build. swab-level
       results from the pre-commit hook are reused from the cache (keyed
       per-gate by a fingerprint), so only scour-only and changed gates run
       fresh — a cached scour is dramatically faster than a cold one.
    """

    scope = " (global)" if global_install else ""
    preamble = (
        _global_preamble("pre-push", capture_stdin=True) + "\n"
        if global_install
        else ""
    )
    # Per-repo reads the pushed refs straight from stdin; the global hook
    # already slurped them into $_sm_stdin (so it could also feed a delegated
    # hook), so the guard loop reads them back from a here-doc instead.
    refs_redirect = (
        "" if not global_install else " <<SLOPMOP_REFS\n$_sm_stdin\nSLOPMOP_REFS"
    )
    return f"""#!/bin/sh
{SB_HOOK_MARKER}
#
# Pre-push hook managed by slop-mop{scope}
# Command: merged-branch-guard + sm scour
# To remove: sm commit-hooks uninstall
#

{preamble}if ! command -v gh >/dev/null 2>&1; then
    echo "❌ gh not found on PATH"
    echo "   This guard checks whether the branch already has a merged PR."
    echo "   Install GitHub CLI: https://cli.github.com/"
    exit 1
fi

zero_sha="0000000000000000000000000000000000000000"

# Git passes the refs being pushed on stdin, one per line:
#   <local ref> <local sha> <remote ref> <remote sha>
# Inspect each pushed branch rather than HEAD so a push that names a
# branch other than the current checkout is still guarded.
while read -r local_ref local_sha remote_ref remote_sha; do
    # Only branch refs can correspond to a PR head.
    case "$local_ref" in
        refs/heads/*) branch=${{local_ref#refs/heads/}} ;;
        *) continue ;;
    esac

    # Skip deletions (local sha all zeros) — nothing is being written.
    if [ "$local_sha" = "$zero_sha" ]; then
        continue
    fi

    merged_line=$(gh pr list \
        --head "$branch" \
        --state merged \
        --json number,url \
        --limit 1 \
        --jq 'if length>0 then "\\(.[0].number)\\t\\(.[0].url)" else "" end' \
        2>/dev/null)
    status=$?

    if [ $status -ne 0 ]; then
        echo "❌ Could not verify merged-PR status for branch '$branch'"
        echo "   gh query failed; refusing push to avoid writing onto a merged branch."
        exit 1
    fi

    if [ -n "$merged_line" ]; then
        pr_number=$(printf '%s' "$merged_line" | cut -f1)
        pr_url=$(printf '%s' "$merged_line" | cut -f2-)
        echo ""
        echo "❌ Push blocked: branch '$branch' already has merged PR #$pr_number"
        echo "   $pr_url"
        echo ""
        echo "You're missing some context. It appears as if a branch was merged"
        echo "out from under you while you were working on it."
        echo "sync against main, checkout a new branch, and open a new PR."
        echo ""
        exit 1
    fi
done{refs_redirect}

# Merged-branch guard passed for every pushed ref. Now run the full scour so
# scour-only failures are caught here instead of in CI. swab-level gate results
# from the pre-commit hook are reused from cache; only scour-only and changed
# gates run fresh, so this is fast on an unchanged tree.
if ! command -v sm >/dev/null 2>&1; then
    echo "❌ sm not found on PATH"
    echo "   Install: pipx install slopmop"
    exit 1
fi

mkdir -p .slopmop
echo "🧽 slop-mop: running scour before push (cached swab results are reused)…"
sm scour --porcelain --json-file .slopmop/last_scour.json
scour_result=$?

if [ $scour_result -ne 0 ]; then
    echo ""
    echo "❌ Push blocked by slop-mop scour"
    echo "   Structured results: .slopmop/last_scour.json"
    echo "   This is the same scour CI runs — fix it here to avoid a red build."
    echo "   Bypass once (not recommended): git push --no-verify"
    echo ""
    exit 1
fi

exit 0
{SB_HOOK_END_MARKER}
"""


def _parse_hook_info(hook_content: str) -> Optional[dict[str, Any]]:
    """Parse sb-managed hook to extract info."""
    if SB_HOOK_MARKER not in hook_content:
        return None

    # Try to extract command label from the script header.
    match = re.search(r"# Command: (.+)", hook_content)
    if match:
        command = match.group(1).strip()
        display = command.removeprefix("sm ")
        return {"verb": display, "managed": True}

    return {"verb": "unknown", "managed": True}


def _hooks_status(project_root: Path, hooks_dir: Path) -> int:
    """Show status of installed hooks."""
    print()
    print("🪝 Git Hooks Status")
    print("=" * 60)
    from slopmop.reporting import print_project_header

    print_project_header(str(project_root))
    print(f"📁 Hooks dir: {hooks_dir}")

    # Surface the global install state so the user knows which hooks are active.
    global_dir = _global_hooks_dir()
    current_hooks_path = bounded_run(
        ["git", "config", "--global", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    if current_hooks_path == str(global_dir) and global_dir.exists():
        print(f"🌐 Global install active: {global_dir}")
        print("   Git runs hooks from the global dir; per-repo hooks are shadowed.")
    print()

    if not hooks_dir.exists():
        print("ℹ️  No hooks directory found")
        print("   Install a hook: sm commit-hooks install <verb>")
        print()
    else:
        hook_types = ["pre-commit", "pre-push", "commit-msg"]
        found_sb_hooks: list[tuple[str, dict[str, Any]]] = []
        found_other_hooks: list[str] = []

        for hook_type in hook_types:
            hook_file = hooks_dir / hook_type
            if hook_file.exists():
                content = hook_file.read_text()
                info = _parse_hook_info(content)
                if info:
                    found_sb_hooks.append((hook_type, info))
                else:
                    found_other_hooks.append(hook_type)

        if found_sb_hooks:
            print("🪣 Slop-Mop-managed hooks:")
            for hook_type, info in found_sb_hooks:
                print(f"   ✅ {hook_type}: {info['verb']}")
            print()

        if found_other_hooks:
            print("📋 Other hooks (not managed by sm):")
            for hook_type in found_other_hooks:
                print(f"   • {hook_type}")
            print()

        if not found_sb_hooks and not found_other_hooks:
            print("ℹ️  No commit hooks installed")
            print()

    print("Commands:")
    print("   sm commit-hooks install           # Install pre-commit + pre-push guard")
    print("   sm commit-hooks uninstall          # Remove sm hooks")
    print(
        "   sm gang press                 # System-wide command intercepts + git wrapper"
    )
    print()
    return 0


def _hooks_install(
    project_root: Path, hooks_dir: Path, verb: str, *, global_install: bool = False
) -> int:
    """Install managed pre-commit + pre-push hooks.

    Per-repo (default): write to this repo's ``.git/hooks``. Machine-wide
    (``global_install``): write to ``~/.slopmop/git-hooks`` and point
    ``git config --global core.hooksPath`` at it so the hooks apply to every
    repo (the generated scripts delegate to repo-local hooks and only act in
    onboarded repos, so other repos are left alone).
    """
    target_dir = _global_hooks_dir() if global_install else hooks_dir
    target_dir.mkdir(parents=True, exist_ok=True)
    hook_file = target_dir / "pre-commit"
    pre_push_file = target_dir / "pre-push"

    # Per-repo installs must not clobber a hook we don't own. The global dir is
    # slopmop-owned, so foreign hooks there can't exist — skip the check.
    if not global_install:
        # Warn if machine-wide hooks are already active: local hooks written to
        # .git/hooks won't run while core.hooksPath shadows them.
        current_hooks_path = bounded_run(
            ["git", "config", "--global", "--get", "core.hooksPath"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if current_hooks_path == str(_global_hooks_dir()):
            print(
                "⚠️  Machine-wide hooks are active (core.hooksPath → "
                f"{current_hooks_path})."
            )
            print(
                "   Per-repo hooks written to .git/hooks won't run while global "
                "hooks shadow them."
            )
            print(
                "   Run 'sm commit-hooks uninstall --global' first, or use "
                "'sm commit-hooks install --global' to update the global hooks."
            )
            print()
    if not global_install:
        for existing, label, fix in (
            (hook_file, "pre-commit", "Manually add 'sm swab' to your existing hook"),
            (
                pre_push_file,
                "pre-push",
                "Manually add the merged-branch guard from sm commit-hooks output",
            ),
        ):
            if existing.exists() and SB_HOOK_MARKER not in existing.read_text():
                print(f"⚠️  Existing {label} hook found at: {existing}")
                print("   This hook is not managed by slopmop.")
                print()
                print("Options:")
                print("   1. Back up your existing hook and run install again")
                print(f"   2. {fix}")
                print()
                return 1

    if any(
        f.exists() and SB_HOOK_MARKER in f.read_text()
        for f in (hook_file, pre_push_file)
    ):
        print("ℹ️  Updating existing slopmop hook...")

    hook_file.write_text(_generate_hook_script(verb, global_install=global_install))
    pre_push_file.write_text(
        _generate_pre_push_hook_script(global_install=global_install)
    )
    hook_file.chmod(
        hook_file.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    )
    pre_push_file.chmod(
        pre_push_file.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    )

    if global_install:
        # Write passthrough delegation scripts for hook types we don't manage.
        # core.hooksPath shadows ALL hook types — without these, commit-msg,
        # post-checkout, prepare-commit-msg, etc. would be silently skipped.
        for pt_hook in _GLOBAL_PASSTHROUGH_HOOKS:
            pt_file = target_dir / pt_hook
            pt_file.write_text(_generate_passthrough_hook(pt_hook))
            pt_file.chmod(
                pt_file.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
            )

        existing_path = bounded_run(
            ["git", "config", "--global", "--get", "core.hooksPath"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if existing_path and existing_path != str(target_dir):
            print(f"⚠️  Replacing existing global core.hooksPath: {existing_path}")
        try:
            bounded_run(
                ["git", "config", "--global", "core.hooksPath", str(target_dir)],
                check=True,
            )
        except subprocess.CalledProcessError as e:
            print(f"❌ Failed to set global core.hooksPath: {e}")
            return 1

    print()
    print(
        "✅ Machine-wide hooks installed!"
        if global_install
        else "✅ Pre-commit hook installed!"
    )
    print("=" * 60)
    if not global_install:
        from slopmop.reporting import print_project_header

        print_project_header(str(project_root))
    print(f"📄 Hook: {hook_file}")
    print(f"📄 Hook: {pre_push_file}")
    print(f"🎯 Pre-commit: sm {verb} + merged/deleted-branch guard")
    print("🎯 Pre-push:   merged-branch guard + sm scour")
    print()
    if global_install:
        print("These hooks now apply to EVERY git repo on this machine via")
        print("'git config --global core.hooksPath'. In each repo they:")
        print("  • delegate to that repo's own .git/hooks first (other tools keep")
        print("    working), then")
        print("  • run slop-mop only if the repo is onboarded (.sb_config.json or")
        print("    [tool.slopmop]) — every other repo is passed through untouched.")
        print()
    print(f"The pre-commit hook runs 'sm {verb}' before each commit and first")
    print("refuses the commit if the branch is already merged or deleted (so")
    print("you don't pile work onto a dead branch).")
    print()
    print("The pre-push hook runs the full 'sm scour' — the same validation CI")
    print("runs — so scour-only failures are caught before you push, not on a red")
    print("build. swab results from the commit hook are reused from cache, so")
    print("only scour-only and changed gates run fresh. Bypass once with")
    print("'git push --no-verify'.")
    print()
    print(
        "To remove: sm commit-hooks uninstall --global"
        if global_install
        else "To remove: sm commit-hooks uninstall"
    )
    print()
    return 0


def _hooks_uninstall(
    _project_root: Path, hooks_dir: Path, *, global_install: bool = False
) -> int:
    """Remove all sm-managed hooks (per-repo, or machine-wide with global)."""
    target_dir = _global_hooks_dir() if global_install else hooks_dir
    if not target_dir.exists():
        print("ℹ️  No hooks directory found")
        return 0

    removed: list[str] = []
    hook_types = ["pre-commit", "pre-push", *_GLOBAL_PASSTHROUGH_HOOKS]

    for hook_type in hook_types:
        hook_file = target_dir / hook_type
        if hook_file.exists():
            content = hook_file.read_text()
            if SB_HOOK_MARKER in content:
                hook_file.unlink()
                removed.append(hook_type)

    if global_install:
        # Only unset core.hooksPath if it still points at our dir, so we don't
        # clobber a hooksPath the user set to something else.
        current = bounded_run(
            ["git", "config", "--global", "--get", "core.hooksPath"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        if current == str(target_dir):
            bounded_run(
                ["git", "config", "--global", "--unset", "core.hooksPath"],
                check=False,
            )

    print()
    if removed:
        print("✅ Removed slopmop-managed hooks:")
        for hook_type in removed:
            print(f"   • {hook_type}")
        if global_install:
            print("   • global core.hooksPath (unset)")
    else:
        print("ℹ️  No slopmop-managed hooks found")
    print()
    return 0


def cmd_commit_hooks(args: argparse.Namespace) -> int:
    """Handle the commit-hooks command."""
    project_root = Path(args.project_root).resolve()
    global_install = bool(getattr(args, "global_install", False))

    if not args.hooks_action:
        args.hooks_action = "status"

    hooks_dir = get_git_hooks_dir(project_root)

    # Global install/uninstall targets ~/.slopmop/git-hooks via core.hooksPath,
    # so it doesn't need to run inside a git repo. Per-repo actions do.
    if not hooks_dir and not (
        global_install and args.hooks_action in ("install", "uninstall")
    ):
        print(f"❌ Not a git repository: {project_root}")
        print("   Initialize git first: git init")
        return 1
    target = hooks_dir if hooks_dir is not None else _global_hooks_dir()

    if args.hooks_action == "status":
        return _hooks_status(project_root, target)
    elif args.hooks_action == "install":
        return _hooks_install(
            project_root, target, args.hook_verb, global_install=global_install
        )
    elif args.hooks_action == "uninstall":
        return _hooks_uninstall(project_root, target, global_install=global_install)
    else:
        print(f"❌ Unknown action: {args.hooks_action}")
        return 1


# ---------------------------------------------------------------------------
# Refit lifecycle helpers — park and restore the pre-commit hook so that
# sm refit --start / --finish can manage it without any --no-verify bypass.
# ---------------------------------------------------------------------------


def _machine_wide_hook() -> Optional[Path]:
    """slop-mop's global pre-commit hook, when git is set to use it."""
    active = bounded_run(
        ["git", "config", "--global", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    hook = _global_hooks_dir() / "pre-commit"
    return hook if active == str(hook.parent) and hook.exists() else None


def _stand_down_machine_wide_hook(hooks_dir: Path, json_mode: bool) -> None:
    """Tell the machine-wide hook, if there is one, to stand down here (#299)."""
    machine_wide = _machine_wide_hook()
    if machine_wide is None:
        return
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / REFIT_MARKER).write_text(
        "`sm refit` is under way, so slop-mop's machine-wide commit hook stands\n"
        "down in this repo. `sm refit --finish` removes this file.\n",
        encoding="utf-8",
    )
    if json_mode:
        return
    if REFIT_MARKER in machine_wide.read_text(encoding="utf-8", errors="replace"):
        print("ℹ️  Machine-wide commit hook is standing down in this repo for refit.")
    else:
        print(
            "⚠️  The machine-wide commit hook is from an older slop-mop and will "
            "still run during refit.\n"
            "   Update it: sm commit-hooks install --global"
        )


def _pre_commit_hook_path(project_root: Path) -> Optional[Path]:
    """Return the canonical pre-commit hook path for *project_root*."""
    hooks_dir = get_git_hooks_dir(project_root)
    if hooks_dir is None:
        return None
    return hooks_dir / "pre-commit"


def _parked_hook_path(project_root: Path) -> Optional[Path]:
    """Return the park-aside path for the pre-commit hook."""
    hook = _pre_commit_hook_path(project_root)
    return hook.with_suffix(HOOK_PARK_SUFFIX) if hook else None


def park_slopmop_hook(project_root: Path, json_mode: bool = False) -> None:
    """Keep slop-mop's commit gates from running for the duration of a refit.

    The repo's own hook is moved aside. The machine-wide hook serves other
    repos too, so it stays and is told to stand down in this one.

    Only acts on hooks installed by slop-mop (identified by ``SB_HOOK_MARKER``).
    Third-party hooks are left in place — they're not ours to manage and the
    user has presumably arranged for them to work safely during refit.

    After ``sm refit --finish``, call ``restore_slopmop_hook`` to put it back.
    """
    parked = _parked_hook_path(project_root)
    if parked is None:
        return
    _park_repo_hook(project_root, parked, json_mode)
    try:
        _stand_down_machine_wide_hook(parked.parent, json_mode)
    except (OSError, subprocess.SubprocessError) as exc:
        if not json_mode:
            print(f"⚠️  Could not stand down the machine-wide hook: {exc}")


def _park_repo_hook(project_root: Path, parked: Path, json_mode: bool) -> None:
    hook = _pre_commit_hook_path(project_root)
    if not hook or not hook.exists():
        return
    try:
        content = hook.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    if SB_HOOK_MARKER not in content:
        return  # not ours — leave it alone

    try:
        hook.rename(parked)
        if not json_mode:
            print(
                f"ℹ️  Pre-commit hook parked for refit: {parked.name}\n"
                "   It will be restored automatically by `sm refit --finish`."
            )
    except OSError as exc:
        # Non-fatal: worst case the user gets their own hook running during
        # refit, which is the pre-lifecycle-management status quo.
        if not json_mode:
            print(f"⚠️  Could not park pre-commit hook (continuing anyway): {exc}")


def restore_slopmop_hook(project_root: Path, json_mode: bool = False) -> None:
    """Restore a previously-parked slop-mop pre-commit hook after ``--finish``."""
    parked = _parked_hook_path(project_root)
    if parked is None:
        return
    try:
        # Before anything that can return early: left behind, this would switch
        # the machine-wide hook off for good.
        (parked.parent / REFIT_MARKER).unlink(missing_ok=True)
    except OSError as exc:
        if not json_mode:
            print(f"⚠️  Could not turn the machine-wide hook back on: {exc}")
    if not parked.exists():
        return

    hook = _pre_commit_hook_path(project_root)
    if hook is None:
        return
    if hook.exists():
        # Something else installed a hook while refit was running.  Don't
        # clobber it; leave the parked backup and warn the user.
        if not json_mode:
            print(
                f"⚠️  Could not restore parked hook: {hook} already exists.\n"
                f"   Parked backup kept at: {parked}"
            )
        return

    try:
        parked.rename(hook)
        if not json_mode:
            print(f"✅ Pre-commit hook restored from refit backup: {hook.name}")
    except OSError as exc:
        if not json_mode:
            print(
                f"⚠️  Could not restore parked hook (manual action needed): {exc}\n"
                f"   Parked backup: {parked}\n"
                f"   To restore manually: mv {parked} {hook}"
            )
