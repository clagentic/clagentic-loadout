"""config_show.keyedit -- the pure part of `config set`: parse KEY=VALUE pairs,
apply them to a mapping, and name the key paths that changed.

Nothing here reads or writes a file, and no message it raises carries a VALUE.
"""

from __future__ import annotations

import copy
from typing import Any

import yaml

MISSING = object()


class PairError(ValueError):
    """A pair that cannot be applied. `detail` names the KEY (or the argument's
    position), never the VALUE."""


Pair = tuple[str, tuple[str, ...], Any]


def parse_pair(index: int, arg: str) -> Pair:
    """Split one `KEY=VALUE` argument into (key, path, value); VALUE is YAML."""
    key, sep, text = arg.partition("=")
    if not sep:
        raise PairError(f"argument {index} has no '=': expected KEY=VALUE")
    if not key.strip():
        raise PairError(f"argument {index} has an empty KEY")
    path = tuple(key.split("."))
    if any(not segment.strip() for segment in path):
        raise PairError(f"key {key!r} has an empty path segment")
    try:
        value = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        # Parser text quotes the value; report the class only.
        raise PairError(f"the value for {key!r} is not valid YAML ({type(exc).__name__})") from exc
    return key, path, value


def check_overlap(pairs: list[Pair]) -> None:
    """Refuse a call where one KEY equals, or is a dotted-path prefix of, another:
    the later pair would replace the earlier one, so the changed list would lie."""
    for i, (key_a, path_a, _va) in enumerate(pairs):
        for key_b, path_b, _vb in pairs[i + 1 :]:
            shorter = min(len(path_a), len(path_b))
            if path_a[:shorter] == path_b[:shorter]:
                raise PairError(f"keys {key_a!r} and {key_b!r} overlap: one replaces the other; give each path once")


def strict_equal(a: Any, b: Any) -> bool:
    """Equality that keeps `1`, `True` and `1.0` apart, recursively."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        # Keys are typed too: dict lookup alone would alias 1, True and 1.0.
        typed_b = {(type(k), k): v for k, v in b.items()}
        return len(a) == len(b) and all(
            (type(k), k) in typed_b and strict_equal(v, typed_b[(type(k), k)]) for k, v in a.items()
        )
    if isinstance(a, list):
        return len(a) == len(b) and all(strict_equal(x, y) for x, y in zip(a, b))
    return a == b


def lookup(config: dict, path: tuple[str, ...]) -> Any:
    node: Any = config
    for segment in path:
        if not isinstance(node, dict) or segment not in node:
            return MISSING
        node = node[segment]
    return node


def apply_pairs(config: dict | None, pairs: list[Pair]) -> tuple[dict, list[str]]:
    """The mapping with every pair applied (missing mappings created), and the
    key paths whose value differs from *config*, in request order."""
    original = config or {}
    result = copy.deepcopy(original)
    for key, path, value in pairs:
        node = result
        for depth, segment in enumerate(path[:-1], start=1):
            nxt = node.get(segment, MISSING)
            if nxt is MISSING:
                nxt = node[segment] = {}
            elif not isinstance(nxt, dict):
                raise PairError(f"{'.'.join(path[:depth])!r} is not a mapping, so {key!r} cannot be set")
            node = nxt
        node[path[-1]] = copy.deepcopy(value)
    changed: list[str] = []
    for key, path, _value in pairs:
        if key in changed:
            continue
        old, new = lookup(original, path), lookup(result, path)
        if old is MISSING or new is MISSING or not strict_equal(old, new):
            changed.append(key)
    return result, changed


def touches_section(pairs: list[Pair], section: str) -> bool:
    return any(path[0] == section for _key, path, _value in pairs)


def scrub(message: str, pairs: list[Pair]) -> str:
    """*message* with every quoted rendering of a requested string value, or of a
    key inside a requested mapping value, replaced; owner validators quote the
    offending value."""
    secrets: list[str] = []

    def collect(node: Any) -> None:
        if isinstance(node, str):
            secrets.append(node)
        elif isinstance(node, dict):
            for k, v in node.items():
                collect(k)
                collect(v)
        elif isinstance(node, list):
            for item in node:
                collect(item)

    for _key, _path, value in pairs:
        collect(value)
    for text in sorted(set(secrets), key=len, reverse=True):
        message = message.replace(repr(text), "[value]")
    return message
