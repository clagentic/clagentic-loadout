"""session.pin -- same-host address pinning for the sandbox network allowlist.

A listed ``host:port`` that resolves to an address this machine owns needs the
``<address>:<port>`` entry as well, or the sandbox proxy refuses the service.
The entries are generated at build time from resolution and are never read from
config. Resolution and the local-address check are injectable so tests drive
the real entry point with synthetic names and documentation addresses.
"""

from __future__ import annotations

import contextlib
import fcntl
import ipaddress
import json
import os
import re
import socket
import time
from pathlib import Path
from typing import Callable, Iterator, Sequence

from clagentic_loadout.artifact_store import StoreKind

Resolver = Callable[[str], Sequence[str]]
LocalCheck = Callable[[str], bool]
VisibilityCheck = Callable[[], bool]

RECORD_FILE = "pins.json"
RECORD_VERSION = 1
_LOCK_WAIT_SECONDS = 5.0
CONFIG_SECTION = "session_pins"
#: Secret-key disposition of `session_pins:` for `config show`.
CONFIG_SECRET_KEYS = ({"section": CONFIG_SECTION, "reason": "a store directory path only"},)
_RECORD_STORE = StoreKind(
    label="session pin record",
    env_var="CLAGENTIC_LOADOUT_SESSION_PINS_DIR",
    section=CONFIG_SECTION,
    key="dir",
    default_subdir="session-pins",
)


def split_host_port(entry: str) -> tuple[str, str | None]:
    """``host`` or ``host:port`` (also ``[v6]:port``) -> (host, port or None)."""
    if entry.startswith("["):
        host, _, rest = entry[1:].partition("]")
        return host, (rest[1:] if rest.startswith(":") and rest[1:] else None)
    if entry.count(":") == 1:
        host, _, port = entry.partition(":")
        return host, (port or None)
    return entry, None


def system_resolver(host: str) -> list[str]:
    """Every address *host* resolves to, de-duplicated; raises OSError when it
    does not resolve."""
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    seen: list[str] = []
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        if addr not in seen:
            seen.append(addr)
    return seen


def system_is_local(address: str) -> bool:
    """Whether this machine owns *address*: loopback, or one a bind succeeds on."""
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return False
    if parsed.is_loopback:
        return True
    family = socket.AF_INET6 if parsed.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as probe:
            probe.bind((address, 0))
    except OSError:
        return False
    return True


def system_has_visibility() -> bool:
    """Whether this process can see the machine's own addresses: at least one
    network interface that is not loopback. A sandbox network namespace holds
    only loopback, where resolution and a bind test answer differently from the
    host, so a build there must not compute pins. Loopback is judged by name
    (``lo``, ``lo0``, ...), the one form every platform's interface listing
    gives. When the interfaces cannot be listed the check answers True: the
    build then computes pins exactly as it always did."""
    try:
        names = [name for _, name in socket.if_nameindex()]
    except (OSError, AttributeError):
        return True
    return any(not re.fullmatch(r"lo\d*", name) for name in names)


def _address_entry(address: str, port: str) -> str:
    return f"[{address}]:{port}" if ":" in address else f"{address}:{port}"


def _pinnable(entry: str) -> tuple[str, str | None] | None:
    """(host, port) of a listed *entry* that names one address to pin, None for
    an empty host or a wildcard pattern."""
    host, port = split_host_port(entry)
    if not host or host.startswith("*"):
        return None
    return host, port


def computed_pins(
    hosts: Sequence[str], resolver: Resolver, is_local: LocalCheck
) -> tuple[dict[str, list[str]], list[str]]:
    """({listed entry: its address entries}, warnings). A host that resolves but
    is not this machine's, or lists no port, maps to an empty list: it was
    computed. A host that does not resolve is absent from the mapping."""
    pins: dict[str, list[str]] = {}
    warnings: list[str] = []
    for entry in hosts:
        parsed = _pinnable(entry)
        if parsed is None:
            continue
        host, port = parsed
        try:
            addresses = list(resolver(host))
        except OSError as exc:
            warnings.append(
                f"host {entry!r} does not resolve ({exc}); kept by name, no address entry"
            )
            continue
        pins[entry] = []
        local = [a for a in addresses if is_local(a)]
        if not local:
            continue
        if port is None:
            warnings.append(
                f"host {entry!r} resolves to this machine but lists no port; no address "
                "entry is added because an address entry without a port would admit every port"
            )
            continue
        for address in local:
            pinned = _address_entry(address, port)
            if pinned not in pins[entry]:
                pins[entry].append(pinned)
    return pins, warnings


