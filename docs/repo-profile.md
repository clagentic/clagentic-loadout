# Repo profile

Back to [README.md](README.md).

A repo profile is one file, `.clagentic/loadout/profile.yaml`, that states the shape a
repository must keep. It replaces per-repo prose as the thing an agent or a reviewer checks a
change against: every repository answers the same question in the same place.

Two classes:

| Class | Meaning | Rules |
|---|---|---|
| `released-tool` | The tree ships to people outside the deployment that built it. | No agent or deployment names, hostnames, domains or usernames in the shipped tree. No absolute host paths. Other tools are optional and pluggable, never a hard requirement. A released tool never adds, removes or changes the tools or permissions of a particular agent or consumer based on its identity, and never names or special-cases a consumer. Behaviour that affects permissions for all sessions is a documented setting the user controls. |
| `internal` | The tree stays inside a deployment. | Other tools are consumed only through their documented interfaces: an installed command, or the top level of a package, never one of its internal modules. |

The profile is read from the **base revision**, like `dispositions.yaml`
(see [review-evaluator.md](review-evaluator.md)). A profile added or loosened in the change
under review does not apply to that change; land it first.

## The file

```yaml
class: released-tool            # required: released-tool | internal
paths:                          # optional; applied in order, a later match wins
  "tests/fixtures/**": {class: internal}
deny:                           # optional; released-tool only
  names: [some-agent-name]      # whole token, case-insensitive
  hosts: [host.example.test]    # a literal; a path prefix such as /srv/data/ also works
  users: [some-username]
tool_packages: [some_tool]      # optional; internal only
test:                           # optional; the commands `clagentic-loadout test run` uses
  full: [python3, -m, pytest, "--junitxml={junit}"]
  paths: ["spec/**"]            # extra globs that count as test files
lint:                           # optional; the commands `clagentic-loadout lint run` uses
  ruff: {argv: [ruff, check, .]}
build:                          # optional; the commands `clagentic-loadout build run` uses
  install: {argv: [npm, ci], timeout_seconds: 900}
  compile: {argv: [npm, run, build], env_passthrough: [CI]}
review:                         # optional; read only by gates, from the merge base
  docs_only:
    paths: ["docs/**/*.md"]     # files that may count as documentation
    depended_on: ["docs/README.md"]  # globs that are code although they look like docs
exposure: local_or_ci_only      # risk posture, read only by gates; see below
data: public_or_none
visibility: public
merge_control: unrestricted
confirmed_at: 2026-10-24
```

A complete example, kept valid by the test suite, is
[`.clagentic/loadout/profile.yaml.example`](../.clagentic/loadout/profile.yaml.example).

The schema is strict. An unknown, misplaced or nested key, a class outside the two above, or a
list entry that is not a one-line string makes the whole file invalid, and the error names the
key path (for example `paths.tests/fixtures/**.class`). A half-understood file is never
half-applied.

A field is also refused where its class never applies: `deny` needs at least one
`released-tool` path (the top-level class or a `paths` override), and `tool_packages` needs at
least one `internal` path. Both are valid in a profile whose classes are mixed.

- **`class`** is the class of every path that no `paths` entry overrides.
- **`paths`** maps a path glob to `{class: ...}`. `*` and `?` stay inside one path segment and
  `**` spans segments. Use it for the parts of a tree that are not what ships, such as tool state
  or fixtures.
- **`deny`** adds values to the deployment's own denial list (below) for this repository. It
  can only add: nothing in a profile removes an entry from the deployment's list.
- **`tool_packages`** lists top-level Python packages of tools this repository consumes. No
  import is checked mechanically. The list is added to the rule statements the reviewer reads
  (and that `loadout-profile check` prints), so the reviewer judges whether code in an
  `internal` path reaches into their internal modules rather than the documented interface.

