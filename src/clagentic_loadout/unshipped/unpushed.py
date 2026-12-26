"""unpushed -- commits in worktrees and local branches that are not on the
origin, by id or by content.

A local head is left out when its work has arrived: it is on or under a ref of
the origin (pull request refs included, or a squash-merged branch would be
listed for ever); its tree is one the origin has, which a push that rewrites the
author still leaves; every file its commits change is the same at the default
branch tip; or every one of its patches is on the default branch. A step of a
line that has arrived has arrived with it. What remains is reported by the end
of each line of work, with every name that holds a step.

Each rule is asked of all heads in one git process, not one process per head.
"""

from __future__ import annotations

from dataclasses import dataclass

from clagentic_loadout.unshipped.git_read import Checkout
from clagentic_loadout.unshipped.origin import RemoteRefs
from clagentic_loadout.unshipped.report import Part

_DIFF = ("diff-tree", "--stdin", "-r", "--no-renames", "--no-ext-diff", "--no-textconv")
#: A landed patch is committed after the commit it repeats; this allows for
#: clocks that disagree.
_CLOCK_SLACK_SECONDS = 86400


@dataclass(frozen=True)
class _Commit:
    tree: str
    time: int
    parents: tuple[str, ...]


def _local_heads(checkout: Checkout) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """``{head: branch names}`` and ``{head: worktree paths}``."""
    branches: dict[str, list[str]] = {}
    refs = checkout.read("for-each-ref", "--format=%(objectname)%09%(refname:lstrip=2)", "refs/heads")
    for line in refs.splitlines():
        head, name = line.split("\t", 1)
        branches.setdefault(head, []).append(name)
    worktrees: dict[str, list[str]] = {}
    block: dict[str, str] = {}
    for line in [*checkout.read("worktree", "list", "--porcelain").splitlines(), ""]:
        if line:
            key, _, value = line.partition(" ")
            block[key] = value
            continue
        head = block.get("HEAD", "")
        if head.strip("0") and "bare" not in block:
            worktrees.setdefault(head, []).append(block["worktree"])
        block = {}
    return branches, worktrees


def _rev_list(checkout: Checkout, form: str, include: list[str], exclude: list[str]) -> list[str]:
    if not include:
        return []
    ids = [*include, *(f"^{i}" for i in exclude)]
    out = checkout.read("rev-list", "--stdin", f"--format={form}", stdin="".join(f"{i}\n" for i in ids))
    return [line for line in out.splitlines() if not line.startswith("commit ")]


def _under(commit: str, graph: dict[str, _Commit]) -> set[str]:
    """*commit* and every ancestor of it that is in *graph*."""
    seen = {commit}
    stack = [commit]
    while stack:
        for parent in graph[stack.pop()].parents:
            if parent in graph and parent not in seen:
                seen.add(parent)
                stack.append(parent)
    return seen


def _by_header(text: str) -> dict[str, list[str]]:
    """diff-tree --stdin output as ``{header line: its file lines}``; a file
    line holds a tab, a header never does."""
    found: dict[str, list[str]] = {}
    current: list[str] = []
    for line in text.splitlines():
        if "\t" in line:
            current.append(line)
        elif line:
            current = found.setdefault(line, [])
    return found


def _commit_changes(
    checkout: Checkout, commits: set[str], graph: dict[str, _Commit]
) -> tuple[dict[str, set[str]], dict[str, tuple[int, int]]]:
    """The files each commit changes, and the lines a non-merge commit adds and
    removes. A merge counts only the files it differs in from every parent."""
    files: dict[str, set[str]] = {c: set() for c in commits}
    lines: dict[str, tuple[int, int]] = {}
    plain = sorted(c for c in commits if len(graph[c].parents) < 2)
    merges = sorted(commits - set(plain))
    if plain:
        out = checkout.read(*_DIFF, "--root", "--numstat", stdin="".join(f"{c}\n" for c in plain))
        for commit, rows in _by_header(out).items():
            added = removed = 0
            for row in rows:
                plus, minus, path = row.split("\t", 2)
                added += int(plus) if plus.isdigit() else 0
                removed += int(minus) if minus.isdigit() else 0
                files[commit].add(path)
            lines[commit] = (added, removed)
    if merges:
        out = checkout.read(*_DIFF, "-c", "--name-status", stdin="".join(f"{c}\n" for c in merges))
        for commit, rows in _by_header(out).items():
            files[commit].update(row.split("\t", 1)[1] for row in rows)
    return files, lines


