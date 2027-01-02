#!/usr/bin/env sh
# install.sh — parameterized installer for clagentic-loadout.
#
# Installs the clagentic_loadout package (from a local checkout, an sdist/
# wheel, or PyPI once published) and makes its console_scripts
# (clagentic-loadout, loadout-poll-wait, loadout-scoped-test-wait,
# loadout-release-dispatch, loadout-release-detect, loadout-git-host-api,
# loadout-review-post, loadout-push, loadout-merge,
# loadout-provision-allowlist) resolvable on PATH for
# whatever environment invokes it next -- interactively, or an agent-spawn
# environment that starts a fresh, non-interactive shell per invocation.
#
# This is the generalization of an earlier one-off /usr/local/bin symlink
# fix: instead of a single hand-maintained symlink for one binary in
# one deployment, this script (a) picks the best available installer
# (pipx > uv > pip --user > venv, in that preference order -- see
# _detect_installer below for why), (b) installs the package through it, and
# (c) verifies + repairs PATH visibility for the resulting console_scripts
# directory, so a subsequent PATH-prepend workaround step in a calling
# harness's own spawn script becomes unnecessary.
#
# The venv tier exists for PEP 668 "externally-managed-environment"
# systems (stock Debian/Ubuntu Python) where neither pipx nor uv is present:
# a bare `pip install --user` is refused there, so this script falls through
# to a self-managed venv under the resolved data dir, then symlinks its
# console_scripts out into a PATH directory. This NEVER passes
# --break-system-packages -- that flag defeats the protection PEP 668 exists
# to provide and is not offered as a default anywhere in this script.
#
# Build source: a non-editable install whose source is the top level of a git
# work tree with a resolvable HEAD builds from a clean export of HEAD (git archive,
# extracted into a fresh directory under TMPDIR and removed on exit), in every
# tier -- never from the checkout in place, so untracked or ignored files (build/,
# *.egg-info, stray bytecode) and uncommitted edits cannot reach the release. A
# checkout with uncommitted changes is still built from HEAD, and says so on stderr.
# --editable runs the checkout itself, and a source without a usable git top level
# is built in place, as before; both are reported.
#
# Venv tier layout (atomic switch): every release is installed into its own
# venv, DATA_DIR/venvs/<id> (id = the first 12 characters of the exported commit
# sha, with no nonce since the content is a function of the commit alone; an
# editable install of a dirty tree adds a timestamp-pid and every editable id a
# "-e" suffix; a timestamp-pid for a source that is not a git top level). Only after the new venv passes verification (every console
# script exits 0 on --help; not --version, which two verbs spell --cli-version)
# is DATA_DIR/venv -- a symlink to the live
# release -- repointed at it with a single rename(2). The --bin-dir
# console-script symlinks target DATA_DIR/venv/bin/<name>, so they never change
# and a verb being executed while an install runs sees either the old release
# or the new one, never a half-written one. A failed build or verification leaves
# the live venv untouched (exit 3).
#
# Pruning: processes may still run from a release that was replaced, so a release
# nothing points at stays for 24 hours, counted from the install or promotion
# that first found it unused (noted in the file clagentic-loadout-unused-since in
# its folder). It is not removed by itself: a later install or promotion that
# switches a link removes it. A call that runs longer than 24 hours after its
# release was replaced can still lose its files.
#
# Source commit record: each venv-tier release also gets a small file,
# clagentic-loadout-source-commit, in its venv root holding commit=<full sha or
# unknown> and dirty=<true|false|unknown>; `clagentic-loadout --source-commit`
# prints it. See _record_source_commit below.
#
# Channels (venv tier): the layout above has one channel, "live". With
# --channel NAME (any other name) the release is built and verified exactly as
# above, then DATA_DIR/venv-NAME is atomically pointed at it and its console
# scripts are linked into DATA_DIR/channels/NAME/bin (the links target
# DATA_DIR/venv-NAME/bin). DATA_DIR/venv and the --bin-dir links are not touched,
# so every process launched from the live release keeps running it. A process
# follows a channel only by having that channel's bin dir on its PATH.
# --promote NAME builds nothing: it repoints DATA_DIR/venv at channel NAME's
# current release (the same atomic switch; the replaced live release is kept as
# previous) and records nothing about any build -- naming the build that passed
# on the channel is the caller's. The live release, the previous live release
# (recorded in DATA_DIR/previous-live) and every channel's current release are
# pointed at and never pruned. Skill install, config seeding and the permission rule copy from the
# source checkout, so a live install runs them and a channel install or a
# promotion (binaries only) does not. To refresh them after a promotion, run a
# live install (no --channel, no --promote) from a checkout at the promoted
# commit: it reuses that release, so nothing is rebuilt, and runs them.
#
# One-time migration: an install that predates this layout has a real
# DIRECTORY at DATA_DIR/venv, and a symlink cannot be renamed over a non-empty
# directory. The first install after upgrading therefore moves the old
# directory aside (into DATA_DIR/venvs/) and renames the symlink in, two
# renames back to back, with a short window in which DATA_DIR/venv does not
# exist. Run that first install while no loadout verb is executing; every
# later install is atomic.
#
# No operator hostnames, no absolute /workspace paths, no lore references —
# runnable by anyone against any checkout or published distribution.
#
# Usage:
#   scripts/install.sh                     # install this checkout (editable
#                                           # if PIP_EDITABLE=1, else a normal
#                                           # build) via the best available
#                                           # installer
#   scripts/install.sh --source <path>     # install from a different sdist/
#                                           # wheel/checkout path
#   scripts/install.sh --installer pipx    # force a specific installer
#                                           # (pipx|uv|pip|venv)
#   scripts/install.sh --editable          # editable/dev install (pip/venv
#                                           # only; pipx/uv passthrough via
#                                           # their own --editable flag where
#                                           # supported)
#   scripts/install.sh --path-dir <dir>    # candidate console_scripts bin dir
#                                           # to verify/append to PATH,
#                                           # instead of each installer's own
#                                           # default (repeatable)
#   scripts/install.sh --data-dir <dir>    # base dir for the self-managed
#                                           # venv tier (default:
#                                           # ~/.local/share/clagentic/loadout,
#                                           # override via
#                                           # CLAGENTIC_LOADOUT_HOME)
#   scripts/install.sh --bin-dir <dir>     # symlink-target bin dir for the
#                                           # venv tier's console_scripts
#                                           # (default: ~/.local/bin, override
#                                           # via CLAGENTIC_LOADOUT_BIN_DIR)
#   scripts/install.sh --git-host-base-url <url>
#                                           # seed ~/.config/clagentic/loadout/
#                                           # config.yaml's git_host.base_url
#                                           # key (the value
#                                           # transport.git_host_api's
#                                           # _resolve_git_host_base config-
#                                           # file tier reads) so no
#                                           # deployment has to hand-export a
#                                           # base-URL env var. See
#                                           # "Git-host config seeding" below.
#   scripts/install.sh --groups-file <path>
#                                           # seed the user-level config.yaml's
#                                           # rules.groups_file key, the
#                                           # setting loadout-rules, profile
#                                           # brief and spec creation read to
#                                           # find the group rules file. See
#                                           # "Groups-file config seeding"
#                                           # below.
#   scripts/install.sh --consumers-file <path>
#                                           # seed rules.consumers_file the
#                                           # same way as --groups-file.
#   scripts/install.sh --skills-dir <dir>  # target dir for the global
#                                           # .claude/skills/-style skill
#                                           # install (default:
#                                           # ~/.claude/skills, override via
#                                           # CLAGENTIC_LOADOUT_SKILLS_DIR).
#                                           # See "Skill install" below.
#   scripts/install.sh --no-seed-config    # skip the user config.yaml seeding
#                                           # entirely, and (venv tier) keep
#                                           # the pip cache inside --data-dir,
#                                           # so with --installer venv plus
#                                           # --data-dir/--bin-dir/--skills-dir
#                                           # nothing is written outside those
#                                           # dirs and TMPDIR. See "Git-host
#                                           # config seeding" below.
#   scripts/install.sh --register-test-report-permission
#                                           # OPT-IN: add exactly one allow rule,
#                                           # Bash(clagentic-loadout test report *),
#                                           # to a Claude Code settings file so
#                                           # the read-only `test report` verb
#                                           # runs without a prompt. Off by
#                                           # default. See "Permission rule"
#                                           # below.
#   scripts/install.sh --claude-settings-file <file>
#                                           # settings file for the step above
#                                           # (default: settings.json in
#                                           # $CLAUDE_CONFIG_DIR, else
#                                           # ~/.claude; override via
#                                           # CLAGENTIC_LOADOUT_CLAUDE_SETTINGS)
#   scripts/install.sh --channel NAME      # venv tier: install to channel NAME
#                                           # instead of live (default: live;
#                                           # override via
#                                           # CLAGENTIC_LOADOUT_INSTALL_CHANNEL)
#   scripts/install.sh --promote NAME      # venv tier: make channel NAME's
#                                           # current release the live release;
#                                           # builds nothing
#   scripts/install.sh --dry-run           # print the resolved plan, install
#                                           # nothing
#   scripts/install.sh --print-plan        # venv tier: print data_dir, bin_dir,
#                                           # release_id, current_release as
#                                           # key=value lines, write nothing
#   scripts/install.sh --help
#
# Exit codes:
#   0   installed (or --dry-run printed the plan) successfully
#   1   usage error (bad flag, unreadable --source path, HOME empty/unset
#       with no compensating override)
#   2   no supported installer found on this system (no pipx, uv, pip3/pip,
#       or a working python3 -m venv for the terminal fallback)
#   3   the underlying installer command failed
#
# Environment overrides (all optional):
#   CLAGENTIC_LOADOUT_INSTALLER       same as --installer
#   CLAGENTIC_LOADOUT_SOURCE          same as --source
#   CLAGENTIC_LOADOUT_HOME            same as --data-dir (venv tier base dir)
#   CLAGENTIC_LOADOUT_BIN_DIR         same as --bin-dir (venv tier
#                                     symlink-target bin dir)
#   CLAGENTIC_LOADOUT_GIT_HOST_BASE_URL
#                                     same as --git-host-base-url
#   CLAGENTIC_LOADOUT_SKILLS_DIR      same as --skills-dir
#   CLAGENTIC_LOADOUT_NO_SEED_CONFIG=1
#                                     same as --no-seed-config
#   CLAGENTIC_LOADOUT_REGISTER_TEST_REPORT_PERMISSION=1
#                                     same as --register-test-report-permission
#   CLAGENTIC_LOADOUT_CLAUDE_SETTINGS same as --claude-settings-file
#   CLAGENTIC_LOADOUT_INSTALL_CHANNEL same as --channel
#   PIP_EDITABLE=1                  same as --editable, for the pip/venv
#                                     fallback paths
#
# Permission rule (opt-in):
#   `clagentic-loadout test report` only reads recorded test runs by run id, so
#   it is safe to allow unprompted. With --register-test-report-permission this
#   installer runs its internal helper (python -m
#   clagentic_loadout.repo_test.permission; not a clagentic-loadout subcommand), which adds the
#   single rule Bash(clagentic-loadout test report *) to permissions.allow in the
#   settings file and changes nothing else (the file is re-written as JSON with
#   two-space indent). It is idempotent, refuses a settings file that is not a
#   JSON object or is a symlink, and never runs unless asked for.
#
# Skill install:
#   This installer also copies this repo's global, LLM-invocable skills
#   (currently: loadout-init, .claude/skills/loadout-init/) out to a
#   HOME-derived skills directory -- default ~/.claude/skills/<skill-name>/,
#   mirroring the same "console_scripts land on PATH" guarantee this script
#   already makes for the Python entry points, applied to skill discovery
#   instead of executable discovery. --skills-dir/CLAGENTIC_LOADOUT_SKILLS_DIR
#   overrides the target dir (e.g. a project-level .claude/skills/ instead of
#   the global one). Idempotent: re-running overwrites only files this
#   installer itself owns (a straight directory copy per skill, mirroring the
#   venv tier's own "re-running installs into the SAME target" contract) --
#   never merges with or deletes unrelated content the target dir might
#   already hold for a different skill. Skipped entirely when HOME is empty/
#   unset and no --skills-dir/CLAGENTIC_LOADOUT_SKILLS_DIR override is given
#   (same empty-HOME fail-fast discipline as every other HOME-derived default
#   in this script, but soft here -- a caller uninterested in skill install at
#   all is not blocked from installing the console_scripts).
#
# Git-host config seeding:
#   This installer seeds ~/.config/clagentic/loadout/config.yaml's
#   `forgejo: base_url:` key -- the config-file tier
#   transport.git_host_api._resolve_git_host_base reads as its lowest-priority
#   non-placeholder source (see docs/integration.md). This is the RELEASED
#   mechanism for supplying a git-host base URL: install once, and no
#   deployment or spawn env has to hand-export an env var.
#
#   --git-host-base-url URL (or CLAGENTIC_LOADOUT_GIT_HOST_BASE_URL) supplies
#   the value explicitly. No hardcoded operator host is ever baked into this
#   script (CLAUDE.md rule 1) -- if neither is given, a clearly-commented
#   TEMPLATE entry is written for the user to fill in, never a dead
#   localhost and never a baked URL.
#
#   --no-seed-config (or CLAGENTIC_LOADOUT_NO_SEED_CONFIG=1) skips this step
#   entirely, for an install that must write nothing under HOME. The default
#   is unchanged: seeding runs.
#
#   Idempotent: the config dir/file are created if absent (mode 700/600 --
#   this file can carry deployment-identifying config even though this
#   particular key is not a secret). An EXISTING git_host.base_url that is
#   not the commented-out template is NEVER overwritten without an explicit
#   --git-host-base-url this run -- a prior real value always wins over a
#   silent template re-write.

