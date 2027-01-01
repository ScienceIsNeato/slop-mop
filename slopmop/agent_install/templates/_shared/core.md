## Slop-mop (`sm`) — substitution table for this repository

`sm` wraps the tools you would normally reach for.  In this repository,
run `sm`, not the underlying tool.  The table below is the redirect —
when your impulse is the left column, run the right column instead.

| Your impulse                                      | Run instead                                  |
|---------------------------------------------------|----------------------------------------------|
| `pytest`                                          | `sm swab`                                    |
| `black .`, `isort .`, `ruff check`, `flake8`      | `sm swab`                                    |
| `mypy .`, `pyright`                               | `sm swab`                                    |
| `vulture`, `radon cc`                             | `sm swab`                                    |
| `pytest --cov`, `diff-cover`                      | `sm scour`                                   |
| `bandit -r .`, `pip-audit`, `detect-secrets`      | `sm scour`                                   |
| `jscpd`, any duplication scanner                  | `sm scour`                                   |
| "what's next?" / drive a PR forward / after a push | `sm sail` — drives swab→scour→CI watch→triage, parks when it needs you |
| `gh pr checks <PR#> --watch`, `gh run watch`      | `sm sail` (watches under the hood) — `sm buff watch <PR#>` only for a standalone wait |
| `gh pr checks <PR#>` (quick snapshot)             | `sm buff status <PR#>`                       |
| `gh pr view <PR#> --comments`                     | `sm buff <PR#>`                              |
| `gh pr view <PR#> --json mergeable` (to judge if a PR can merge) | `sm sail` / `sm buff status <PR#>` — `mergeable` only reports git-conflict state, not merge-readiness. `sm buff status` also reports what the branch rules still ask for |
| Reading CI logs to find the failing test          | `sm sail` surfaces it; for raw detail use `sm buff inspect <PR#>`, then `gh run list/view` |
| `gh api ... resolveReviewThread`                  | `sm buff resolve <PR#> <THREAD_ID> --message "..."` (for findings in a review's text, pass the review's `PRR_` id) |
| `gh pr review --approve` after addressing threads | `sm buff verify <PR#>` first                 |
| `gh pr merge`                                     | **Wait for human decision.** Sail stops at "PR ready for human review." Share the PR, await their merge call. |
| `gh issue create` for slop-mop tool friction      | `sm barnacle file`                           |
| No `.sb_config.json` in repo (first setup)        | `sm init --non-interactive`                  |
| "not sure what to do next"                        | `sm sail`                                    |
| "why won't sm / this gate run?"                   | `sm doctor`                                  |
| Stale `.slopmop/sm.lock`, broken state dir        | `sm doctor --fix`                            |
| Intercepts not firing for raw tools               | `sm gang press`                              |

### Hard rules

- **NEVER** run raw `pytest`, `black`, `mypy`, or `ruff` in this repo.
  `sm swab` runs them in dependency order, caches clean results across
  commits, and auto-fixes what it can.  A bare `pytest` wastes a full
  run on things swab would have skipped from cache.
- Start with `sm buff` for CI triage. If you still need raw run-level
  detail (forensics, missing error context, log spelunking), use
  `gh run list/view` directly, then return to the `sm buff` workflow to
  keep the remediation loop consistent. Keep `gh run watch` on the buff
  rail.
- **NEVER** open or update a PR without `sm scour` passing first.
- **NEVER** merge a PR autonomously.  `sm sail` reaches PR_READY and stops.
  The human makes the final merge decision.  This is a safety wall.
- **NEVER** file slop-mop tool-friction issues with raw `gh issue create`.
  `sm barnacle file` adds the correct labels, issue shape, and source context.
- **NEVER** bypass or silence a failing check.  If a gate is wrong,
  fix the gate.  If your env is wrong, `sm doctor` will tell you.
