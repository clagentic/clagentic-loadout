# Session profile: `loadout-session`

`loadout-session` builds one complete runtime settings layer for a role from the
user-level loadout config and starts the runtime with it. The layer turns the
runtime's native sandbox on, writes each credential path and each host in the two
places that need it from one list, pins the address of a listed host that lives on
this machine, adds the role's scratch directory with edit auto-accept, and allows each
configured MCP server by name. Roles are opaque keys: the verb names no agent, no
consumer and no deployment value; those arrive through config.

```sh
loadout-session layer  --role ROLE [--write]
loadout-session launch --role ROLE [--runtime COMMAND] [-- RUNTIME_ARGS...]
clagentic-loadout session layer|launch ...        # the same verbs through the umbrella
```

Nothing in this verb imports or calls another tool except the runtime command
`launch` execs. The layer is carried by the runtime's settings flag only: the verb has
no option that writes a user-level settings file or a file inside a repository.

## Configuration

The section lives only in the user-level file `~/.config/clagentic/loadout/config.yaml`
(the deployment tier). A repository's own `.clagentic/loadout/config.yaml` is never
read for it, so a cloned repository cannot widen a session's sandbox.

```yaml
session_profile:
  scratch_root: /srv/scratch/{role}     # required; must be absolute after {role} is replaced
  weaker_nested_sandbox: false          # default false
  runtime_command: claude               # default "claude"
  pin_same_host: true                   # default true
  default_mode: acceptEdits             # default "acceptEdits"
  hosts:                                # host or host:port, shared by every role
    - api.example.test:443
  credential_paths:                     # absolute paths, shared by every role
    - /etc/example/shared.env
  tool_only_paths:                      # absolute paths denied to the file tools only
    - /etc/example/tool-only.env
  mcp_servers:                          # server names, shared by every role
    - notes
  socket_commands:                      # argv prefixes of commands that need a local unix socket
    - sock-tool ipc
  roles:                                # per-role additions; the keys are opaque
    role-a:
      hosts: [git.example.test:443]
      credential_paths: [/etc/example/role-a.env]
      tool_only_paths: [/etc/example/role-a-tool-only.env]
      mcp_servers: [tickets]
      socket_commands: [other-tool]
      review_profiles: [reviewer]       # per role only; see "Review engines in a role layer"
```

Role lists are added to the shared lists, de-duplicated, order kept. A role with no
entry under `roles:` gets the shared lists and a note on stderr. A role key is never
checked against any roster; because it becomes the file name `<role>.json`, it must be a
plain token (letters, digits, `.`, `_`, `-`, starting with a letter or digit).

`default_mode` is the runtime permission mode the session starts in, written to
`permissions.defaultMode`. The default, `acceptEdits`, is the approved model's edit
auto-accept: the file tools edit inside the working and scratch directories without a
prompt while everything else still follows the deny rules. Set it when a deployment
wants a stricter or different start mode. The value is passed through as written; the
verb does not list the runtime's mode names, so the runtime judges an unknown name.

A value that is present but unusable (a relative scratch root, a non-boolean flag, an
empty `default_mode`, a list that is not a list) is a configuration error: the message names the key and the
value it resolved to, and the verb exits 114. A `credential_paths` or `tool_only_paths`
entry must be a canonical absolute path: a leading `/`, then one or more plain names
separated by single `/` (no empty part, `.` or `..`), with at most one trailing `/`
marking a directory. `/`, `//etc/x`, `/etc//x`, `/etc/./x`, `/etc/../x` and `/etc/x//`
are errors, because the deny rule rendered from them might never match the real file. An unrecognised key is reported on stderr
and ignored.

If there is no config file, no `session_profile` section, or a section without
`scratch_root`, the verb prints on stderr what is missing (the file path it read, the
section and each missing key), prints no layer, starts nothing, and exits 0.

## What `layer` emits

`layer --role ROLE` prints one JSON object. Every key below was measured against the
runtime; the right-hand column is what was observed.