def _flatten(pins: dict[str, list[str]], hosts: Sequence[str]) -> list[str]:
    entries: list[str] = []
    for entry in hosts:
        for pinned in pins.get(entry, ()):
            if pinned not in entries:
                entries.append(pinned)
    return entries


def pinned_entries(
    hosts: Sequence[str], resolver: Resolver, is_local: LocalCheck
) -> tuple[list[str], list[str]]:
    """(address entries, warnings) for the listed *hosts*, computed by live
    resolution. Wildcard patterns are skipped: they name no single address to
    resolve."""
    pins, warnings = computed_pins(hosts, resolver, is_local)
    return _flatten(pins, hosts), warnings


def pin_record_path(*, config_root: str | Path | None = None) -> Path:
    """The pin record file, under loadout's state root (environment variable,
    then the ``session_pins.dir`` user config key, then
    ``<user config root>/state/session-pins``). Not created here."""
    from clagentic_loadout.artifact_store import resolve_root

    return resolve_root(_RECORD_STORE, config_root=config_root) / RECORD_FILE


def _read_record(path: Path) -> tuple[dict[str, list[str]], str | None]:
    """(record entries, problem). A missing or unreadable record is an empty
    record plus a sentence naming what was found."""
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, "it does not exist"
    except (OSError, ValueError) as exc:
        return {}, f"it cannot be read ({exc})"
    hosts = doc.get("hosts") if isinstance(doc, dict) else None
    if not isinstance(hosts, dict):
        return {}, "it holds no hosts mapping"
    entries = {
        key: list(value)
        for key, value in hosts.items()
        if isinstance(value, list) and all(isinstance(item, str) for item in value)
    }
    return entries, None


@contextlib.contextmanager
def _record_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive advisory lock on a lock file beside the record, so the
    read-merge-write of concurrent builds cannot drop each other's entries.
    Raises OSError when the directory or lock file cannot be made or the lock is
    not granted within the wait."""
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    fd = os.open(path.parent / (path.name + ".lock"), os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        deadline = time.monotonic() + _LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"the lock beside {str(path)!r} was not granted within "
                        f"{_LOCK_WAIT_SECONDS:g}s"
                    ) from None
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _merge_into_record(path: Path, pins: dict[str, list[str]]) -> None:
    """Replace the entries of the hosts in *pins* in the record at *path*, keeping
    the rest. The whole read, merge and atomic write runs under the record lock."""
    from clagentic_loadout.review.atomic_io import write_bytes_atomic

    with _record_lock(path):
        known, _ = _read_record(path)
        merged = {**known, **pins}
        if merged == known and path.exists():
            return
        payload = json.dumps({"version": RECORD_VERSION, "hosts": merged}, indent=2, sort_keys=True)
        write_bytes_atomic(path, payload.encode("utf-8") + b"\n", mode=0o644)
        os.chmod(path, 0o644)


def pins_for_layer(
    hosts: Sequence[str],
    resolver: Resolver,
    is_local: LocalCheck,
    *,
    record_path: Path,
    has_visibility: Callable[[], bool],
) -> tuple[list[str], list[str]]:
    """(address entries, warnings) for a layer build.

    A build that can see this machine's addresses computes the pins and records
    them at *record_path* (replacing the entries of the hosts it computed, keeping
    the rest). A build that cannot (``has_visibility`` False) neither resolves nor
    binds: it takes each listed host's pins from the record and warns, naming the
    record. A listed host with no record entry gets no pin and a warning."""
    if has_visibility():
        pins, warnings = computed_pins(hosts, resolver, is_local)
        if pins:
            try:
                _merge_into_record(record_path, pins)
            except OSError as exc:
                warnings.append(f"pin record {str(record_path)!r} could not be written: {exc}")
        return _flatten(pins, hosts), warnings

    listed = [e for e in hosts if _pinnable(e) is not None]
    if not listed:
        return [], []
    known, problem = _read_record(record_path)
    warnings = [
        f"this network namespace has no non-loopback interface, so same-host pins are not "
        f"computed; pins were read from the record {str(record_path)!r}"
        + (f" ({problem})" if problem else "")
    ]
    for entry in listed:
        if entry not in known:
            warnings.append(
                f"host {entry!r}: the pin could not be computed in this network namespace "
                f"and no record exists for it in {str(record_path)!r}; no address entry is added"
            )
    return _flatten(known, hosts), warnings