# Groups-file config seeding:
#   --groups-file PATH writes `rules: groups_file: PATH` into the same
#   ~/.config/clagentic/loadout/config.yaml (same dir/file modes, same symlink
#   refusal, same soft skip on an empty HOME) -- the lowest-priority tier
#   rules.groups.resolve_groups_location reads, after --groups-file and
#   CLAGENTIC_LOADOUT_GROUPS_FILE. A value passed this run replaces any prior
#   rules.groups_file; without the option an existing value is left alone and
#   no rules section is written. Every other key and section is preserved.
#   PATH is a deployment value supplied by the caller; nothing is baked in.
#   A PATH that is missing or unreadable at install time is still written,
#   with one stderr notice -- the install never refuses over it. Skipped by
#   --no-seed-config.
#   --consumers-file PATH seeds `rules: consumers_file: PATH` the same way
#   (shared helper, same replace/preserve/missing-path behaviour); both flags
#   together land under one rules: section. A rules: line carrying a trailing
#   comment or an empty inline map is treated as the block header, never
#   duplicated.

set -eu

PROG="install.sh"
EXIT_OK=0
EXIT_USAGE=1
EXIT_NO_INSTALLER=2
EXIT_INSTALL_FAILED=3

SOURCE_PATH=""
INSTALLER_OVERRIDE=""
EDITABLE=0
DRY_RUN=0
PRINT_PLAN=0
# Additional bin dirs the caller wants checked/reported for PATH visibility,
# on top of whatever the chosen installer's own default target is. Space-
# separated accumulation (POSIX sh has no arrays); repeatable --path-dir.
EXTRA_PATH_DIRS=""
# Base dir for the self-managed venv tier. Only consulted when the
# venv installer is selected; overridable via --data-dir or
# CLAGENTIC_LOADOUT_HOME.
DATA_DIR=""
# Symlink-target bin dir for the venv tier's console_scripts. Only
# consulted when the venv installer is selected; overridable via --bin-dir or
# CLAGENTIC_LOADOUT_BIN_DIR. Mirrors PIPX_BIN_DIR/UV_TOOL_BIN_DIR, which the
# pipx/uv tiers already had -- the venv tier had no equivalent override for
# its own HOME-derived symlink-target dir until this fix.
BIN_DIR=""
# Git-host base URL to seed into config.yaml's git_host.base_url key.
# Overridable via --git-host-base-url or
# CLAGENTIC_LOADOUT_GIT_HOST_BASE_URL. Empty means "write the commented
# template instead" -- see _seed_git_host_config below. Never a hardcoded
# operator host (CLAUDE.md rule 1).
GIT_HOST_BASE_URL=""
# Groups file path to seed into config.yaml's rules.groups_file key. Set only
# via --groups-file; empty means "leave rules.groups_file alone".
GROUPS_FILE=""
# Consumer-map path to seed into rules.consumers_file. Set only via
# --consumers-file; empty means "leave rules.consumers_file alone".
CONSUMERS_FILE=""
# Target dir for the global skill install. Overridable via
# --skills-dir or CLAGENTIC_LOADOUT_SKILLS_DIR. Empty means the HOME-derived
# default, ~/.claude/skills -- see _install_skills below. Never a hardcoded
# operator path (CLAUDE.md rule 1).
SKILLS_DIR=""
# 1 skips _seed_git_host_config and keeps the venv tier's pip cache inside
# DATA_DIR. Overridable via --no-seed-config or
# CLAGENTIC_LOADOUT_NO_SEED_CONFIG=1; default 0 leaves behavior unchanged.
NO_SEED_CONFIG=0
# 1 runs the permission-rule helper after the install. Opt-in
# only; see "Permission rule" in the header.
REGISTER_TEST_REPORT_PERMISSION=0
# Settings file the opt-in step updates. Empty means the verb's own default.
CLAUDE_SETTINGS_FILE=""
# Release channel for the venv tier: "live" (today's behaviour) or a name that
# gets its own DATA_DIR/venv-NAME link and bin dir. --channel or
# CLAGENTIC_LOADOUT_INSTALL_CHANNEL; empty resolves to live below.
CHANNEL=""
# Channel whose current release becomes the live release (--promote); empty is
# an ordinary install.
PROMOTE_CHANNEL=""
# 1 once --channel / --promote was passed, so a value that trims to empty is
# reported instead of reading as "not given".
CHANNEL_FLAG_GIVEN=0
PROMOTE_FLAG_GIVEN=0

_usage() {
    cat <<'EOF'
Usage: install.sh [OPTIONS]

Options:
  --source PATH        Install from this sdist/wheel/checkout path instead of
                        the checkout install.sh itself lives in.
  --installer NAME      Force a specific installer: pipx, uv, pip, or venv.
                        Default: auto-detect, preferring pipx, then uv, then
                        pip --user, then a self-managed venv (the last-resort
                        tier for PEP 668 externally-managed environments with
                        no pipx/uv).
  --editable            Editable/dev install where the chosen installer
                        supports it (pip/venv: -e; pipx/uv: passed through as
                        their own editable-install flag).
  --path-dir DIR         An additional console-script directory to verify/
                        report for PATH visibility (repeatable).
  --data-dir DIR         Base dir for the self-managed venv tier (default:
                        ~/.local/share/clagentic/loadout, override via
                        CLAGENTIC_LOADOUT_HOME). Ignored by the other tiers.
  --bin-dir DIR          Symlink-target bin dir for the self-managed venv
                        tier's console_scripts (default: ~/.local/bin,
                        override via CLAGENTIC_LOADOUT_BIN_DIR). Ignored by
                        the other tiers (pipx/uv have their own
                        PIPX_BIN_DIR/UV_TOOL_BIN_DIR).
  --git-host-base-url URL
                        Seed ~/.config/clagentic/loadout/config.yaml's
                        git_host.base_url key (override via
                        CLAGENTIC_LOADOUT_GIT_HOST_BASE_URL). Never
                        overwrites an existing real value without this flag
                        being passed again. Omit to write a commented
                        template instead of a value.
  --groups-file PATH     Seed ~/.config/clagentic/loadout/config.yaml's
                        rules.groups_file key with PATH, replacing any prior
                        value. Without this option an existing value is left
                        untouched. A PATH that does not exist yet is still
                        written, with a notice on stderr. Skipped by
                        --no-seed-config.
  --consumers-file PATH  Seed ~/.config/clagentic/loadout/config.yaml's
                        rules.consumers_file key with PATH, exactly as
                        --groups-file seeds rules.groups_file: it replaces any
                        prior value, leaves every other key alone, and a PATH
                        that does not exist yet is still written, with a
                        notice on stderr. Skipped by --no-seed-config.
  --skills-dir DIR      Target dir for this repo's global .claude/skills/
                        install (default: ~/.claude/skills, override via
                        CLAGENTIC_LOADOUT_SKILLS_DIR). Each shipped skill is
                        copied to <dir>/<skill-name>/, overwriting only that
                        skill's own subdirectory.
  --no-seed-config       Do not seed ~/.config/clagentic/loadout/config.yaml
                        (override via CLAGENTIC_LOADOUT_NO_SEED_CONFIG=1) and,
                        on the venv tier, keep pip's cache under --data-dir.
                        With --installer venv and --data-dir/--bin-dir/
                        --skills-dir, nothing is written outside those dirs
                        and TMPDIR.
  --register-test-report-permission
                        Opt-in: add the single allow rule
                        Bash(clagentic-loadout test report *) to a Claude Code
                        settings file (override via
                        CLAGENTIC_LOADOUT_REGISTER_TEST_REPORT_PERMISSION=1).
                        Nothing else in that file is changed. Off by default.
  --claude-settings-file FILE
                        Settings file for the step above (default:
                        settings.json in $CLAUDE_CONFIG_DIR, else ~/.claude;
                        override via CLAGENTIC_LOADOUT_CLAUDE_SETTINGS).
  --channel NAME        Venv tier: install to release channel NAME instead of
                        the live release (default: live; override via
                        CLAGENTIC_LOADOUT_INSTALL_CHANNEL). The live venv and
                        --bin-dir links stay as they are; the channel's
                        console scripts are linked into
                        <data dir>/channels/NAME/bin. Skill install, config
                        seeding and the permission rule are skipped (a live
                        install runs them). Other tiers ignore it and say so.
  --promote NAME        Venv tier: repoint the live venv at channel NAME's
                        current release. Switches binaries only: builds
                        nothing and runs no skill install, config seeding or
                        permission rule. To refresh those, run a live install
                        from a checkout at the promoted commit; it reuses the
                        release. The replaced live release is kept as previous.
  --dry-run              Print the resolved installer + command, install
                        nothing.
  --print-plan           Venv tier only: print the resolved data_dir, bin_dir,
                        release_id and current_release as key=value lines on
                        stdout and exit without writing anything. Used by
                        `clagentic-loadout update`.
  -h, --help            Show this help and exit.
  --version              Show this script's own version marker and exit.

A non-editable install of a git checkout (the top level of a work tree with a
commit) builds from a clean export of HEAD, never from the checkout in place:
uncommitted changes and untracked or ignored files are not in the release, and
the install says so. Its release id is the 12-character commit sha.

The venv tier records the full source commit and a dirty flag in each release
(never in the source checkout); read it with `clagentic-loadout --source-commit`.
An exported build records dirty=false (the release holds only the commit). An
editable install or a source without git metadata reports unknown.
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --source)
            [ "$#" -ge 2 ] || { echo "$PROG: --source requires a PATH argument" >&2; exit "$EXIT_USAGE"; }
            SOURCE_PATH="$2"
            shift 2
            ;;
        --installer)
            [ "$#" -ge 2 ] || { echo "$PROG: --installer requires an argument (pipx|uv|pip)" >&2; exit "$EXIT_USAGE"; }
            INSTALLER_OVERRIDE="$2"
            shift 2
            ;;
        --editable)
            EDITABLE=1
            shift
            ;;
        --path-dir)
            [ "$#" -ge 2 ] || { echo "$PROG: --path-dir requires a DIR argument" >&2; exit "$EXIT_USAGE"; }
            EXTRA_PATH_DIRS="$EXTRA_PATH_DIRS $2"
            shift 2
            ;;
        --data-dir)
            [ "$#" -ge 2 ] || { echo "$PROG: --data-dir requires a DIR argument" >&2; exit "$EXIT_USAGE"; }
            DATA_DIR="$2"
            shift 2
            ;;
        --bin-dir)
            [ "$#" -ge 2 ] || { echo "$PROG: --bin-dir requires a DIR argument" >&2; exit "$EXIT_USAGE"; }
            BIN_DIR="$2"
            shift 2
            ;;
        --git-host-base-url)
            [ "$#" -ge 2 ] || { echo "$PROG: --git-host-base-url requires a URL argument" >&2; exit "$EXIT_USAGE"; }
            GIT_HOST_BASE_URL="$2"
            shift 2
            ;;
        --groups-file)
            [ "$#" -ge 2 ] || { echo "$PROG: --groups-file requires a PATH argument" >&2; exit "$EXIT_USAGE"; }
            GROUPS_FILE="$2"
            shift 2
            ;;
        --consumers-file)
            [ "$#" -ge 2 ] || { echo "$PROG: --consumers-file requires a PATH argument" >&2; exit "$EXIT_USAGE"; }
            CONSUMERS_FILE="$2"
            shift 2
            ;;
        --skills-dir)
            [ "$#" -ge 2 ] || { echo "$PROG: --skills-dir requires a DIR argument" >&2; exit "$EXIT_USAGE"; }
            SKILLS_DIR="$2"
            shift 2
            ;;
        --no-seed-config)
            NO_SEED_CONFIG=1
            shift
            ;;
        --register-test-report-permission)
            REGISTER_TEST_REPORT_PERMISSION=1
            shift
            ;;
        --claude-settings-file)
            [ "$#" -ge 2 ] || { echo "$PROG: --claude-settings-file requires a FILE argument" >&2; exit "$EXIT_USAGE"; }
            CLAUDE_SETTINGS_FILE="$2"
            shift 2
            ;;
        --channel)
            [ "$#" -ge 2 ] || { echo "$PROG: --channel requires a NAME argument" >&2; exit "$EXIT_USAGE"; }
            CHANNEL="$2"
            CHANNEL_FLAG_GIVEN=1
            shift 2
            ;;
        --promote)
            [ "$#" -ge 2 ] || { echo "$PROG: --promote requires a NAME argument" >&2; exit "$EXIT_USAGE"; }
            PROMOTE_CHANNEL="$2"
            PROMOTE_FLAG_GIVEN=1
            shift 2
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --print-plan)
            PRINT_PLAN=1
            shift
            ;;
        -h|--help)
            _usage
            exit "$EXIT_OK"
            ;;
        --version)
            echo "$PROG (clagentic-loadout installer)"
            exit "$EXIT_OK"
            ;;
        *)
            echo "$PROG: unknown argument: $1" >&2
            _usage >&2
            exit "$EXIT_USAGE"
            ;;
    esac
