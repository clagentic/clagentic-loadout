# Running a repository's tests: `clagentic-loadout test`

Back to [README.md](README.md).

`clagentic-loadout test` runs the tests a repository declares and lets anyone read the
results by run id. Running tests and reading results are the same for every repository, so
the verb takes its commands from the repository's [profile](repo-profile.md) rather than from
a script that lives with one deployment.

Interface version: **1**. The JSON field names, the run id grammar, the test id format and the
exit codes below are the contract; a change to any of them is a breaking change.

```
clagentic-loadout test run full|impacted [--repo-root DIR] [--base REV] [--timeout SECONDS] [--detach]
                                         [--isolated-home] [--env NAME=VALUE]...
clagentic-loadout test run files PATH... [--repo-root DIR] [--timeout SECONDS] [--detach]
                                         [--isolated-home] [--env NAME=VALUE]...
clagentic-loadout test run tier NAME [--repo-root DIR] [--timeout SECONDS] [--detach]
                                     [--isolated-home] [--env NAME=VALUE]...
clagentic-loadout test report [RUN_ID|latest] [--repo R] [--sha S] [--wait SECONDS]
                              [--summary | --failing-ids | --failures | --collected-ids
                               | --diff BASE_RUN_ID [--collected]]
clagentic-loadout test list [--repo R] [--limit N]
clagentic-loadout test stop RUN_ID
```

## Declaring the commands

The `test` block of `.clagentic/loadout/profile.yaml`:

```yaml
test:
  full: [python3, -m, pytest, "--junitxml={junit}"]
  files: [python3, -m, pytest, "--junitxml={junit}"]
  impacted: [./select-and-run-tests, --since, "{base}", --junit, "{junit}"]
  base: origin/main
  tiers:
    integration: [python3, -m, pytest, -m, integration, "--junitxml={junit}"]
```

- Each of `full`, `impacted` and `files` is an argv list. It is run without a shell, with the
  repository root as the working directory, with no stdin.
- Under `junit`, every command must contain the `{junit}` placeholder. Loadout replaces it with the path the
  command has to write its JUnit XML report to, and reads the counts and failing test ids
  from that file. A command that writes no readable report leaves an `unrunnable` run.
