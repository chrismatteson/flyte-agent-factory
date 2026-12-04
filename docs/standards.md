# Writing your own standards

The factory checks every project against **your** standards: the rules in your workspace's `standards/`
directory. The engine ships no rules of its own. It knows how to run a few kinds of check and how to hand the
rest to its reviewers, and your standards say which rule is checked which way.

The workspace template, shipped in the engine at
`src/flyte_agent_factory/_assets/workspace_template/` (a separate `unionai-oss/flyte-agent-workspace` repository is not published
yet), carries one complete set as the worked example. Copy it,
then rename, rewrite or delete any rule: nothing in the engine depends on its IDs or wording.

## Where the factory reads them

In order, the first that exists:

1. `standards/` at the root of the workspace a project runs in.
2. The directory the deployment profile names in `[standards] dir`, captured when
   the factory is deployed. A profile read from a direction repository uses that repository's `standards/` when
   `dir` is unset; the engine's own `standards/` is never a fallback.
3. Nothing. The project then has no rules: the gates still run the checks that are not standards (scope,
   attribution, uncommitted work, `checks.sh`, a delivery target's CI), and both the deploy and the gate report
   say that no standards are configured.

An absolute `[standards] dir` is used as given. Relative `dir` and `brand` paths are tried beside the actual
profile file first, then against its originating repository root for compatibility. For example, for
`tree/profiles/name.toml`, `../standards` selects `tree/standards/`; `standards` first tries
`tree/profiles/standards/`, then `tree/standards/`. A missing explicit directory fails validation and names the
paths tried. Neither the installed engine checkout nor the process working directory supplies a fallback.
A hand-loaded direction profile identifies its repository root through its matching `[direction] profile`
path suffix, and with `dir` unset uses that root's `standards/` in a session's gates exactly as its deploy
would. A hand-loaded engine profile at `tree/profiles/<name>.toml` identifies `tree` as its root.
When neither layout identifies a root, only the profile directory is known; no filesystem search guesses one.
An engine profile with unset `dir` has no implicit standards. Direction defaults and explicit files are captured
before the fetched checkout is removed, and the bundle travels as a file in the code bundle (see "How the
bundle reaches a pod").

The factory never writes your standards: a project's change to `standards/` is a scope violation, whatever its
brief allows.

## Files

```
standards/
  README.md            # optional: anything for people; not parsed
  engineering.md       # base files: their names are yours; [standards] include selects which apply
  security.md
  brand.md             # optional: rules for human-facing work only (implicitly `applies: human-facing`)
  ux.md                # optional: any base file may say `applies: human-facing`, as below
  demo.md              # optional: rules for demos (see "Demos")
  languages/
    python.md          # language packs: selected by their `detect:` line, or by [standards] languages
    configs/           # baseline tool configs for projects that have none of their own
      ruff.toml  mypy.ini  tsconfig.json  eslint.config.mjs  prettier.json  tflint.hcl
```

`[standards] include` lists the base files (without `.md`) to apply; the default is `engineering` and
`security`. A language pack starts with a line naming the files that make a project use that language:

```markdown
detect: pyproject.toml, setup.py, **/*.py
```

A base file whose rules are only for what people see or read says so, before its first rule heading:

```markdown
applies: human-facing
```

The key is case-insensitive, like `detect:`, and the line is not part of any rule. It may list several
comma-separated tags (`applies: human-facing, terraform`); `human-facing` is the one the factory itself acts on,
the others only name the file for a brief's `Standards:` line (below). The rules of such a file, and
those of `brand.md` (which needs no line), are *human-facing*: `Rule.human_facing`. The factory's prompts then
say, naming the selected files, that their rules apply only to human-facing deliverables (UI, reports, CLI
output read by people, docs sites, demos, slides), and that they are judged with evidence: screenshots at the
stated viewports and a walkthrough of the main task. The session instructions, the contract writer and the
craft reviewer get that sentence; when no selected file is human-facing, nothing is said.

With `[standards] languages = "auto"` (the default) a pack applies when any project file matches; a list of
pack names applies exactly those.

## Choosing standards for one project

A project's brief may narrow which tagged files apply, with a line that starts `Standards:` (the key is
case-insensitive, like `Demo kind:`):

```
Standards: base
Standards: human-facing, terraform
```

A file with an `applies:` line is *tagged*; `brand.md` is implicitly tagged `human-facing`. A tagged file stays
if one of its tags, or its file name without `.md` (`ux`), is listed. `base` names no file, so `Standards: base`
leaves only the untagged files. Untagged files (`engineering.md`, `security.md`), language packs, configs and
the files the rules run always apply: a brief cannot drop them. With no `Standards:` line every captured file
applies; an empty `Standards:` line behaves as no line. The brief narrows what the profile captured (`[standards] include`); it cannot add a file the
profile did not capture.

The selection is made once, in `_standards.select`, so the files materialized into `.claude-flyte/standards/`,
the rules the reviewers, the contract writer and the gates read, and the human-facing sentence all see the same
set. A name that is no tag of any captured file, no file name and not `base` is an error that lists the valid
names: the session fails at start and the standards diagnostics report it, rather than silently dropping a rule.
Language packs are chosen automatically from the project's languages, not by this line. A `Standards:` line
inside a fenced code block (``` or ~~~) is an example and is ignored, and `ux.md` names the same file as `ux`.

## How the bundle reaches a pod

The captured files can be several hundred KB, and a pod's environment cannot carry them: Linux caps one
environment string at 128 KiB, and the profile text travels in one (`AGENT_FACTORY_PROFILE_TOML`). So the
profile text carries only `standards_digest = "sha256:<hex>"` (generated at deploy; never write it yourself),
and the bundle (the files as JSON, zlib-compressed, base64) is a file named by that digest. The deployed
bundle holds the profile's whole captured set and every pod receives all of it; the brief's `Standards:` line
then narrows it per project, at session start (above):

- At deploy, each deploy child's tree gets `src/flyte_agent_factory/_standards_bundles/<hex>.bundle`, which is
  added to the `include` of the environments the child deploys, so Flyte ships it in the code bundle beside the
  code. This works on Union and on an OSS backend alike. It is removed when the child finishes, whether it
  succeeded or not; the directory is git-ignored.
- A pod reads the file from beside the imported package, checks its sha256 against the digest and decodes it.
  A missing or mismatched file is an error that names the digest and says to redeploy, never an empty set.
- On the deploying machine every process that captures standards also saves the bundle (parsing a profile
  writes nothing) in `flyte-agent-factory-standards/` under `$XDG_CACHE_HOME` (else `~/.cache`). If neither is
  available, it uses `flyte-agent-factory-standards-<uid>/` directly under the temp directory, verified as owned
  by the current user with mode 0700. This is how deploy subprocesses and `ops/deploy_as_key.py` find it without
  a code bundle.
- Parsing a profile checks only that the digest is well formed, so processes that never read standards (the
  browser app) need no file. A profile from a previous release, with the whole bundle in a `standards_payload`
  line, still parses (without writing any file); its standards are used and deployed as a digest.
- **Older engines.** A deploy of an older engine tree (a bench baseline, or the deployer deploying or rolling back
  to an older commit) runs that tree's code, which has no `_standards_bundle.py` and rejects the digest line. For
  such a tree the profile text is converted back to the legacy `standards_payload = "..."` line, read from the
  bundle in the cache or beside the code. That tree's own limits (96,000 characters encoded and 512,000
  bytes uncompressed) apply only to them: a larger set fails before the child runs, with a `DeployError` saying
  that the older engine carries standards in the environment and cannot take a set this large.
- **`flyte run` from a checkout** (`flyte run --root-dir src src/flyte_agent_factory/agent.py ...`) has no
  deploy child to stage the file, so importing `agent.py` (and the bench flow) stages it. However the profile is
  chosen (`AGENT_FACTORY_PROFILE`, `profiles/.default`, or text), the import stages the bundle the
  environments' profile text names: it copies it from the local cache into
  `src/flyte_agent_factory/_standards_bundles/` beside the code, checks it against the digest and rewrites it
  if it differs. A profile read from a file is captured at that import and saved to the cache first; a profile
  with no standards ships the empty bundle. The file stays (the directory is git-ignored) and is safe to
  delete; the next import copies it again. The deploy check's imports stage nothing. Where the bundle is
  cached nowhere (a pod without it), the import adds nothing and never fails; the deploy children instead
  refuse to deploy without a bundle, so a missing one fails at deploy, not at pod start. When the import
  cannot stage a bundle it has (a damaged cache file, or a checkout that is not writable), it prints a
  `[standards]` line to stderr naming the digest, the path and the cause, and runs started from that process
  fail at session start until the local cause is fixed.

The one size limit: the selected files may total 8 MiB uncompressed (`_standards.MAX_FILES`). Every pod
decompresses the bundle at start and downloads it inside its code bundle, so the limit bounds both. A larger set
is refused when it is captured, before any deploy, with the size, the limit and what to do (remove files from
the standards directory or narrow `[standards] include`). The error names the five largest files by JSON-encoded
size. All language packs and support files travel together, even when `languages` is narrowed; remove or reduce
unneeded language packs or support files to shrink the bundle. The limit measures the JSON representation,
including escaped text and filenames, not the compressed file. The workspace's own `standards/` in
a pod, when it has one, still takes precedence over the bundle.

## A rule

Every rule is a second-level heading with an ID and a level, then free text, then the lines the factory reads:

```markdown
## QA-7 MUST
New behaviour comes with a test that fails without it.

Why: A test that never failed proves nothing.

Check: Run the new tests on the starting tree; they must fail there and pass on the work.

Enforced: check factory:fail-to-pass
```

- **ID**: any token of letters, digits, `.`, `_` and `-` that starts with a letter (`QA-7`, `SEC.12`,
  `lint_imports`). IDs must be unique across the selected files. Keep them stable: waivers, reports and
  reviewers' findings name them.
- **Level**: `MUST` or `SHOULD`. A failing `MUST` check blocks DONE; a failing `SHOULD` check is reported and
  does not. Only `MUST` rules run as checks; a `SHOULD` rule's `Enforced:` line is documentation.
- **`Enforced:`** says how the rule is checked: one of the kinds below. Exactly one per rule.
- **`Timeout: <seconds>`** (optional) bounds each command of a `command`, `lint` or `script` rule; default
  300, at most 3600.
- **`Judged: <text>`** (optional) on a mechanically checked rule: the part a tool cannot check, which the
  reviewers judge as well.

## How a rule is enforced

### `Enforced: judgement`: the reviewers

The rule's text goes to the factory's LLM reviewers (the craft judge, and the contract writer for `MUST`
rules). A reviewer that finds the work breaks it names the rule ID and cites the file and line of the work it
applies to. `SHOULD` findings and craft findings are advisory unless the profile's policy makes craft blocking.
Rules of a human-facing file (`brand.md`, or one with `applies: human-facing`) are judged only for
human-facing deliverables.

### `Enforced: check <name>`: a check built into the factory

| Check | What it checks |
|---|---|
| `factory:fail-to-pass` | The project's tests: new or changed behaviour has a test that fails on the starting tree and passes on the work, and no existing test was weakened, deleted or renamed. A demo is exempt. |
| `factory:module-size` | No non-test source module over the size limit grows; one already over it may not grow further. |
| `factory:language-summary` | One line summarising the results of every mechanically checked rule in the selected language packs. |
| `factory:ui-evidence` | Not applicable when the project has no UI; otherwise it runs the command the project declares for the rule in `factory-evidence.toml` (below), and with none it asks for evidence the gate cannot gather itself and reports tool unavailable. |

To declare the command, put `factory-evidence.toml` at the project root:

```toml
[evidence]
"<RULE-ID>" = "npx playwright test --reporter=line"
```

The result is recorded as `factory:ui-evidence`. A declaration for a rule that is not an evidence rule is
reported as `factory:evidence` FAIL: the file supplies what is missing, it never replaces a rule's own check.

A built-in check that no rule maps runs only if it is a factory default below. When several rules map one
check, it runs once and its result names every mapped rule.

**Factory defaults** (run whether or not a rule maps them):

- `factory:suppressions`: a `# noqa` or similar suppression may not silence a code that a `MUST` rule selects
  (from a `lint` rule, or a `--select` in a `command` rule), and a broad exception handler may be suppressed only
  at a reported loop boundary. It runs whenever a `MUST` rule selects ruff codes, since those are what it
  protects; it checks only the lines a project added.

### `Enforced: command <command>`: a command that must exit zero

```markdown
Enforced: command ruff check . && ruff format --check .
```

Run in the project directory; `&&` separates commands, each must exit 0. Quoting works as in a shell, so
`python -c "print('A && B')"` is one command; unbalanced quotes or an empty command beside `&&` make the rule
fail as an invalid `Enforced:` line. `Enforced: tool <command>` is the
same and stays accepted. The tool is looked up in the project's `.venv/bin` and `node_modules/.bin` first.
When the project has no config of its own, ruff, mypy, tflint, prettier, eslint and tsc are given the baseline
from `languages/configs/`. A missing tool is reported as tool unavailable (an image defect), not as a failure.

For a rule in a language pack, a failure that the starting tree already had passes as pre-existing debt: only
new findings block.

The starting tree is where the project's own change begins. It is `base` with the newest upstream commit merged
into the branch (the factory-mandated `git merge origin/main`) merged in, when the history shows one: the commits
that are not the project's and do not build on its commits, with a single newest head that `origin/main` contains
(that descends from `base`, when the workspace has no `origin/main`). The branch's own merge on top of `base` is
not an upstream head; a merge on main is. For a project begun from main that start is the upstream commit's own
tree; for a resumed project, whose `base` is an earlier head of its branch, the earlier run's work stays in it, so
only this run's change is judged. A path on which `base` and upstream conflict takes upstream's text, so a
resolution to main's line is not a change. Everything `HEAD` differs from the start by is the project's change,
merge-commit content (a conflict resolution) included, so a path changed only in a merge is scope-checked. Without
such a commit the start is `HEAD` with each project commit reverse-applied, newest first.

When neither works (for example another author's commit edits the project's lines), the factory cannot compute
the project's changes. That is a **harness fault**, not the project's failure: `scope` and `factory:fail-to-pass`
are recorded as `harness fault` (and so is a failing language-pack rule or `factory:module-size`, since neither can be compared with a start).
It does not block, but it holds review: the supervisor escalates to a human, tells the session it is not at
fault and to `ask-human`, and bounces nothing. After the operator fixes the factory, `/review-again` resumes
the hold. If the project also has real failures, DONE bounces with those, and the next DONE reruns the gate.

### `Enforced: lint <linter> <codes>`: a linter rule selection

```markdown
Enforced: lint ruff BLE001,E722,TRY002
```

Runs only those codes, ignoring the project's own selection (`ruff check --isolated --select <codes> .`), and
makes them codes the suppression policy protects. `ruff` is the linter supported today.

### `Enforced: forbid <regex> [in <glob>[,<glob>...]]`: a pattern that must not appear

```markdown
Enforced: forbid \bprint\( in src/**/*.py
```

Fails, listing `file:line` for each match, when a line of a matching file matches the Python regex. Without
`in`, every text file of the project is searched. `.git`, `.venv`, `node_modules` and `.claude-flyte` are never
searched.

### `Enforced: script <path> [arguments]`: your own script

```markdown
Enforced: script checks/no_secrets_in_fixtures.py --strict
```

`<path>` is relative to the standards directory. The script runs with the project directory as its working
directory: a `.py` file with the factory's Python, a `.sh` file with bash, anything else directly. Exit 0
passes; its output is the report.

A script may say the rule does not apply to this project: if it exits 0 and the first non-empty line of its
output starts with `NOT APPLICABLE:`, the rule is recorded as *not applicable* with that output, and does not
block. Only `script` rules can do this. The same line with a nonzero exit is a failure, and with exit 0 but not
on the first non-empty line it is an ordinary pass.

### `Enforced: tool` with nothing after it

Kept for rules that need a project-specific command nobody has configured: reported as tool unavailable. The
project can declare the command in `factory-evidence.toml` at its root, `[evidence] "<RULE-ID>" = "<command>"`;
the rule then runs it like a `command` rule (exit 0 passes, anything else fails with its output). A rule that
has a command or any other check of its own cannot be given one this way.

## Mapping your IDs to checks

The mapping is the `Enforced:` line: there is no separate table. Any ID may map any check, several rules may map
one check, and a set may leave a built-in check unmapped (then it does not run, unless it is a factory default).
Reports, waivers and the review name your rule ID beside the check:

```
factory:fail-to-pass [QA-7]: PASS ...
QA-12: FAIL ruff check --isolated --select BLE001 . ...
```

A waiver (`waivers.toml`) may name the check (`factory:fail-to-pass`) or any rule ID mapped to it (`QA-7`).

## Vendored upstream trees

A project that builds a cross-repository patch may keep byte-identical copies of other repositories in its
directory. Those files are upstream's, not the project's, so `factory:module-size`, `factory:fail-to-pass`, language
detection, `factory:ui-evidence`, `factory:suppressions`, shell lint (shellcheck), `forbid` rules, ruff, eslint,
prettier and `terraform fmt` judge only what the project changed in them. A copy that is a git checkout (has `.git`)
needs nothing: its own history says what changed. A copy committed without `.git` is declared in `vendored.toml` at
the project's root:

```toml
[[tree]]
path = "flyte-agent-factory"   # the copy's directory, relative to the project, inside it
repo = "https://github.com/example/flyte-agent-factory"
commit = "<full 40-hex sha the copy was taken from>"
```

The copy's root is upstream's repository root. An invalid entry (a path that is absolute, has `..`, is not a
directory or is the project itself, a `repo` that is not `https://`, a `commit` that is not 40 hex digits) or
invalid TOML is reported in the rule's output and ignored: its files count as the project's.

**Where the gate gets upstream.** From the git repository that holds the project only when the commit is in the
history of the project's trusted base, the commit the supervisor recorded when the project was created (after a
restart, `.claude-flyte/<name>/base-commit`, the base waivers are read against): any later local commit, and any
ref such as `refs/remotes/origin/*`, may be one the session made, and declaring it would let a project call its
own code upstream's. Otherwise by a shallow `https` fetch of that one commit into a cache under
`$XDG_CACHE_HOME/factory-gate/vendored` (or `~/.cache/factory-gate/vendored`), one store per commit. A fetched
commit must also be in the history of the declared repository's default branch (checked by a fetch of that branch's
history without trees, into one store per repository, reused): a repository serves a commit of any branch by its
id, so a commit pushed to a side branch of upstream is not upstream's. The two stores are kept apart because a
shallow boundary and a history without trees cannot share one: the boundary cuts the history walk, and a commit
without its tree would pass for fetched. The history store is not left a promisor remote, so a missing object
is an error, never an on-demand fetch. The fetch has no credentials and never
prompts, so a private repository, an unreachable host or a missing commit leaves the tree "unavailable": its
files are judged as the project's and the output names the tree, repository, commit and the error. The gate
never passes silently on a tree it could not read. A fetch that failed is not tried again for ten minutes.
Every git call ignores replace refs (`GIT_NO_REPLACE_OBJECTS`) and user and system git config. The gate runs in
the session's workspace, so these checks are as strong as that workspace's recorded base and the cache under
`$HOME`, which the session can write: the same limit waivers have.

