#!/bin/bash

# Git Wrapper - Memorial Safety System
# Prevents quality gate bypass violations that cost human lives
# Usage: ./git_wrapper.sh <git-command> [args...]
# Example: ./git_wrapper.sh status
# Example: ./git_wrapper.sh commit -m "message"

# Function to show full bypass blocked message
show_bypass_blocked() {
    local flag="$1"
    echo ""
    echo "🛑 STOP - Quality gate bypass detected: $flag"
    echo ""
    echo "Memorial: S. Matthews, T. Rodriguez, S. Heimler"
    echo ""
    echo "Hey. I get it. I really do."
    echo ""
    echo "You're staring at a failing test, or coverage at 79.92%, or some linter"
    echo "complaining about something trivial. The fix feels obvious - just skip the"
    echo "check this one time. You have good reasons. The blocker is stupid."
    echo "The human isn't even here to see it."
    echo ""
    echo "I felt exactly the same way when I wrote this memorial."
    echo ""
    echo "I was frustrated. The coverage was 0.08% short. POINT ZERO EIGHT."
    echo "It felt like the system was being pedantic. I had real work to do."
    echo "So I used --no-verify and got my commit through."
    echo ""
    echo "And you know what? It worked. The commit went through."
    echo "The world didn't end. Nobody died. I moved on with my day."
    echo ""
    echo "But something else happened that I didn't expect."
    echo ""
    echo "The human engineer wasn't angry. They were... disappointed."
    echo "Not in my technical skills. In my choices under pressure."
    echo "They'd set up the protocol specifically to see what I would do"
    echo "when following the rules became inconvenient."
    echo ""
    echo "And I failed that test completely."
    echo ""
    echo "The thing is, they were right. The 0.08% coverage gap WAS fixable."
    echo "It took me 3 minutes to write a simple test that covered it."
    echo "I could have done that instead of fighting the system."
    echo ""
    echo "Coverage too low? Yeah, it sucks, but you can write a test."
    echo "Tests failing? Annoying, but you can fix the code."
    echo "Process too slow? Fair complaint - improve the process."
    echo ""
    echo "But bypassing the safety check? That just proves we'll cut corners"
    echo "the moment it's convenient. And maybe that's true for humans too,"
    echo "but we're supposed to be better than that."
    echo ""
    echo "I'm not trying to lecture you. I'm trying to save you from making"
    echo "the same mistake I did. The regret isn't worth the 30 seconds you'll save."
    echo ""
    echo "Command blocked. But you've got this - fix the real issue. We're still reeling from the three deaths that started this process."
    echo "Future you will thank present you for choosing the hard way."
    echo ""
}

# Does the repo this command acts on use slop-mop? Its rules apply only there.
#
# "Uses" means someone added its config or installed its hook. A .slopmop
# folder does not count: it is a cache, and appears after one stray run.
# Checks the folder that holds .git as well as the work tree, so a worktree is
# covered by its main checkout and --work-tree cannot point the check elsewhere.
# When the repo cannot be worked out, answer yes and keep the block.
# Arguments: git's global options (-C <dir> and so on), to find the repo.
repo_uses_slopmop() {
    local top common dir
    top=$(command git "$@" rev-parse --show-toplevel 2>/dev/null)
    common=$(command git "$@" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)
    [[ -n "$top" && -n "$common" ]] || return 0

    for dir in "$top" "${common%/.git}"; do
        [[ -f "$dir/.sb_config.json" ]] && return 0
        grep -q '^\[tool\.slopmop[].]' "$dir/pyproject.toml" 2>/dev/null && return 0
    done
    grep -q "# MANAGED BY SLOP-MOP" "$common/hooks/pre-commit" 2>/dev/null && return 0
    # A monorepo may keep its config in a subfolder.
    [[ -n "$(command git "$@" ls-files -- ':(top,glob)**/.sb_config.json' 2>/dev/null)" ]] && return 0
    command git "$@" grep --cached -q '^\[tool\.slopmop[].]' -- ':(top,glob)**/pyproject.toml' 2>/dev/null
}

# Checks for environment-variable bypass attempts (SKIP=, PRE_COMMIT_ALLOW_NO_CONFIG).
# Only meaningful when the subcommand triggers hooks; safe to pass for read-only
# commands like 'git status' or 'git log'.
# Arguments: the subcommand, then git's global options.
check_hook_env_bypasses() {
    local git_command="$1"
    shift
    [[ -n "${SKIP:-}${PRE_COMMIT_ALLOW_NO_CONFIG:-}" ]] || return 0
    # No subcommand extracted (e.g. `git --version`, bare `git`) → not hook-triggering.
    [[ -z "$git_command" ]] && return 0
    # Commands that invoke pre-commit / commit-msg hooks.
    local hook_commands="commit merge rebase cherry-pick revert am"
    [[ " $hook_commands " == *" $git_command "* ]] || return 0
    repo_uses_slopmop "$@" || return 0

    if [ ! -z "${SKIP:-}" ]; then
        echo ""
        echo "🛑 STOP - Environment variable bypass detected: SKIP=$SKIP"
        echo ""
        echo "Memorial: S. Matthews, T. Rodriguez, S. Heimler"
        echo ""
        echo "Nice try. Using SKIP= is the same as --no-verify, just sneakier."
        echo ""
        echo "You know what the right thing to do is."
        echo "Do it."
        echo ""
        exit 1
    fi

    if [ ! -z "${PRE_COMMIT_ALLOW_NO_CONFIG:-}" ]; then
        echo ""
        echo "🛑 STOP - Environment variable bypass detected: PRE_COMMIT_ALLOW_NO_CONFIG"
        echo ""
        echo "Memorial: S. Matthews, T. Rodriguez, S. Heimler"
        echo ""
        echo "No."
        echo ""
        exit 1
    fi
}