- **On a press-ganged machine** these rules are enforced at the shell level:
  `sm gang press` installs command intercepts that conscript forbidden tools into
  sm equivalents automatically, blocking bypass attempts. They act only in repos
  that have slop-mop config.
  (`press` = Royal Navy term for forcible conscription; `sm gang discharge` removes them.)

### Excluding paths from all gates

Built-in global excludes (always active, no config needed):
`node_modules`, `venv`, `__pycache__`, `dist`, `build`, `htmlcov`, `cursor-rules`, `logs`,
and all dot-prefixed directories (`.git`, `.venv`, `.next`, `.gradle`, etc.)

For project-specific directories not in that list, add them **once** at the top level of `.sb_config.json`:

```json
"exclude_paths": ["Pods", "vendor", "target", "local"]
```

This applies to every gate. Do **not** reach for per-gate `extra_exclude_paths` unless you
need a gate-specific exception. `sm init` auto-populates common ones for detected project types.

### The loop — there is one verb, and it is `sm sail`

```text
until sail says "PR ready for human review":
    sm sail            # drives swab → scour → push → CI watch → triage,
                       # then parks with ONE thing for you to do:
    #   failing gate  → fix the reported issues
    #   "commit"      → git add -A && git commit -m "..."
    #   "push / PR"   → git push  (and gh pr create --fill if new)
    #   review thread → fix in code, or resolve honestly with evidence
    #   ⚓ HOLD / fork → make the call, or escalate to the human
    # then run sm sail again
```

`sm sail` is autonomous: a single invocation keeps running the next step until
the workflow parks on something only you can do, or the PR is ready. It runs
`swab`, `scour`, `buff watch`, and review triage **under the hood** — you don't
call those directly. (It never commits, pushes, or opens the PR on its own —
those need your authored message and body, so it parks and asks.) Reach for an
individual verb (`sm swab -g <gate>`, `sm buff resolve`) only for surgical work.

#### Definition of done — a PR turn is not over until sail says "PR ready"

Once you start sailing a change, you own it through to green. **Do not end your
turn with `sm sail` parked on a step you could have taken** — a failing gate, an
uncommitted change, an unpushed commit, an unresolved review thread. "I ran sail
once" is not done. You are done only when `sm sail` prints **"PR ready for human
review."**

Until then you are still in the loop: run `sm sail`, do the one thing it parked
on, run `sm sail` again. Convergence over 2–4 rounds is normal — LLM reviewers
(CodeRabbit, Cursor Bugbot) re-review every push, so each round can surface a
smaller batch. Keep sailing.

There are exactly **two** reasons to return to the human before "PR ready":

1. **A decision you can't make** — an architectural fork, a product call, or
   genuinely ambiguous intent. Resolve that thread `--scenario
   needs_human_feedback --no-resolve` with the specific question, finish
   everything else, then surface the single decision.
2. **A blocker you can't clear** — the same CI gate failing repeatedly despite
   real fixes, stalled progress, or an external outage. Report what's stuck.

Everything else — a nitpick, lint finding, coverage gap, or a bug you
understand — is yours to fix, then `sm sail` again. Never mark a thread resolved
just to fake green, and never silence a failing check. (`/sm-sail` carries the
full loop; `/sm-buff` is the under-the-hood triage reference.)

### Why you lose if you bypass `sm`

- **Cache:** swab/scour skip gates whose inputs haven't changed since
  the last clean run at this commit.  Raw tool invocations re-run
  everything every time.
- **Ordering:** gates declare dependencies (`type-blindness` needs
  `missing-annotations` needs `sloppy-formatting`).  `sm` runs them in
  order so a formatting fix doesn't invalidate a type-check you just
  waited for.  You can't get this from raw tool calls.
- **Remediation:** `sm` output tells you *what to do next*, not just
  *what's broken*.  `gh pr checks` says "failed"; `sm buff` says "line
  42 has a stale mock — here's the fix".
- **Auto-fix:** `sm swab` auto-applies formatters and safe rewrites.
  Running `black` by hand then `isort` by hand then `autoflake` by hand
  is three passes where swab does one.