def _differing(checkout: Checkout, trees: set[str], default_tree: str) -> dict[str, set[str]]:
    """The files in which each tree differs from *default_tree*."""
    if not trees:
        return {}
    pairs = "".join(f"{tree} {default_tree}\n" for tree in sorted(trees))
    out = _by_header(checkout.read(*_DIFF, "--numstat", stdin=pairs))
    return {tree: {row.split("\t", 2)[2] for row in out.get(f"{tree} {default_tree}", [])} for tree in trees}


def _patch_ids(checkout: Checkout, commits: list[str]) -> dict[str, str]:
    """``{commit: patch id}``; a commit whose patch is empty has none."""
    if not commits:
        return {}
    patches = checkout.read(
        *_DIFF, "--root", "-p", "--full-index", stdin="".join(f"{c}\n" for c in commits)
    )
    found: dict[str, str] = {}
    for line in checkout.read("patch-id", "--stable", stdin=patches).splitlines():
        patch, commit = line.split()
        found[commit] = patch
    return found


def _on_default_by_patch(
    checkout: Checkout,
    under: dict[str, set[str]],
    graph: dict[str, _Commit],
    files: dict[str, set[str]],
    default: str,
) -> set[str]:
    """The heads of *under* whose every patch is on the default branch."""
    merges = {c for c in graph if len(graph[c].parents) > 1}
    # A merge that resolved something holds work no single patch carries.
    open_heads = [h for h, commits in under.items() if not any(files[c] for c in commits & merges)]
    plain = sorted({c for h in open_heads for c in under[h] - merges})
    if not plain:
        return set()
    since = min(graph[c].time for c in plain) - _CLOCK_SLACK_SECONDS
    landed = checkout.read("rev-list", "--no-merges", f"--max-age={since}", default).split()
    ids = _patch_ids(checkout, plain)
    there = set(_patch_ids(checkout, landed).values())
    return {
        h
        for h in open_heads
        if any(c in ids for c in under[h] - merges)
        and all(ids[c] in there for c in under[h] - merges if c in ids)
    }


def never_pushed(checkout: Checkout, remote: RemoteRefs, *, now: float) -> Part:
    branches, worktrees = _local_heads(checkout)
    heads = sorted({*branches, *worktrees})
    part = Part()
    wanted = sorted(set(remote.refs.values()))
    present = checkout.present_commits(wanted)
    missing = len(wanted) - len(present)
    if missing:
        part.notes.append(
            f"{missing} ref(s) of the origin name objects that are not in the checkout, so they "
            f"were not compared and more may be listed than is unpushed"
        )
    known = sorted(set(present.values()))

    graph: dict[str, _Commit] = {}
    for line in _rev_list(checkout, "%H%x09%T%x09%ct%x09%P", heads, known):
        commit, tree, time, parents = line.split("\t")
        graph[commit] = _Commit(tree, int(time), tuple(parents.split()))
    under = {h: _under(h, graph) for h in heads if h in graph}
    if not under:
        return part

    arrived_trees = set(_rev_list(checkout, "%T", known, []))
    arrived = {h for h in under if graph[h].tree in arrived_trees}

    in_question = {c for h, commits in under.items() if h not in arrived for c in commits}
    everything = {c for commits in under.values() for c in commits}
    files, lines = _commit_changes(checkout, everything, graph)

    default = present.get(remote.default_tip)
    if default is None:
        part.notes.append(
            "the default branch tip is not in the checkout, so work that is on it by content "
            "may be listed"
        )
    elif in_question:
        default_tree = checkout.read("rev-list", "--no-walk", "--format=%T", default).split()[-1]
        rest = {h: under[h] for h in under if h not in arrived}
        differing = _differing(checkout, {graph[h].tree for h in rest}, default_tree)
        arrived |= {
            h for h, commits in rest.items() if not set().union(*(files[c] for c in commits)) & differing[graph[h].tree]
        }
        rest = {h: commits for h, commits in rest.items() if h not in arrived}
        arrived |= _on_default_by_patch(checkout, rest, graph, files, default)

    landed = set().union(*(under[h] for h in arrived))
    open_heads = [h for h in under if h not in landed]
    inner = set().union(*(under[h] - {h} for h in open_heads))
    for end in (h for h in open_heads if h not in inner):
        line = under[end]
        steps = sorted(h for h in line if h in branches or h in worktrees)
        newest = max(graph[c].time for c in line)
        part.entries.append(
            {
                "head": end,
                "branches": sorted(n for h in steps for n in branches.get(h, ())),
                "worktrees": sorted(p for h in steps for p in worktrees.get(h, ())),
                "commits": len(line),
                "lines_added": sum(lines.get(c, (0, 0))[0] for c in line),
                "lines_removed": sum(lines.get(c, (0, 0))[1] for c in line),
                "age_seconds": max(0, int(now) - newest),
            }
        )
    return part