done

# Env-var overrides apply only when the corresponding flag was not given.
if [ -z "$INSTALLER_OVERRIDE" ] && [ -n "${CLAGENTIC_LOADOUT_INSTALLER:-}" ]; then
    INSTALLER_OVERRIDE="$CLAGENTIC_LOADOUT_INSTALLER"
fi
if [ -z "$SOURCE_PATH" ] && [ -n "${CLAGENTIC_LOADOUT_SOURCE:-}" ]; then
    SOURCE_PATH="$CLAGENTIC_LOADOUT_SOURCE"
fi
if [ -z "$DATA_DIR" ] && [ -n "${CLAGENTIC_LOADOUT_HOME:-}" ]; then
    DATA_DIR="$CLAGENTIC_LOADOUT_HOME"
fi
if [ -z "$BIN_DIR" ] && [ -n "${CLAGENTIC_LOADOUT_BIN_DIR:-}" ]; then
    BIN_DIR="$CLAGENTIC_LOADOUT_BIN_DIR"
fi
if [ -z "$GIT_HOST_BASE_URL" ] && [ -n "${CLAGENTIC_LOADOUT_GIT_HOST_BASE_URL:-}" ]; then
    GIT_HOST_BASE_URL="$CLAGENTIC_LOADOUT_GIT_HOST_BASE_URL"
fi
if [ -z "$SKILLS_DIR" ] && [ -n "${CLAGENTIC_LOADOUT_SKILLS_DIR:-}" ]; then
    SKILLS_DIR="$CLAGENTIC_LOADOUT_SKILLS_DIR"
fi
if [ "$NO_SEED_CONFIG" -eq 0 ] && [ -n "${CLAGENTIC_LOADOUT_NO_SEED_CONFIG:-}" ] \
    && [ "${CLAGENTIC_LOADOUT_NO_SEED_CONFIG:-0}" != "0" ]; then
    NO_SEED_CONFIG=1
fi
if [ "$REGISTER_TEST_REPORT_PERMISSION" -eq 0 ] \
    && [ -n "${CLAGENTIC_LOADOUT_REGISTER_TEST_REPORT_PERMISSION:-}" ] \
    && [ "${CLAGENTIC_LOADOUT_REGISTER_TEST_REPORT_PERMISSION:-0}" != "0" ]; then
    REGISTER_TEST_REPORT_PERMISSION=1
fi
if [ -z "$CLAUDE_SETTINGS_FILE" ] && [ -n "${CLAGENTIC_LOADOUT_CLAUDE_SETTINGS:-}" ]; then
    CLAUDE_SETTINGS_FILE="$CLAGENTIC_LOADOUT_CLAUDE_SETTINGS"
fi
_CHANNEL_FROM_FLAG="$CHANNEL"
if [ -z "$CHANNEL" ] && [ -n "${CLAGENTIC_LOADOUT_INSTALL_CHANNEL:-}" ]; then
    CHANNEL="$CLAGENTIC_LOADOUT_INSTALL_CHANNEL"
fi

# Trim leading/trailing whitespace from path-shaped values BEFORE the
# emptiness guards below run --
# a whitespace-only "--data-dir ' '" previously passed every [ -n ... ]
# check and went on to `mkdir -p` a literal whitespace directory. Trimming
# first means a whitespace-only value is correctly treated as "not given".
_trim() {
    # POSIX-portable trim via word-splitting through $* -- deliberately no
    # sed/awk dependency for a two-line operation this small.
    # shellcheck disable=SC2048,SC2086
    set -- $1
    echo "$*"
}
SOURCE_PATH="$(_trim "$SOURCE_PATH")"
DATA_DIR="$(_trim "$DATA_DIR")"
BIN_DIR="$(_trim "$BIN_DIR")"
GIT_HOST_BASE_URL="$(_trim "$GIT_HOST_BASE_URL")"
SKILLS_DIR="$(_trim "$SKILLS_DIR")"
GROUPS_FILE="$(_trim "$GROUPS_FILE")"
CONSUMERS_FILE="$(_trim "$CONSUMERS_FILE")"
# A channel name is checked as given: _trim would drop a trailing newline and let
# "foo<newline>" read as "foo", so validity is judged on these untrimmed copies.
_CHANNEL_RAW="$CHANNEL"
_PROMOTE_RAW="$PROMOTE_CHANNEL"
CHANNEL="$(_trim "$CHANNEL")"
PROMOTE_CHANNEL="$(_trim "$PROMOTE_CHANNEL")"
_CHANNEL_FROM_FLAG="$(_trim "$_CHANNEL_FROM_FLAG")"
if [ "$CHANNEL_FLAG_GIVEN" -eq 1 ] && [ -z "$CHANNEL" ]; then
    echo "$PROG: --channel was given an empty value; name a channel, or omit the flag for the default." >&2
    exit "$EXIT_USAGE"
fi
if [ "$PROMOTE_FLAG_GIVEN" -eq 1 ] && [ -z "$PROMOTE_CHANNEL" ]; then
    echo "$PROG: --promote was given an empty value; name the channel to promote." >&2
    exit "$EXIT_USAGE"
fi

# A channel name becomes part of file names under DATA_DIR (venv-NAME,
# channels/NAME), so it is limited to letters, digits, "_" and "-", starting with
# a letter or digit: no path separator, no dot-dot, no leading dash.
_valid_channel_name() {
    case "$1" in
        ""|*[!A-Za-z0-9_-]*|-*|_*) return 1 ;;
    esac
    return 0
}
if [ -z "$CHANNEL" ]; then
    CHANNEL="live"
fi
if [ -n "$(_trim "$_CHANNEL_RAW")" ]; then
    if ! _valid_channel_name "$_CHANNEL_RAW"; then
        echo "$PROG: --channel must be letters, digits, '_' or '-' and start with a letter or digit (got: '$_CHANNEL_RAW')" >&2
        exit "$EXIT_USAGE"
    fi
fi
if [ -n "$PROMOTE_CHANNEL" ]; then
    if ! _valid_channel_name "$_PROMOTE_RAW"; then
        echo "$PROG: --promote must be letters, digits, '_' or '-' and start with a letter or digit (got: '$_PROMOTE_RAW')" >&2
        exit "$EXIT_USAGE"
    fi
    if [ "$PROMOTE_CHANNEL" = "live" ]; then
        echo "$PROG: --promote needs a channel other than live; live is what a promotion switches to." >&2
        exit "$EXIT_USAGE"
    fi
    if [ -n "$_CHANNEL_FROM_FLAG" ] && [ "$_CHANNEL_FROM_FLAG" != "live" ]; then
        echo "$PROG: --promote and --channel '$_CHANNEL_FROM_FLAG' cannot be combined: a promotion switches live and installs nothing to a channel." >&2
        exit "$EXIT_USAGE"
    fi
    # A promotion installs nothing, so a channel from the environment is moot.
    CHANNEL="live"
fi

# Fail fast on empty/unset HOME rather than silently resolving
# ${HOME:-}/.local/... down to root-relative paths (/.local/bin,
# /.local/share/clagentic/loadout) -- `set -u` alone does not catch this,
# since ${HOME:-} is a deliberately guarded expansion that degrades to an
# empty string instead of erroring, and every one of this script's
# HOME-derived defaults (DATA_DIR here, plus each installer tier's own
# DEFAULT_BIN_DIR: PIPX_BIN_DIR/UV_TOOL_BIN_DIR/pip's sysconfig lookup/the
# venv tier, all below) inherits that empty string silently.
#
# An agent-spawn environment that never sets HOME is a real, expected
# caller (not a misconfiguration), so this only fails when HOME is empty
# AND nothing else was given that would let every HOME-derived resolution
# below be replaced.
#
# Rule: DATA_DIR compensation is NOT sufficient by itself whenever
# the venv tier could still be SELECTED this run -- i.e. INSTALLER_OVERRIDE
# is unset (auto-detect can still land on venv, e.g. PEP 668 with no pipx/
# uv) or is explicitly "venv". When it is explicitly "pip", "pipx", or "uv"
# instead, the venv tier is provably unreachable this run (the case
# statement below only builds the forced tier's command), so no bin-dir
# compensation is required for it here -- pip's own DEFAULT_BIN_DIR
# resolution and pipx/uv's PIPX_BIN_DIR/UV_TOOL_BIN_DIR are each that tier's
# own concern, not this one.
#
# When the venv tier IS reachable, its bin-dir must ALSO be compensated, via
# --bin-dir/CLAGENTIC_LOADOUT_BIN_DIR (BIN_DIR here) -- otherwise --data-dir
# alone passes this guard while `mkdir -p "$DEFAULT_BIN_DIR"` further down
# still creates a root-relative /.local/bin, the exact hazard class the
# fail-fast guard above closed for DATA_DIR itself.
case "$INSTALLER_OVERRIDE" in
    ""|venv)
        _venv_tier_reachable=1
        ;;
    *)
        # "pip", "pipx", "uv", or any other value the later validation will
        # reject on its own merits -- none of these resolve to the venv
        # tier's HOME-derived DEFAULT_BIN_DIR this run.
        _venv_tier_reachable=0
        ;;
esac

if [ -z "${HOME:-}" ] \
    && [ -z "$DATA_DIR" ] \
    && [ -z "${PIPX_BIN_DIR:-}" ] \
    && [ -z "${UV_TOOL_BIN_DIR:-}" ]; then
    echo "$PROG: HOME is empty or unset, and no override was given to compensate." >&2
    echo "$PROG: resolved: HOME='${HOME:-}' DATA_DIR='$DATA_DIR' BIN_DIR='$BIN_DIR' PIPX_BIN_DIR='${PIPX_BIN_DIR:-}' UV_TOOL_BIN_DIR='${UV_TOOL_BIN_DIR:-}' installer_override='${INSTALLER_OVERRIDE:-<auto>}'" >&2
    echo "$PROG: refusing to fall back to root-relative paths (e.g. /.local/bin," \
        "/.local/share/clagentic/loadout) -- that succeeds silently while" \
        "installing nowhere useful, which is worse than failing here." >&2
    echo "$PROG: fix one PER-TIER override (only the tier you will actually use" \
        "needs compensating): venv tier -- --data-dir DIR (or" \
        "CLAGENTIC_LOADOUT_HOME) PLUS --bin-dir DIR (or CLAGENTIC_LOADOUT_BIN_DIR," \
        "both required, see the next check below); pipx tier -- PIPX_BIN_DIR;" \
        "uv tier -- UV_TOOL_BIN_DIR; pip tier -- no override exists here, set" \
        "HOME to a real, writable directory instead. Auto-detect (no" \
        "--installer) can still land on the venv tier, so the venv-tier" \
        "compensation is required unless --installer pipx/uv/pip is forced." >&2
    exit "$EXIT_USAGE"
fi

if [ -z "${HOME:-}" ] \
    && [ -n "$DATA_DIR" ] \
    && [ -z "$BIN_DIR" ] \
    && [ "$_venv_tier_reachable" -eq 1 ]; then
    echo "$PROG: HOME is empty or unset; --data-dir/CLAGENTIC_LOADOUT_HOME was" \
        "given but that only compensates the venv tier's own venv base dir," \
        "not its symlink-target bin dir." >&2
    echo "$PROG: resolved: HOME='${HOME:-}' DATA_DIR='$DATA_DIR' BIN_DIR='$BIN_DIR' installer_override='${INSTALLER_OVERRIDE:-<auto>}'" >&2
    echo "$PROG: the venv tier's DEFAULT_BIN_DIR still falls back to" \
        "\"\${HOME:-}/.local/bin\" -- a root-relative path -- unless --bin-dir" \
        "DIR (or CLAGENTIC_LOADOUT_BIN_DIR) is also given." >&2
    echo "$PROG: fix one of: pass --bin-dir DIR (or CLAGENTIC_LOADOUT_BIN_DIR);" \
        "set HOME to a real, writable directory; force --installer pipx or" \
        "--installer uv with PIPX_BIN_DIR/UV_TOOL_BIN_DIR set instead." >&2
    exit "$EXIT_USAGE"
