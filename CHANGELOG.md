# Changelog

All notable changes to slopmop are recorded here. The release workflow reads
the section matching the version being cut and uses it as the GitHub Release
body, so **a release cannot be published without a matching section here.**

Format: one `## X.Y.Z` section per release, newest first.

## 2.20.0

Eleven barnacles, filed from using slop-mop on a repo that mixes Python with a
plain JavaScript app. Most had one thing in common: a gate that had not looked
at the code reported that the code was fine.

`sm init` also got wrong which gates to switch off. Every new repo started
with two off that apply, and running it again did not put that right.

Commit gates could also skip git worktrees without a word.

It also fixes the eight bugs that were still open in the backlog.

### Behavior changes

- **Asking for a disabled gate now exits 1** — `sm swab -g <gate>` on a gate
  that `.sb_config.json` switches off printed "NO SLOP DETECTED" and exited 0.
  It now says the gate did not run, and how to turn it on. In JSON the status
  is `error` and `data.disabled_gates` lists the gates. If some of the gates
  named did run, their verdict stands and the disabled ones are listed
  alongside it. Runs of a whole level (`sm swab`, `sm scour`) keep their exit
  codes, but no longer print the clean banner when no gate ran. (#397)
- **`.mjs`, `.cjs`, `.mts` and `.cts` files are checked** — code-sprawl,
  debugger-artifacts and the other source-reading gates skipped them, so a
  6,000-line module passed. Expect new findings if you have such files. (#394)
- **The JavaScript coverage gate fails when its command fails** — a runner that
  exited non-zero, because a test failed or the project's own stricter
  threshold was missed, still passed if its report cleared slop-mop's.
- **Naming a folder that is skipped by default now scans it** — `include_dirs`
  or `include_paths` naming `dist` was overruled by the built-in skip list.
  Your own `exclude_dirs` still wins, and a `node_modules` inside the folder
  stays out. `sm init` points out a skipped folder that holds committed
  source. (#393)
- **New repos start with `silenced-gates` and `gate-dodging` on** — both apply
  to any repo with a `.sb_config.json`, and `sm init` asked whether they
  applied before it had written that file. They were recorded as
  `enabled: false, disabled_by: init` in every newly initialized repo. Expect
  both to run after a fresh init (`gate-dodging` also needs a git repo).
- **`sm gang press` leaves repos without slop-mop alone** — it blocked `mypy`,
  `pytest` and the rest in every repo under your home folder, because it took
  its own `~/.slopmop` folder as a sign of a slop-mop repo. It also blocked
  `git commit --no-verify` everywhere. Both now apply only where there is a
  `.sb_config.json` or a `[tool.slopmop]` section, or, for `--no-verify`, an
  installed slop-mop hook. A leftover `.slopmop` cache folder no longer counts
- **`sm gang press` makes commit gates run in git worktrees** — if your global
  git hooks skip the repo's own hook there, the git wrapper now runs it before
  `git commit`, and a failure stops the commit. Only slop-mop's own pre-commit
  hook is run, so a repo where you never installed it is not affected. This
  covers shells that load the wrapper, not GUI git clients. `sm upgrade`
  refreshes the wrapper on a machine that already has it
- **Re-running `sm init` turns on gates that apply now and did not before** —
  its output has always said so, but the old `enabled: false` won. Init a
  JavaScript project, add a `tsconfig.json`, re-run, and `type-blindness.js`
  stayed off. Init now revisits the gates it switched off itself, including
  those whose tool was missing, and lists the ones it turns on. In a repo set
  up by an earlier version, the first re-run also turns on the two gates above.
  **Upgrade note:** a gate you switched off stays off if it is in
  `disabled_gates`, is marked `disabled_by: user`, or has no marker. The
  exception is a gate you switched off by editing the file before an earlier
  re-run of init, which may have marked it `disabled_by: init` (next entry).
  Check the list init prints, and use `sm config --disable <gate>` to keep one
  off.

- **Scope set for a category now reaches its gates** — `sm init`
  used to write each gate's default scope into the config (`exclude_dirs: []`,
  `include_paths: []` and so on), and those copies overrode the scope set above
  them. A scope setting equal to the gate's default now counts as not set. No
  file is rewritten. `test_dirs` can be set once for the whole project, and
  `sm init` does that. **Upgrade note:** expect gates to start following scope
  you had already written. A gate can no longer opt out of its category's scope
  with an empty list; name the paths it should cover. (#383, #388, #391)
- **Commits include what auto-fix repaired** — the hook fixed files and left the
  repairs out of the commit, so the commit held the code that had failed. A
  repaired file that was fully staged is now staged again. If only part of it
  was staged, the commit stops and says so, because staging the rest would
  commit changes you had held back. (#390)
- **A gate pointed at code it cannot check now fails** — with `include_paths:
  ["web"]` on a JavaScript gate and no `package.json`, the gate was skipped and
  the run passed. This applies to paths set on the gate itself, not to ones it
  inherits. The JavaScript test and coverage gates also warn about pages in
  their `include_paths` with 15 or more lines of inline script, which tests
  cannot import. (#381)
- **`sm refit --finish` runs a full scour first** — it declared success from a
  plan that left out gates skipped because another gate had failed. Gates that
  fail go back on the plan, and plans now include the skipped ones. Scour and
  swab JSON list them as `unchecked_gates`. (#380)
- **`sm buff` only says "clean" when GitHub would merge the PR** — `status`,
  `watch` and `inspect` report whether it can merge and what the branch rules
  ask for. Conflicts, or a branch that is behind, exit 1. Waiting for an
  approval still exits 0, with `overall_state` set to `merge_blocked` instead
  of `clean`. (#386)
- **Findings in the text of a review count as open feedback** — reviewers put
  them there when GitHub refuses an inline comment. `sm buff resolve` accepts
  the review's id and hides the review as resolved. (#386)

### Fixes

- **Regex literals in JavaScript tests are read as regexes** — a quote or brace
  inside one made `bogus-tests.js` misread the rest of the file and report
  good tests as empty. Commented-out tests are no longer counted, and
  `expect(` inside a string no longer passes for an assertion. (#379)
- **The machine-wide commit hook stands down during a refit** — it blocked the
  commits refit makes while gates still fail. It does so only in the repo being
  refitted. To get this, run `sm commit-hooks install --global` again. (#299)
- **`sm refit --start --json` reports its formatting commit** — the commit sha,
  its files, and any outside the configured scope. (#360)
- **A tracked file you deleted but did not stage no longer crashes gates** —
  several tried to read it.
- **`sm refit --start` no longer dies after two minutes** — the scour it runs
  had the 120-second limit meant for git and gh calls. Validation runs, and
  the commits and pushes that trigger one through a hook, now get an hour.
  Running out of it is reported as such in refit, buff and audit, rather than
  as a traceback or as a problem in the code. (#392)
- **`sm init` configures the test runner a JavaScript project uses** — it wrote
  jest commands for projects that run something else. It now uses the
  project's own `test` script, and sets up lcov coverage for `node --test`.
  For other runners the coverage command is left unset, and the gate warns
  until you set one. (#396)
- **The JavaScript test and coverage gates have a `timeout` setting** — it
  works like the Python one: 300 seconds by default, 600 at most. A coverage
  run that is stopped no longer scores the previous run's report. (#401)
- **A missing ESLint config is reported as that** — it was reported as
  unparseable JSON, and the suggested fix was a command that fails the same
  way. Other ESLint startup errors now show what ESLint said. (#398)
- **Unused files and dependencies found by knip are listed** — current knip
  versions report them in a shape slop-mop did not read, so the JavaScript
  dead-code gate showed raw JSON as if knip had crashed. If there were other
  findings too, these were left out without a word.
- **ESLint and Prettier leave Python virtualenvs alone** — files inside
  `.venv` failed the gate, and auto-fix reformatted them. (#399)
- **Python tools are found in a pipx install** — flake8, vulture and radon sit
  next to slop-mop, where it did not look, so their gates did nothing. A
  missing flake8 is now reported as missing, not as a parse error. (#402)
- **Top-level loops and conditionals are not functions** — code-sprawl
  reported a long `for` block as an oversized function called `for()`. Java
  and C# methods are also now reported by name. (#395)
- **silenced-gates only reports gates that could run** — it flagged
  type-blindness in projects with nothing to type-check, and advised re-running
  `sm init`, which did not clear it. The advice is now a command that does.
  (#400)
- **Repeating `-g` adds gates** — `-g a -g b` ran only `b`.
- **The machine-wide hooks work in git worktrees** — they looked for the repo's
  own hooks, and for an uncommitted `.sb_config.json`, where a worktree has
  neither. To get the fix, run `sm commit-hooks install --global` again.
  `sm commit-hooks install` run from a worktree also wrote the hook to a
  folder git never reads, and `sm status` could not see the real one
- **Worktrees use the project's own tools** — mypy, pyright and others came
  from PATH instead of the main checkout's virtualenv, so clean code could
  fail on type stubs that were installed
- **Re-running `sm init` no longer claims your choice as its own** — a gate
  switched off by editing `.sb_config.json` was marked `disabled_by: init` on
  the next run, and so was one switched off with `sm config --disable`. `sm
  refit` then stopped asking about it. A disable with no marker now keeps
  having none, and a gate in `disabled_gates` is marked as yours.

## 2.19.0

The weekly code-scanning run had been red since October 19 — six consecutive
failures — over four vulnerabilities. One was ours. The other three were
semgrep's dependencies, in packages slop-mop has never imported a single line
from, and they could not be fixed from here at all: semgrep pins each of them
below the patched version, on its latest release as much as on ours.

The ignore-list that had been holding this together was the real bug. Every
new advisory against `mcp` meant another suppression, re-argued and re-earned,
for code that does not run. The fix is to stop owning the tree: slop-mop
*execs* semgrep, so semgrep belongs on `PATH`, not in slop-mop's dependencies.

### Behavior changes

- **semgrep is no longer a library dependency of `slopmop[security]`** —
  slop-mop invokes semgrep as a subprocess and imports nothing from it, but it
  was declared as a Python dependency, so semgrep's whole transitive tree
  landed inside the environment slop-mop audits. `mcp`, `opentelemetry-api`
  and `wcmatch` advisories were therefore reported *against slop-mop*, with no
  upgrade path and no reachable code path. Four findings became zero, and the
  scanner itself is unchanged.
  **Upgrade note:** `pipx install slopmop[security]` no longer brings semgrep
  with it. The semgrep scanner still runs whenever semgrep is on `PATH` —
  install it alongside slop-mop with `pipx install semgrep`, in its own
  environment. If you skip it, the security gate now says so out loud rather
  than quietly scanning less (see the first fix below).

- **`required-deps.json` can mark a tool as needing its own environment** — a
  new optional `isolated` field. The GitHub Action `pipx install`s those tools
  separately instead of `pipx inject`ing them into slop-mop's venv, which is
  the mechanism that put the baggage inside the audited environment in the
  first place. The manifest `schema_version` is unchanged at `1`, and older
  consumers ignore the field, so no pinned Action breaks.

### Fixes

- **A scanner that never ran has not found nothing** — with semgrep absent,
  the security gate reported "semgrep found issues". The subprocess runner
  catches `FileNotFoundError` and returns `-1` with `Command not found:
  semgrep` on stderr rather than raising, so the gate read the absence of the
  tool as the output of the tool. A missing scanner now degrades to a warning
  that names the command to install it, in the human-readable output and in
  the SARIF alike — a verdict nobody computed is not a clean verdict, and it
  is not a dirty one either.

- **black's pin lived in two places and the Action read the stale one** —
  `pyproject.toml` declares black for the `[lint]` extra, while
  `lint_format.py` carried a second pin that is what actually drives
  `required-deps.json`. Bumping the first alone would have left every Action
  consumer installing the affected version while slop-mop's own CI went green.
  Both now say `26.10.1`, and a test fails if they ever disagree again.

- **`GIT_DIR` in the environment overrode the repository being inspected** —
  worktree-root detection ran `git -C <path>`, but `-C` only changes the
  working directory; an inherited `GIT_DIR` still wins. Under slop-mop's own
  pre-commit hook, which exports it, an unrelated project resolved to
  slop-mop's checkout. Git-invoking helpers now scrub inherited `GIT_*`
  pointers, keeping `GIT_CEILING_DIRECTORIES`: that one narrows discovery
  rather than redirecting it, and dropping it would have let git search
  further up the filesystem than the caller allowed.

## 2.18.1

A setting that did nothing. The Python test gate has always offered a
`timeout`, and every generated config writes one, but the gate never read it.

### Fixes

- **The Python test gate honours its `timeout` setting** —
  `overconfidence:untested-code.py` declared `timeout` in its schema,
  documented it, and then ran pytest under a hardcoded 300s. A repo whose
  suite had grown to six minutes on a 2-vCPU CI runner was killed at 300s, and
  raising the setting would have changed nothing. The same suite passes
  locally in under three minutes, so the failure only ever showed up in CI,
  under a message blaming a "5 minutes" budget nobody had chosen.
  The gate now runs for the configured number of seconds. The default is
  still 300, so nothing changes unless you set it. A value above 600s runs as
  600, the subprocess runner's ceiling for any command, and the schema says
  so. A value that is not a positive integer falls back to 300. The timeout
  message quotes the budget that was in force and names the setting to raise.

## 2.18.0

Two fixes from 2.17.0 did not do what they claimed, and the check that tells a
human a PR is ready turned out to be claiming something nobody had verified.

The first two were caught by running 2.17.0 against the repo that reported the
original problems, which is the only reason they were caught at all: both had
passing unit tests.

### Behavior changes

- **`sm sail` holds instead of claiming threads it did not check** (#322) —
  sail ran the review-thread gate and read its exit status, taking 0 for "no
  unresolved threads". A gate disabled in the repo config also exits 0, so
  sail announced "All CI green, no unresolved threads" over a PR carrying five
  of them. Nothing had queried the threads; the gate had been turned off and
  said nothing about it.
  Sail now asks whether the gate can run before believing what its exit status
  implies. At PR_OPEN it holds and names the reason. At PR_READY — the line a
  human acts on — it reports CI as green and the threads as UNVERIFIED, with
  the command to check them, rather than asserting both.
  **Upgrade note:** if you have `myopia:ignored-feedback` disabled on purpose,
  `sm sail` will now hold at PR_OPEN rather than advancing. Re-enable the gate,
  or check threads yourself with `sm buff inspect <PR#>`.

- **Security scanner budgets are configurable** (#323) — `scanner_timeout`
  defaults to the previous hardcoded value, so nothing changes unless you set
  it. The report behind this was CI variance: the same commit that scans in 8s
  locally has been killed at the 120s budget on a shared runner. A scanner that
  is stopped verifies nothing, so raising the budget is the right lever rather
  than narrowing what gets scanned. The timeout message now quotes the
  configured budget instead of a constant that may no longer be in force.

### Fixes

- **The Dart suite really does run once per scour now** (#363) — 2.17.0 made
  `coverage-gaps.dart` reuse the report `untested-code.dart` leaves, and
  declared a dependency so the suite is ordered first. The freshness check then
  accepted a report only if written after the *coverage gate* started — which
  that ordering guarantees never happens. Every report was rejected, the poll
  ran out, and the suite ran a second time anyway. The measured saving was
  zero.
  Freshness now compares against when the run began. On the reporting repo the
  coverage gate went from 92s to 0.04s, reporting the same 83.4% it reports
  when it runs the suite itself. A report from an earlier run is still
  rejected, which is what the check was for.

- **A worktree's test gate runs the project's Python** (#367) — 2.17.0 taught
  slop-mop to borrow the main checkout's virtualenv from a linked worktree, but
  put that in one of two functions that search for the project interpreter. The
  test gate calls the other one. So the gate believed a venv was available and
  then ran pytest with slop-mop's own interpreter: it stopped skipping the
  suite and started failing against the wrong Python in about a second,
  reporting "0 test(s) failed". That is worse than the bug it replaced. The two
  searches are now one. On the reporting repo's worktree the server suite runs
  and returns real results.

## 2.17.0

Onboarding two new repos produced eight barnacles. Most of them were the same
thing wearing different clothes: a gate reporting a pass for work it had not
done. A security scan that never read its own results. A test suite skipped in
a worktree while the run said everything passed. A cache serving a green result
for code it could not see changing. A scope setting that silently matched
nothing, and a cleanup pass that rewrote files the repo had told it to leave
alone.

### Behavior changes

- **semgrep findings now fail the security gate** (#366) — `semgrep scan`
  exits 0 whether or not it found anything; non-zero needs `--error`. The gate
  read the exit status and returned "No issues found" before opening the
  report, which made its entire findings branch unreachable on every normal
  run. A scan returning 34 findings was reported clean. The exit status now
  says only that semgrep ran.
  **Upgrade note: expect findings on your first run after upgrading, and
  expect most of them to be noise.** On this repo it surfaced seven, and not
  one was a real defect — four from a Python-3.7 compatibility ruleset on a
  repo requiring 3.10, and three rules that are sound in general but wrong at
  those lines. Two levers, deliberately different: `semgrep_exclude_rules`
  takes rule or ruleset ids that *cannot* apply to your project, and a finding
  you simply judge wrong is suppressed at the line with `# nosemgrep: <rule>`
  and a reason. Both default to nothing, so nothing is waved through on your
  behalf. Budget an hour for that first pass.

- **A `.` in `include_dirs` means the whole project, including alongside other
  entries** (#369) — it was special-cased only as the exact list `["."]`. In
  any longer list it was compared as a literal path prefix, and no
  repo-relative path starts with `./`, so `include_dirs: [".", "src"]` — the
  value `sm init` writes — matched zero files and passed its gate in
  hundredths of a second having looked at nothing.
  **Upgrade note:** a gate that has been quietly scanning nothing will start
  scanning, and may report findings that were always there. Check any config
  with `.` plus another directory; that is the shape that was broken.

- **Category-level scope settings now reach their gates** (#359) — gate config
  was read from `[category]["gates"][gate]` and nowhere else, so anything set
  beside `gates` — `laziness: {include_dirs: [...], gates: {...}}` — was read
  by nobody and reported by nobody. A silent no-op is indistinguishable from a
  working setting, which is how a repo that scoped all five categories to one
  package had its whole tree formatted anyway. `include_dirs`, `src_dirs`,
  `exclude_dirs`, `extra_exclude_paths` and `include_paths` now inherit from
  the category; a gate that sets one still wins. Non-scope keys deliberately
  do not inherit — a category-wide `threshold` would silently redefine
  unrelated gates.
  **Upgrade note:** if your config already has one of those keys at category
  level, it starts taking effect, so gates in that category may look at less
  than they did. That is what the setting asked for, but it is a real change.

- **The refit formatting pass respects your config** (#359) — it built its
  formatting gates with an empty config, so nothing reached them: not the
  repo's `exclude_paths`, not `include_dirs`, not the gate's own
  `exclude_dirs`. A formatting gate auto-fixes, so an unconfigured one
  rewrites every file it can find — and refit commits the result without
  prompting. It now goes through the registry like every other caller, and
  skips gates the repo disabled.
  **Upgrade note:** `sm refit --start` will format less than it used to on any
  repo that had configured a scope.

### Fixes

- **A semgrep timeout is no longer reported as a completed scan** (#365) — a
  scan killed by the timeout produces no JSON, which fell through to
  `"Scan completed"`. Timeouts now fail and say the scan is incomplete so
  nothing was verified; unparseable output fails too. The "when in doubt,
  pass" fallback is gone.

- **A git worktree finds the project's virtual environment** (#367) — venvs
  are gitignored, so a worktree never has one; it lives in the checkout it was
  made in. Looking only under the project root found none, so the test gate
  warned and returned in about a millisecond while scour reported all-passed,
  with a roughly 3000-test suite never run and one suppressed warning as the
  only trace. Discovery falls back to the main checkout, and the warning now
  names the consequence — "did not run, so nothing it covers was verified" —
  rather than only the missing prerequisite.

- **The result cache notices every language it supports** (#364) — it kept its
  own extension list beside the one in `checks/base.py`, and that copy had
  drifted. `.dart` was never added, so a Dart-only edit left the fingerprint
  unchanged and every Dart gate replayed its last cached pass: a formatter
  rejecting a file while slop-mop called it clean. Go, Rust, Java, Kotlin,
  Swift, C, C++, C#, PHP and Ruby were invisible for the same reason. The
  fingerprint now derives from one list, and a test asserts the two cannot
  diverge again.

- **Dart gates no longer rerun on unrelated edits** (#364) — with no
  `cache_inputs` override they fell back to the whole-project fingerprint, so
  editing a `.py` or a `.md` reran a Flutter suite that takes one to three
  minutes. All six now scope to Dart sources plus what decides a build:
  pubspec, its lockfile, and `.arb` localization data.

- **One Flutter suite per scour instead of two** (#363) — `untested-code.dart`
  ran `flutter test` and `coverage-gaps.dart` ran `flutter test --coverage`:
  the same suite twice, the two slowest gates in the run at 189s and 203s on a
  1404-test client. The tests gate now runs with coverage and coverage-gaps
  reads the report it leaves, which is how the Python pair has always worked.
  Reuse is guarded on modification time, because a report from an earlier run
  describes code that has since changed.

- **Coverage can be pointed at the code you maintain** (#362) — `--cov=.` was
  hardcoded, and a command-line `--cov` overrides the config file, so a
  `.coveragerc` saying otherwise had no effect at all. A repo with a
  maintained package beside unmaintained scripts could not scope the
  measurement by any means. The target is now derived: the gate's
  `include_dirs` first, then a coverage source the project declared in its own
  config, and the whole tree only when nobody has said anything.

- **An include scope that matches nothing scans nothing** (#369) — the
  non-git walk returned `["."]` when no file matched, turning a narrow config
  into a full scan. The git-backed path already returned nothing; they agree
  now.

- **`laziness:sloppy-formatting.py` honours `include_dirs`** (#359) — it
  neither declared the field nor passed it on, so a project that scoped the
  gate still had every Python file examined and, because this gate auto-fixes,
  rewritten. Include values are normalised, so `./pkg`, `pkg/` and `pkg` all
  mean the same directory rather than silently meaning "no scope".

- **`sm refit --start` survives a slow gate** (#356) — a probe that outran its
  budget raised `TimeoutExpired` through the command, which died with a raw
  traceback. The probe is deterministic, so it died identically on every retry
  and onboarding simply stopped, with nothing saying which gate or what to do.
  Taking too long is now an answer: it is recorded against that gate, the
  remaining gates are still probed, and the message says the gate is not
  broken and offers a way forward.

- **Reviewing a precheck no longer re-probes everything** (#358) — every
  `sm refit --start --approve-gate` rebuilt the precheck first, running a full
  single-gate scour for every gate, so a twenty-gate review cost twenty
  complete prechecks. It was also approving output nobody had read. A
  review-only invocation now records the decision against the run it was made
  about, and falls back to a rebuild when the saved config fingerprints no
  longer match.

- **The refit formatting commit says what it contains** (#359) — it reported a
  count and committed. It now lists the files and flags any that fall outside
  the configured scope, so an unscoped pass is visible while it happens rather
  than afterwards in `git log`.

## 2.16.0

Press-ganging was switched off in every AI coding session, and had been for
months. It looked installed the whole time.

### Behavior changes

- **Shell intercepts enforce on their own** (#352) — each generated wrapper
  called a shared `_sm_in_slopmop_repo` helper to decide whether it was inside
  a slop-mop repo. Tools that snapshot a shell's active functions do not carry
  it: Claude Code's snapshot held all fourteen public wrappers and no
  definition of the private helper. Every intercept therefore ran a missing
  command, printed `command not found`, took the `||` branch and executed the
  real tool. `gh pr view` — blocked by name, with a paragraph explaining why
  `mergeable` is not merge-readiness — ran unblocked inside a repo carrying a
  `.slopmop` marker.
  The previous attempt guarded the call with `type` so the stray stderr line
  went away while the fallthrough stayed, trading a loud broken guardrail for
  a silent one in exactly the shells the mechanism exists for. Each wrapper
  now inlines its own marker walk instead: identical behaviour sourced,
  copied or snapshotted, with no second definition left to lose, and no
  `dirname` subprocess per directory level.
  **Upgrade note:** intercepts start firing in agent shells, so commands that
  have been passing through there — `gh pr view`, `gh run watch`, raw
  `pytest`, `mypy` — begin getting blocked. That is the intended behaviour
  returning, not a new restriction. It takes effect only once the block is
  re-pressed on a machine.

### Fixes

- **A stale press is now visible** (#352) — `~/.slopmop/aliases.sh` is
  generated into `$HOME` once and was then never revisited, so every fix to
  wrapper generation reached the source and no machine. One install was still
  running the wrappers 2.0.0 emitted, fifteen minor releases later. The file
  has stamped its own generating version on line 2 the entire time and
  nothing read it. `sm doctor` gains `sm_env.gang`, which compares that stamp
  against the running version and hands over the re-press command. It reports
  only — regenerating machine-wide shell intercepts is not a repair `--fix`
  should make unasked.

- **`sm upgrade` refreshes an existing press** (#352) — upgrading is the
  moment the generated block is known to be behind, so it is the moment to
  redo it. Only when a block is already pressed: pressing one on a machine
  that never opted in would alias commands system-wide as a side effect of an
  upgrade. It runs out of process, because after the install the running
  interpreter still holds the pre-upgrade slopmop and generating in-place
  would write the old wrappers under the new version's stamp — stale content
  labelled fresh, which would defeat the check above.

- **The action's `required-deps` manifest matches its pins again** (#353) —
  `pyproject.toml` had pinned `ruff==0.16.3` while the committed manifest
  still advertised `0.15.0`. The dogfood job runs this repo through the
  action at `@v2`, and that tag had been sitting on a 2.12.0-era commit, so
  nothing was verifying against a current gate config. Moving the tag
  surfaced the drift on its first day.

## 2.15.0

Unresolved PR commentary stops being a suggestion. You cannot instruct a
model into reliably addressing review feedback; you can make the alternative
fail.

### Behavior changes

- **Unresolved PR comments now block** (#349) — `myopia:ignored-feedback`
  already turned unresolved review threads into a finding, but
  `fail_on_unresolved` defaulted to `False`, so it only warned. An agent
  optimising for a green board walks past a warning. It defaults to `True`
  now, which turns "the agent should address commentary" into "the agent
  cannot reach a clean board without addressing it" — a property that holds
  for any model regardless of what its prompt says.
  **Upgrade note:** repos with this gate enabled and no explicit
  `fail_on_unresolved` will start failing scour where they previously warned.
  Nothing is newly detected — the same threads were already reported, just
  ignorably. Set `fail_on_unresolved: false` to restore the old behaviour.

- **The gate runs on every commit, and warns there rather than blocking**
  (#349) — it moved from scour to swab, where it costs about two seconds
  against a live PR and steps aside entirely when there is no network, no
  `gh`, or no PR. Severity follows the invocation: swab warns, scour fails,
  and a targeted `-g` run takes the stricter reading so it never reports
  more softly than the scour it stands in for.
  Blocking on swab would deadlock the ordinary order of work — you fix the
  code, try to commit the fix, and the thread is still open because you have
  not pushed yet — so the commit path warns and the PR path blocks.
  **Upgrade note:** expect a new warning on commits made while a review
  thread is open. Offline, the gate skips, so this enforcement is absent
  without a network; scour still catches it before the PR.

- **The swab warning says what to do** (#349) — it names the PR, states that
  it becomes a failure on scour, tells the agent to handle it in the next
  commit, gives the command, points at the triage report, and says outright
  that replying with why a comment does not apply is a resolution. Agents
  otherwise read "resolve" as "must change code", which produces worse
  outcomes than the warning did.

### Fixes

- **The run level no longer leaks into subprocesses** (#349) — the first cut
  carried it in an environment variable, and gates spawn subprocesses
  including the project's own pytest. The marker was inherited, so this gate
  warned instead of failing inside a repo's test suite depending on which
  slop-mop command launched it. A repository's test results must not depend
  on that. The level is process-local, and two tests pin the property.

## 2.14.1

A sweep for subprocess calls that could run away: one that made a gate eight
times slower than the work it was doing, and one that could hang forever.

### Fixes

- **`laziness:sloppy-formatting.py` spawned black once per file** (#346) — on
  a 300-file repo that is 300 process launches at roughly 75ms each: 22.6s of
  a 27.1s gate, against about a second of actual formatting. `auto_fix` had
  the same shape. Batched, the gate runs in 2.2s and the black step drops
  from 22.57s to 0.18s. Worth stating plainly because the first guess was
  wrong: this was never file discovery or cache hashing, which measure at
  0.02s and 0.00s — it was the launches, and it was equally slow on a repo
  with nothing ignored.

- **`sm upgrade` could hang indefinitely** (#346) — it validates by running a
  full swab against `project_root`, which defaults to the working directory,
  and the call had no timeout. Run from a home directory, with no git repo
  and no config to scope it, that walked hundreds of thousands of files; one
  report ran thirteen minutes before the user killed it. A directory with no
  slop-mop config cannot say whether an upgrade succeeded, so validation is
  now skipped there by name rather than scanned by accident.
  **Upgrade note:** running `sm upgrade` outside a project now prints
  `Validation: skipped` instead of scanning. The summary previously said
  `Validation: sm swab` unconditionally, which would have named a run that
  never happened. Inside a project it is unchanged.

- **29 CLI subprocess calls had no timeout** (#346) — gate checks have always
  gone through a runner that bounds them, but the CLI helpers called
  subprocess directly: git, `gh`, the package install, the validation run.
  All are bounded now, with the install and validation given a longer limit
  than the git and `gh` default.
  **Upgrade note:** a command that genuinely exceeds its limit now fails
  instead of waiting forever. The default is generous for the metadata
  commands these helpers run.

- **Formatter targets could exceed the command-line limit** (#346) — removing
  the arbitrary file ceiling in 2.14.0 left the non-git fallback returning an
  unbounded list, so autoflake, isort and flake8 could each have failed
  wholesale with "Argument list too long" rather than checking anything. The
  fallback now applies the same platform-derived budget as the git-backed
  path, and black batches within it.

## 2.14.0

A gate can no longer see a file the repository ignores. Discovery now asks
git rather than walking the tree, which is both a correctness fix and the
largest performance change in a while.

### Behavior changes

- **Gitignored files are never scanned, counted, or cached** (#343) — the
  previous implementation translated the root `.gitignore` into exclude
  patterns by hand. Only directory entries survived that translation. Glob
  patterns, nested `.gitignore` files, root-anchored patterns, negations,
  `.git/info/exclude` and the user's global excludes file were all missed, so
  a generated file under a scanned source directory was analysed and
  reported. `git ls-files -co --exclude-standard` is the authority and gets
  every one of those right.
  **Upgrade note:** finding counts will drop on any repo that was having
  ignored files scanned, and the first run after upgrading recomputes cache
  fingerprints once, because ignored files no longer contribute to them.
  Nothing was silenced — those findings were in files the repo already said
  were not its code.

- **`laziness:sloppy-formatting.py` accepts `exclude_dirs`** (#343) — the gate
  read the value but never declared it, so `sm config --set` rejected it as an
  unknown field and the runtime exclude merge, which only writes into declared
  fields, skipped the gate entirely. That is why it kept walking virtualenvs
  on a repo that ignores them.

### Fixes

- **Five gates reached the filesystem their own way** (#343) —
  `ambiguity-mines`, `code-sprawl` and `dangling-references` walked it
  directly; `repeated-code` and `missing-annotations` handed whole
  directories to jscpd and mypy, neither of which knows what `.gitignore`
  is. jscpd now gets its own `--gitignore`; mypy is handed the project's
  files through an `@response` file, so no directory is ever crawled
  regardless of repo size.

- **Formatter targets collapsed to directories on ordinary repos** (#343) —
  above 300 files the resolver replaced its file list with the parent
  directories, and a directory handed to black or ruff is a directory they
  crawl, ignored subtrees included. 300 was low enough that this was the
  normal path rather than an edge case. There is no hand-picked ceiling any
  more: the bound is this platform's `ARG_MAX`, measured at runtime, and
  crossing it warns that exact targeting was lost instead of degrading in
  silence.

### Performance

- Discovery on this repository drops from **34,354 files to 472**, and from
  241ms to 18ms, paid once per gate rather than once. The report that
  prompted the work had 137,457 files walked against 739 that git tracked —
  43GB of orphaned images, stale agent worktrees, two virtualenvs — re-walked
  by every gate on every run.

## 2.13.3

### Findings name names — "(location unknown)" retired for lint sections

A release pipeline stalled two full gate cycles on
`laziness:sloppy-formatting.py — "1 issue(s) found — (location unknown)"`.
The culprit was ONE isort-dirty file whose path the gate had parsed into its
log output — and then discarded, building its Finding from the bare count.
CI renders findings, not log files, so the reader got a number and no way to
act on it.

Every lint section (black, isort, ruff format, ruff `--select I`) now returns
structured findings: per-file entries with project-relative paths where the
tool output names files, and the section's labeled text (`Isort: …`) where it
doesn't. The count template survives only as the summary line; it can no
longer be the sole finding. Absolute tool paths are relativized so SARIF and
report locations stay stable across machines.

### The verdict tools are pinned exactly

The `lint` extra declared floors (`black>=26.3.1`, `isort>=5.12.0`,
`ruff>=0.1.0`, …), so `pipx install slopmop==X` resolved whatever was newest
at install time. The same slopmop version could pass a repo on one machine
and fail it in CI purely because a formatter released new style opinions
between installs — with zero changed lines in the repo under test. black,
isort, autoflake, flake8, and ruff are now `==` pins; upgrading a formatter
is a deliberate slopmop release with a changelog entry, never a side effect
of reinstalling.

## 2.13.2

### The fix that matters: ask git what the source is

Gates hand their tool a path and trust the tool's ignore flag to skip the
rest. Those flags are POST-FILTERS — `isort --skip`, `detect-secrets
--exclude-files`, `flake8 --extend-exclude` all still walk and open the files
first. So a repo with a nested `.venv`, an uploads directory, or agent
worktrees pays full price for directories its config explicitly excluded, and
the gate blows its timeout. Every name list we add loses to the next repo's
layout: `.venv` vs `env`, `storage`, `.claude/worktrees`, `test-results`.

**The repository already knows.** `resolve_tool_paths()` now asks
`git ls-files -co --exclude-standard` and hands tools exactly the project's
own files, falling back to a walk when git is unavailable. On the repo that
surfaced this, git listed **139 Python files in 24ms where walking found
20,445** — and the isort check went from **47.8s to 0.22s**. One helper, used
by every gate, so this class of failure is fixed once rather than per gate.

### Bug fixes

- **flake8 silently checked nothing on nested layouts** — `_get_python_targets`
  only inspected TOP-LEVEL entries, adding a directory for being named
  src/tests/test/lib or holding `__init__.py`. A repo keeping code one level
  down (`server/app` beside `client/`) matched none of them, so the target list
  came back empty and the gate reported "no critical errors" without looking at
  a single file. Selection is now by content.

- **A formatter/linter that runs out of time is no longer reported as a
  finding** — a killed `isort` surfaced as "Import order issues found" with
  no file to look at, and a killed `black` as "Formatting check failed",
  sending people hunting for drift that was never detected. Each tool now
  says it ran out of time and names the knob that fixes it. Same pathology as
  the detect-secrets timeout fixed in 2.13.1, in the lint/format gate.

### New configuration

- **`tool_timeout` on `laziness:sloppy-formatting.py`** (default 60) — a
  large tree can format in 40-55s standalone and tip past the fixed ceiling
  once `scour` runs gates in parallel. Raising the timeout is the honest fix;
  the alternative was narrowing what gets formatted.

## 2.13.1

### Bug fixes

- **detect-secrets no longer times out on repos that exclude their build
  output** (#244) — scan-path pruning only looked at *top-level* entries, but
  excluded artifacts almost always live one level down: `client/build` beside
  `client/lib`, `server/.venv` beside `server/app`. The parent was handed over
  whole, so the scanner re-hashed exactly the directories the config had
  excluded and blew the 60s ceiling anyway. Pruning is now nested — a
  directory containing an excluded descendant is expanded into its surviving
  children, while a directory with nothing excluded below it is still passed
  as a single path. Depth- and count-capped, falling back to the previous
  shallow list if a repo fans out past the cap.
- **A detect-secrets timeout is no longer reported as a finding** (#244) — a
  killed scan reached no verdict, so it says nothing about whether a secret
  exists, but it surfaced as SLOP DETECTED with `(location unknown)` as the
  only detail. It now **WARNS** and names the lever that fixes it
  (`exclude_dirs`), matching how the module already treats a scanner that
  fails to start. **Upgrade note:** a repo whose secret scan was timing out
  moves from FAILED to WARNED.

## 2.13.0

Everything below except the `mcp` advisory came out of running `sm refit`
cold against a repository nobody here had seen — `botingw/rulebook-ai` — and
hitting the tool's own defects along the way. Ten were filed as barnacles
against this repo. The case-study artifacts are in `DOCS/case-studies/`.

### Behavior changes

- **A security scanner that fails to start is no longer a finding** (#332) —
  when bandit, semgrep or pip-audit could not be imported, the gate reported
  "N security scanner(s) found issues" with a fabricated finding naming a
  vulnerability that did not exist, while concealing that nothing had been
  scanned. The guard for this already existed in the codebase and was never
  called. Startup failures now produce a **WARNED** result naming the install
  command. **Upgrade note:** a repo whose environment is missing a scanner
  moves from FAILED to WARNED — the gate stops failing, so check `sm doctor`
  if you were relying on that failure. A scanner that ran and genuinely
  errored still FAILS.
- **Findings across byte-identical copies of a file are collapsed** (#331) —
  repos that vendor or distribute duplicated trees reported the same defect
  once per copy (one unused import in seven identical template copies read as
  five to seven findings). Survivors carry an `[also in N identical copies]`
  note. **Upgrade note:** reported finding counts will drop on such repos.
  The underlying files are unchanged; only the deduplicated count is new.
- **Version drift in `sm doctor` warns instead of failing** (#331) — a
  patch-level mismatch between an installed tool and its pin blocked
  `sm refit` outright. Missing and rejected tools still FAIL.
- **`missing-annotations` reports a could-not-run as ERROR** (#331) — when
  mypy exited non-zero for a non-type reason (duplicate module names, config
  errors) the gate reported `FAILED: 0 type error(s) found` with empty
  output. It now returns ERROR carrying mypy's own message. Genuine type
  errors still FAIL.
- **The hull grade label carries a findings count and delta** (#331) — e.g.
  `F — scuttled · 20 findings (down 37)`. The **letter grades are unchanged**,
  so `minimum-grade` in the GitHub Action behaves exactly as before.

### Fixes

- **`string-duplication` reported paths that did not exist** (#332) — two
  layered bugs: `os.path.relpath` was called with no start directory, so
  paths resolved against the process working directory; and on macOS the
  scanner's resolved `/private/var/...` tempdir spelling did not match the
  unresolved `/var/...` one, leaving `/private` glued to the front of every
  project path. Paths are now project-relative, with both spellings remapped
  and symlinked roots resolved on both sides.
- **`dangling-references` could not tell code from prose** (#332) — Python
  subscript-then-call — indexing a dict of handlers, then calling the result
  — matches the inline-link pattern exactly, so a code sample using that form
  inside a fenced block was reported as a broken link, with the call's
  argument name as the supposed target. Fenced blocks are now skipped and
  inline code spans blanked, with multi-backtick and line-wrapping spans
  handled. (Written without the literal form: the released version flagged
  this very entry.)
- **`sm refit --iterate` named the wrong failing gate** (#332) — a targeted
  scour runs the requested gate *and its dependencies*, so a failing
  dependency was reported under the iterated gate's name, pointing at that
  gate's log, which had not been rewritten and still showed the previous
  run's output. The failing gate and log now come from the artifact's
  `first_to_fix`.
- **`sm init` disabled gates, then `sm refit` blocked on init's own choice**
  (#331) — auto-disabled gates now record that provenance, and refit treats a
  tool-owned disable as resolved rather than pending review. A gate you
  disabled yourself is still yours, and stays that way across re-runs.
- **`ambiguity-mines` did not mention `exclude_dirs`** (#331) — vendored and
  distributed copies should be excluded rather than refactored, which is what
  its sibling `repeated-code` already advised. The hint now names the option
  and prints the command.

### Chores

- **Ignore three `mcp` server-transport advisories** (#330) — PYSEC-2026-3481,
  3482 and 3483 have no upgrade path: `mcp` arrives transitively from semgrep,
  which pins `mcp==1.23.3` exactly, still true as of semgrep 1.172.0. The
  ignore must be re-checked when semgrep unpins `mcp`; until then the weekly
  scheduled scan would fail every week on an advisory nothing can act on.
- **Case-study artifacts and barnacle write-up** (#331, #333) — baseline and
  final scour artifacts plus the full ledger, including a correction to a
  test-count claim that credited us with a repair we had not made.

## 2.12.0

### New gate checks

- **`unpinned-action-ref` in `myopia:github-actions-hygiene`** (#326) — GitHub
  Actions referenced by mutable tag/branch refs (`@v5`, `@main`) are now
  findings; an immutable pin is a full 40-hex commit SHA. Local (`./`) and
  `docker://` refs are exempt, and deliberate moving tags (e.g. a first-party
  action) can be exempted via the new `allow_unpinned` config list.
  **Upgrade note:** repos with tag-pinned actions will see new findings —
  remediation is pin-to-SHA or allowlist.

### Fixes

- **Preflight and `sm config` honored less of the config than the executor** (#324, #326,
  #327) — three divergences in "is this gate enabled / what config applies"
  are fixed: `sm refit --start`/doctor readiness ignored `[tool.slopmop]` in
  pyproject.toml; preflight and `sm config` ignored category-level
  `enabled: false`; and the venv-detection logic in the pyright gate could
  drift from the shared helpers. All of these now delegate to single
  canonical implementations (`slopmop/core/gate_config.py`,
  `slopmop.checks.mixins.detect_venv_path`).
- **Uppercase 40-hex SHAs count as pinned** (#326) — git SHAs are
  case-insensitive hex.

### Internals

- **One gate-name parser** (#327) — the `category:gate` format is parsed by
  `GateRef` everywhere (25+ ad-hoc `split(":")` sites removed), and the dead
  structured-config enablement API (zero consumers, inverted defaults) is
  deleted.
- **Named timeout tiers** (#327) — `checks/timeouts.py` replaces ~60 scattered
  timeout literals with six intent-named constants; no value changes.
- **Real-registry smoke tests + self-sufficient functional tests** (#326) —
  registration/priority regressions can no longer hide behind mocked
  registries or test-ordering luck.
- **CI hygiene** (#324, #325) — the action dogfood enforces a minimum grade
  (no more green badge over a failed verdict) and provisions project deps via
  the action's `project-install` input (#327); the release workflow fails
  loudly if the action-pin bump produces no change; artifact retention capped.

## 2.11.0

### Gate dependencies

- **The string-duplication scanner is a declared npm dependency** (#316) — the
  `myopia:string-duplication` gate now declares `find-duplicate-strings` (npm,
  pinned) in its `requirements()`, so it appears in `sm doctor --required-deps`
  and the v2 GitHub Action installs it. The vendored copy under `tools/` is a
  development convenience whose built output is gitignored, so it isn't present
  in a fresh clone or a pip/pipx-installed slop-mop — without this the gate
  warned-and-skipped in CI.

### Fixes

- **`.slopmop/` gitignore management recognizes the contents form** (#316) —
  `ensure_slopmop_gitignored` now treats `.slopmop/*` (used by repos that commit
  a file under `.slopmop/`, e.g. `required-deps.json` for the v2 Action) as
  already-ignored, instead of appending a duplicate `.slopmop/` rule each run.

## 2.10.0

### Gate dependencies

- **`sm doctor --required-deps` is applicability-aware** (#315) — the dependency
  manifest now excludes tools belonging to gates that don't apply to the repo
  (e.g. the Dart/Flutter gates when there's no `pubspec.yaml`). A gate that
  won't run doesn't make its tools "required", so the manifest — and the v2
  GitHub Action that installs from it — reflects exactly what the repo actually
  needs, instead of warning about system tools for gates that never execute.

## 2.9.0

### Gate dependencies

- **Every gate now declares the external tools it needs** (#305–#310) — each
  gate exposes a `requirements()` contract: the tool name, how it's installed
  (system / Python / npm / env var), an exact version pin, and whether it's
  required or merely degrades the gate when absent. This replaces the scattered,
  hardcoded tool lists with one source of truth per gate, covering the linters
  and formatters (ruff, black, isort, flake8, autoflake), the analyzers (mypy,
  pyright, vulture, radon), the security scanners (bandit, semgrep,
  detect-secrets, pip-audit), the string-duplication runtime (node), the
  Dart/Flutter toolchain, and actionlint.
- **`sm doctor --required-deps` emits a dependency manifest** (#311) — a
  schema-versioned JSON document listing exactly the tools your repo's enabled
  gates need, by exact pin, for the config you actually run. Deterministic and
  byte-stable, so CI and the GitHub Action can install precisely the right
  toolset (and cache on it) instead of installing everything and hoping. This is
  the single source of truth the v2 Slop-Mop Action installs from.
- **Missing `pyright` is now a hard failure, not a silent skip** (#308) — when a
  gate genuinely *requires* a tool and it isn't installed, the gate reports a
  could-not-run **ERROR** that fails the verdict, rather than quietly passing.
  Optional tools still degrade gracefully (the gate warns and runs). A broken CI
  environment can no longer mask a gate that never actually ran.
- **`sm doctor` reads the same contract** (#310) — doctor's gate-readiness and
  tool-inventory checks now derive entirely from `requirements()` and honour
  your repo's resolved config (`.sb_config.json` merged with `[tool.slopmop]` in
  `pyproject.toml`), so "which tools are missing" reflects exactly what the gates
  will see — and a tool a disabled gate would have needed is no longer flagged.

## 2.8.0

### Workflow

- **`sm sail` drives to green on its own** (#302) — `sm sail` is now autonomous.
  A single invocation runs the next workflow step (swab → scour → CI watch →
  review triage) and keeps going until it parks on something only you can do —
  fix a failing gate, commit, push, open the PR, resolve a review thread — or
  the PR is ready for human review. It no longer stops after one step, so you
  run one command instead of re-invoking it between every check. Commit, push,
  and PR creation stay manual (they need an authored message and body), so sail
  never mutates git or publishes on its own.
- **One verb, the rest under the hood** (#302) — the agent-facing surface
  collapses onto `sm sail`. `swab`, `scour`, and `buff` still exist for surgical
  work, but the drive-to-green loop, the definition of done (a change isn't done
  until sail reports *PR ready for human review*), and the command guidance all
  route through sail. `/sm-sail` is the primary loop; `/sm-buff` is demoted to
  the under-the-hood triage reference.

## 2.7.0

### Hooks

- **Scour on push** (#298) — native pre-push hook now runs the full `sm scour`
  after the merged-branch guard. Reuses the swab cache so only scour-only and
  changed gates run fresh (~135ms cached vs ~3.6s cold, 27× speedup).
- **Machine-wide install** (#298) — `sm commit-hooks install --global` writes
  hooks to `~/.slopmop/git-hooks/` and sets `git config --global core.hooksPath`
  so every onboarded repo on the machine gets swab on commit + scour on push.
  Global hooks delegate to each repo's own `.git/hooks` first (preserving other
  tools' hooks), skip non-onboarded repos, and write passthrough delegation scripts for all
  other hook types (commit-msg, prepare-commit-msg, post-checkout, etc.) so
  `core.hooksPath` doesn't silently swallow them. `--global` also works on
  install/uninstall.
- **Status + UX** (#298) — `sm commit-hooks status` now surfaces an active
  global install; per-repo install warns when global hooks are already shadowing
  `.git/hooks`.

## 2.6.0

### New gates

- **`myopia:conflicting-metadata`** (#291) — flags pages that disagree with
  themselves about their own URL: canonical vs `og:url`, canonical vs the
  sitemap (trailing-slash / scheme drift, including `sitemapindex` children),
  and `noindex` pages still listed in the sitemap. PURE, scour-level; auto-skips
  repos with no HTML.
- **`overconfidence:dangling-references`** (#289) — flags broken relative
  Markdown links and images whose target isn't on disk (the classic
  rename/move leftover). False-positive-free by construction; auto-skips repos
  with no Markdown.

### Hooks

- **Merged/deleted-branch commit guard** (#287) — the pre-commit hook now
  refuses commits onto a branch that's already merged or whose remote was
  deleted, so work doesn't pile onto a closed-out branch.

### CI / infra

- Dogfood the published `slop-mop-action@v1` in CI (#285).
- Cancel superseded workflow runs to cut Actions spend (#286).

Both new gates are opt-out and applicability-gated: existing projects pick them
up automatically on the next `sm scour` after upgrading, and only where
relevant (HTML / Markdown present).