| Key | Value | Measured |
|---|---|---|
| `sandbox.enabled` | `true` | Turns the native sandbox on for shell commands. |
| `sandbox.autoAllowBashIfSandboxed` | `true` | A sandboxed shell command runs without a prompt. The sandbox is the bound; there is no command allow list as a bound. The only `Bash` allow rules are the gate-store verbs below. |
| `sandbox.excludedCommands` | the gate-store verbs, each as `<command prefix> *`: `clagentic-loadout test run *`, `clagentic-loadout lint run *`, `clagentic-loadout build run *`, `clagentic-loadout push *`, `loadout-push *`, `loadout-review post *`, `loadout-review-post *` | The same list for every role. Measured: the `<prefix> *` and `<prefix>:*` spellings exclude the command; a bare prefix, or the first word alone, matched nothing and the verb ran inside the shell sandbox. These verbs run outside the shell sandbox and run the repository's own command inside a sandbox of their own ([below](#gate-store-verbs-and-the-child-sandbox)). |
| `sandbox.failIfUnavailable` | `true` | See [failIfUnavailable](#failifunavailable-as-measured). |
| `sandbox.enableWeakerNestedSandbox` | from config, default `false` | Needed on hosts where the sandbox itself runs inside a container; accepted as a documented setting. |
| `sandbox.network.allowedDomains` | every listed host exactly as written, then pinned address entries | The proxy admits only listed `host` or `host:port` targets. |
| `sandbox.filesystem.denyRead` | every credential path | Shell commands cannot read the path. |
| `permissions.defaultMode` | from `session_profile.default_mode`, default `acceptEdits` | With the default, the native file tools auto-accept edits inside the working directories and the additional directories. |
| `permissions.additionalDirectories` | `[<scratch_root with {role} replaced>]` | Clears the runtime's write wall around the role scratch root. `sandbox.filesystem.allowWrite` is not needed for it. |
| `permissions.allow` | `WebFetch(domain:<hostname>)` per host, `mcp__<server>` per server, then one `Bash(<verb> *)` rule per gate-store verb | The server-level form `mcp__<server>` allows every tool of that server without a prompt. An excluded verb is not auto-allowed by the sandbox, so each carries an exact-prefix rule. |
| `permissions.deny` | `Read(//<path>)` and `Edit(//<path>)` per credential path and per tool-only path | An absolute path takes the runtime's `//` form, for example `Read(//etc/example/shared.env)`. |

The sandbox bounds shell commands only. The native file and web tools are bounded by
permission rules. Each credential path and each host is therefore written twice from
one list, by one function each, so the sandbox key and the rule cannot differ:

- a credential path becomes a `denyRead` entry, a `Read(//path)` deny and an `Edit(//path)` deny;
- a host becomes an `allowedDomains` entry (as written) and a `WebFetch(domain:hostname)` allow (the hostname without its port).

### Gate-store verbs and the child sandbox

`test run`, `lint run`, `build run` and the verification inside `push` write a store a gate
reads (test reports, check reports, the push verdict record). Each runs the repository's own
declared command, which an agent can edit, so loadout splits the work:

- the verb itself runs outside the shell sandbox (`sandbox.excludedCommands` plus an exact-prefix
  `Bash` allow rule, the same for every role) and writes the record from fixed code;
- the repository's command runs inside a sandbox that loadout builds with the host's sandbox
  executable: the whole filesystem read-only (the host `/tmp` included, nothing hidden), one
  writable place (a fresh unlisted per-run directory, sticky mode `1733`, created under the host
  `TMPDIR` else `/tmp`, bound at its own host path and set as `TMPDIR`, so a command that drops to
  another user can still write; a write to any other absolute `/tmp` path fails read-only), a
  private process namespace, no network,
  and every `credential_paths` entry of this profile (shared and every role) hidden. The record
  step reads only the report in that subdirectory, with `O_NOFOLLOW`, after the command has
  ended, and parses the report itself.
  A role gets no write root on the gate stores or on the output root.

The reviewer verbs that write a store a gate reads are gate-store verbs too, by the same
mechanism and without a child sandbox (they run no repository command): `loadout-review post`
writes the review record and, through the review-post path, the verdict records;
`loadout-review-post` writes the verdict records. `loadout-review keep-evidence` is not
excluded: it copies the bytes of the files its caller names into the review-evidence store, which
the sandbox can read, so run outside the sandbox it would let a caller escape the sandbox's read
bound by naming a credential path. It stays inside the sandbox, and writes the store only where a
role layer grants a write root on it (the reviewer roles'). It binds its caller like `post`
(`--caller`, `--identity-dir`) and keeps evidence only for a comment on that caller's own review
records. `loadout-review stage-evidence` is not excluded either: it writes only a staged-evidence
directory beside the staged review body, which the sandbox can write, and `loadout-review post`
(already excluded) moves that set into the store under the comment it verifies, reading only
that computed directory. `loadout-review stage-inputs` is not excluded either: it is the one
step that reads the file paths a caller names (inside the sandbox), and `loadout-review post`
reads its input files only from the set it staged. An excluded command is not
rewritten with a shell prefix, so an exported `CLAGENTIC_IDENTITY_DIR` does not reach it; every
gate-store verb that binds a caller takes `--identity-dir PATH` (`loadout-push`,
`clagentic-loadout push`, `loadout-review post` and `loadout-review-post`) and binds with it as
it would with the variable. The prefixes match the
subcommand directly after the verb, as in `loadout-review post --caller <role> ...`; a
`--caller` placed before the subcommand, or the `clagentic-loadout pr-review` form, is not
excluded and stays inside the shell sandbox. `loadout-review run` (it runs the model) and the
read-only subcommands are not excluded.

What this does not do: the command can still write anything it likes into its temp
directory, read every file the caller can read except the masked paths, and, where the
repository declares it, use the network. A command that writes into the worktree, or needs a
tool installed at a path it cannot write, has to write under `TMPDIR` instead.

Host requirements. The sandbox executable is optional for a host that never runs these
verbs; where they run it is required, and they fail closed. It is looked up as `bwrap` in the
fixed tool search below, or as the name or path in the user-level config key
`sandbox.executable`; the caller's `PATH` is never consulted. Where it is not setuid it needs unprivileged
user namespaces. Before each run the verb starts a probe sandbox with the real flags and
checks that a write outside the output directory is refused. If the executable is absent, cannot
start a sandbox, or does not bound writes, the verb exits non-zero, writes no record, never
runs the command, and names the executable and the failed check (`test run` exit 73,
`lint run` and `build run` exit 120, push verification refuses the push). Output directories
live under `sandbox.output_root`, default `<user config root>/state/sandbox-runs`. Running
the verbs from inside another sandbox needs a host that lets the executable nest.

#### The unsandboxed part starts from a cleaned environment

The verb itself runs outside the shell sandbox, so what the caller's environment could make it
load is cut where loadout can cut it:

- **Fixed tool search.** The verb's own tools (the sandbox executable, `git`) are resolved from
  `/usr/local/bin`, `/usr/bin`, `/bin`, `/usr/local/sbin`, `/usr/sbin`, `/sbin`, in that order, or
  from the user-level key `sandbox.tool_dirs` (a list of absolute directories) when it is set.
  The caller's `PATH` is not used for these lookups.
- **Tool environment allow list.** Every subprocess the verb starts for itself (the sandbox
  executable, its start probe, `git`) gets only `HOME`, `LANG`, `LC_ALL`, `LC_CTYPE`, `LOGNAME`,
  `TMPDIR` and `USER` from the caller, and a `PATH` made of the tool search. No `LD_*`, `PYTHON*`,
  `BASH_ENV` or `ENV`. The repository command's own environment is the caller's (or the entry's
  allow list for push verification); it reaches the command only inside the sandbox, handed over
  with `--clearenv` and `--setenv`. Provenance `git` also runs with `core.fsmonitor=false`, since
  a repository can set a command there.
- **Isolated restart.** Started as its console script (`clagentic-loadout test|lint|build run`,
  `clagentic-loadout push`, `loadout-push`), the verb replaces itself with `python -I` on the same
  script, from the caller's environment without `LD_*`, `PYTHON*`, `GIT_*`, `BASH_ENV` and `ENV`:
  no user site, no `PYTHON*` variable honoured, no current directory on `sys.path`.

Residuals, measured on a real role-layer session (`claude -p --settings <layer>`), stated plainly:

- The restart runs after the first interpreter has started, so it cannot undo what that start
  already did: a `sitecustomize` found through `PYTHONPATH`, and a loader variable such as
  `LD_PRELOAD`, act before any loadout code runs. A console script whose installer writes `-I` into
  its shebang would close the first of these; the installers do not.
- **(a) Committed repository settings loaded by a later lane.** The runtime applies the `env` key
  of a project settings file, and a `SessionStart` hook that writes the runtime's env file, to the
  excluded verb's environment. With `PYTHONPATH` and `LD_PRELOAD` set that way in a fresh session,
  a planted `sitecustomize.py` and a library constructor both ran inside the unsandboxed verb. So a
  lane that loads a repository's committed settings can load whatever the repository's earlier
  author put there. Loadout does not block this.
- **(b) The card is the bound.** From inside a session, a Write or Edit to
  `<repo>/.claude/settings.json` or `settings.local.json` is a permission card (denied
  automatically with no approval surface), a shell redirect to them is refused read-only, and the
  runtime's env-file variable is not set in an agent shell command. The layer carries no deny
  rule for these files; the card is what stands between the agent and them.
- A command that starts with a variable assignment (`PYTHONPATH=… clagentic-loadout test run`)
  does not match the excluded-command or allow rules; the runtime denied it, and an `export` in an
  earlier call did not reach the verb.

The network is off unless the repository declares `network: true` (the `test` block, or a
`lint`, `build` or `push.verify` entry); the run record then names the widening.

### Commands that need a local socket

On runtimes whose sandbox refuses AF_UNIX socket creation (`socket()` fails with
`EPERM` whatever the path), a verb that talks to a local unix socket cannot run inside
the shell sandbox. `socket_commands` (shared and per role, optional) lists the argv
prefixes of such verbs. For each prefix the layer adds `<prefix> *` to
`sandbox.excludedCommands` and `Bash(<prefix> *)` to `permissions.allow`, after the
gate-store verbs, de-duplicated. With the key absent the layer is the one built without it.

```yaml
session_profile:
  socket_commands: [sock-tool ipc]      # becomes "sock-tool ipc *" and "Bash(sock-tool ipc *)"
  roles:
    role-a:
      socket_commands: [other-tool]
```

Each entry is a bare command name (never a path) optionally followed by plain words,
separated by single spaces. A wildcard, a shell metacharacter, a path as the first word,
an empty entry or a non-string is a configuration error (exit 114); the layer appends
the ` *` itself.

Cost, stated plainly: a listed verb runs outside the shell sandbox entirely. Its
filesystem and network bounds do not apply, and the `Bash` allow rule lets it run with
no prompt. List the narrowest prefix that reaches the socket, and only verbs whose own
behaviour you trust. Unlike the gate-store verbs, loadout wraps nothing around them.

### Tool-only paths

`tool_only_paths` (shared and per role, absolute) is a second credential list. Each
entry becomes a `Read(//<path>)` and an `Edit(//<path>)` deny rule and is never written
to `sandbox.filesystem.denyRead`. Use it for a file that a role's own credentialed
commands read from the sandboxed shell, and that the native file tools must not show.

Scope, stated plainly:

- A tool-only path is readable by any sandboxed shell command. Only the native file
  tools are denied.
- Under a permission hook that admits a file-tool call without the runtime's own path
  check, nothing bounds a tool-only path.
- A path listed in both `credential_paths` and `tool_only_paths` keeps both bounds, once
  each, and the verb prints a warning on stderr naming it.
- An entry ending in `/` is a directory. Its rules render in both forms, for example
  `Read(//etc/example/dir)` and `Read(//etc/example/dir/**)` (and the same for `Edit`).
  A `credential_paths` directory goes to `denyRead` as written. Which of the two rule
  forms the runtime applies to a file under the directory is not yet measured; both
  are emitted until it is.
- Both lists render their rules through one function, so moving a path between them
  changes only whether it appears in `denyRead`.

A built layer for a synthetic role:

```json
{
  "sandbox": {
    "enabled": true,
    "autoAllowBashIfSandboxed": true,
    "failIfUnavailable": true,
    "enableWeakerNestedSandbox": false,
    "network": {
      "allowedDomains": ["api.example.test:443", "git.example.test:443", "192.0.2.10:443"]
    },
    "filesystem": {
      "denyRead": ["/etc/example/shared.env", "/etc/example/role-a.env"]
    }
  },
  "permissions": {
    "defaultMode": "acceptEdits",
    "additionalDirectories": ["/srv/scratch/role-a"],
    "allow": [
      "WebFetch(domain:api.example.test)",
      "WebFetch(domain:git.example.test)",
      "mcp__notes",
      "mcp__tickets"
    ],
    "deny": [
      "Read(//etc/example/shared.env)",
      "Edit(//etc/example/shared.env)",
      "Read(//etc/example/role-a.env)",
      "Edit(//etc/example/role-a.env)"
    ]
  }
}
```

## Review engines in a role layer

A role that runs `loadout-review` inside the sandbox needs each configured review
engine (carrier and fallback) to reach its model host and write its state home. Both
come from the user-level review profile, never from code:

```yaml
review:
  profiles:
    reviewer:
      carrier: ["my-review-cli"]
      carrier_hosts: [review.example.com:443]     # host or host:port
      carrier_state_roots: [/srv/my-review-cli]   # absolute directories
      fallback: ["my-other-cli"]
      fallback_hosts: [other.example.com:443]
      fallback_state_roots: [/srv/my-other-cli]
session_profile:
  roles:
    lane-role:
      review_profiles: [reviewer]   # optional; unset grants no engine access
```

- `roles.<role>.review_profiles` lists the review profiles whose engines the role's layer
  carries. Only an explicit list grants engine access: unset or `[]` carries none, with
  no warning, even when a review profile with the role's name exists. A role with no
  listed review profile gets a layer identical to the one built without this feature.
- The declared hosts join `sandbox.network.allowedDomains` and the matching
  `WebFetch(domain:<hostname>)` allow through the same path as `hosts`, including the
  same-host pin. The declared roots join `permissions.additionalDirectories`.
- An engine that declares no hosts or no state roots yields a warning on stderr naming
  the profile and the engine; no host is guessed. A listed profile that is not defined
  also warns.
- Side-traffic hosts an engine may contact stay out unless the profile lists them.
- The four keys are user-level only. A repo-level value is ignored with a warning.
- When an engine still fails on a sandbox refusal, `loadout-review run` names the refused
  path or host on the chunk's stage line (`refused_path`, `refused_host`); see
  [verbs.md](verbs.md).

## Writing and launching

Without `--write`, `layer` writes nothing. With `--write` it writes the layer to
`~/.clagentic/loadout/session/<role>.json` (the runtime dir is created mode 0700, the
file is mode 0600 and replaced atomically) and prints only that absolute path. The same
file serves both launch forms:

```sh
# 1. loadout launches the runtime
loadout-session launch --role role-a -- --resume

# 2. any launcher that takes a settings file: the runtime itself, or an optional
#    console's open-session command
claude --settings "$(loadout-session layer --role role-a --write)"
```

`launch` builds and writes the layer exactly as `layer --write` does, then execs
`<runtime> --settings <path> <runtime args>`. The runtime command is `claude` unless
`session_profile.runtime_command` or `--runtime` says otherwise (the flag wins). A
command that is not on PATH exits 115 with a message naming the command and where it
came from (the flag, the config value or the default). `clagentic: console` is an
optional second launch path only; nothing here depends on it.

### Launching from an install channel

`launch --channel NAME [--data-dir DIR]` runs the runtime with the channel's console
scripts first on PATH, so a session, its subagents and a resumed session resolve
`clagentic-loadout` to that channel's build. The exec carries an explicit environment:
every variable is passed unchanged except PATH, which becomes
`<data dir>/channels/NAME/bin` followed by the PATH the launcher had.

- The data dir resolves as `scripts/install.sh` resolves it: `--data-dir`, else
  `CLAGENTIC_LOADOUT_HOME`, else `$HOME/.local/share/clagentic/loadout`. A relative value
  is made absolute against the launcher's working directory, so the PATH entry survives a
  later change of directory.
- The name follows the install channel rule (letters, digits, `_` and `-`, starting with
  a letter or digit). `--channel live` prepends nothing, since `live` is the default bin dir.
- A bin dir that does not exist, or has no executable `clagentic-loadout` (one that PATH lookup finds in that
  directory), is a launcher usage failure:
  stderr names the resolved path and the reason, nothing is started, no layer file is written, and the
  exit code is 115. An invalid or empty name exits 1.
- Without `--channel`, argv and environment are exactly as before, and the `update.channel`
  config key is never read by `launch`.

The settings file carries the sandbox block and the additional directories into the
session, a spawned agent and a resumed session alike, the same as the flag does on the
command line. A bare by-name start of an agent is an ordinary session: its permissions,
hooks and servers come from settings, never from the agent definition, so only a session
started with the settings flag wears this layer.

## failIfUnavailable as measured

With `sandbox.failIfUnavailable` set to `true` and a sandbox that cannot start, the
session still starts. Every sandboxed command then fails at the sandbox (it fails
closed). A request to run a command outside the sandbox raises a permission prompt and
never runs silently. The layer sets the key because the approved model requires it; it
does not make the session refuse to start.

## Same-host address pin as measured

A listed `host:port` that resolves to an address this machine owns also gets an
`<address>:<port>` entry in `allowedDomains`, generated at build from resolution (never
read from config, never hardcoded), de-duplicated, and rebuilt on every `layer` or
`launch`. Rules:

- a listed host without a port that resolves to this machine gets no address entry and a
  warning, because an address entry without a port would admit every port;
- a host that does not resolve is kept by name with a warning;
- a wildcard entry is kept as written and never resolved;
- with `session_profile.pin_same_host: false` no address entry is emitted and nothing is
  resolved, read or written, so a listed same-host service is refused inside the sandbox.

### Pin record

Resolution and the bind test answer differently inside a sandbox's own network namespace,
which holds only loopback. So the pins do not depend on where the build runs:

- A build that can see this machine's addresses (its namespace has a non-loopback
  interface; loopback is judged by interface name, `lo`, `lo0`, ...) computes the pins as
  above and records them in `pins.json` under the state root `session-pins` (environment
  variable `CLAGENTIC_LOADOUT_SESSION_PINS_DIR`, then user config `session_pins.dir`, then
  `<user config root>/state/session-pins`). The file maps each listed `host:port` entry to
  its address entries; a visible build replaces the entries of the hosts it computed and
  keeps the rest. It holds addresses, no secret, and is written atomically at mode 0644. A
  write that fails is a warning; the emitted layer and the exit code do not change.
- A build that cannot see them neither resolves nor binds. It takes each listed host's
  pins from the record and warns, naming the record it read. A listed host with no record
  entry gets no pin and a warning that the pin could not be computed in this network
  namespace and no record exists.

The installer or any unsandboxed `layer` run writes the record; run one after changing the
host list so a sandboxed regenerate reads current pins.

Scope of the pin, measured on one runtime version with three runs:

- The pinned `<address>:<port>` entry admits every service this machine serves on that
  address and port, not only the listed hostnames, to any command that connects to the
  address literal through the sandbox proxy and names another service in TLS SNI or the
  Host header. The proxy filters on the CONNECT target, never on SNI or Host.
- Another service addressed by its own hostname is still refused unless it is listed,
  even when it is pinned to the same address.
- Other ports on the address are not admitted, with or without the entry.
- A plain request to the address that ignores the proxy environment dials directly and
  fails at connect.

The layer still pins the entry, because without it a listed same-host service is
refused. Whether that scope is acceptable is the deployment's decision; set
`pin_same_host: false` to refuse the pin.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | ok, including the missing-config report |
| 1 | usage error |
| 114 | a `session_profile` value is malformed |
| 115 | the runtime command is not on PATH, or the `--channel` bin dir has no executable `clagentic-loadout` |
| 116 | the layer could not be written |
| 117 | the runtime could not be started |