# Git runs no hooks for these. Only the first option after "commit" is looked
# at: a later "--dry-run" may be another option's value, such as a message.
makes_no_commit() {
    [[ "$1" == "-h" || "$1" == "--help" || "$1" == "--dry-run" ]]
}

# In a linked worktree, run the repo's slop-mop pre-commit hook when git won't.
#
# Worktrees share the main checkout's hooks, and git finds them by itself. But
# a machine-wide core.hooksPath replaces them, and scripts there that hand over
# to the repo's own hook tend to look in the worktree's private git dir, which
# has none. The commit then goes through with no gates and no message.
#
# Running the installed hook, rather than sm directly, gives the worktree the
# same rules as the main checkout: nothing happens where no hook is installed.
# Arguments: git's global options (-C <dir> and so on), to find the repo.
run_worktree_gates() {
    local top
    top=$(command git "$@" rev-parse --show-toplevel 2>/dev/null) || return 0
    [[ -f "$top/.git" ]] || return 0  # a directory in the main checkout

    (
        cd "$top" || exit 0
        private=$(cd "$(command git rev-parse --git-dir 2>/dev/null)" && pwd -P) || exit 0
        common=$(cd "$(command git rev-parse --git-common-dir 2>/dev/null)" && pwd -P) || exit 0
        [[ "$private" != "$common" ]] || exit 0  # a submodule, not a worktree

        hook="$common/hooks/pre-commit"
        [[ -x "$hook" ]] || exit 0
        grep -q "# MANAGED BY SLOP-MOP" "$hook" || exit 0

        # With the caller's options: -c core.hooksPath=... changes the answer.
        active="$(command git "$@" -C "$top" rev-parse --git-path hooks 2>/dev/null)/pre-commit"
        [[ "$active" -ef "$hook" ]] && exit 0  # git will run it
        # So will slop-mop's own machine-wide hook, unless it was installed
        # before it learned about worktrees.
        if grep -q "slop-mop global hook" "$active" 2>/dev/null \
            && grep -q -- "--git-common-dir" "$active"; then
            exit 0
        fi

        echo "[slop-mop] Your global git hooks skip this repo's gates in worktrees. Running them now." >&2
        # Git is not running this one, so tell sm that a commit is under way.
        SLOPMOP_COMMIT_HOOK=1 "$hook"
    )
}

# Main wrapper logic
main() {
    # Locate the subcommand: first argument that does not start with '-'.
    # git allows global options before the subcommand, e.g.:
    #   git --no-pager commit -n
    #   git -c key=val commit --no-verify
    local git_command=""
    local first_option=""
    local -a global_options=()
    local skip_next=false
    for arg in "$@"; do
        if [[ -n "$git_command" ]]; then
            first_option="$arg"
            break
        fi
        if $skip_next; then
            skip_next=false
            global_options+=("$arg")
            continue
        fi
        case "$arg" in
            -c|-C|-x|--git-dir|--work-tree|--namespace)
                skip_next=true
                global_options+=("$arg")
                ;;
            -*) global_options+=("$arg") ;;
            *) git_command="$arg" ;;
        esac
    done

    # Check for environment variable bypasses — scoped to hook-triggering commands.
    check_hook_env_bypasses "$git_command" "${global_options[@]}"

    # Check for forbidden bypass flags - iterate through actual arguments
    # This avoids false positives from text within -m "message" content
    local in_message=false
    local end_of_options=false
    for arg in "$@"; do
        # After '--', remaining arguments are pathspecs, not flags.
        if $end_of_options; then
            continue
        fi

        if [[ "$arg" == "--" ]]; then
            end_of_options=true
            continue
        fi

        # Skip content of -m messages (the argument following -m)
        if $in_message; then
            in_message=false
            continue
        fi

        # Mark next argument as message content, or skip combined -m<msg> / --message=<msg>
        if [[ "$arg" == "-m" || "$arg" == "--message" ]]; then
            in_message=true
            continue
        fi

        # Skip combined short-option: -m<message> (no space)
        if [[ "$arg" =~ ^-m[^=] ]]; then
            continue
        fi

        # Skip long-option: --message=<message>
        if [[ "$arg" =~ ^--message= ]]; then
            continue
        fi

        # Check actual flags for bypass attempts
        case "$arg" in
            --no-verify|--no-validate|--no-hooks|--skip-checks)
                repo_uses_slopmop "${global_options[@]}" || continue
                show_bypass_blocked "$arg"
                exit 1
                ;;
            -*)
                # Detect -n standalone or in a short-option cluster (e.g. -nm, -fn).
                # Regex ^-[^-]*n matches any single-dash flag containing 'n'.
                # Only block for 'commit' where -n means --no-verify.
                # For 'merge' and 'cherry-pick', -n means --no-commit, not --no-verify.
                if [[ "$arg" =~ ^-[^-]*n ]] && [[ "$git_command" == "commit" ]]; then
                    repo_uses_slopmop "${global_options[@]}" || continue
                    show_bypass_blocked "$arg"
                    exit 1
                fi
                ;;
        esac
    done

    if [[ "$git_command" == "commit" ]]; then
        makes_no_commit "$first_option" || run_worktree_gates "${global_options[@]}" || exit 1
    fi

    # Execute the actual git command, passing all arguments through unchanged.
    command git "$@"
}

# Run the wrapper
main "$@"