fi

if [ -z "$DATA_DIR" ]; then
    DATA_DIR="${HOME:-}/.local/share/clagentic/loadout"
fi
if [ "$EDITABLE" -eq 0 ] && [ -n "${PIP_EDITABLE:-}" ] && [ "${PIP_EDITABLE:-0}" != "0" ]; then
    EDITABLE=1
fi

# Default source: the checkout this script lives in (scripts/.. == repo root).
if [ -z "$SOURCE_PATH" ]; then
    _script_dir="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
    SOURCE_PATH="$(CDPATH= cd -- "$_script_dir/.." && pwd)"
fi

if [ ! -e "$SOURCE_PATH" ]; then
    echo "$PROG: --source path does not exist: $SOURCE_PATH" >&2
    exit "$EXIT_USAGE"
fi

# ---------------------------------------------------------------------------
# Installer detection: pipx > uv > pip --user > venv.
#
# pipx is preferred because it installs each Python CLI application into its
# own isolated venv and symlinks only the console_scripts onto a single,
# well-known bin directory (~/.local/bin by default) -- exactly the PATH-
# wiring guarantee this script exists to make. uv is a close second (same
# isolation property via `uv tool install`). Bare `pip install --user` is
# the least isolated option (shares site-packages with anything else the
# user pip-installed) but was, until the venv tier was added, the universal
# last-resort fallback.
#
# It no longer is: PEP 668 "externally-managed-environment" systems (the
# system Python on stock Debian/Ubuntu, among others) refuse `pip install
# --user` outright, and pipx/uv are not always present to route around it
# (they're commonly installed FROM pip in the first place, so their absence
# and PEP 668's presence tend to travel together). The venv tier below is
# the terminal fallback for that case: a self-managed virtualenv this
# script owns end to end, with console_scripts symlinked out to a normal
# PATH directory.
#
# Trade-off named per conformance rule 4 / the PR body: PEP 668 is detected
# PROACTIVELY, by checking for the interpreter's own EXTERNALLY-MANAGED
# marker file (PEP 668 sec. "Marking an environment as externally managed"),
# rather than by pattern-matching pip's stderr for the string
# "externally-managed-environment" after a failed install attempt. Sniffing
# stderr text is fragile against pip version/locale changes and would mean
# discovering the failure only after already having tried and failed;
# checking the marker is a cheap, stable, versioned part of the interpreter
# distribution itself, and lets the plan be resolved (and printed) before
# any command runs -- consistent with "no stale guesses" in error/plan
# reporting.
# ---------------------------------------------------------------------------

_have_cmd() {
    command -v "$1" >/dev/null 2>&1
}

# Resolve the python3 interpreter used for detection/venv creation once, so
# every check below (marker probe, venv creation, sysconfig lookups) agrees
# on the same interpreter.
_py() {
    if _have_cmd python3; then
        echo python3
    elif _have_cmd python; then
        echo python
    else
        return 1
    fi
}

# Cheap, proactive PEP 668 probe: does this interpreter's stdlib directory
# carry the EXTERNALLY-MANAGED marker file? No install attempt required.
_pep668_externally_managed() {
    _py_bin="$(_py)" || return 1
    _stdlib_dir="$("$_py_bin" -c 'import sysconfig; print(sysconfig.get_path("stdlib"))' 2>/dev/null)" || return 1
    [ -n "$_stdlib_dir" ] && [ -f "$_stdlib_dir/EXTERNALLY-MANAGED" ]
}

# Diagnostic trail for the plan/failure report -- conformance rule 4
# (resolved values, not stale guesses): which tiers were probed and what was
# found/missing for each. Written directly to stderr as detection proceeds
# (rather than buffered and replayed later) so it survives unchanged
# whether _detect_installer is called from a plain command or a $(...)
# capture -- no data has to cross the command-substitution boundary except
# the one value that actually needs to (the chosen tier's name, via stdout).
_probe() {
    echo "$PROG: probe: $1" >&2
}

_detect_installer() {
    if [ -n "$INSTALLER_OVERRIDE" ]; then
        echo "$INSTALLER_OVERRIDE"
        return 0
    fi
    if _have_cmd pipx; then
        _probe "pipx: found ($(command -v pipx))"
        echo "pipx"
        return 0
    fi
    _probe "pipx: not found on PATH"
    if _have_cmd uv; then
        _probe "uv: found ($(command -v uv))"
        echo "uv"
        return 0
    fi
    _probe "uv: not found on PATH"
    if _have_cmd pip3 || _have_cmd pip; then
        if _pep668_externally_managed; then
            _probe "pip: found ($(command -v pip3 || command -v pip)), but interpreter is externally-managed (PEP 668 marker present) -- skipping to venv tier"
        else
            _probe "pip: found ($(command -v pip3 || command -v pip)), no PEP 668 marker detected"
            echo "pip"
            return 0
        fi
    else
        _probe "pip3/pip: not found on PATH"
    fi
    if _py >/dev/null 2>&1; then
        _probe "venv: $(_py) available, using self-managed venv tier"
        echo "venv"
        return 0
    fi
    _probe "venv: no python3/python interpreter found to create one"
    return 1
}

_DETECT_STATUS=0
INSTALLER="$(_detect_installer)" || _DETECT_STATUS=$?

if [ "$_DETECT_STATUS" -ne 0 ]; then
    echo "$PROG: no supported installer found (see probe results above)." >&2
    echo "$PROG: install one of these first, e.g. 'python3 -m pip install --user pipx' (if not externally-managed) or ensure a python3 interpreter is on PATH for the venv tier." >&2
    exit "$EXIT_NO_INSTALLER"
fi

case "$INSTALLER" in
    pipx|uv|pip|venv) ;;
    *)
        echo "$PROG: --installer must be one of: pipx, uv, pip, venv (got: $INSTALLER)" >&2
        exit "$EXIT_USAGE"
        ;;
esac

# Channels exist only in the venv tier, where each release has its own venv.
if [ "$INSTALLER" != "venv" ]; then
    if [ -n "$PROMOTE_CHANNEL" ]; then
        echo "$PROG: --promote needs the venv tier (resolved installer: $INSTALLER); the $INSTALLER tier keeps no per-release venvs to promote between." >&2
        exit "$EXIT_USAGE"
    fi
    if [ "$CHANNEL" != "live" ]; then
        echo "$PROG: channel '$CHANNEL' is not supported by the $INSTALLER tier (venv tier only); installing as for live." >&2
        CHANNEL="live"
    fi
fi

# ---------------------------------------------------------------------------
# Build the install command for the resolved installer.
# ---------------------------------------------------------------------------

_pip_bin() {
    if _have_cmd pip3; then
        echo pip3
    else
        echo pip
    fi
}

# ---------------------------------------------------------------------------
# Venv tier helpers (per-release venvs + atomic switch; see the header).
#
# The script list is read from pyproject.toml's [project.scripts] table
# (parsed with a small awk state machine -- no TOML library available in plain
# sh) so it never drifts from the package's own declared entry points; a
# hardcoded fallback list covers the case where SOURCE_PATH isn't a checkout
# with a readable pyproject.toml (e.g. a bare sdist/wheel path).
# ---------------------------------------------------------------------------

_FALLBACK_SCRIPT_NAMES="clagentic-loadout loadout-poll-wait loadout-scoped-test-wait loadout-release-dispatch loadout-release-detect loadout-git-host-api loadout-review-post loadout-push loadout-merge loadout-provision-allowlist loadout-session loadout-transcript"

_project_script_names() {
    _pyproject="$1/pyproject.toml"
    [ -r "$_pyproject" ] || return 1
    awk '
        /^\[project\.scripts\]/ { in_section=1; next }
        /^\[/ { in_section=0 }
        in_section && /^[A-Za-z0-9_-]+[ \t]*=/ {
            sub(/[ \t]*=.*/, "");
            gsub(/[ \t]/, "");
            print;
        }
    ' "$_pyproject"
}

# Release id for this install. A git checkout is identified by its commit sha (so
# re-installing the same commit reuses the same release). A non-editable build
# is an export of HEAD, whose content depends on the commit alone, so its id is
# the sha with no nonce however dirty the checkout is. Only an editable install
# runs the live tree, so a dirty tree there gets the sha plus a timestamp-pid
# nonce, and every editable install is a different artifact than a built one. A
# source that is not the top level of a git work tree (sdist/wheel path, plain
# directory, git absent or unusable) gets a timestamp-pid id, always fresh.
#
# Prints "<full-sha> <dirty>" (dirty = 1 or 0) when SOURCE_PATH is the top level
# of a git work tree with a resolvable HEAD; prints nothing otherwise. Read-only
# against the source: rev-parse and status write nothing there. The dirty flag
# describes the checkout; for an exported build the caller resets it to 0 once
# it has told the user, because the release holds none of those changes.
_source_git_state() {
    if _have_cmd git && [ -d "$SOURCE_PATH" ]; then
        _src_real="$(CDPATH= cd -- "$SOURCE_PATH" && pwd -P)"
        _top="$(git -C "$SOURCE_PATH" rev-parse --show-toplevel 2>/dev/null || true)"
        _top_real=""
        if [ -n "$_top" ]; then
            _top_real="$(CDPATH= cd -- "$_top" && pwd -P)"
        fi
        if [ -n "$_top_real" ] && [ "$_top_real" = "$_src_real" ]; then
            _sha="$(git -C "$SOURCE_PATH" rev-parse HEAD 2>/dev/null || true)"
            if [ -n "$_sha" ]; then
                # A failed probe (corrupt index, held index.lock) prints nothing,
                # which is indistinguishable from a clean tree; read it as dirty
                # so an editable record never says clean and an exported build
                # still tells the user the checkout state is unknown.
                _gstatus_rc=0
                _gstatus="$(git -C "$SOURCE_PATH" status --porcelain --untracked-files=all 2>/dev/null)" || _gstatus_rc=$?
                if [ "$_gstatus_rc" -ne 0 ]; then
                    echo "$PROG: git status failed (exit $_gstatus_rc) in $SOURCE_PATH -- reading the tree as dirty." >&2
                    _gstatus="status-failed"
                fi
                if [ -n "$_gstatus" ]; then
                    echo "$_sha 1"
                else
                    echo "$_sha 0"
                fi
            fi
        fi
    fi
}

#
# _release_id takes the _source_git_state result as $1 so the release id and the
# source-commit record derive from ONE probe and cannot disagree on dirty.
_release_id() {
    _rid=""
    _state="$1"
    if [ -n "$_state" ]; then
        _rid="$(printf '%.12s' "${_state%% *}")"
        if [ "${_state##* }" = "1" ]; then
            _rid="$_rid-$(date +%Y%m%d%H%M%S)-$$"
        fi
    fi
    if [ -z "$_rid" ]; then
        _rid="$(date +%Y%m%d%H%M%S)-$$"
    fi
    if [ "$EDITABLE" -eq 1 ]; then
        _rid="$_rid-e"
    fi
    echo "$_rid"
}

# 0 when the release's own check (interpreter $1) ran every script given after it
# with --help, loading their shared code once, and all ended with 0. Anything else
# is no answer -- a failing script, a release older than that check -- and the
# caller starts the scripts one by one, which names the one that fails. sys.path[0]
# is set as for a script in that bin dir, so nothing in the working directory is
# imported.
_scripts_answer_help() {
    _sah_py="$1"
    shift
    [ -x "$_sah_py" ] && [ "$#" -gt 0 ] || return 1
    _sah_out="$("$_sah_py" -c 'import os, sys
sys.path[0] = os.path.dirname(sys.argv[1])
from clagentic_loadout._install_check import help_scripts
sys.exit(help_scripts(sys.argv[1:]))' "$@" 2>/dev/null)" || return 1
    case "$_sah_out" in
        *all-scripts-answered-help) return 0 ;;
    esac
    return 1
}