- **`test`** declares the argv `clagentic-loadout test run` uses for `full`, `impacted` and
  `files`, a default `base`, and named `tiers`. Review ignores it. Its shape and use are in
  [repo-test.md](repo-test.md). `test.paths` lists globs of files that count as tests in
  addition to the built-in rule (a `test`, `tests` or `__tests__` directory; a base name that
  starts `test_` or ends `_test.<ext>`; a name containing `.test.` or `.spec.`; `conftest.py`).
  It extends that rule and never replaces it, and documentation (`.md`, `.txt`, `.rst`, or
  anything under `docs/`) is never a test whatever it matches. It is read from the merge base.
  `loadout-profile brief --role builder` shows it under `tests.paths`.
  `test.ratio_warn` (positive integer, default 2) is the budget of net test lines to net code
  lines, and `test.ratio_floor_lines` (positive integer, default 100) is the net test growth
  below which a change is never over budget; both feed the advisory ratio
  ([verbs.md](verbs.md#testcode-ratio-loadout-changeset-ratio)) and are read from the merge
  base. A value that is not a positive integer falls back to its default with a warning naming
  the key; it does not invalidate the profile. `test.timeout_seconds` (positive number, default
  14400) is how long a test run may take before it is ended and reads `timed_out`; it is
  handled the same way (see [repo-test.md](repo-test.md#run-timeout)). `test.network` (`true` or
  `false`, default `false`) declares that the test commands need the network; they run in a
  sandbox with no network otherwise ([repo-test.md](repo-test.md#the-command-runs-in-a-sandbox)).
  `test.cache_env` (a list of variable names, default none, for example `[GOCACHE]`) points each
  named toolchain cache variable at a fresh per-run directory inside the sandbox's writable
  directory; the cache is cold every run (see [repo-test.md](repo-test.md)). `test.env_passthrough`
  (a list of upper-case variable names, default none) names the caller variables the test commands
  keep when `test.network` is `true`; they then run under an allow list instead of the whole
  environment (see [repo-test.md](repo-test.md)). `test.prepare_when` (a non-empty list of
  repo-relative file paths, optional, needs `test.prepare`) lets a run skip the prepare step
  when those files are unchanged since the last successful prepare in the checkout; absent
  means prepare always runs (see [repo-test.md](repo-test.md#concurrent-runs)).

- **`lint`** and **`build`** each declare an ordered mapping of a check name to a command, in the
  entry shape of `push.verify`: `argv` (a list of strings, run with no shell), `timeout_seconds`
  (positive number, default 600), `env_passthrough` (names of environment variables to hand
  the command on top of the built-in allowlist) and `network` (`true` when the command needs the
  network; it runs in a sandbox with none otherwise) and `cache_env` (toolchain cache variable
  names, as for `test.cache_env`). `clagentic-loadout lint run` and
  `clagentic-loadout build run` run the entries in the order written, in the repository root, and
  stop at the first one that fails ([verbs.md](verbs.md#clagentic-loadout-lint-and-build--run-the-declared-lint-and-build-commands)).
  A step a build needs first, such as `npm ci`, is simply the first entry. Only the declared
  argv runs; nothing is detected or defaulted. A block that is not a mapping, an entry with no
  `argv`, a non-string `argv` element, an unknown entry key, or a bad `timeout_seconds` or
  `env_passthrough` makes the profile invalid, and the error names the key path
  (for example `build.compile.argv`). `loadout-profile check` lists the declared names.

- **`review`** holds `docs_only`, the docs allowlist (next section), `scanners`, the category
  of each scanner's hits, and `clearance`, the findings a reviewer may clear itself (below).
  Review and the merge gate read it; nothing else does.

## The docs allowlist (`review.docs_only`)

`review.docs_only` declares which changed files may count as documentation, so a change that
touches nothing else can take the lighter docs-only review
([verbs.md](verbs.md#docs-only-review)). It is read only by gates and
`loadout-changeset classify`, from the **merge base**, so a pull request that edits it is
judged by the list it started from, and a change to the profile is itself code.

| Key | Meaning |
|---|---|
| `paths` | Path globs (`*` and `?` stay in one segment, `**` spans segments) whose files may be documentation. |
| `depended_on` | Path globs that are code even though they look like docs: the agent and instruction files and the specs or docs other work depends on. They win over `paths`. |

Absent means nothing is docs-only: every change is code. A path that matches `paths` is still
code when it is a configuration or data file (`yaml`, `yml`, `json`, `toml`, `ini`, `cfg`), sits
in a CI or host workflow directory or the loadout configuration directory, is a hook, a script or
other source file or a dotfile, or is an executable, symlink or submodule entry. The tool names no
agent or instruction file; list yours in `depended_on`. The schema is as strict as the rest of the
profile: an unknown key, a non-list, an empty or absolute glob or one with a `..` segment makes the
whole file invalid.

A repository adopting the list lands it on the base branch first, in a change of its own: the
profile is read at the merge base, so the change that adds it is not classified by it. The
release that reads `review` must be installed wherever the profile is read, because an older
release reads an unknown key as an invalid profile; that is why this repository declares the
list only once the release that reads it is the one installed.

## Clearing your own finding (`review.clearance`)

A reviewer can clear its own earlier blocking finding at the same head (`loadout-review post
--clear`, [verbs.md](verbs.md#clearing-your-own-finding)). Whether the merge gate accepts that
clearance in place of a disposition depends on what the finding protects, which is policy:

```yaml
review:
  clearance:
    process_record:
      rule_ids: ["*.some-rule.5"]   # fnmatch patterns over the rule id
      categories: [test_gap]        # finding categories (see review-facts)
```

A finding is **process record** when its rule id matches a `rule_ids` pattern, or when the
block has findings and every one of them states a listed category. Process record guards
something a person can supply, such as a compliance record in the pull request body, so an
evidence-bearing clearance from the reviewer that raised it is enough. Everything else is
**security content** and still needs a disposition on the base branch. The default is security
content: an absent block, a missing or invalid profile, or a finding the lists do not name, all
fail closed. Nothing is named in code. The schema is as strict as the rest of the profile
(an unknown key, a non-list, a multi-line entry or an unknown category makes the file invalid).
Like the rest of `review`, it is read at the merge base, so the change that adds it is not
judged by it, and the release that reads `review.clearance` must be installed wherever the
profile is read, because an older release reads the unknown key as an invalid profile. The gate's
rules are in [merge-authority.md](merge-authority.md#reviewer-clearance).

## Risk posture

Five optional keys state how much a repository matters. They are read only by gate roles
(the reviewers and the merge gate), from the **merge base**: a pull request that edits them
does not change the posture it is judged by until the edit lands. `loadout-profile brief` never
prints them to a planner or a builder, and neither does any other brief.

| Key | Values | Evaluator value |
|---|---|---|
| `exposure` | `internet` | exposed |
| | `internal_authenticated`, `local_or_ci_only` | internal |
| `data` | `regulated_or_customer` | regulated |
| | `internal` | internal |
| | `public_or_none` | public |
| `merge_control` | `code_owner_review_required`, `review_required` | controlled |
| | `unrestricted` | uncontrolled |
| `visibility` | `public`, `private` | a claim; see below |
| `confirmed_at` | a date (`YYYY-MM-DD`), at most 180 days old and not in the future | |

- **Worst case.** A key that is missing, has an unrecognised value, or sits in a profile whose
  `confirmed_at` is missing, not a date, in the future, or more than 180 days old resolves to
  the worst case: exposed, regulated, uncontrolled. An unrecognised or unconfirmed posture
  never makes the file invalid and never holds a merge by itself; it is stricter, and it is
  reported.
- **Overrides.** A tree exposure marker, or a public repository as the host reports it,
  still marks a path exposed whatever the profile says. A profile can raise stakes, never
  hide them.
- **`visibility`** is a declared claim. The host's record stays authoritative for the gate. A
  declared `public` raises the exposure even where the host reports otherwise; a declared
  value that disagrees with the host is reported as a completeness item.
- **`merge_control`** is the profile's claim about review enforcement. Branch protection is not
  read, and CODEOWNERS never changes it.

### Completeness

`loadout-profile check` lists what is missing from the profile as `completeness` items, each
with a `key`, a `reason` and a `fix`, in a fixed order: the profile file itself, each posture
key, the visibility check, then a retired `stakes.yaml`. The same items are printed by the push
verification step (`push.verify`) and the verification records it leaves carry
`profile-completeness:<keys>` as their evidence; `loadout-spec new` writes them into the draft's
`profile_completeness` section. Items are for reporting: `check` still exits `0` for a valid
profile with items, and none of them blocks a push or a merge. Fix them in `profile.yaml`
rather than living with the worst-case defaults.

### Migrating from `stakes.yaml`

`stakes.yaml` is retired and no longer read; this is a breaking change for a repository that
relied on it. See [review-evaluator.md](review-evaluator.md#stakesyaml-is-retired) for the key
mapping. A leftover file is ignored and reported as a completeness item.

### What is configured elsewhere

`authorized_roles` is not a profile key, and nothing about it is removed. It is configured in
the `merge:` section of the loadout config (`config.yaml`), loaded by the merge gate
configuration module; see [merge-authority.md](merge-authority.md) for who reads it. Today it
is read only by `loadout-doctor` (and by a caller building its own invocation).

## What review does with it

`loadout-review run` reads the profile at the PR's base revision and states what the class
rules say about the diff as ordinary findings with facts. The evaluator scores them like any
other finding; no severity is named by the rule.

| Finding rule | When |
|---|---|
| `repo-profile.denied-value` | An added line in a `released-tool` path contains a denied name, host or username. |
| `repo-profile.host-path` | An added line in a `released-tool` path contains a `/home/<user>`, `/Users/<user>` or `C:\Users\<user>` path. Placeholder users (`user`, `username`, `you`, `example`, `someone`, `x`, `foo`, `alice`, `bob`, `test` and a few like them) are ignored. |
| `repo-profile.missing` | The base revision has no profile. Always reported, with no setting to turn it off; it is advisory and scores `none`. |
| `repo-profile.invalid` | The base revision has a profile that is not valid; the message names the problem. Always reported: the file is there and is being ignored. |
| `repo-profile.more` | More than 100 rule hits in one diff; the rest are counted here. |

Only added lines are checked, and the profile file itself is never checked (it may list the
values it forbids). Nothing is checked mechanically for the `internal` class. Rules that need
judgement, such as "other tools stay optional" or "use a tool only through its documented
interface", are stated for the reviewer and are not guessed at mechanically.

**Stated rules in the reviewer prompt.** Each chunk prompt carries a `## Repository class rules`
section after the rulebook and before the diff. For every class that governs a file in the chunk
(by `class` and `paths`), it lists that class's stated rules and the chunk files it governs; the
`internal` section also carries the `tool_packages` list. The same applies to a delta review, for
the delta's chunks. The section is context for the reviewer to judge against: it is not a check,
names no severity, and is absent when the base revision has a missing or invalid profile (those
are reported as findings instead).

**How severe.** A rule hit states `reachable: no`: a shape violation is not an attack path, so
the evaluator holds it at `low`. At the default threshold (`block_at: high`) it is advisory; a
deployment that wants rule hits to block sets `review.evaluator.block_at: low`
(see [review-evaluator.md](review-evaluator.md#configuration)). A missing or invalid profile
states no impact at all and scores `none`, so it cannot block at any threshold.

**Never a merge refusal.** A missing or invalid profile is reported as a finding and nowhere
else. It is not a degraded input, and the merge gate has no code path that reads the profile:
the gate computes its outcome from the findings a verdict fence carries, and these findings are
advisory. A repository with no profile still merges; it only carries the finding.

## The deployment's settings

One setting belongs to the deployment that reviews a repository, not to the repository, so
it lives in the user-level config (`~/.config/clagentic/loadout/config.yaml`) and is never
read from the repo:

```yaml
review:
  repo_profile:
    deny:                       # values a released-tool tree must not carry
      names: [some-agent-name]
      hosts: [host.example.test]
      users: [some-username]
```

- **`deny`** is the denial list. The names a released tool must not carry are specific to the
  deployment, and the tool is the one place they must not be written down. `loadout-review run`
  merges this list with the profile's own `deny`.

A malformed `review.repo_profile` stops `run` with exit 3 before any model is called; the merge
gate never reads it.

## `loadout-profile`

```
loadout-profile check [--repo-path DIR] [--ref REV]
loadout-profile init  [--repo-path DIR] [--ref REV] [--force] [--stdout]
loadout-profile brief --role ROLE [--step STEP] [--repo-path DIR] [--ref REV] [--repo NAME]
                      [--groups-file FILE]
```

`brief` shapes the profile for the role reading it and lists the standing rules that apply to
the repository, that role and that step; see [`loadout-profile`](verbs.md#loadout-profile--validate-a-repo-profile-draft-one-or-brief-a-role).
`ROLE` is a word of the **brief and spec role vocabulary** (`project-orchestrator`, `planner`,
`builder`, `reviewer`, and the others in [Roles and classes](verbs.md#roles-and-classes); `lead`
is a legacy alias of `project-orchestrator`), not one of the credential roles that `--caller`
takes, although the two lists share some words.
`STEP` is one of the seven built-in steps (`file`, `direct`, `scope`, `dispatch`, `review`,
`merge`, `hand-off`) or one the user config's `rules.steps` adds to them, the way `role_classes`
adds to the role vocabulary. The brief's `rules` section names each declared step's source
(`default` or `deployment`) and the source of the step asked.

`check` validates the profile with the same loader the review uses and prints one JSON object:
the class, the rules the class carries, the overrides, how many denial entries the profile
adds, and `tool_packages`. `rules` is the statements of the top-level class; `class_rules` maps
each class in effect (top-level or a `paths` override) to its statements. By default it reads the working tree, so a profile can be checked
before it is committed; with `--ref` it reads that revision, as the review does.

`init` drafts a profile for a repository that has none, from the file list of a revision
(`--ref`, default `HEAD`). A root packaging manifest (`pyproject.toml`, `package.json`,
`Cargo.toml`, `go.mod` and similar) or a license file drafts `released-tool`; with neither the
draft is `internal`. For a `released-tool` draft, each top-level hidden directory that is not
repository or host configuration (`.github`, `.forgejo`, `.gitea`, `.gitlab`, `.clagentic`) is
proposed as an `internal` override, because tool state is not part of what ships. The draft
opens with a comment saying it is a draft and listing what it was inferred from. It is written
to `.clagentic/loadout/profile.yaml`; `--stdout` prints it and writes nothing; an existing file
is never replaced without `--force`. A draft is a starting point: review it, then commit it to
the base branch.

Exit codes: `0` ok, `1` usage, `60` no profile, `61` invalid profile, `62` repository,
revision or file could not be read or written, `63` the profile already exists. Both
subcommands are local, need no credential and bind no caller.