- The report path is in a per-run shared directory outside the run record (see
  [the sandbox](#the-command-runs-in-a-sandbox)): an unlisted directory with a random name at a
  host-visible path under `TMPDIR` (else `/tmp`), mode `1733`. Other local users can create entries
  in it but cannot list it, and the sticky bit stops anyone but a file's owner removing a file; what
  protects the report is the refusals below, not the directory's privacy. Loadout does not create the report: the command does, so the file
  belongs to whichever user the command wrote it as, which lets a command that switches to
  another unprivileged user still produce one. After the command ends, the report is refused
  (the run is `unrunnable`, `problem` says why, nothing is stored) when it is not a regular
  file with one link, is writable by any user, or is owned by a user that is neither the
  caller nor one the command's processes were seen running as. A verified report is recorded as
  `report_verification` (`status`, `owner_uid`, `command_uids`) in the run summary. Remaining
  risk: a report that is group-writable is accepted, and the user ids are sampled, so a brief one
  can be missed, which refuses rather than trusts. The runner looks closest when the report is
  written: it checks the report path at least about every 4 ms, and when the file appears or its owner,
  size or modification time changes it samples at once, searching the whole host for processes of
  the command's session, and keeps sampling at the fast intervals until the file's owner has been
  seen or is the caller, or the file is gone. For the first second of the command, the start window,
  processes already
  seen are re-checked every 1 ms and the host is searched for new ones every 4 ms. After it both
  back off to every 100 ms while nothing changes; a new process, a new user id or a change of the
  report file resets both. The command's leader process is sampled once more after it exits and
  before it is reaped. Under the sandbox that final sample covers the sandbox process, not the
  command, so a command that switches user, writes the report and exits at once can be missed,
  which refuses a good report. What can be missed otherwise: a descendant that creates the report under another user and exits
  before the next check of the path and the sample that follows it; a process that switches user
  and exits without touching the report, on which no check depends; and a user that wrote nothing
  but was handed a file by a change of owner, which is refused unless that user was seen. The
  prepare step and a `go-test-json` run have no report whose owner is checked and are not sampled.
  A path in the scratch directory that
  is not a regular file (for example a named pipe) is refused without being read.
- `{base}` is allowed in `impacted` only. It is replaced by the full commit SHA of the base
  revision: `--base`, else the profile's `base`. `impacted` with neither is refused.
- `files` appends the paths given on the command line to its argv. A path must be an existing
  file inside the repository root and must not start with `-`.
- `tiers` maps a tier name to an argv list, run by `test run tier NAME`. The names are the
  repository's own. A name starts with a lowercase letter, then lowercase letters, digits, `-`
  or `_`, at most 32 characters. A tier argv follows the rules of `full`: it must contain
  `{junit}` and may not use `{base}`; errors name the key path (`test.tiers.<name>`). A tier run
  executes only that tier's command. An undeclared tier exits `72` naming `test.tiers.<name>`;
  a malformed name is a usage error (`1`).
- `prepare` is an optional argv list, run once in the repository root, without a shell and with
  no stdin, before the command of every mode and tier (foreground and `--detach`). Use it to
  bring the checkout to the state its tests expect, for example `prepare: [./bin/prepare]`.
  It carries no `{junit}` placeholder. Its output goes to `prepare.log` in the run directory.
  When it exits non-zero, is killed by a signal, cannot start, or exceeds `--timeout`, the tests
  are not run: the run is `unrunnable` (exit `73`), `problem` names the prepare step and how it
  ended, and `failure_log_tail` is the redacted end of `prepare.log`. A run whose profile
  declares it records `prepare` (`command`, `exit_code`) in the result, and `test report
  --summary` shows it. Without the key a run is recorded exactly as before. Loadout ships no
  default prepare command. The prepare step is not sandboxed: it runs as the caller, with the
  caller's environment, network and write access (see
  [The command runs in a sandbox](#the-command-runs-in-a-sandbox)). What it writes persists in the
  checkout, and a later run in the same checkout reads it. Runs in one checkout never overlap (see
  [Concurrent runs](#concurrent-runs)), but loadout makes no other cross-run guarantee for
  prepare: a prepare that does not rebuild its output from scratch shares state across runs.
- `prepare_when` is optional (a non-empty list of repo-relative file paths, needs `prepare`). After
  a successful prepare the run records, per checkout, a digest of those files' content and of the
  prepare argv, in the `prepared` subdirectory of `<reports root>-locks` (outside the reports
  root, so the run store holds runs only). A later run whose digest matches skips the prepare step and records
  `prepare: {command, skipped: true, reason}` in its result instead of `exit_code`. A changed,
  missing or unreadable input, or no recorded digest, runs prepare; a prepare that fails or is
  interrupted forgets the digest. Without the key prepare runs every time. A path may not be
  absolute or contain `..`; a bad value makes the profile invalid, naming `test.prepare_when`.
  Loadout reads the files as bytes and knows no tool or file type: the repository lists the files
  its own prepare depends on.
- `network` is optional (`true` or `false`, default `false`) and declares that the commands need
  the network. They run in a sandbox with the filesystem read-only and no network (see
  [`test run`](#test-run)); `true` turns the network on for the block, and the run record's
  `sandbox.network` reads `declared by the repository`. The prepare step is outside the sandbox
  and always has the caller's network.
- `cache_env` is optional (a list of environment variable names, default none) for a toolchain
  that keeps a cache outside `TMPDIR`, such as Go's `GOCACHE`. The launcher sets each named
  variable to a fresh directory under the run's writable directory, overriding any value the
  caller has, so the command writes its cache inside the one writable place and nowhere else (the
  prepare step is not sandboxed and keeps the caller's values). The cache is cold on every run and is removed with the run. There is no
  persistent cache on purpose: a run of a change under test could write into a cache that outlives
  it and make a later gate run of another head read what the earlier run planted (a Go action
  cache that serves a poisoned compile is the example). A name is upper-case letters, digits and
  `_`; a path, a value with `=`, a lowercase name, `TMPDIR`, `PATH`, `HOME` and any `LD_*` name
  are refused naming `test.cache_env` and the value. The run record's `sandbox.cache_env` lists
  the names declared (never paths). A repository that declares none sees the caller's own values,
  and a write to them outside the writable directory fails read-only. Example for Go:
  `cache_env: [GOCACHE]`.
- `env_passthrough` is optional (a list of environment variable names, default none) and applies
  only when `network` is `true`. With the network on, test code that a change under test can
  alter could send any variable it inherits (a token, for example) out of the host, so the
  command then runs under an allow list instead of your whole environment (the prepare step keeps
  the caller's whole environment):
  `PATH`, `HOME`, `TMPDIR` (always the run's writable directory) and the locale variables `LANG`,
  `LANGUAGE`, `LC_ALL`, `LC_CTYPE`, `LC_COLLATE`, `LC_MESSAGES`, `LC_MONETARY`, `LC_NUMERIC`,
  `LC_TIME`, `LC_ADDRESS`, `LC_IDENTIFICATION`, `LC_MEASUREMENT`, `LC_NAME`, `LC_PAPER` and
  `LC_TELEPHONE`, plus the names listed here. Any other `LC_*` name is dropped. Name each further variable the commands
  need, for example `env_passthrough: [REGISTRY_URL]`; its value is copied from your
  environment. Without `network` the commands see your environment as before, and the key
  changes nothing: a secret there cannot leave the host. A name is upper-case letters, digits
  and `_`; a non-list, a lowercase name or a value with `=` makes the profile invalid, naming
  `test.env_passthrough` and the value. The run record's `sandbox.env_passthrough` lists the
  names (never values) when any are declared and `network` is on. `cache_env` names still
  take their per-run directory on top.
- `report_format` is optional and applies to every mode and tier of the block: `junit` (the
  default, and what a block without the key means) or `go-test-json`. Any other value makes the
  profile invalid, naming `test.report_format`. Under `go-test-json` the command writes an event
  stream, one JSON object per line, to its standard output (the stream `go test -json` writes),
  and no command carries `{junit}`: there is no report file. Loadout captures the command's
  standard output to `go-test.jsonl` in the run directory, leaves its standard error in
  `output.log`, and converts the stream in-process; no extra binary is needed on the host.
  Example: `full: [go, test, -json, ./...]` with `report_format: go-test-json`. See
  [Reading a go-test-json stream](#reading-a-go-test-json-stream).
- Every key is optional. Asking for a mode whose key is absent exits `72` and names the key
  (`test.files`); a missing, invalid or absent-`test` profile is refused cleanly too. The block
  is validated strictly like the rest of the profile, and `loadout-profile check` reports an
  invalid one with the key path.
- The profile is read from the working tree, because a run tests the change in front of you.
  The commands in it are run as you: run tests only in a repository you trust.
- A non-zero exit from the command counts as a failed run even when the report lists no
  failing test, and the summary's `problem` says so.

`--repo-root` names the directory that holds the profile and need not be a git work tree; in
that case the commit fields of the run are null.

## Where runs are kept

Each run is a directory named by its run id, `YYYYMMDDTHHMMSSZ-<pid>`, under the **reports
root**:

1. the `CLAGENTIC_LOADOUT_TEST_REPORTS_DIR` environment variable,
2. the user-level config (`~/.config/clagentic/loadout/config.yaml`), `test.reports_dir`,
3. `<user config root>/state/test-reports` (the user config root is
   `~/.config/clagentic/loadout`).

The reports root is created mode `0700` by `run`. A run directory holds `provenance.json`,
`result.json` (written last: a directory without it is an unfinished run that `latest` and
`--sha` never select; a detached run is still readable by its run id, see below),
`junit.xml` and `output.log`. When a run is unrunnable, `run` prints the end of the command's
output to stderr, and the same tail (the last 40 lines, redacted, at most 8192 characters) is
recorded in `result.json` as the optional `failure_log_tail`, so a detached run can be diagnosed
with `test report --summary`.

Every run records: the repository (top-level path, name, and the origin remote as parsed
parts `remote: {host, port, owner, owner_digest, owner_digest_exact, owner_digest_lower, name}`, with `port` null when
the URL names none; the owner, of whatever shape (one segment, a GitLab subgroup `group/sub`, an
Azure DevOps `org/project/_git`), is recorded as `owner_digest`, the sha256 of its exact `/`-joined
bytes (case is kept, so owners differing only in case stay distinct), with `owner` always null
and `owner_digest_exact` true, because a path segment can carry a credential; `owner_digest_lower`
is the sha256 of the lowercased owner, also a digest, kept so a record can be compared with an older
one; a label shows the owner as `host/.../name`. The record is null when the remote is not an accepted URL shape; URL text,
userinfo, query, fragment and owner text are never recorded, so no credential in them can be.
Older records are read as written and never rewritten: a record with a plaintext `owner` still
matches `--repo` and `--expect-repo` by that text (its digest is computed from it), and a record
whose `owner_digest` lacks `owner_digest_exact` hashed the lowercased owner, so it matches a wanted
remote or a current record whose `owner_digest_lower` equals it. Two current records, or a current
record and a wanted URL, are compared by exact digest, so owners differing only in case differ. The record also holds the HEAD commit, whether the tree had uncommitted
changes, the base commit when one was used, the declared command, the command's exit code,
and the counts.

## Concurrent runs

Two advisory `flock` locks, kept in `<reports root>-locks` (a sibling of the reports root, so the run store holds runs only), keep concurrent `test run`
invocations from breaking each other. A wait never refuses a run, and it is not charged to the
run's `--timeout`, which bounds only the prepare step and the command and starts counting when
they do. A run that waits for a lock is `running` with phase `queued`, and the report names who it
waits on. A lock belongs to the open file, so it is released on every exit, a kill included.
A waiting run looks again after a pause that grows to one second in the first seconds of a wait,
so a freed lock is taken, and a changed position or holder is reported, within about one second.

The wait has a budget of its own, `CLAGENTIC_LOADOUT_TEST_LOCK_WAIT_SECONDS`, else the user-level
config key `test.lock_wait_seconds` (`~/.config/clagentic/loadout/config.yaml`), else no bound: the
run stays queued until the lock is free. That default is safe because every holder is bounded by its
own run timeout and the lock is released when its process ends. The budget is shared by the host
slot and the checkout lock. `0` means no bound. A value that is not a number of seconds of zero
or more is refused (exit `1`) with the value and its source named; nothing is run or recorded. A run
whose wait passes a configured budget never started: it ends `not_started` (exit `73`, `counts`
zero), not `timed_out`, with `problem` saying the tests were not run and naming the lock scope and
the total seconds waited, and `lock_wait` recording `{scope, waited_seconds,
host_waited_seconds, checkout_waited_seconds, budget_seconds, holders}` (`scope` the lock whose wait
ran out, `waited_seconds` the time from the start of the wait to its expiry, which includes the time
between the two locks and so can exceed the two parts added, the holders last seen). Every gate that requires a `complete` run treats it as not passing.

- **Per checkout.** The lock is keyed by the resolved repository root and held from the start
  of the prepare step until the test command ends (the test command alone when no prepare is
  declared). A second run in the same checkout waits, and records `waited_seconds` (always
  present; `0` when it did not wait). Runs in different checkouts never wait on each other.
- **Per host, full runs only.** `run full` first takes one of `N` host slots, so overlapping
  full suites in different checkouts are bounded; `files`, `impacted` and `tier` runs take none.
  The run records `host_waited_seconds` when a bound applied. `N` is, in order, the
  `CLAGENTIC_LOADOUT_TEST_MAX_CONCURRENT_FULL` environment variable, the user-level config key
  `test.max_concurrent_full` (`~/.config/clagentic/loadout/config.yaml`), then the default `2`:
  full suites are the heavy runs and the overlap that broke timing-sensitive tests was three or
  more at once, so two lets one suite run while the next starts. `0` means no bound. A value
  that is not a whole number from 0 to 1024 is refused (exit `1`) with the value and its source
  named; nothing is run or recorded.
- **Variables that add workers.** A variable set by [`test.env`](#variables-from-the-user-config)
  can make the test command start several workers, which multiplies the memory the run takes.
  `test.max_concurrent_full` bounds full runs only; `files`, `impacted` and `tier` runs take no host
  slot, so nothing here bounds one of them beside another run. Choose the value for the runs that
  can meet.
- **Host slots are first-come.** A full run takes a numbered ticket in the host queue and tries
  the slots only when no live ticket is older than its own, so across every repository and
  checkout a later run never starts while an earlier one waits. A ticket whose process has died
  is skipped and removed; a run removes its own when it takes a slot, when its lock wait budget
  runs out and when it exits. With no bound (`0`), and for runs that take no host slot, no ticket
  is taken. A run of a version without tickets takes none and can still pass the queue until
  every lane runs the newer version.
- **Review runs have a queue of their own.** `loadout-review run` can take a place in the same kind
  of queue, with its own limit and directory, so a review never waits for a suite nor a suite for a
  review; see [verbs.md](verbs.md#the-review-queue).
- **The checkout is checked again after the wait.** Once a run holds its locks and before its
  prepare step or command starts, it confirms its checkout still exists and, when started with
  `--expect-head`, is still at that head. If not, it ends `not_started` (exit `73`) with a problem
  naming the checkout and the head found, and spawns nothing. A spawn that fails because the
  working directory is missing says so and names the directory; one that fails because the
  executable is missing names the executable.
- **A run prepared clean stays recorded clean only if its tree did not change.** The tests run in
  the live checkout, so the head and tree state are read again after the locks are taken and again
  after the command ends, for every mode, foreground and detached, with or without
  `--expect-head`. If the head moved, the tree has uncommitted changes or untracked unignored
  files (whatever `status.showUntrackedFiles` says), or the state cannot be read, or a detached
  supervisor was not given the state recorded at the start, the record carries `dirty: true`
  (in `result.json`, which
  `test report` shows) and `problem` says what was found and when. Nothing that needs a clean run
  then accepts it. The state, counts and exit code are unchanged, so a caller that reads the exit
  code alone does not see it. This includes what the prepare step leaves behind: one that rewrites
  a tracked file or creates an unignored one makes every such run dirty. A run prepared dirty is
  left as recorded. An edit made and reverted between two reads is not seen.

Each lock file has a `.holder` record beside it, written after the lock is taken and removed when
it is released. It names the run that holds the lock (run id, pid, start identity, repo name,
checkout root and start time). A run that
waits reads it to say which run it waits on (see [what a running run is doing](#what-a-running-or-interrupted-run-is-doing)); a record whose
process is not alive, or a lock with no record (one held by a version that wrote none), names
nobody.

A test id is `<classname>::<name>` from the JUnit `testcase` (just `<name>` when there is no
class name). A case with a `failure` or `error` child is failing; one with `skipped` is
skipped.

### Reading a go-test-json stream

Under `report_format: go-test-json` the run's `result.json` records `report_format`, and the
rules are:

- A test id is `<package>::<test>` from the event's `Package` and `Test` (just `<test>` when the
  event names no package). Lines that are not a JSON object with a string `Action` are skipped.
- `pass` ends a test as passed, `skip` as skipped, `fail` as failed. A test that ran or printed
  output and never reached one of those counts as failed (a panic, a timeout, a kill). Output
  after a test has ended does not reopen it; a new `run` event does, so `-count=N` gives N cases.
- A `fail` with no `Test` is a package-level failure (a build failure, a `TestMain` failure, a
  panic outside a test): a failing id of its own, `<package>`, counted as one failed case. So a
  package with a failing test lists two failing ids, the test and its package. `failed` equals
  the number of failing ids (`id_scheme` 2).
- A `/` inside a subtest name cannot be told from nesting, so two distinct tests can share an
  id; the ids are a multiset, so both are counted.
- A run whose standard output holds no parseable event is `unrunnable` with `problem` saying so,
  never a complete run with zero counts.
- Caps: a line over 1 MiB, or an event whose package and test names together pass 512
  characters, is skipped; the stream is read line by line up to 256 MiB; at most 200000 distinct
  tests are tracked and 10000 failed cases kept, and a stream past either of those limits is
  `unrunnable`. `--failures` text is each failing test's `Output` events, cut at 6000
  characters per case and 4 MiB held in all. A case over its cap keeps up to its first 3000 characters
  and up to its last 3000, with `...[truncated: N characters dropped]...` between them, so the
  end of the output (a panic, the final assertion) survives. Capture keeps whole lines only: the
  head ends at a line end and the tail starts at a line start, and the partial line a cut falls
  in is dropped and counted in the marker, never kept, so a line a redaction rule matches is
  kept whole or not at all. The text is then passed through the
  same redaction and bounds as for JUnit.
- `test report --diff` between a `junit` run and a `go-test-json` run still prints the
  comparison and adds `report_format_note` ("ids are not comparable across report formats").

## `test run`

Prints the run summary as JSON (`run_id`, `state`, `mode`, `tier`, `counts`, `failing_id_count`,
`command_exit_code`, `problem`, `repo` (name, path, `remote` parts), `head_sha`, `dirty`, timestamps)
and exits. It also prints one line to stderr before the command starts and one after it ends,
each naming the run id, repository name and path, head SHA (`unknown` outside a git work
tree) and `dirty`. Once the first line has printed, the second always prints, including when
the run is then refused (for example the result cannot be recorded): it reads
`finished (refused, exit <code>)` and the exit code is unchanged.

- `--expect-repo VALUE` refuses (exit `78`) unless the tree to test is that repository, matched
  like `test report --repo` (path, name, `owner/name`, or a remote URL naming the same host,
  port, owner and name; two ports are two repositories). `--expect-head SHA` refuses (exit `78`)
  unless HEAD is that commit (full SHA or a prefix of 7 or more hex characters), and also when
  the head is unknown. A refusal names the expected and the actual value and happens before the
  command runs and before any run is recorded.

| Code | Meaning |
|---|---|
| `0` | Every test passed. |
| `1` | Usage error (including a bad path, an unresolvable `--base` or a `--timeout` that is not above zero). |
| `70` | The tests failed: a failing test, or a non-zero command exit. |
| `71` | The repository has no valid profile. |
| `72` | The profile does not declare what this run needs; the message names the key. |
| `73` | The command could not run (not found), passed its timeout (the run reads `timed_out`), never started because its wait for a lock passed the lock wait budget (the run reads `not_started`), or left no readable JUnit report. Also a host that cannot build the sandbox the command runs in: the message names the executable and the failed check, nothing is recorded and the command never runs. |
| `74` | The run could not be recorded under the reports root. |
| `78` | Refused: the tree is not the repository or commit given by `--expect-repo` / `--expect-head`. |

With `--detach`, the table applies to the checks that run before the start (`1`, `71`, `72`, `74`,
`78`, and `73` when the supervisor process cannot be started); once the run has started the
exit code is `0`. See "Detached runs".

The command's own exit code is recorded in the run and is never this verb's exit code.

### The command runs in a sandbox

The sandbox covers the test command only. The prepare step runs as the caller, with the caller's
network, environment and write access; what it writes persists in the checkout and a later run
there reads it, and loadout makes no cross-run guarantee for it. The command runs inside a sandbox
that loadout builds with the host's sandbox executable: the filesystem read-only, one writable place, a private process namespace, no
network unless `test.network` is `true`, and the credential paths of the session profile hidden.
The writable place is a fresh per-run directory loadout creates under the host `TMPDIR` (else
`/tmp`), with a random, unlisted name and mode `1733` (others may create files in it but not list
it; sticky). It is bound read-write at its own host path and is the child's `TMPDIR`; the
`{junit}` report lives there. A sandboxed test writes its temp files through `TMPDIR` (Python's
`tempfile` does this by default); a write to any other absolute `/tmp` path fails read-only. Nothing
under the host `/tmp` is hidden: a checkout, interpreter or script there is readable as usual. A
command that switches to another user can still write its temp files and its report. The run record
directory stays private to the caller (mode 0700) and is never reachable from inside the sandbox. Loadout, outside the sandbox, then reads only that
one report with `O_NOFOLLOW`, after checking that the shared directory is still the one it made;
it refuses a report that is not a regular file with one link, is writable by anyone, or is owned
by a user the command was not seen running as, parses it itself and writes the record; the
directory is removed afterwards. The child's environment is handed to the sandbox executable through
an unlinked file (its `--args FD` option), not on its command line, so no environment value appears in
the arguments (`/proc/<pid>/cmdline`, which other local users can read) of the sandbox or of anything it
is started with. A sandbox executable
without `--args` is refused as unavailable; there is no command-line fallback. Requirements, the failure reasons and what the sandbox does not bound:
[session-profile.md](session-profile.md#gate-store-verbs-and-the-child-sandbox).

### Per-run HOME and environment

Both options are off by default; without them, and without a matching
[`test.env`](#variables-from-the-user-config) entry, a run is exactly what it was, and its summary
reads `isolated_home: false`, `env_overrides: []` and `env_from_config: []`. They apply to every mode (`full`,
`impacted`, `files`, `tier`) and with `--detach`, and to the test command only, not the prepare
step.

- `--isolated-home` sets the command's `HOME` to a fresh, empty directory inside the run's own
  writable directory (it goes with the run). A test that reads state under the real `HOME`
  (`~/.config`, `~/.cache` and the like) and passes on a host that has it then fails here, as it
  would on a clean runner. Only the user who started the run can write to that `HOME`, so a command
  that switches to another user cannot. `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, `XDG_DATA_HOME` and
  `XDG_STATE_HOME` are not inherited, so tools fall back to their defaults under the empty `HOME`.
  `XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS` are not inherited either: they lead to the
  caller's running user session. Only the test command loses these two; a detached run still starts
  its supervisor with them, because they decide where it is
  [placed](#starting-a-detached-supervisor-in-its-own-scope). An `--env` override of any of the six
  still applies. Other variables that point into the real home are passed on as before.
- `--env NAME=VALUE`, repeatable, sets `NAME` to `VALUE` in the command's environment, on top of
  the environment it would otherwise get (with `test.network` that is the allow list plus
  `env_passthrough`). `NAME` is upper-case letters, digits and `_`. `PATH`, `TMPDIR`, `HOME`
  (use `--isolated-home`) and any `LD_*` name are refused, as are a lowercase or malformed name,
  a value with a NUL character and a name given twice: exit `1`, before the command runs and
  before any run is recorded. A declared `test.cache_env` variable keeps its per-run directory
  over an override of the same name.

The summary and the stored result record `isolated_home` (true or false), `env_overrides`
(the names of all variables set for the command by `--env` or by the user config) and
`env_from_config` (those of them that came from the user config; `[]` when none did and for an
older record). Loadout never writes the values to a report or to the provenance
record (what the command itself prints goes to the run's log), and a refusal of a name never
shows its value.

An override value reaches the command through the sandbox's unlinked argument file, like the rest
of its environment, so it is not in the arguments of the sandbox launcher. A detached run hands the
values to its supervisor in that process's environment, not in its arguments or in those of the
command that starts it in a transient scope; the supervisor takes the variable out of its
environment before it starts anything, so nothing it starts inherits it.

The `test run` command you type is different: `--env NAME=VALUE` is one of its own arguments, so
other local users can read the value there for as long as that command runs (the whole run in the
foreground, until it returns with `--detach`), and a shell may keep it in its history. Do not use
`--env` for secrets.

#### Variables from the user config

The user-level config (`~/.config/clagentic/loadout/config.yaml`) can set variables for the test
command of one repository, so a run needs no `--env`. Off unless the key `test.env` is there.

```yaml
test:
  env:
    - repo: example/project
      runs: [full, integration]
      set: {EXAMPLE_OPTIONS: "--verbose"}
```

It is a list of entries, each a mapping of exactly three keys:

- `repo`: a text, matched against the recorded repository of the run as `--expect-repo` is, so
  every checkout that matches it is covered.
- `runs`: a non-empty list of modes (`full`, `impacted`, `files`) and tier names. A mode word always
  means the mode, so a tier that has the name of a mode cannot be named here.
- `set`: a non-empty mapping of variable name to text. A name and a value are refused as `--env`
  refuses them (`HOME` included). Quote a number or `true`: only a text is accepted.

A variable from the config reaches the command the way an `--env` one does, detached runs included,
and not the prepare step. An `--env` of the same name wins, and the name is then not in
`env_from_config`; `--env NAME=` sets it to empty for one run. Entries that match a run and set
different variables are joined; two that set the same variable for it are refused.

Every entry is checked on every run. A malformed one refuses the run, of any repository, with exit
`1` before any run is recorded; the message names the key path and holds no value of `set`.

The key is not for secrets: `config show` prints it, redacting a value only as its rules for key
names and token shapes do.

### Run timeout

Every run, of any mode or tier, foreground or detached, has an effective timeout, the longest
its command (and its `prepare` step, each on its own) may take:

1. `--timeout SECONDS`, a number above zero;
2. else the profile's `test.timeout_seconds`, a positive number;
3. else the built-in default of **14400** seconds (4 hours), above every observed full suite.

A `test.timeout_seconds` that is not a positive number (zero, negative, text, a boolean, not
finite) does not invalidate the profile, as with `ratio_warn`: the default applies and a warning
naming the key is printed to stderr at the start of the run. The effective value and where it came
from are recorded in the run's provenance and shown by `--summary` and in the printed run summary
as `timeout: {seconds, source}`, with `source` one of `flag`, `profile` or `default` (and a
`warning` when the profile's value was unusable).

A command that reaches the timeout is ended with everything it started, including a process
in a session of its own, and the run reads
`timed_out` (terminal, `result.json` written): `problem` names the limit and its source, the
exit code is `73`. Before this, a foreground run past `--timeout` read `unrunnable`.

A foreground run that receives a termination signal (SIGTERM or SIGHUP) ends its command the same
way, writes `result.json` with state `interrupted` and exits with `128` plus the signal number.
A foreground run records its own process in `provenance.json`, as a detached run records its
supervisor; one whose process dies without writing a result (SIGKILL, a host restart) therefore
reads `interrupted`, with the same exit code as a detached interrupted run, instead of "has not
finished". A foreground run also records each command it starts in `command-process.json`, as a
detached supervisor does, so a running one reads phase `command` with the command's pid and
liveness, and an interrupted one names the command that may have outlived it. Its command is not
ended in that case; the run id, printed on stderr at the start, still finds the run. Callers that run the verb in a pipeline, such as a `push.verify` check,
see that line as soon as it is printed, and a check that times out has its whole process tree
ended, including the test command.

A tier run has `mode` `tier` and `tier` set to the tier name; every other run has `tier` null.
Runs recorded before tiers existed have no `tier` field, and readers treat that as null. The
field is additive, so the interface version stays 1.

## `test report`

Read-only: it opens nothing for write and creates nothing, not even a missing reports root.
It takes run ids, never filesystem paths, so it can be allowed without a prompt (see
below).

- **Choosing the run.** `RUN_ID` (default `latest`) is untrusted input and must match the run
  id grammar before it touches a path; it is resolved directly under the reports root, and a
  run directory that is a symlink is refused. `latest` is the newest finished run by run id,
  so a run that waited in a queue is ordered by when it was made, not by when it started. A
  skipped run older than the answer is named only when its run id is what makes it unfit: one
  whose recorded start alone is later than now, or unreadable, is not named.
  `--repo` narrows `latest` to one repository, by path, name, `owner/name` or remote URL.
  Records written before the provenance schema moved to version 2 hold `remote_url` text
  instead of `remote` parts, and version 2 records have no `port`; schemas 1, 2 and 3 stay
  readable and matchable and are never rewritten. A record without a `port` key has an
  unknown port, and a comparison with it (`--diff`, `--repo`) ignores the port; two known
  ports that differ are two repositories. Without `--repo`,
  `latest` is scoped to the git repository holding the current directory (stated on stderr);
  when the current directory is in no git work tree and runs are on record for more than one
  repository, it exits `78` naming them and asking for `--repo`. With one repository on record
  it returns that repository's newest run. `--sha` is scoped the same way.
- **`RUN_ID --repo R`** asserts the run belongs to repository `R` (same matching as above) and
  exits `78`, naming both, when it does not.
- **`--sha S`** selects the newest clean run recorded for exactly that commit: the full SHA or
  an unambiguous prefix of 7 or more hex characters. It never falls back to `latest`. With no
  match it exits `77` and lists the runs that exist; a run on a dirty tree, or one that
  recorded no commit ("commit unknown"), is never selected. `--sha` cannot be combined with
  an explicit run id.
- **`--summary`** (default): JSON with the run id, `state` (`complete`, `unrunnable`, `timed_out`, `not_started`, or for a detached run `running`, `interrupted` or `stopped`), `timeout` (`seconds` and `source`, null for a run recorded before it existed), mode,
  `tier` (the tier name for a tier run, else null), counts, `id_scheme` (the failing-id scheme the run
  was recorded with; null for a run recorded before it existed, and `id_basis` is added when the record
  has one), the repository, `head_sha`, `dirty`, `base_sha` and `commit_known`. An `unrunnable`
  run that left output also carries `failure_log_tail`. When a command ended by a signal its
  `command_exit_code` is negative and `problem` names the signal, for example `the command was
  killed by signal 13 (SIGPIPE)`; a signal number with no known name is given alone.
- **`--failing-ids`**: the failing test ids, sorted, one per line. One line per failed test
  case, so an id that failed twice appears twice and the line count equals `counts.failed`.
- **`--failures`**: a JSON list with one record per failed test case, in report order (two
  failed cases that share an id each get a record). A record has `id`, `kind` (`failure` or
  `error`), `message` (the report's `message` attribute) and `excerpt` (the element text).
  Each value is redacted whole (URL userinfo, `Authorization` values, bearer and `token=`
  literals, terminal escapes and control characters) and only then cut: at most 1000
  characters of message, 4000 of excerpt per case and 40000 of text in total. The `id` is cut
  the same way, to at most 1000 characters. A cut value (id, message or excerpt) keeps its
  start and its end, with `...[truncated: N characters dropped]...` between them; the end is
  at least half of the cap, so a traceback keeps its final exception line. A value of more than 8 MiB (8388608 characters)
  is never read: its text is replaced by `[omitted: value of N characters exceeds the 8 MiB
  redaction ceiling]`. When the total cap is reached the list ends with one record that has no
  `id`, only `omitted_cases` and `note`. A run with no failed case prints `[]`. An `unrunnable`
  or `interrupted` run, or one whose recorded report cannot be read, is refused (exit `78`); a
  `running` run exits `79`.
- **`--diff BASE_RUN_ID`**: JSON with `head_only`, `base_only` and `shared_count` of failing
  ids, and `repo_check`. Ids are compared as a multiset: an id that failed more often at head
  than at base is in `head_only` once per extra failure. A run recorded before per-case ids
  holds one entry per name; comparing it with a newer run compares presence only and adds
  `id_basis: "collapsed"` with a reason, and a `--summary` of such a run carries a
  `failing_id_note` when its counts differ. It refuses two runs proven to be from different repositories: remote
  URLs are compared when both runs recorded one, otherwise resolved paths. When only one run
  recorded a remote and the paths differ, or either run recorded no repository, `repo_check`
  is `unverified` instead of a refusal.
- **`--collected-ids`**: every test id the run collected (passed, failed and skipped), sorted,
  one per line, read from the run's stored JUnit report. One line per test case, so two cases
  that share an id appear twice and the line count equals `counts.collected`. Ids have the same
  form as `--failing-ids`. A run whose stored report is missing, is a symlink or is not readable
  XML is refused (exit `78`) with the run and the reason named, and nothing is printed. A
  `go-test-json` run is refused (exit `78`) naming the format: the collected view reads JUnit
  only.
- **`--diff BASE_RUN_ID --collected`**: the same JSON as `--diff` (`head_run`, `base_run`,
  `head_only`, `base_only`, `shared_count`, `repo_check`), but over collected ids instead of
  failing ids, so it names the tests one run collected and the other did not. Ids are compared
  as a multiset. It refuses the same pairs as `--diff` (different repositories, unlike tiers) and
  the same runs as `--collected-ids`. `--collected` without `--diff` is a usage error (exit `1`),
  as is `--collected-ids` together with another form.
- `--diff` compares like with like: it refuses (exit `78`) when exactly one of the two runs is
  a tier run, or when both are tier runs of different tiers. Two runs of the same tier, and two
  non-tier runs, compare as before.
- An `unrunnable` run has no results, so `--failing-ids`, `--failures`, `--collected-ids` and `--diff` refuse it (exit `78`)
  rather than report an empty set.

| Code | Meaning |
|---|---|
| `0` | The answer was printed. |
| `1` | Usage error. |
| `75` | The reports root does not exist, or holds no matching finished run. |
| `76` | The run id is malformed or no such run exists; the message names the id. |
| `77` | No clean run matches `--sha` (or the prefix is ambiguous). |
| `78` | Refused: `--collected-ids` or `--collected` on a run whose JUnit report cannot be read or is go-test-json, `--diff` across repositories or unlike tiers, a run without results, `RUN_ID --repo` naming another repository, or `latest` outside git with several repositories on record. |
| `79` | The run is still running: `--wait` timed out, or `--failing-ids` / `--failures` / `--collected-ids` / `--diff` was asked of a running run. |

The code `79` is also the installer helper's code for a settings file it could not read or write
(see below). That helper is a separate process the installer calls, never a `test report`
invocation, so a caller of this verb only ever sees the meaning above.

## `test list`

`clagentic-loadout test list [--repo R] [--limit N]` is read-only (it writes nothing, not even
the record of an interrupted run) and prints one JSON object per line, newest run id first, at
most `N` runs (default 20). Each object has `run_id`, `state`, `mode`, `tier`, `head_sha`,
`dirty`, `started_at`, `finished_at`, `command_exit_code`, `counts` (null until a run is
complete) and `date_mark`.

With `--repo`, or inside a git work tree, `list`, `latest` and `--sha` with a full SHA read the
runs newest id first and stop at the answer. The run id does not say which repository a run is
of, so a repository with few or no recent runs is still searched far back. Outside a git work
tree without `--repo`, every run is read.

Unlike `latest`, it lists every state: `complete`, `unrunnable`, `timed_out`, `not_started`, and for a detached
run `running`, `interrupted` and `stopped`. A run dated later than now, or whose date cannot be read, is not
hidden: its `date_mark` is `future-dated` or `undatable` (else null), so a run that `latest`
skips can still be found by id. Scoping follows `report`: `--repo` names a repository (path,
name or remote URL); without it the list is scoped to the git repository of the current
directory, and refused (exit `78`) when that is none and several repositories are on record.
Exit `75` when there is no reports root or no matching run, `1` for a bad `--limit`.

## `test stop`

`clagentic-loadout test stop RUN_ID` ends a detached run that is still `running`, so a hung run
never needs a host-side kill. It takes a run id only (not `latest`, not a path).

- It ends the run's supervisor, and the test command's own process group. The command runs in a
  session of its own, so ending the supervisor's session alone would leave it running; the
  supervisor therefore records each command it starts in `command-process.json` in the run
  directory (pid, start ticks, boot id), and `stop` reaches the command only by that record. When
  the supervisor is alive and the record is absent or names a process that is no longer running
  (a prepare step that has exited), `stop` waits for a live record (within the 5 seconds below);
  if none appears, `stop` ends the supervisor, exits `78` and says the command
  could not be identified, rather than signalling a process it cannot verify. The supervisor is
  ended first, so it cannot record a result of its own, then the command's group, then `stop`
  waits (up to 5 seconds) for them to be gone. Each is ended with everything it started, found by
  parent links and by the sessions and groups those processes lead; a process that daemonised, so
  that it shares none of these with the tree, is not reached.
- Only a verified process is signalled: the supervisor by its recorded identity (pid, start ticks
  and boot id, so a reused pid is never the run), the command by the same identity check and by
  leading its own process group. Only the user that owns the run directory may stop it.
- The run then reads `stopped`: `result.json` carries `state: stopped`, `problem`, `finished_at`,
  `stopped_by` (the stopping user) and `stopped_at`, and `counts` is null. The run summary is
  printed to stdout and the exit is `0`. If the run finished by itself just before, that result
  stands and is printed.
- A [queued run](#what-a-running-or-interrupted-run-is-doing) has no command: its wait record shows no spawn was reached, so
  `stop` ends the supervisor, the run reads `stopped`, its scratch directory is removed, the run
  it waited on is untouched, and the exit is `0`. `stop` does not wait for a command record in
  that case.
- An `interrupted` run whose recorded command is still alive (the supervisor was killed, the
  command outlived it) has that command's process group ended, again only by the recorded
  identity and only when it leads its own group. The run stays `interrupted`: its record gains
  `surviving_command` (`pid`, `ended_by`, `ended_at`, `note`), its `processes` field is dropped,
  its scratch is removed, and the exit is `0`.
- Any other run that is not running (`complete`, `unrunnable`, `interrupted` with no live
  command, `timed_out`, `not_started` or `stopped`) is printed as it stands, nothing is changed or signalled,
  and the exit is `0`. `stop` is safe to repeat. A foreground run has no supervisor to stop; it
  ends with its caller.

| Code | Meaning |
|---|---|
| `0` | The run was stopped, or was not running; its summary was printed. |
| `1` | Usage error. |
| `74` | The processes were ended but the `stopped` record could not be written. |
| `76` | The run id is malformed, or no such run exists (a foreground run still in progress has no record to stop). |
| `78` | Refused: the run was started by another user, its processes were still running after being signalled, or its command was never recorded and so could not be identified (the supervisor was ended; the message gives the run's recorded phase, since a command spawned in the `starting` phase may still be running unseen). |

## Detached runs

A full suite can take longer than a caller is allowed to keep one command open. `--detach`
splits the run from the call:

```
clagentic-loadout test run full --detach --expect-head <sha>
clagentic-loadout test report <run-id> --wait 540
```

- `test run ... --detach` makes every check a foreground run makes, with the same exit codes
  (arguments, `--repo-root`, `--expect-repo`, `--expect-head`, the dirty-tree and commit
  record, the profile's command): nothing is started or recorded when one fails. It then starts
  a supervisor process in a new session, with no stdin and its output going to the run's
  `output.log`, so it keeps running when the caller exits or the caller's process group is
  killed. It prints one JSON object (`run_id`, `state: "running"`, `mode`, `tier`, `repo`,
  `head_sha`, `dirty`, `pid`, `started_at`, `run_dir`) and exits `0`. The run id is bound to
  the head and `dirty` recorded at that moment; a later [change to the tree](#concurrent-runs)
  turns `dirty` true in the finished record.
- The supervisor runs the command the way a foreground run does: the same per-run report
  directory, the same sampling of the command's user ids, the same report verification. A
  detached run is held to the report trust checks above, unchanged.
- The run's `provenance.json` gains a `process` object: the supervisor's pid, its start time
  (clock ticks since boot) and the boot id, plus the mode, tier, command and start time. A pid
  that has been reused, or the same pid after a reboot, is not the run. The run id keeps its
  grammar; its pid is the caller's, and `process.pid` is the supervisor's.
- Without `--detach`, the output and exit codes of `test run` are unchanged.

### Starting a detached supervisor in its own scope

`--detach` leaves the caller's process group but not its cgroup, so a kill of the cgroup the caller
lives in (a service stop or restart, a scope teardown, an out-of-memory group kill) ends the
supervisor and, with it, the run. A run killed that way leaves no result and reads `interrupted`;
`supervisor_placement` and `interrupt_evidence` (see
[what a running or interrupted run is doing](#what-a-running-or-interrupted-run-is-doing)) say where
it lived and when it was last alive.

An opt-in setting starts the supervisor in a transient scope of its own, outside that cgroup. It is
off by default, and a run without it starts exactly as before. Set `CLAGENTIC_LOADOUT_TEST_DETACH_SCOPE`
to `true`, or the user-level config key `test.detach_scope` (`~/.config/clagentic/loadout/config.yaml`);
the environment variable wins. A value that is not true or false (or `1`, `0`, `yes`, `no`, `on`,
`off`) is refused (exit `1`) with the value and its source named; nothing is run or recorded.

With the setting on, the supervisor is started once, and where is decided before it is. The record
claims no placement: `supervisor_placement.cgroup`, read from the supervisor itself, is the only
statement of where it ran.

- `systemd-run` not installed: the supervisor starts plain, in the caller's cgroup. A line on stderr
  says so, and the run's `process` record carries `detach_scope: {requested, source, via,
  reason: "systemd-run not installed"}`.
- `systemd-run` installed: the supervisor starts through `systemd-run --scope` (`--user --scope`
  unless the caller is root) and the record carries `detach_scope: {requested, source, via}`;
  `supervisor_placement.cgroup` names the scope when it took. If that one start fails (the command
  cannot be run, or exits nonzero before the supervisor has written any record in the run
  directory), the run ends `unrunnable` with systemd-run's exit code and the end of its output in
  `problem`, exit `73`. Nothing is retried and no plain supervisor is started in its place. A
  command that is still running with no record after ten seconds is not judged: the run goes on and
  its cgroup field shows where it is.

With the setting off the record carries no `detach_scope`, and the supervisor starts as it does
without the feature.

### States

`test report RUN_ID` reads one of seven states. `stopped` exists only for detached runs;
`running` and `interrupted` read for a foreground run by its own recorded process, and
`timed_out` and `not_started` can be a foreground run's too.

| State | Meaning |
|---|---|
| `running` | The run has no `result.json` and its recorded process (a detached run's supervisor, a foreground run's own process) is alive. `counts` is null. |
| `interrupted` | The run has no `result.json` and its recorded process is gone (killed, or the host restarted), or a foreground run was ended by a termination signal. `counts` is null, `problem` says so. |
| `timed_out` | The command passed the run's [timeout](#run-timeout) and was ended with its process tree. `counts` are zero, `problem` names the limit and where it came from. |
| `not_started` | The run's wait for a lock passed the configured [lock wait budget](#concurrent-runs), so no prepare step or command ran. `counts` are zero, `problem` says the tests were not run and names the scope and the seconds waited, `lock_wait` names the holders last seen. Never passing. |
| `stopped` | [`test stop`](#test-stop) ended the run. `counts` is null; `stopped_by` and `stopped_at` say who and when. |
| `complete` | As before. |
| `unrunnable` | As before. |

An interrupted read is written once as `result.json` (atomically), so every later read gives the
same answer, including its `finished_at`. It is written only into a run directory owned by the
reader. `interrupted` is terminal. The command a killed supervisor started may still be running
in its own session. The interrupted record says so (`processes`, below) and `test stop` ends
that command by its recorded identity; the state stays `interrupted`.

### What a running or interrupted run is doing

A `running` summary carries `phase`, `waiting_on` and `processes`; an `interrupted` one carries
`processes`. `test report` also prints a one-line text version of them on stderr.

- `phase`: `queued` while the run waits for a host slot or the checkout lock, `starting` after
  its locks are taken and before a command exists, `command` once the command record names a
  live process (the prepare step counts as a command), `finishing` once the command has ended
  and the supervisor is reading its report and recording the result.
- `waiting_on`: null unless queued; then `{scope, runs, holders, position, runs_ahead, since,
  waited_seconds}`: `position` is the run's place in the host queue (1 is next) and `runs_ahead`
  the run ids queued before it, both null outside the host slot wait and for a run that holds no
  place in the queue; they are gone once the run takes the slot. `scope`
  is `host` or `checkout`, `runs` the run ids that hold the lock (null when no live holder is
  recorded), `holders` each holder's `{run_id, repo, root, started_at}` (null when none is
  recorded; a holder of an older version has the run id alone), `since` when the run began to
  wait and `waited_seconds` how long that is as of the read. Reading it writes nothing.
- `processes`: `supervisor` is `{pid, alive}`. `command` is `{pid, alive, state}` (plus
  `group_alive` once a command is recorded). Before a command exists `pid` and `alive` are null
  and `state` is `not started` (queued) or `starting`. Once one is recorded `state` is `running`
  or `exited`. `alive` null means unknown: an interrupted run whose command record is missing
  or unreadable, or that was `starting` when it was killed, reads `unknown` and its scratch is
  kept.

A queued run is not a new state: it is `running` with `phase: queued`, so `--wait` and every
reader that waits while the state is `running` keep waiting. An interrupted run whose wait record
says `queued` and that has no command record never reached a spawn: its `processes.command.state`
is `not started` and its scratch is removed like any other confirmed-gone run's.

The supervisor writes `wait.json` in the run directory (`phase`, `scope`, `waiting_on`,
`queue_ahead`, `since`). A record it cannot write is named in the finished run's `record_problems`; a `queued`
record that cannot be replaced is removed, so a stale one never claims that no command exists.
The command record is written as before; a failed write there is named in `record_problems` too.

A `running` summary also carries `activity`, read from the size and modification time of the run's
own `output.log` and never from its content: `output_bytes`, `output_last_written_at` (ISO UTC) and
`seconds_since_output`. A reader tells a slow run from a stalled one by whether the first two move
between reads. `activity` is null when the log is absent or not a regular file, and finished runs
carry none. While a run waits for a lock or runs its prepare step the command has printed nothing,
so those phases read as silent.

Every run records, in the `process` object of its `provenance.json`, where its process lives:
`parent_pid`, `cgroup` (the process's path from `/proc/<pid>/cgroup`, the unified hierarchy
when the host has one) and `cgroup_unavailable`, null when the cgroup was read and the reason
when it was not (no `/proc`, as on a host that is not Linux); an unreadable value never fails the
run. For a detached run the process is its supervisor, read right after it starts, so
`parent_pid` is the caller. A summary of any run recorded this way carries them as
`supervisor_placement: {parent_pid, cgroup, cgroup_unavailable}`, while the run is `running` and
after it ends. A run recorded before this existed has no `supervisor_placement`.

The supervisor of a run rewrites `heartbeat.json` (`{at, pid}`) in the run directory every five
seconds while it lives. An `interrupted` summary, which an uncatchable kill (SIGKILL, an OOM or
cgroup kill) leaves with no result of its own, carries `interrupt_evidence`, written once with the
rest of the interrupted record:

- `supervisor_last_heartbeat_at`: the last time the supervisor was alive; the run died after it.
  Null when it never beat.
- `output_last_written_at`: the last write to `output.log`. The test command writes it and can
  outlive its supervisor, so it dates the death only when the command is gone too (see
  `processes`).
- `interrupt_first_read_at`: when the interrupt was first read. This is the record's
  `finished_at`, not the time of death: the run died between the last heartbeat and this time.

`test report` repeats the three on its stderr line for an interrupted run.

A run records the path of its own writable scratch directory (`loadout-run-*` under the temp
location) in `scratch.json` when it starts. The one-time interrupted write removes that directory
once the run's recorded command process is also gone (the command outlives a killed supervisor),
and records `scratch: {path, removed, problem}`. The path must be absolute, a real directory (not a
link) with the `loadout-run-` prefix, owned by the reader; a directory already gone counts as
removed. Otherwise `removed` is false and `problem` says why. A run that recorded no scratch has no
`scratch` field.

A scratch directory that nothing removed, whether or not anybody reads its run, is swept up later.
A test run, and a push verification before its first sandboxed check, first looks at the
`loadout-run-*` directories in the temp location and removes those that are all of: a real directory
(not a link) owned by the caller, unchanged itself for 24 hours, and used by no live process. A
process uses a directory when its working directory, root or an open file is in it, or its
environment or mount table names it. When the process table cannot be read, nothing is removed.

A directory is renamed to end in `.sweep` before it is emptied, and one so named is taken again
without waiting 24 hours. The sweep has a bound of 10 seconds of its own, outside the run's and the
check's timeout; deletion runs in a child process that ends at that bound, and what is left waits for
the next start. When there was something old or half deleted, one line says how many were removed and
how many kept, and why (`in use`, `time bound`, `could not be removed`, `processes cannot be
listed`): in the `scratch_sweep` field of a run record, or on standard error of a push.

Known limits of the sweep:

- A process that cannot be read keeps no directory by itself. One that uses a directory which no
  readable process uses, and which was unchanged for 24 hours, is not seen.
- A process in another PID namespace that shares the temp location is not seen.
- Nothing is swept on a host where no run or push verification starts.
- A sweep run as root also deletes what somebody moved into a leftover run folder.

`--summary` of a running, interrupted, timed-out or stopped run prints that state and exits `0`.
`--failing-ids`, `--failures`, `--collected-ids` and `--diff` of a running run exit `79` and name the state; of an
interrupted, timed-out or stopped run they exit `78`, like an unrunnable run. `latest` and `--sha`
are unchanged: they select finished runs, and an interrupted, timed-out or stopped run, which has
no result, is never selected by them, so what they pick does not depend on whether anyone has
read it yet. Read it by its run id.

### `--wait SECONDS`

`test report RUN_ID --wait SECONDS` re-reads the run about twice a second until it is terminal
(`complete`, `unrunnable`, `interrupted`, `timed_out`, `not_started` or `stopped`) or `SECONDS` have passed, then prints what it would
have printed without `--wait`. It exits `79` only when the run is still running at the end of
the wait; any other exit code is the one `test report` gives without `--wait`. `SECONDS` is a
number of zero or more, and is capped only by the caller; for an agent whose tool calls are
limited, use less than 600.

`test report latest --wait SECONDS`, without `--sha`, takes at the call the newest run of the
repository that is finished, running or queued, and prints `waiting for run <run-id>` on stderr.
It then follows that run by its id: a run that starts later changes nothing, and it is printed
however it ended, a queued run stopped before it started included. The limit covers the time in
the queue; when it passes, the state of the run waited for is printed with exit `79`, and the
line on stderr starts by saying it is still running. Somebody else's run in the same repository can be
the newest, so give the run id to wait for a particular run. Outside a git work tree without
`--repo`, finished, running and queued runs of more than one repository are refused (exit `78`).

### Agent recipe

```
clagentic-loadout test run full --detach --expect-head <sha>      # prints the run id, exits 0
clagentic-loadout test report <run-id> --wait 540                 # repeat while the exit code is 79
clagentic-loadout test report <run-id> --summary                  # state, counts, head_sha, dirty
```

No call is open for more than the `--wait` given. Repeat the second line until its exit code is
not `79`; `complete` with `failed: 0` and `dirty: false` at the expected `head_sha` is a passing
run. `interrupted`, `timed_out`, `not_started` and `stopped` mean the run must be started again. A hung run is
ended with `clagentic-loadout test stop <run-id>`; it also ends by itself at its timeout.

## The optional permission rule

`test report` is the one verb meant to run without an operator prompt, so the installer can
add a single allow rule for it to a Claude Code settings file. It is **off by default**:

```
scripts/install.sh --register-test-report-permission [--claude-settings-file FILE]
```

The installer is the only path that writes the rule: there is no `clagentic-loadout` verb or
subcommand for it. The installer calls an internal helper module in the installed environment
(`python -m clagentic_loadout.repo_test.permission`); it is not part of the interface.

The rule is exactly `Bash(clagentic-loadout test report *)`, added to `permissions.allow`.
Nothing else is changed: no other rule, no other key. The file is parsed as JSON and written
back with two-space indent, other contents preserved. Running it again changes nothing. A file
that is not a JSON object, whose `permissions` or `allow` has the wrong type, or that is a
symlink, is refused and left untouched, and the installer then fails.

The default settings file is `settings.json` in `$CLAUDE_CONFIG_DIR`, else `~/.claude`;
`CLAGENTIC_LOADOUT_CLAUDE_SETTINGS` or `--claude-settings-file` overrides it.