# 0 when every console script in the venv dir $1 exits 0 on --help and the
# release is a complete install (pip check, every declared dependency and every
# module import in its interpreter; see clagentic_loadout/_install_check.py). When
# SCRIPT_NAMES_DECLARED=1 (names read from pyproject) every name must exist --
# a missing declared script is a failure; with the hard-coded fallback list
# absent names are skipped but at least one must be present. --help is the one
# flag every verb shares (two release verbs reserve --version for a business
# argument) and it still imports the whole entry-point module chain.
_verify_release() {
    _vdir="$1"
    _vpy="$_vdir/bin/python3"
    if [ ! -x "$_vpy" ]; then
        _vpy="$_vdir/bin/python"
    fi
    # The scripts up to the first missing declared one, as positional parameters
    # so that a path holding spaces stays one.
    _missing=""
    set --
    for _vname in $SCRIPT_NAMES; do
        if [ ! -x "$_vdir/bin/$_vname" ]; then
            if [ "$SCRIPT_NAMES_DECLARED" -eq 1 ]; then
                _missing="$_vdir/bin/$_vname"
                break
            fi
            continue
        fi
        set -- "$@" "$_vdir/bin/$_vname"
    done
    if ! _scripts_answer_help "$_vpy" "$@"; then
        for _vscript in "$@"; do
            if ! "$_vscript" --help >/dev/null 2>&1; then
                echo "$PROG: verification failed: $_vscript --help did not exit 0." >&2
                return 1
            fi
        done
    fi
    if [ -n "$_missing" ]; then
        echo "$PROG: verification failed: declared script $_missing is missing." >&2
        return 1
    fi
    if [ "$#" -eq 0 ]; then
        echo "$PROG: verification failed: no console script from [$SCRIPT_NAMES] found in $_vdir/bin." >&2
        return 1
    fi
    # --help imports none of the lazily imported dependencies (the schema
    # validator loads on first use), so a release missing one passes the loop
    # above. Check the declared dependencies and every module in the release's
    # own interpreter; -I keeps the caller's environment out of the check.
    if [ ! -x "$_vpy" ]; then
        echo "$PROG: verification failed: no interpreter in $_vdir/bin." >&2
        return 1
    fi
    if ! _vout="$("$_vpy" -I -m pip check 2>&1)"; then
        echo "$PROG: verification failed: pip check reports broken requirements in $_vdir:" >&2
        echo "$_vout" >&2
        return 1
    fi
    if ! _vout="$("$_vpy" -I -m clagentic_loadout._install_check 2>&1)"; then
        echo "$PROG: verification failed: $_vdir is not a complete install:" >&2
        echo "$_vout" >&2
        return 1
    fi
    return 0
}

# rename(2) $1 over $2 even when $2 is a symlink to a directory (a plain
# `mv` would move $1 INTO that directory instead). GNU `mv -T` where it
# exists; otherwise the interpreter's os.replace, which is rename(2) itself.
_atomic_replace() {
    if mv -T "$1" "$2" 2>/dev/null; then
        return 0
    fi
    _py_replace="$(_py)" || return 1
    "$_py_replace" -c 'import os, sys; os.replace(sys.argv[1], sys.argv[2])' "$1" "$2"
}

# Repoint VENV_DIR (DATA_DIR/venv for live, DATA_DIR/venv-NAME for a channel;
# a symlink) at venvs/$1. If DATA_DIR/venv is still a real directory
# (pre-layout install), move it aside first -- the one non-atomic step, kept to
# two back-to-back renames. Sets PREVIOUS_RELEASE to the release now demoted to
# "previous" (empty when there was none).
_switch_live_venv() {
    _new_id="$1"
    _live="$VENV_DIR"
    _tmp_link="$DATA_DIR/.venv.switch.$$"
    PREVIOUS_RELEASE=""
    rm -f "$_tmp_link"
    ln -s "venvs/$_new_id" "$_tmp_link"
    if [ -L "$_live" ]; then
        _cur_dest="$(readlink "$_live" 2>/dev/null || true)"
        case "$_cur_dest" in
            venvs/*) PREVIOUS_RELEASE="${_cur_dest#venvs/}" ;;
        esac
        if ! _atomic_replace "$_tmp_link" "$_live"; then
            rm -f "$_tmp_link"
            echo "$PROG: could not switch $_live to venvs/$_new_id; live venv left untouched." >&2
            return 1
        fi
    elif [ -e "$_live" ]; then
        PREVIOUS_RELEASE="legacy-$(date +%Y%m%d%H%M%S)-$$"
        echo "$PROG: MIGRATION: $_live is a real directory from a pre-layout install; moving it to venvs/$PREVIOUS_RELEASE and linking venvs/$_new_id in its place. This is the one non-atomic switch -- a verb executing right now may fail." >&2
        if ! mv "$_live" "$DATA_DIR/venvs/$PREVIOUS_RELEASE"; then
            rm -f "$_tmp_link"
            echo "$PROG: could not move $_live aside; live venv left untouched." >&2
            return 1
        fi
        if ! mv "$_tmp_link" "$_live"; then
            mv "$DATA_DIR/venvs/$PREVIOUS_RELEASE" "$_live" || true
            rm -f "$_tmp_link"
            echo "$PROG: could not link venvs/$_new_id as $_live; restored the previous directory." >&2
            return 1
        fi
    else
        if ! mv "$_tmp_link" "$_live"; then
            rm -f "$_tmp_link"
            return 1
        fi
    fi
    return 0
}

# The release id a symlink $1 under DATA_DIR points at (venvs/<id>), empty when
# it is not such a link.
_link_release() {
    _lr_dest=""
    if [ -L "$1" ]; then
        _lr_dest="$(readlink "$1" 2>/dev/null || true)"
    fi
    case "$_lr_dest" in
        venvs/*) echo "${_lr_dest#venvs/}" ;;
    esac
}

# Record release $1 as the previous live release, so a later channel install
# (which does not switch live) still keeps it when it prunes.
_record_previous_live() {
    _rpl_tmp="$DATA_DIR/.previous-live.$$"
    if printf '%s\n' "$1" > "$_rpl_tmp" && mv "$_rpl_tmp" "$DATA_DIR/previous-live"; then
        return 0
    fi
    rm -f "$_rpl_tmp"
    echo "$PROG: warning: could not record the previous live release in $DATA_DIR/previous-live." >&2
}

# Keep the releases passed as $1 and $2, the live release, the previous live
# release and every channel's current release. Every other release venv may still
# have processes running from it: it gets a note, and is removed by a prune that
# finds the note older than 24 hours. A kept release loses its note, so the time
# starts anew when it is unused again. An age, not a search for processes: a
# search differs between systems and does not see every process. In-progress
# builds (dot-prefixed) and non-directories are never touched.
_prune_releases() {
    _keep_a="$1"
    _keep_b="$2"
    _keep_live="$(_link_release "$DATA_DIR/venv")"
    _keep_prev=""
    if [ -f "$DATA_DIR/previous-live" ]; then
        _keep_prev="$(cat "$DATA_DIR/previous-live" 2>/dev/null || true)"
    fi
    _keep_channels=""
    for _kc_link in "$DATA_DIR"/venv-*; do
        _keep_channels="$_keep_channels $(_link_release "$_kc_link")"
    done
    for _entry in "$DATA_DIR"/venvs/*; do
        [ -d "$_entry" ] || continue
        [ -L "$_entry" ] && continue
        _ename="${_entry##*/}"
        _note="$_entry/clagentic-loadout-unused-since"
        case " $_keep_a $_keep_b $_keep_live $_keep_prev $_keep_channels " in
            *" $_ename "*)
                if [ -e "$_note" ] && ! rm -f "$_note" 2>/dev/null; then
                    echo "$PROG: warning: could not remove $_note; venvs/$_ename may be pruned early once unused again." >&2
                fi
                continue
                ;;
        esac
        if [ ! -e "$_note" ]; then
            if ! touch "$_note" 2>/dev/null; then
                echo "$PROG: warning: could not write $_note; venvs/$_ename is kept." >&2
            fi
            continue
        fi
        # -mmin is in both GNU and BSD find. A note dated in the future (the clock
        # was set back) or one find cannot read matches nothing: the release stays.
        [ -n "$(find "$_note" -prune -mmin +1440 2>/dev/null)" ] || continue
        echo "$PROG: pruning old release venvs/$_ename" >&2
        rm -rf "$_entry"
    done
}

# Record the full source commit and dirty state in the root of release venv $1,
# where `clagentic-loadout --source-commit` reads it back (it is never written
# into the source checkout). Runs before the live switch, so the record is in
# place the moment the release goes live. An existing record is kept: a release
# directory is only reused for the same clean sha. An editable install records
# nothing: it runs the live checkout, so a build-time commit would go stale.
# A source with no usable git metadata records unknown, and a failed write only
# warns -- the install never fails over this step.
_record_source_commit() {
    _rec_dir="$1"
    _rec_file="$_rec_dir/clagentic-loadout-source-commit"
    if [ "$EDITABLE" -eq 1 ] || [ -e "$_rec_file" ]; then
        return 0
    fi
    if [ -n "$SOURCE_GIT_STATE" ]; then
        _rec_commit="${SOURCE_GIT_STATE%% *}"
        if [ "${SOURCE_GIT_STATE##* }" = "1" ]; then
            _rec_dirty="true"
        else
            _rec_dirty="false"
        fi
    else
        _rec_commit="unknown"
        _rec_dirty="unknown"
    fi
    _rec_tmp="$_rec_file.$$"
    if printf 'commit=%s\ndirty=%s\n' "$_rec_commit" "$_rec_dirty" > "$_rec_tmp" \
        && mv "$_rec_tmp" "$_rec_file"; then
        echo "$PROG: recorded source commit $_rec_commit (dirty=$_rec_dirty) in $_rec_file." >&2
    else
        rm -f "$_rec_tmp"
        echo "$PROG: warning: could not record the source commit in $_rec_file; --source-commit will report unknown." >&2
    fi
}

# ---------------------------------------------------------------------------
# Build source (see the header). Probed once, before the build, so files the
# build itself drops into the source tree can never change the answer, and the
# release id and the record share one probe.
#
# A non-editable source that is a git work-tree top level with a HEAD is built
# from `git archive` of that commit, extracted into BUILD_SOURCE under a per-run
# scratch dir that the EXIT trap removes. The scratch dir is created only when the
# install will run, so --dry-run and --print-plan write nothing.
# ---------------------------------------------------------------------------

BUILD_SOURCE="$SOURCE_PATH"
SOURCE_EXPORT_DIR=""
SOURCE_GIT_STATE=""
_RUN_TMP=""

_cleanup_run_tmp() {
    if [ -n "$_RUN_TMP" ] && [ -d "$_RUN_TMP" ]; then
        rm -rf "$_RUN_TMP"
    fi
}

# Extract commit $1 of SOURCE_PATH into SOURCE_EXPORT_DIR. A failure here is a
# failed install: silently falling back to the in-place tree would build exactly
# what the export exists to keep out.
_export_commit() {
    _RUN_TMP="$(mktemp -d "${TMPDIR:-/tmp}/clagentic-loadout-install.XXXXXX")" || {
        echo "$PROG: could not create a scratch directory under ${TMPDIR:-/tmp} for the commit export." >&2
        exit "$EXIT_INSTALL_FAILED"
    }
    trap _cleanup_run_tmp EXIT
    trap 'exit 130' INT
    trap 'exit 143' HUP TERM
    SOURCE_EXPORT_DIR="$_RUN_TMP/export"
    BUILD_SOURCE="$SOURCE_EXPORT_DIR"
    _exp_tar="$_RUN_TMP/export.tar"
    if ! mkdir -p "$SOURCE_EXPORT_DIR" \
        || ! git -C "$SOURCE_PATH" archive --format=tar -o "$_exp_tar" "$1" \
        || ! tar -xf "$_exp_tar" -C "$SOURCE_EXPORT_DIR"; then
        echo "$PROG: could not export commit $1 of $SOURCE_PATH into $SOURCE_EXPORT_DIR; nothing was installed." >&2
        exit "$EXIT_INSTALL_FAILED"
    fi
    rm -f "$_exp_tar"
    echo "$PROG: building from a clean export of commit $1 in $SOURCE_EXPORT_DIR, not from $SOURCE_PATH in place." >&2
}

if [ -z "$PROMOTE_CHANNEL" ]; then
    SOURCE_GIT_STATE="$(_source_git_state)"
    if [ "$EDITABLE" -eq 1 ]; then
        echo "$PROG: editable install: running $SOURCE_PATH in place, not from a commit export." >&2
    elif [ -z "$SOURCE_GIT_STATE" ]; then
        echo "$PROG: $SOURCE_PATH is not the top level of a git work tree with a commit (or git is unavailable): building it in place, not from a commit export." >&2
    else
        _exp_sha="${SOURCE_GIT_STATE%% *}"
        if [ "${SOURCE_GIT_STATE##* }" = "1" ]; then
            echo "$PROG: $SOURCE_PATH has uncommitted changes (or its status could not be read): they are not in this release, which is commit $_exp_sha exactly." >&2
        fi
        # The release holds none of the checkout's uncommitted changes.
        SOURCE_GIT_STATE="$_exp_sha 0"
        if [ "$DRY_RUN" -eq 0 ] && [ "$PRINT_PLAN" -eq 0 ]; then
            _export_commit "$_exp_sha"
        else
            # The scratch dir does not exist yet and is not created: these two
            # modes write nothing. The name only labels the planned command.
            BUILD_SOURCE="<clean export of commit $_exp_sha>"
        fi
    fi
fi