Use `sm sail` for forward motion; use individual verbs (`sm swab -g <gate>`, `sm buff resolve`, etc.) for surgical work.

### Setting up slop-mop in a repo (the install handoff)

When asked to "install" or "set up" slop-mop in this repo, do **not** improvise
ad-hoc setup. It is an ordered handoff — each step is a real `sm` verb (see
`sm -h`). Run them in order, skipping any already done:

1. **CLI present?** If `sm` is "command not found", install the utility:
   `pipx install slopmop[all]`.
2. **Repo-local agent instructions?** `sm agent install` (add
   `--target copilot|cursor|claude` as needed) so every agent here follows the
   rails.
3. **Config?** No `.sb_config.json` yet → `sm init --non-interactive` to
   generate one tuned to the detected stack.
4. **Onboard the existing code:** run the refit sequence below, then enter the
   maintenance loop.

"Install slop-mop in the repo" means all of the above, not just step 1. Unsure
which steps remain? `sm sail` reads the repo state and names the next move.

### Refit (step 0 — before entering the loop)

Refit is a nearly necessary first step for any repository adopting slop-mop. It is not part of the maintenance loop — it is how you earn the right to enter it.

- `sm refit --start` runs a full scour, captures the failing gates, and persists a one-gate-at-a-time remediation plan.
- `sm refit --iterate` resumes that plan: reruns the current gate, auto-commits when it passes, and stops on the first blocker.
- `sm refit --finish` runs a full scour once the plan is complete. If it passes, the repo moves from remediation to maintenance mode. Gates that fail are added to the plan: go back to `sm refit --iterate`.
- Let `refit` own the structured remediation commits; do not improvise commit sequencing during remediation.
- When another agent or wrapper is driving the loop, prefer `sm refit --json` or `--output-file` and consume `.slopmop/refit/protocol.json` instead of parsing prose.

While not recommended, you can use `--baseline` to accept all existing failures and transition to maintenance immediately. This is only offered as a way to unblock operations when a full refit is not feasible.

### Tooling preference

Prefer MCP tools `sm_swab` / `sm_scour` / `sm_buff` / `sm_doctor` if
available. Otherwise, run CLI commands from the project root.

### Live Dogfood Protocol

For live refit efforts in real target repositories, use barnacles to report
slop-mop friction upstream instead of treating it as target-repo work.

A **barnacle** is a defect or unexpected behaviour in slop-mop itself,
discovered while using it in a real repository. Barnacles are one-way GitHub
issues in the slop-mop repo, tagged for maintainer triage. They are not a
machine-local queue and they are not claimed or resolved from the target repo.

#### When To File
- Work in the target repository using normal `sm` rails.
- File a barnacle when slop-mop gives invalid guidance, blocks valid work,
  produces a false positive/negative, or makes the next step unclear.
- Do not file a barnacle for real target-repo lint, test, coverage, or review
  failures. Fix those normally.

#### How To File
Run this from the affected repository:

```bash
sm barnacle file \
  --title "short summary of the slop-mop friction" \
  --command "sm <verb> [flags]" \
  --expected "expected behaviour" \
  --actual "what actually happened" \
  --repro-step "first reproduction step" \
  --repro-step "second reproduction step" \
  --tried "what you already tried" \
  --output "short relevant output excerpt" \
  --workflow swab \
  --blocker-type blocking \
  --json
```

Use `--dry-run` if GitHub auth is unavailable and you need to capture the
structured issue body for a human. The generated body is written to
`.slopmop/last_barnacle_issue.md` by default; pass `--body-file <path>` if you
need a specific retry artifact location.

#### After Filing
- If the barnacle is non-blocking, continue the target-repo rail.
- If it blocks forward progress, stop that rail and report the issue URL.
- Do not invent a local workaround that hides the slop-mop defect.

#### Core Rule
- Never push through genuine slop-mop friction. File a barnacle issue with
  reproduction steps and let the upstream fix improve the tool for everyone.