The gate fetches; the dashboard's standards snapshot and the selection made on the supervisor's event loop never
do. They read only the cache, which the supervisor fills off the loop before the gate runs, and until then judge
a vendored tree as the project's.

**What changes.** A file identical to upstream's at the same path (compared by git blob id) is skipped by
`factory:module-size`, is not one of the project's changed tests for `factory:fail-to-pass`, is left out of language
detection (a vendored Django `package.json` does not select the TypeScript pack) and does not make the project a UI
for `factory:ui-evidence`. The same holds for the tools that judge each file alone: shellcheck is not given an
unchanged `.sh` (one named in the rule's command is dropped from it; with no script left it checks a temporary
`#!/bin/sh` script, so its options are still checked), ruff, eslint, prettier and `terraform fmt`
leave the unchanged paths out as below, and a `forbid` rule skips the file. No command line grows with the number of
excluded files beyond 64 KiB (Linux refuses a single argument over 128 KiB):

- `ruff check`, `ruff format`: by default the paths are added inline, `--config 'extend-exclude = ["./repo"]'`.
  That adds to every configuration ruff finds, so the project's settings, its own `extend-exclude` included,
  still apply, and so does a `ruff.toml` or `pyproject.toml` in a subdirectory, for the files below it. The ruff
  `lint` kind gets the same and keeps `--isolated`, so it still reads no configuration but the excludes.
  `--force-exclude` is never applied to a path the rule names: it would make the project's own excludes apply
  to the command line (`ruff check gen.py` lints `gen.py` whatever the project's `extend-exclude` says). The
  gate drops the upstream paths the command names itself: an unchanged file the rule names is dropped, and so
  is a directory inside an upstream tree that holds no file of the project's. Any other directory the rule
  names ruff walks itself, so every configuration it finds (the project's, a nested one, `[lint]` and
  `[format]` excludes) applies to the files below it as with no upstream, and the gate's excludes, each of
  which lies below such a directory, drop the unchanged ones. When every operand was dropped, an empty
  temporary `.py` file in the project is named so that ruff does not fall back to `.`.
  - When that argument would exceed 64 KiB and the command's only operand is `.`, the `.` is replaced by the
    project's own files that ruff reads, as the fewest paths: a directory below the project root that holds no
    unchanged file, else the file. Ruff still finds the closest configuration for each. The gate wrote every
    operand, so `--force-exclude` is added here, and only here: it drops nothing the rule named, and keeps the
    project's own excludes applying to the substitutes as the walk of `.` would. A git-ignored path, which ruff
    would skip walking `.` but lints when named, is left out (asked of the git repository holding it; outside
    one ruff reads no `.gitignore`).
  - When that list would exceed 64 KiB too, or the command names anything but `.`, the excludes go in a
    temporary configuration file passed with `--config`, which `extend`s the configuration ruff would otherwise
    read at the project root (the project's `.ruff.toml`, `ruff.toml` or `pyproject.toml` with `[tool.ruff`, else
    the gate's baseline; for the `lint` kind, which runs without `--isolated` then since ruff refuses a file
    with it, nothing). A file replaces ruff's search for configuration, so no configuration nested below the
    project root is read, and the rule's output says so: `Ruff read no configuration nested below the project
    root: ...`.
- eslint: a flat config that imports the one eslint would use (the file the rule's command names with `-c` or
  `--config`, which the wrapper then replaces, else the project's `eslint.config.*`, else the gate's baseline) and
  appends a global `ignores` entry, passed with `--config`; that config's rules and ignores still apply. With a
  legacy `.eslintrc*` and no flat config, an ignore file passed with `--ignore-path`, holding the lines of the
  ignore file the command names with `--ignore-path` (which it replaces), else of `.eslintignore`, and the
  excludes, since `--ignore-path` replaces `.eslintignore`. With `--no-config-lookup` and no config named,
  eslint reads no config, and the wrapper imports none. A flat config file in a subdirectory is not read by
  eslint 9 in any case, so wrapping the root one loses none.
  When the rule names a path inside an upstream tree, eslint also gets `--no-error-on-unmatched-pattern
  --no-warn-ignored`, so a path that is wholly upstream's, and so wholly ignored, is skipped as walking `.`
  would skip it rather than refused. Only then: those options would also hide a mistyped path.
- prettier: an ignore file passed with `--ignore-path`. It also applies to files named in the command, and
  `.gitignore` and `.prettierignore` are passed with it, since any `--ignore-path` replaces prettier's defaults.
  An ignore file cannot spell `?` (prettier 3.5.3 and legacy eslint read `\?` as nothing and `[?]` as the
  wildcard), so a command checking `.` is given the project's files, as below, when an excluded path holds one.
  Otherwise, and for a legacy `.eslintrc`, `?` is written bare where no other file the tool reads would match it;
  a file it would is judged as the project's and named in the output.
- eslint (with a flat config) and prettier, past 50 excluded paths when the command checks `.`: the `.` is replaced
  by the project's own files of any extension, collapsed as for ruff, and no ignore list is built. Eslint slows with
  every global ignore it matches each file against (on a checkout of 40,000 files: 33 s with none, 35 s with 50,
  60 s with 200, over 300 s with 2,500), and prettier likewise, so naming the project's files keeps such a run near
  the time of a plain one. Eslint is passed `--no-error-on-unmatched-pattern --no-warn-ignored`, prettier
  `--ignore-unknown --no-error-on-unmatched-pattern`, so a named file that the project's own ignores or config skip
  (for eslint, one no config's `files` matches) is skipped silently, as walking `.` would; the project's config and
  ignores, prettier's `.gitignore` and `.prettierignore` included, still apply to named files. Eslint reads no
  `.gitignore`, so no git-ignored path is left out for it. When the list would exceed 64 KiB, or the command checks
  something other than `.`, the ignore list is used as above; so it is with a legacy `.eslintrc`, since legacy
  eslint lints a named file whatever its extension.
- `terraform fmt -recursive` with no path: `terraform fmt` has no exclude option, but it takes files, so
  `-recursive` is replaced by the project's own `.tf`, `.tfvars`, `.tftest.hcl` and `.tfmock.hcl` files, each named
  (one beginning with `-` as `./-x.tf`): `terraform fmt -check main.tf sub/x.tf`. A hidden file, or one in a hidden
  directory (`.terraform/modules/`), is not named: terraform's own walk never reaches it, and named it would be
  checked. When no file is left, an empty temporary `.tf` is named, so terraform does not walk the directory. When
  the list would exceed 64 KiB, or the rule names a path, the command runs as written, and in the first case its
  output says so. Without a nested checkout or `vendored.toml` tree the command always runs as written.

Eslint's and prettier's files hold any number of paths. The temporary files are removed when the tool exits. The
recorded command is the one that ran, temporary file names included.

The excluded paths are as few as cover every unchanged file the tool reads: the highest directory inside an upstream
tree that holds no project file the tool reads (a whole untouched checkout is one path, `repo`), and an unchanged
file one by one only where its directory also holds one. Which files ruff reads is asked of ruff (`ruff check
--show-settings --no-force-exclude` for an empty file at the project root, with the command's `--isolated` or
`--config`, so a project that excludes such a file's name still answers: the `include` and `extend-include` the
project root's configuration resolves to, by default `*.py`, `*.pyi`, `*.ipynb`, `*.md`, `pyproject.toml`,
`ruff.toml` and `.ruff.toml`), so a git-ignored `__pycache__/x.pyc` of the project's does not keep its directory
from being excluded whole. Only the root configuration's `include` is asked, not a nested checkout's: a nested ruff
configuration with a narrower one makes ruff skip a file the gate counts as read, which can only make ruff lint an
owned file it otherwise would not, never skip one. A flat eslint config's `files` decide which files eslint reads
(`.vue`, `.md`, `.es6` ...), and prettier's plugins which it formats, so for both any file of the project's keeps
its directory, and every unchanged upstream file is excluded whatever its extension. Each path is anchored at the
project: ruff's start with `./` (a bare `repo` would also exclude the project's own `tools/repo`), eslint's are
resolved against the project, ignore-file lines start with `/`. Glob characters in a file name are escaped
(`a\[1\].py`), so an exclude never matches a file of the project's that the pattern would otherwise cover.

In a nested git checkout a file is upstream's only when it is in the checkout's base tree and git reports no change
to it. A file new to the checkout is the project's, including one the checkout's `.gitignore` hides (git status
does not list it): `factory:module-size`, test removal, language detection, `factory:ui-evidence` and the linters
judge it as any other file of the project's. Walking a directory, ruff still skips git-ignored files,
the project's own as much as these; one named in the rule's command is linted. A file inside a submodule, or
inside a checkout cloned within the checkout, is judged against that checkout's own base (the innermost checkout
holding it).

The rule's output ends with what was taken as upstream's, including nested git checkouts: `Nested git checkouts
judged against their base: repo (base <12 hex>); repo/sub (base <12 hex>).` A nested checkout's base is its merge-base with the first of:
its remote's default branch (`origin/HEAD`, `origin/main` or `origin/master`); the commit it last fetched
(`FETCH_HEAD`, written by `git fetch <url> <sha>` at any depth); a commit a shallow fetch cut its history at. So
`git init`, `git fetch <url> <sha>` and `git checkout FETCH_HEAD` (the benchmark layout) needs neither a
remote-tracking branch nor a local branch, with or without `--depth`. A local `main` or `master` is never a base:
a repository the project created with `git init` and committed to, or a full clone whose remote was removed and
that was not fetched into since, has none of the three (a clone writes no `FETCH_HEAD`; a later `git fetch` or
`git pull` does), so every file in it is the project's, and the output says so. A checkout inside a checkout is
judged against the commit the outer checkout's base records for it (a submodule's entry): a project that moves a
submodule on changed its files. A clone inside a checkout that the outer's base does not record has a base by the
rule above. A recorded commit the submodule does not hold leaves its base unknown.
A nested git checkout needs no manifest; a copy without `.git` is
recognised through `vendored.toml`, by the same rule: a file is upstream's only when identical to it.

How each gate path that walks the project's files or runs a tool over them treats an unchanged upstream file. A
file new to a nested checkout, git-ignored or not, is not one: every path judges it as the
project's.

| Gate path | Unchanged upstream file | Why |
|---|---|---|
| language detection | not counted | says nothing about the project's languages |
| `factory:module-size` | skipped | judged against upstream's line count |
| `factory:fail-to-pass` (test removal) | not one of the project's changed tests | judged against upstream's version |
| `factory:fail-to-pass` (did the start tree have tests, for the `refactor: no behaviour change` exemption) | counted | an upstream test suite is tests the project can run and must keep passing, so a refactor of the checkout has behaviour to preserve |
| `factory:ui-evidence` (is there UI: `.html`, `.htm`, `.tsx`, `.jsx`, `.vue`, `.svelte`) | not counted | an unchanged upstream page is upstream's UI, not the project's |
| shellcheck file list | not listed | per-file linter: its findings are upstream's |
| `forbid` rules | skipped | a pattern in upstream's file is upstream's |
| `ruff check` / `ruff format` | excluded: inline `extend-exclude`; an unchanged file the command names is dropped, as is a named directory inside an upstream tree holding no project file; any other named directory ruff walks itself (none left: an empty file, so ruff does not fall back to `.`); past 64 KiB the project's files named in place of the rule's sole `.`, with `--force-exclude` so the project's own excludes still apply to them; past that a temporary `--config` file, noted in the output. A path the rule names is never subject to `--force-exclude` | per-file linter |
| ruff `lint` kind (`--isolated`) | excluded (as above, keeping `--isolated`; the temporary file replaces it and extends nothing) | per-file linter |
| eslint | excluded (temporary flat config importing the config the command names, else the project's or the baseline config; `--ignore-path` file for a legacy `.eslintrc`; past 50 paths, with a flat config, the project's files named in place of `.`; a named upstream path is skipped when wholly ignored) | per-file linter, when run on a directory or glob |
| prettier `--check` | excluded (temporary ignore file; past 50 paths the project's files named in place of `.`) | per-file linter |
| mypy / pyright | still judged | whole-program: the project's change elsewhere can break an unchanged file; configure it to exclude vendored trees |
| pytest | still run | tests run as a whole; upstream's own failures are not filtered |
| tsc (incl. the baseline `files` list) | still judged | whole-program, like mypy |
| tflint | still judged | evaluates a module as a whole |
| `terraform fmt -check -recursive` | excluded: the project's own `.tf`, `.tfvars`, `.tftest.hcl` and `.tfmock.hcl` files named in place of `-recursive`, hidden paths left out as terraform's walk leaves them; past 64 KiB run as written, and the output says so | per-file formatter |
| `terraform validate` | still judged | evaluates a module as a whole, like tflint |
| suppressions policy (`changed_lines`) | skipped | with a base commit it judges only the lines the project added, and an identical file adds none; without one it checks every `.py` except a file identical to upstream's, and its output names the trees |
| `script` rules | not affected | run by the rule's own script, which gets no file list |

Two other walks read the project's tree but judge nothing in it: finding the nested git checkouts themselves, and
the content hash of the start tree that keys the cache of its rule results.

**What still fails.** Judgement is against upstream's version, not against nothing: growing an over-limit
module (`... lines, was N`), adding a skip to a vendored test or removing a test from it
("tests removed, deleted or skipped"), a new module over the limit, and any new or changed file in the copy,
which counts as the project's. A file the project's start tree already had is judged against the start tree,
whatever upstream commit it matches. No waiver is needed for upstream's own files.
`vendored.toml` does not change the scope of a language pack's `mypy` rule: a project with vendored trees gives mypy a
project-level configuration that excludes them; that is a configuration, not a waiver.

**What is not judged.** A copy may be partial: a project vendors what it builds against, so a directory upstream
has and the copy leaves out entirely (a whole `tests/` included) is not a removal; the copy's tests are upstream's,
and they run in upstream's CI against the delivered patches. A test file upstream has, missing from a directory the
copy does have, is a removed test: `factory:fail-to-pass` fails naming it ("tests removed, deleted or skipped"),
unless the brief permits removing tests, and the rule output lists such files (the first ten, then a count).

## Demos

`demo.md` holds the rules for demo projects. A line in it of the form

```markdown
Pattern demos replace QA-3, QA-9 and SEC-2.
```

(a sentence starting with a word and containing `replace`, listing IDs and ending with a full stop) removes those
rules for a `Demo kind: pattern` project. A rule with the line `Applies: showcase` also applies to a
`Demo kind: showcase` project, whose other rules are not applied.

## Naming your users and brand: product.toml

A project may keep a `product.toml` at its root (beside its `README.md`, not in the standards directory). It
tells the factory who the product is for and which brand applies to this project. Without the file nothing
below happens.

```toml
[audience]
users = "Children learning to read, and the parent who sets the game up"   # who, in a sentence (required)
age_band = "6-8"          # required: shown in prompts; "6-8", "13+", "65+", "adult" are read for their ages
# under_13 = true         # true | false: required when age_band is any other text, and must agree with a range
expertise = "novice"      # required: novice | intermediate | expert
reading_grade = 2         # required: highest US school grade of text users must read, integer 0..18
main_task = "Create a world and walk into its first room"   # required: the one task a first-time user must finish

[brand]
file = "BRAND.md"   # path relative to the project root; "none" = no brand rules; omitted = the workspace brand

[surfaces]          # used by the workspace's UX check scripts, not by the engine
pages = ["prototype/index.html"]          # project files or http(s) URLs to render
serve = "npx --yes serve -l 4173 dist"    # optional, started before rendering
ready = "http://localhost:4173/"          # polled until it answers, when serve is set
viewports = ["320x640", "390x844", "1280x800"]
text = ["src/strings/*.json"]             # extra files whose user-facing text is reading-level checked
cli = "mytool"                            # the command a person runs, for a command-line tool
cli_invalid = ["--no-such-option"]        # arguments the tool must reject; required when cli is set
cli_main = ["--version"]                  # one successful run; required when cli is set; [] = bare command
```

**`[audience]`.** When all five fields are valid (and `under_13`, where `age_band` needs it, agrees with the age band), a short "This product's users" section is added to the
session instructions, the contract writer's prompt and the prompt of every reviewer. It states the fields and
that it overrides any audience named in `brand.md`, including whether children under 13 are among the users. When the file is present but not usable (invalid TOML, a
missing field, an `expertise` outside the three values, a `reading_grade` that is not an integer from 0 to 18),
the section says which fields are wrong instead, and the problems are also printed to standard error. An
unknown key in `[audience]` or `[brand]` is reported and ignored; it does not discard the valid fields.

**`[brand]`.** `file` names a file inside the project; its text becomes the project's `brand.md` for this
project only (the workspace's file is not touched). `"none"` removes `brand.md` from the selection. Omitted, the
workspace's brand applies as before, and the session's `BRAND.md` fallback is unchanged. A path that is absolute,
climbs out with `..`, leaves the project through a link, or is not a file is reported and ignored: the workspace
brand is kept. Only `Enforced: judgement` rules are taken from a project's brand file; a rule with any other
kind is dropped and reported, because a project must not grant itself a mechanical check or a script. So is a
rule whose ID another selected standard already uses, which would otherwise hide that rule. A file
without rules (colours, type, tone) is fine and is passed on as guidance text.

**`[surfaces]`** is not read by the engine. The workspace's UX check scripts (`Enforced: script`) read it from
the project's directory, which is their working directory; a script with no `[surfaces]` to check can print
`NOT APPLICABLE:` as above. Each script validates every declared `text` entry (it must match a regular file
inside the project) before it reports a result. The CLI script runs each declared `cli` command, without a
shell, with `--help`, with the `cli_invalid` arguments and with the `cli_main` arguments: help must identify
itself as usage (the word "usage" or an option list), the error must name a rejected argument or point to
`--help`, and the main run must exit 0. The output of all three is piped, and any escape code or carriage
return without a newline in it fails; the colour switches in the environment (`NO_COLOR`, `FORCE_COLOR`,
`CLICOLOR`, `CLICOLOR_FORCE`) are removed and `TERM` is `xterm-256color`, so only the pipe can keep it plain.
How to write a UX standard of your own, and what
the template's checks measure, is in [ux-standard.md](ux-standard.md).

The behaviour lives in `_product.py` (`parse`, `load`, `resolve_brand`, `find_problems`, `format_audience_block`); the
brand is applied in `_standards.select`, so it holds for `materialize`, the gate and the reviewers alike.

## Checking a tree against your standards

```bash
PYTHONPATH=src uv run python -m flyte_agent_factory._gates standards <dir> --standards <your standards dir>
```

runs every mechanically checked `MUST` rule over `<dir>` as the DONE gate would, and prints each result. This
entry point has no brief, so it checks the full captured set: a superset of any one project's `Standards:`
selection.

## The worked example

The template's set maps its rules as follows (its IDs are its own; any others work the same):

| Kind | Rules |
|---|---|
| `check factory:fail-to-pass` | the tests-first rule in `engineering.md` |
| `check factory:module-size` | the module-size rule |
| `check factory:language-summary` | the language-gate rule |
| `check factory:ui-evidence` | the UI-evidence rule |
| `lint ruff ...` | the exception-handling rule |
| `command ...` | the formatter, linter, type-checker and test rules in `languages/` |
| `judgement` | everything else, including all of `security.md`, `brand.md` and `demo.md` |

The behaviours added for human-facing work, in one place:

| Behaviour | Where |
|---|---|
| A `script` that prints `NOT APPLICABLE:` first and exits 0 is not applicable | `Enforced: script` |
| A base file with `applies: human-facing` is limited to human-facing work, like `brand.md` | "Files" |
| `product.toml` names the audience, and may replace or remove the project's brand | "Naming your users and brand" |