case "$INSTALLER" in
    pipx)
        if [ "$EDITABLE" -eq 1 ]; then
            set -- pipx install --force --editable "$BUILD_SOURCE"
        else
            set -- pipx install --force "$BUILD_SOURCE"
        fi
        DEFAULT_BIN_DIR="${PIPX_BIN_DIR:-${HOME:-}/.local/bin}"
        ;;
    uv)
        if [ "$EDITABLE" -eq 1 ]; then
            set -- uv tool install --force --editable "$BUILD_SOURCE"
        else
            set -- uv tool install --force "$BUILD_SOURCE"
        fi
        DEFAULT_BIN_DIR="${UV_TOOL_BIN_DIR:-${HOME:-}/.local/bin}"
        ;;
    pip)
        _pip="$(_pip_bin)"
        if [ "$EDITABLE" -eq 1 ]; then
            set -- "$_pip" install --user --editable "$BUILD_SOURCE"
        else
            set -- "$_pip" install --user "$BUILD_SOURCE"
        fi
        # `pip install --user`'s console_scripts land in the interpreter's
        # user base bin dir; ask the SAME interpreter pip is attached to,
        # rather than assuming a fixed path, since --user's base varies by
        # platform/venv configuration.
        DEFAULT_BIN_DIR="$("$_pip" show pip >/dev/null 2>&1 && "$(command -v python3 || command -v python)" -c 'import sysconfig; print(sysconfig.get_path("scripts", f"{sysconfig.get_default_scheme()}_user"))' 2>/dev/null || echo "${HOME:-}/.local/bin")"
        ;;
    venv)
        # Self-managed venv tier: a virtualenv per release under
        # DATA_DIR/venvs/<id>, switched in atomically via the DATA_DIR/venv
        # symlink (see the header). Nothing here ever passes
        # --break-system-packages -- this tier exists precisely to avoid
        # needing that flag.
        VENV_DIR="$DATA_DIR/venv"
        _py_bin="$(_py)" || {
            echo "$PROG: venv tier selected but no python3/python interpreter is on PATH." >&2
            exit "$EXIT_NO_INSTALLER"
        }
        SCRIPT_NAMES="$(_project_script_names "$BUILD_SOURCE" 2>/dev/null || true)"
        SCRIPT_NAMES_DECLARED=1
        if [ -z "$SCRIPT_NAMES" ]; then
            SCRIPT_NAMES="$_FALLBACK_SCRIPT_NAMES"
            SCRIPT_NAMES_DECLARED=0
        fi
        # SOURCE_GIT_STATE was probed once, above, before any build.
        if [ -n "$PROMOTE_CHANNEL" ]; then
            # A promotion builds nothing: the release is whatever the channel
            # already points at.
            RELEASE_ID="$(_link_release "$DATA_DIR/venv-$PROMOTE_CHANNEL")"
            RELEASE_DIR="$DATA_DIR/venvs/$RELEASE_ID"
            if [ -z "$RELEASE_ID" ] || [ ! -d "$RELEASE_DIR" ]; then
                echo "$PROG: channel '$PROMOTE_CHANNEL' has no release to promote ($DATA_DIR/venv-$PROMOTE_CHANNEL resolves to '${RELEASE_ID:-nothing}')." >&2
                exit "$EXIT_USAGE"
            fi
            set -- promote "$PROMOTE_CHANNEL"
        else
            RELEASE_ID="$(_release_id "$SOURCE_GIT_STATE")"
            RELEASE_DIR="$DATA_DIR/venvs/$RELEASE_ID"
            if [ "$CHANNEL" != "live" ]; then
                VENV_DIR="$DATA_DIR/venv-$CHANNEL"
            fi
            if [ -x "$RELEASE_DIR/bin/python3" ] || [ -x "$RELEASE_DIR/bin/python" ]; then
                echo "$PROG: reusing existing venv at $RELEASE_DIR" >&2
            else
                echo "$PROG: creating venv at $RELEASE_DIR" >&2
            fi
            _venv_pip="$RELEASE_DIR/bin/pip"
            if [ "$EDITABLE" -eq 1 ]; then
                set -- "$_venv_pip" install --upgrade --editable "$BUILD_SOURCE"
            else
                set -- "$_venv_pip" install --upgrade "$BUILD_SOURCE"
            fi
        fi
        # Console scripts land in the venv's own bin dir; this tier then
        # symlinks them out to DEFAULT_BIN_DIR (a normal, already-on-PATH
        # user bin dir) rather than asking the caller to add the venv's bin
        # dir itself to PATH -- keeping this tier's PATH story identical to
        # pipx/uv's (a single well-known bin dir with symlinks in it).
        # BIN_DIR (--bin-dir/CLAGENTIC_LOADOUT_BIN_DIR) overrides
        # this HOME-derived default, mirroring PIPX_BIN_DIR/UV_TOOL_BIN_DIR
        # above -- the fail-fast guard already required this compensation
        # when HOME is empty, so by the time this line runs either HOME is
        # real or BIN_DIR is set.
        DEFAULT_BIN_DIR="${BIN_DIR:-${HOME:-}/.local/bin}"
        if [ "$CHANNEL" != "live" ]; then
            # A channel keeps its own bin dir under DATA_DIR; the --bin-dir
            # links belong to the live release and are not touched.
            DEFAULT_BIN_DIR="$DATA_DIR/channels/$CHANNEL/bin"
        fi
        ;;
esac

echo "$PROG: installer=$INSTALLER source=$SOURCE_PATH editable=$EDITABLE" >&2
if [ "$INSTALLER" = "venv" ]; then
    echo "$PROG: venv-dir=$VENV_DIR release=$RELEASE_DIR" >&2
fi
echo "$PROG: command: $*" >&2

if [ "$REGISTER_TEST_REPORT_PERMISSION" -eq 1 ]; then
    echo "$PROG: would register the test-report allow rule in ${CLAUDE_SETTINGS_FILE:-<default settings file>} after installing." >&2
fi

if [ -n "$GROUPS_FILE" ]; then
    if [ "$NO_SEED_CONFIG" -eq 1 ]; then
        echo "$PROG: --groups-file given but --no-seed-config is set -- rules.groups_file would not be written." >&2
    else
        echo "$PROG: would write rules.groups_file=$GROUPS_FILE into the user config.yaml." >&2
    fi
fi

if [ -n "$CONSUMERS_FILE" ]; then
    if [ "$NO_SEED_CONFIG" -eq 1 ]; then
        echo "$PROG: --consumers-file given but --no-seed-config is set -- rules.consumers_file would not be written." >&2
    else
        echo "$PROG: would write rules.consumers_file=$CONSUMERS_FILE into the user config.yaml." >&2
    fi
fi

if [ "$PRINT_PLAN" -eq 1 ]; then
    if [ "$INSTALLER" != "venv" ]; then
        echo "$PROG: --print-plan needs the venv tier (--installer venv); resolved installer: $INSTALLER" >&2
        exit "$EXIT_USAGE"
    fi
    _plan_current=""
    if [ -L "$VENV_DIR" ]; then
        _plan_current="$(readlink "$VENV_DIR" 2>/dev/null || true)"
        _plan_current="${_plan_current#venvs/}"
    fi
    printf 'data_dir=%s\nbin_dir=%s\nrelease_id=%s\ncurrent_release=%s\nchannel=%s\n' \
        "$DATA_DIR" "$DEFAULT_BIN_DIR" "$RELEASE_ID" "$_plan_current" "${PROMOTE_CHANNEL:-$CHANNEL}"
    exit "$EXIT_OK"
fi

if [ "$DRY_RUN" -eq 1 ]; then
    echo "$PROG: --dry-run -- not executing." >&2
    exit "$EXIT_OK"
fi

# Without this, the venv tier's pip writes its cache under ~/.cache/pip. A
# caller-set PIP_CACHE_DIR still wins. PIP_NO_CACHE_DIR is deliberately not
# consulted: pip reads values such as 0/false as caching ENABLED, so honouring
# "any nonempty value" would let pip fall back to its HOME cache; an unused
# cache dir is harmless when caching really is off.
if [ "$NO_SEED_CONFIG" -eq 1 ] && [ "$INSTALLER" = "venv" ] \
    && [ -z "${PIP_CACHE_DIR:-}" ]; then
    PIP_CACHE_DIR="$DATA_DIR/pip-cache"
    export PIP_CACHE_DIR
fi

if [ "$INSTALLER" = "venv" ] && [ -n "$PROMOTE_CHANNEL" ]; then
    # Promotion: repoint live at the channel's current release. Nothing is built
    # or verified here; the release was verified when it was installed.
    _current_id="$(_link_release "$VENV_DIR")"
    if [ "$_current_id" = "$RELEASE_ID" ]; then
        echo "$PROG: $VENV_DIR already points at release $RELEASE_ID; nothing to switch." >&2
    else
        if ! _switch_live_venv "$RELEASE_ID"; then
            exit "$EXIT_INSTALL_FAILED"
        fi
        _record_previous_live "$PREVIOUS_RELEASE"
        echo "$PROG: switched $VENV_DIR -> venvs/$RELEASE_ID (previous: ${PREVIOUS_RELEASE:-none}); promoted from channel $PROMOTE_CHANNEL." >&2
        _prune_releases "$RELEASE_ID" "$PREVIOUS_RELEASE"
    fi
elif [ "$INSTALLER" = "venv" ]; then
    # Only the live DATA_DIR/venv has a legacy real-directory layout to migrate. A
    # channel link that is something else is not ours to move or delete.
    if [ "$CHANNEL" != "live" ] && [ -e "$VENV_DIR" ] && [ ! -L "$VENV_DIR" ]; then
        echo "$PROG: $VENV_DIR exists and is not a symlink; refusing to install channel $CHANNEL over it (nothing was moved or removed, live is untouched)." >&2
        exit "$EXIT_INSTALL_FAILED"
    fi
    mkdir -p "$DATA_DIR/venvs"
    _built_here=0
    _current_id=""
    if [ -L "$VENV_DIR" ]; then
        _current_id="$(readlink "$VENV_DIR" 2>/dev/null || true)"
        _current_id="${_current_id#venvs/}"
    fi
    if [ -e "$RELEASE_DIR" ]; then
        if _verify_release "$RELEASE_DIR"; then
            echo "$PROG: release $RELEASE_ID already built and verified." >&2
        else
            # Never remove or rebuild an existing release in place, linked or not:
            # a process may run from it. Build a sibling and switch to it.
            _failed_id="$RELEASE_ID"
            RELEASE_ID="$RELEASE_ID-r$(date +%Y%m%d%H%M%S)-$$"
            RELEASE_DIR="$DATA_DIR/venvs/$RELEASE_ID"
            shift
            set -- "$RELEASE_DIR/bin/pip" "$@"
            echo "$PROG: existing release $_failed_id failed verification; building a replacement at $RELEASE_DIR." >&2
        fi
    fi
    if [ ! -e "$RELEASE_DIR" ]; then
        _built_here=1
        if ! "$_py_bin" -m venv "$RELEASE_DIR" || ! "$@" || ! _verify_release "$RELEASE_DIR"; then
            rm -rf "$RELEASE_DIR"
            echo "$PROG: install command failed (installer=$INSTALLER); live venv $VENV_DIR left untouched." >&2
            exit "$EXIT_INSTALL_FAILED"
        fi
    fi

    _record_source_commit "$RELEASE_DIR"

    if [ "$_current_id" = "$RELEASE_ID" ]; then
        echo "$PROG: $VENV_DIR already points at release $RELEASE_ID; nothing to switch." >&2
    else
        if ! _switch_live_venv "$RELEASE_ID"; then
            if [ "$_built_here" -eq 1 ]; then
                rm -rf "$RELEASE_DIR"
            fi
            exit "$EXIT_INSTALL_FAILED"
        fi
        echo "$PROG: switched $VENV_DIR -> venvs/$RELEASE_ID (previous: ${PREVIOUS_RELEASE:-none})." >&2
        if [ "$CHANNEL" = "live" ]; then
            _record_previous_live "$PREVIOUS_RELEASE"
            _prune_releases "$RELEASE_ID" "$PREVIOUS_RELEASE"
        else
            # A channel's own previous release is not kept: only live, the
            # previous live and each channel's current release are.
            _prune_releases "$RELEASE_ID" ""
        fi
    fi
elif ! "$@"; then
    echo "$PROG: install command failed (installer=$INSTALLER)." >&2
    exit "$EXIT_INSTALL_FAILED"
fi

# ---------------------------------------------------------------------------
# venv tier only: symlink the venv's console_scripts out to DEFAULT_BIN_DIR.
# The links target DATA_DIR/venv/bin/<name> (the live-release symlink), so
# they are identical across releases and never need rewriting on a switch.
# Idempotent: stale symlinks that already point into THIS venv's
# bin dir are replaced; a pre-existing file/symlink that points somewhere
# ELSE is left alone and reported, never clobbered.
# ---------------------------------------------------------------------------

if [ "$INSTALLER" = "venv" ]; then
    mkdir -p "$DEFAULT_BIN_DIR"

    _symlink_failures=""
    for _name in $SCRIPT_NAMES; do
        _venv_script="$VENV_DIR/bin/$_name"
        _target="$DEFAULT_BIN_DIR/$_name"
        if [ ! -x "$_venv_script" ]; then
            # Not every declared script is necessarily installed by every
            # partial/editable build; skip silently rather than fail the
            # whole run over one missing entry point.
            continue
        fi
        if [ -L "$_target" ]; then
            _existing_dest="$(readlink "$_target" 2>/dev/null || true)"
            if [ "$_existing_dest" = "$_venv_script" ]; then
                continue
            fi
            # A symlink we don't recognize as ours -- replace only if it
            # points elsewhere INTO the same venv dir (a stale prior
            # install); otherwise leave it and report.
            case "$_existing_dest" in
                "$VENV_DIR"/*)
                    rm -f "$_target"
                    ln -s "$_venv_script" "$_target"
                    ;;
                *)
                    _symlink_failures="$_symlink_failures $_target(existing-symlink->$_existing_dest)"
                    ;;
            esac
        elif [ -e "$_target" ]; then
            _symlink_failures="$_symlink_failures $_target(existing-non-symlink-file)"
        else
            ln -s "$_venv_script" "$_target"
        fi
    done

    if [ -n "$_symlink_failures" ]; then
        echo "$PROG: could not refresh symlink(s), left untouched (not owned by this installer):$_symlink_failures" >&2
    fi
fi

# ---------------------------------------------------------------------------
# PATH verification + repair (retiring a calling harness's own PATH-prepend
# workaround step).
#
# Checks every candidate console-script bin dir (the installer's own default
# plus any --path-dir overrides) against the CURRENT PATH. If none are on
# PATH, this script does not silently leave the caller broken: it prints an
# explicit, copy-pasteable export line for the user's shell rc file AND, for
# a Bourne-compatible interactive shell sourcing this script directly rather
# than executing it, exports PATH into the current shell.
# ---------------------------------------------------------------------------

_dir_on_path() {
    _dir="$1"
    case ":$PATH:" in
        *":$_dir:"*) return 0 ;;
        *) return 1 ;;
    esac
}

_candidate_dirs="$DEFAULT_BIN_DIR$EXTRA_PATH_DIRS"
if [ "$CHANNEL" != "live" ]; then
    # A channel's bin dir is deliberately not on anyone's PATH here: a process
    # follows the channel only by putting this dir on its own PATH.
    _candidate_dirs=""
fi
_missing_dirs=""
for _dir in $_candidate_dirs; do
    if [ -d "$_dir" ] && ! _dir_on_path "$_dir"; then
        _missing_dirs="$_missing_dirs $_dir"
    fi
done

if [ -n "$_missing_dirs" ]; then
    echo "$PROG: console-script directory not on PATH:$_missing_dirs" >&2
    for _dir in $_missing_dirs; do
        echo "  export PATH=\"$_dir:\$PATH\""
    done
    echo "$PROG: add the export(s) above to your shell rc file (~/.bashrc," \
        "~/.zshrc, or an agent-spawn environment's own init script) so" \
        "console_scripts resolve in EVERY subsequent shell, not just this" \
        "one. If this script was sourced (not executed) in the current" \
        "shell, PATH has already been updated for THIS session only." >&2
    for _dir in $_missing_dirs; do
        PATH="$_dir:$PATH"
    done
    export PATH
elif [ "$CHANNEL" != "live" ]; then
    echo "$PROG: channel $CHANNEL console scripts are in $DEFAULT_BIN_DIR; put that directory on PATH to run from the channel." >&2
else
    echo "$PROG: console-script directory already on PATH: $DEFAULT_BIN_DIR" >&2
fi

# ---------------------------------------------------------------------------
# Skill install: copy this repo's global, LLM-invocable skills
# (.claude/skills/<skill-name>/) out to a HOME-derived skills dir, so a
# harness that discovers skills from e.g. ~/.claude/skills/ picks them up
# without a manual copy step -- the same "make the thing actually reachable
# after install" guarantee this script already provides for console_scripts
# on PATH, applied to skill discovery instead.
#
# Target dir resolution, highest precedence first: --skills-dir,
# CLAGENTIC_LOADOUT_SKILLS_DIR, then a HOME-derived default
# (~/.claude/skills). No hardcoded operator path anywhere (CLAUDE.md rule 1).
#
# Skipped (not a hard failure) when HOME is empty/unset and no --skills-dir/
# CLAGENTIC_LOADOUT_SKILLS_DIR override was given -- a caller that only
# wants the console_scripts installed, in an environment with no usable
# HOME, is not blocked by this optional step.
#
# Idempotent: each shipped skill is copied wholesale into
# <skills-dir>/<skill-name>/, overwriting only that skill's own
# subdirectory (a plain recursive copy, mirroring the venv tier's own
# "re-running installs into the SAME target" contract) -- never touching any
# OTHER skill subdirectory that may already live under the same skills dir.
#
# Runs only when the actual install proceeds -- --dry-run exits earlier
# (right after printing the resolved plan, before the install command
# itself runs), so this step is unreachable in a dry-run invocation and
# needs no separate dry-run guard of its own.
# ---------------------------------------------------------------------------

_SKILLS_SOURCE_ROOT="$SOURCE_PATH/.claude/skills"
_SHIPPED_SKILL_NAMES="loadout-init"

_install_skills() {
    if [ ! -d "$_SKILLS_SOURCE_ROOT" ]; then
        echo "$PROG: no .claude/skills/ found under $SOURCE_PATH -- skipping skill install." >&2
        return 0
    fi

    _resolved_skills_dir="$SKILLS_DIR"
    if [ -z "$_resolved_skills_dir" ]; then
        if [ -z "${HOME:-}" ]; then
            echo "$PROG: HOME is empty or unset and no --skills-dir/CLAGENTIC_LOADOUT_SKILLS_DIR override was given -- skipping skill install (console_scripts are unaffected)." >&2
            return 0
        fi
        _resolved_skills_dir="${HOME:-}/.claude/skills"
    fi

    mkdir -p "$_resolved_skills_dir"

    for _skill_name in $_SHIPPED_SKILL_NAMES; do
        _skill_source="$_SKILLS_SOURCE_ROOT/$_skill_name"
        if [ ! -d "$_skill_source" ]; then
            echo "$PROG: shipped skill $_skill_name not found at $_skill_source -- skipping." >&2
            continue
        fi
        _skill_target="$_resolved_skills_dir/$_skill_name"
        rm -rf "$_skill_target"
        cp -R "$_skill_source" "$_skill_target"
        echo "$PROG: installed skill $_skill_name -> $_skill_target" >&2
    done
}

# Skills, config seeding and the permission rule copy from SOURCE_PATH, so they
# belong to an install built from that source: a live install runs them, a
# channel install and a promotion (which switches binaries only) do not.
_LIVE_INSTALL=1
if [ "$CHANNEL" != "live" ]; then
    _LIVE_INSTALL=0
    echo "$PROG: channel install -- skipping skill install, config seeding and the permission rule (a live install runs them)." >&2
elif [ -n "$PROMOTE_CHANNEL" ]; then
    _LIVE_INSTALL=0
    echo "$PROG: promotion switches binaries only -- skipping skill install, config seeding and the permission rule; run this installer without --promote from a checkout at the promoted commit to refresh them." >&2
else
    _install_skills
fi

# ---------------------------------------------------------------------------
# Optional permission rule (opt-in; see "Permission rule" in the header).
# Calls the installer-internal helper module in the installed environment; no
# clagentic-loadout subcommand writes the rule. A failure here is
# fatal because the caller asked for the rule and would otherwise believe it
# was in place.
# ---------------------------------------------------------------------------

# Print the interpreter path a console script runs under. pip writes a
# `#!/bin/sh` wrapper whose `'''exec' <python> "$0" "$@"` line carries the
# interpreter, quoted when the path contains spaces, when the path is long; read
# that form when the shebang names a shell. Prints nothing when none is found.
_console_script_interpreter() {
    _csi_first="$(sed -n '1s/^#![[:space:]]*//p' "$1")"
    case "$_csi_first" in
        */sh | */bash)
            _csi_rest="$(sed -n "/^'''exec' /{s///;p;q;}" "$1")"
            case "$_csi_rest" in
                \"*) _csi_rest="${_csi_rest#\"}"; printf '%s\n' "${_csi_rest%%\"*}" ;;
                \'*) _csi_rest="${_csi_rest#\'}"; printf '%s\n' "${_csi_rest%%\'*}" ;;
                *) printf '%s\n' "${_csi_rest%% *}" ;;
            esac
            ;;
        *) printf '%s\n' "$_csi_first" ;;
    esac
}

_register_test_report_permission() {
    if [ "$INSTALLER" = "venv" ]; then
        _loadout_bin="$VENV_DIR/bin/clagentic-loadout"
    else
        _loadout_bin="$DEFAULT_BIN_DIR/clagentic-loadout"
    fi
    if [ ! -x "$_loadout_bin" ]; then
        _loadout_bin="$(command -v clagentic-loadout 2>/dev/null || true)"
    fi
    if [ -z "$_loadout_bin" ]; then
        echo "$PROG: cannot register the test-report permission: no clagentic-loadout executable found in $DEFAULT_BIN_DIR or on PATH." >&2
        exit "$EXIT_INSTALL_FAILED"
    fi
    # The helper is a module entry point, not a clagentic-loadout subcommand, so
    # run it with the interpreter the installed console script itself uses.
    _loadout_python="$(_console_script_interpreter "$_loadout_bin")"
    if [ -z "$_loadout_python" ] || [ ! -x "$_loadout_python" ]; then
        echo "$PROG: cannot register the test-report permission: no usable interpreter in the shebang of $_loadout_bin." >&2
        exit "$EXIT_INSTALL_FAILED"
    fi
    if [ -n "$CLAUDE_SETTINGS_FILE" ]; then
        set -- --settings-file "$CLAUDE_SETTINGS_FILE"
    else
        set --
    fi
    if ! "$_loadout_python" -m clagentic_loadout.repo_test.permission "$@" >&2; then
        echo "$PROG: registering the test-report permission failed (settings file: ${CLAUDE_SETTINGS_FILE:-<default>})." >&2
        exit "$EXIT_INSTALL_FAILED"
    fi
}

if [ "$REGISTER_TEST_REPORT_PERMISSION" -eq 1 ] && [ "$_LIVE_INSTALL" -eq 1 ]; then
    _register_test_report_permission
fi

# ---------------------------------------------------------------------------
# Git-host config seeding: write ~/.config/clagentic/loadout/
# config.yaml's `forgejo: base_url:` key -- the config-file tier
# transport.git_host_api._resolve_git_host_base reads (see docs/integration.md
# and that module's GIT_HOST_CONFIG_SECTION/GIT_HOST_CONFIG_KEY_BASE_URL
# constants, which this MUST stay in lockstep with). Section RENAMED from
# `git_host:` to `forgejo:` (lr-08b451) -- this key is Forgejo-only
# plumbing (discarded entirely on the GitHub path), and the old name read
# as "the git host for this deployment" when it never was one. The read
# side below also recognizes the pre-rename `git_host:` section name so an
# existing install's idempotency check still finds a real prior value
# there (matching _resolve_git_host_base's own legacy-section compat
# shim); the WRITE side only ever emits the new `forgejo:` name.
#
# Idempotent, never clobbers a real existing value without --git-host-base-
# url/CLAGENTIC_LOADOUT_GIT_HOST_BASE_URL being supplied THIS run: if
# config.yaml already has a forgejo.base_url (or, pre-migration, a legacy
# git_host.base_url) that is not the commented-out template, and no
# explicit URL was given this run, the file is left untouched. When
# GIT_HOST_BASE_URL is empty and there is no prior real value, a
# clearly-commented TEMPLATE line is written (never a dead localhost, never
# a baked operator host -- CLAUDE.md rule 1) so a subsequent hand-edit is a
# one-line uncomment+fill, not archaeology.
#
# Safety (write path is new; this is a NEW filesystem-write surface): the
# config dir is created mode 700 and the file mode 600 (this file is not
# secret-bearing today, but co-locating with a possible future
# credentials-adjacent key under the same root argues for the tighter
# default rather than loosening it later). GIT_HOST_BASE_URL is written as
# a single-quoted YAML scalar with any embedded single quote escaped per
# YAML rules (doubled) -- it is never interpolated into a shell command, so
# a hostile flag value cannot achieve shell injection here.
#
# Symlink handling, READ and WRITE sides (security-review finding): a
# SYMLINK found at the target config path is refused outright, before either
# side runs --
# `_target_is_symlink` below gates BOTH (1) the pre-existing-content read
# that preserves other top-level sections, via awk, and (2) the final
# replace. This function does not read through, resolve-and-validate, or
# write through a symlink at $_CONFIG_FILE under any circumstance; a
# symlink there is a refuse-and-report condition, full stop. (An EARLIER
# version of this comment claimed the write side alone was symlink-safe via
# `rm -f` unlink-before-rename -- true for the WRITE, but that framing
# undersold that the READ side, which runs first to preserve existing
# sections, had no equivalent guard. Both sides are now covered by the same
# up-front refusal.)
# ---------------------------------------------------------------------------

_CONFIG_ROOT="${HOME:-}/.config/clagentic/loadout"
_CONFIG_FILE="$_CONFIG_ROOT/config.yaml"
_GIT_HOST_TEMPLATE_MARKER="# TEMPLATE -- fill in your git host's base URL and uncomment, e.g. https://git.example.com"

_yaml_single_quote() {
    # Escape a value for a YAML single-quoted scalar: only a literal single
    # quote needs escaping (doubled), no backslash-escape processing in
    # single-quoted YAML -- so this is deliberately narrower than a general
    # shell-quoting helper.
    printf '%s' "$1" | sed "s/'/''/g"
}

_seed_git_host_config() {
    if [ -z "${HOME:-}" ]; then
        echo "$PROG: HOME is empty or unset -- skipping git-host config seeding (nothing writable to seed under)." >&2
        return 0
    fi

    # Security-review finding: refuse a SYMLINK at the target path OUTRIGHT,
    # before any read or write. `-L` is checked FIRST and independently of `-f`/
    # `-e` -- POSIX `-f`/`-e` FOLLOW a symlink to test the file it points
    # at, so a symlink pointing at a regular file would otherwise pass a
    # "-e && -f" style guard silently, and its target's contents would then
    # be read (to preserve existing sections) before this function unlinks
    # and replaces whatever sits at $_CONFIG_FILE -- a local TOCTOU /
    # confused-deputy read, distinct from (and in addition to) the write-
    # side unlink-before-rename protection below. No resolve-and-validate
    # fallback is offered: a symlink at this path is never expected in
    # normal use, so refusing outright is not a usability regression.
    if [ -L "$_CONFIG_FILE" ]; then
        echo "$PROG: $_CONFIG_FILE is a symlink -- refusing to read through or write through it. Remove the symlink and re-run (there is no option to redirect the write path; edit $_CONFIG_FILE by hand instead if needed)." >&2
        return 0
    fi

    if [ -e "$_CONFIG_FILE" ] && [ ! -f "$_CONFIG_FILE" ]; then
        echo "$PROG: $_CONFIG_FILE exists and is not a regular file -- refusing to touch it." >&2
        return 0
    fi

    _existing_real_value=""
    _read_rc=0
    if [ -f "$_CONFIG_FILE" ]; then
        # A real (non-template, non-comment) base_url line under a
        # forgejo: section (or, pre-rename, a legacy git_host: section --
        # lr-08b451 compat shim, matching _resolve_git_host_base's own
        # read-side fallback). Deliberately simple line-oriented parsing (no
        # YAML library in plain sh) -- good enough to detect "does a real
        # value already exist," which is all this idempotency check needs;
        # the actual read at resolve time goes through the real YAML loader
        # in provider_config.load_user_config_section.
        # Read to a variable (no pipe) so awk's exit status is seen: a failed
        # read must not look like "no value yet" and trigger a rewrite.
        _existing_all="$(awk '
            /^(forgejo|git_host):[ \t]*$/ { in_section=1; next }
            /^[A-Za-z_][A-Za-z0-9_]*:/ { in_section=0 }
            in_section && /^[ \t]+base_url:[ \t]*/ && !/^[ \t]*#/ {
                sub(/^[ \t]+base_url:[ \t]*/, "");
                if ($0 !~ /^[ \t]*$/) print;
            }
        ' "$_CONFIG_FILE")" || _read_rc=$?
        _existing_real_value="$(printf '%s\n' "$_existing_all" | sed -n '1p')"
    fi
    if [ "$_read_rc" -ne 0 ]; then
        echo "$PROG: forgejo.base_url not seeded: could not read $_CONFIG_FILE (awk exit $_read_rc); the file is left untouched." >&2
        return 0
    fi

    # Template-only file and no URL supplied: the rewrite would only re-emit the
    # template (moving its section to the end), so leave the file as it is.
    if [ -z "$_existing_real_value" ] && [ -z "$GIT_HOST_BASE_URL" ] && [ -f "$_CONFIG_FILE" ] \
        && grep -F -q -- "$_GIT_HOST_TEMPLATE_MARKER" "$_CONFIG_FILE"; then
        echo "$PROG: $_CONFIG_FILE already has the forgejo.base_url template -- leaving it untouched." >&2
        return 0
    fi

    if [ -n "$_existing_real_value" ] && [ -z "$GIT_HOST_BASE_URL" ]; then
        echo "$PROG: $_CONFIG_FILE already has a forgejo.base_url set -- leaving it untouched (pass --git-host-base-url to replace it)." >&2
        return 0
    fi

    mkdir -p -m 700 "$_CONFIG_ROOT"

    if [ -n "$GIT_HOST_BASE_URL" ]; then
        _quoted="$(_yaml_single_quote "$GIT_HOST_BASE_URL")"
        _base_url_line="  base_url: '$_quoted'"
        _seed_msg="seeded forgejo.base_url"
    else
        _base_url_line="  $_GIT_HOST_TEMPLATE_MARKER
  # base_url: 'https://git.example.com'"
        _seed_msg="wrote a commented forgejo.base_url TEMPLATE (no value supplied -- pass --git-host-base-url or edit $_CONFIG_FILE directly)"
    fi

    if [ -f "$_CONFIG_FILE" ]; then
        # Preserve any OTHER top-level section already in the file; only
        # the forgejo:/git_host: section(s) are rewritten -- both the new
        # and the legacy section name are stripped here so a not-yet-
        # migrated file never ends up with a stale git_host: section left
        # alongside the freshly-written forgejo: one. Simple line-oriented
        # rewrite (drop the old section(s), append the new one) -- avoids a
        # YAML-parse-then-reserialize round trip that could reformat
        # unrelated sections' comments/ordering.
        _tmp_rewrite="$_CONFIG_ROOT/.config.yaml.rewrite.$$"
        rm -f "$_tmp_rewrite"
        : > "$_tmp_rewrite"
        chmod 600 "$_tmp_rewrite"
        _rewrite_rc=0
        awk '
            /^(forgejo|git_host):[ \t]*$/ { in_section=1; next }
            /^[A-Za-z_][A-Za-z0-9_]*:/ { in_section=0 }
            !in_section { print }
        ' "$_CONFIG_FILE" >> "$_tmp_rewrite" || _rewrite_rc=$?
        if [ "$_rewrite_rc" -ne 0 ]; then
            rm -f "$_tmp_rewrite"
            echo "$PROG: forgejo.base_url not seeded: rewriting $_CONFIG_FILE failed (awk exit $_rewrite_rc); the file is left untouched." >&2
            return 0
        fi
        {
            echo "forgejo:"
            echo "$_base_url_line"
        } >> "$_tmp_rewrite"
    else
        _tmp_rewrite="$_CONFIG_ROOT/.config.yaml.rewrite.$$"
        rm -f "$_tmp_rewrite"
        {
            echo "forgejo:"
            echo "$_base_url_line"
        } > "$_tmp_rewrite"
        chmod 600 "$_tmp_rewrite"
    fi

    # Break any pre-existing symlink/file at the target path before the
    # atomic rename, rather than opening/writing through it -- a symlink
    # planted at $_CONFIG_FILE by another process/user is never followed.
    rm -f "$_CONFIG_FILE"
    mv "$_tmp_rewrite" "$_CONFIG_FILE"
    chmod 600 "$_CONFIG_FILE"

    echo "$PROG: $_seed_msg ($_CONFIG_FILE)." >&2
}

# Seed rules.groups_file. Separate from _seed_git_host_config because that
# function returns early when a real forgejo.base_url already exists, and the
# two keys are independent. The value reaches awk through the environment, so
# it is never interpolated into a shell command or an awk program.
#
# Shared by every rules.* path key: _seed_rules_key KEY VALUE LABEL, where LABEL
# is the flag name without its leading dashes (groups-file, consumers-file).
_seed_rules_key() {
    _seed_key="$1"
    _seed_value="$2"
    _seed_label="$3"
    [ -n "$_seed_value" ] || return 0
    if [ -z "${HOME:-}" ]; then
        echo "$PROG: HOME is empty or unset -- skipping $_seed_label config seeding (nothing writable to seed under)." >&2
        return 0
    fi
    if [ -L "$_CONFIG_FILE" ]; then
        echo "$PROG: $_CONFIG_FILE is a symlink -- not seeding rules.$_seed_key through it." >&2
        return 0
    fi
    if [ -e "$_CONFIG_FILE" ] && [ ! -f "$_CONFIG_FILE" ]; then
        echo "$PROG: $_CONFIG_FILE exists and is not a regular file -- not seeding rules.$_seed_key." >&2
        return 0
    fi
    if [ ! -r "$_seed_value" ]; then
        echo "$PROG: notice: ${_seed_label%-file} file $_seed_value does not exist or is not readable; writing it to rules.$_seed_key anyway." >&2
    fi

    mkdir -p -m 700 "$_CONFIG_ROOT"
    _seed_tmp="$_CONFIG_ROOT/.config.yaml.seed.$$"
    rm -f "$_seed_tmp"
    : > "$_seed_tmp"
    chmod 600 "$_seed_tmp"
    _seed_line="$_seed_key: '$(_yaml_single_quote "$_seed_value")'"
    if [ -f "$_CONFIG_FILE" ]; then
        _seed_src="$_CONFIG_FILE"
    else
        _seed_src="/dev/null"
    fi
    # Only the direct child of the top-level rules mapping is replaced: the
    # first indented line under rules: fixes the child indent, and the key at
    # any deeper level is left alone. The rules body is buffered so the new key
    # is written at that detected indent. A rules: line may carry a trailing
    # comment (still a block header) or an empty inline map (rewritten to a
    # block header); any other inline value is passed through untouched. In
    # every case the rules: line counts as seen, so no second top-level
    # rules: block is appended.
    _seed_rc=0
    SEED_LINE="$_seed_line" SEED_KEY="$_seed_key" awk '
        function flush(   i, pad) {
            pad = (indent == "") ? "  " : indent
            print pad line
            for (i = 1; i <= n; i++) print buf[i]
            n = 0
        }
        BEGIN { line = ENVIRON["SEED_LINE"]; key = ENVIRON["SEED_KEY"]; indent = ""; n = 0 }
        /^rules:[ \t]*(#.*)?$/ { if (in_rules) flush(); in_rules = 1; seen = 1; indent = ""; print; next }
        /^rules:[ \t]*\{[ \t]*\}[ \t]*(#.*)?$/ {
            if (in_rules) flush()
            in_rules = 1; seen = 1; indent = ""
            sub(/[ \t]*\{[ \t]*\}/, "")
            print
            next
        }
        /^rules:/ { if (in_rules) flush(); in_rules = 0; seen = 1; inline_map = 1; print; next }
        /^[A-Za-z_][A-Za-z0-9_]*:/ { if (in_rules) flush(); in_rules = 0 }
        in_rules {
            if (indent == "" && $0 ~ /^[ \t]+[^ \t#]/) {
                match($0, /^[ \t]+/)
                indent = substr($0, 1, RLENGTH)
            }
            if (indent != "" && index($0, indent key ":") == 1) next
            buf[++n] = $0
            next
        }
        { print }
        END {
            if (in_rules) flush()
            else if (!seen) { print "rules:"; print "  " line }
            # Exit 10 reports that the key could not be written: a non-empty
            # inline rules: mapping is user YAML this seeder does not rewrite.
            if (inline_map) exit 10
        }
    ' "$_seed_src" >> "$_seed_tmp" || _seed_rc=$?
    if [ "$_seed_rc" -ne 0 ] && [ "$_seed_rc" -ne 10 ]; then
        rm -f "$_seed_tmp"
        echo "$PROG: rules.$_seed_key not seeded: rewriting $_CONFIG_FILE failed (awk exit $_seed_rc); the file is left untouched." >&2
        return 0
    fi
    rm -f "$_CONFIG_FILE"
    mv "$_seed_tmp" "$_CONFIG_FILE"
    chmod 600 "$_CONFIG_FILE"
    if [ "$_seed_rc" -eq 10 ]; then
        echo "$PROG: rules.$_seed_key was NOT seeded: rules: in $_CONFIG_FILE is an inline mapping, which is left untouched. Add $_seed_line under rules: yourself." >&2
        return 0
    fi
    echo "$PROG: seeded rules.$_seed_key ($_CONFIG_FILE)." >&2
}

if [ "$NO_SEED_CONFIG" -eq 1 ]; then
    echo "$PROG: --no-seed-config -- skipping git-host config seeding." >&2
elif [ "$_LIVE_INSTALL" -eq 0 ]; then
    echo "$PROG: channel install or promotion -- skipping config seeding." >&2
else
    _seed_git_host_config
    _seed_rules_key groups_file "$GROUPS_FILE" groups-file
    _seed_rules_key consumers_file "$CONSUMERS_FILE" consumers-file
fi

echo "$PROG: install complete (installer=$INSTALLER)." >&2
exit "$EXIT_OK"
