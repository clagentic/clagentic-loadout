"""workfile.store -- the files on disk::

    <root>/.lock                              held by every call that changes the store
    <root>/<encoded key>/<encoded name>       one header line, then the caller's bytes

The header holds the put time and the end. A file ends at that end or at its put
time plus the ``max_days`` now in force, whichever is first; file timestamps are
never read for this. Header and bytes are written in one atomic replace.

An entry without a valid header is not this verb's: it is never listed, fetched,
counted or deleted. No symlink below the root is followed.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import stat
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, unquote

from clagentic_loadout.workfile.config import CONFIG_SECTION, KEY_MAX_TOTAL_MB, Settings

_DAY = 24 * 60 * 60
_LOCK_NAME = ".lock"
LOCK_WAIT_SECONDS = 10.0
_DIR_MODE = 0o700
_FILE_MODE = 0o600
#: The temp file of the atomic writer is ``.<name>.<32 hex digits>.tmp``; the
#: longest stored name leaves room for it in a 255-byte file name.
MAX_ENCODED_BYTES = 255 - len("..") - 32 - len(".tmp")
_TEMP_RE = re.compile(r"\.(.+)\.[0-9a-f]{32}\.tmp")
_MARK = b"clagentic-workfile 1"
_HEADER_RE = re.compile(re.escape(_MARK) + rb" (\d{1,12}) (\d{1,12})\n")
_HEADER_BYTES = 64


class UsageError(ValueError):
    """A key or name that cannot be stored."""


class StoreError(Exception):
    """The store cannot be used."""


class FullError(Exception):
    """The file does not fit beside the live files."""


@dataclass(frozen=True)
class Entry:
    key: str
    name: str
    size: int
    ends: int


@dataclass(frozen=True)
class SweepResult:
    removed: int
    failed: tuple[str, ...]


def _encoded(text: str) -> str:
    # '.' too, so no stored name is '.', '..', the lock or a temp file.
    return quote(text, safe="").replace(".", "%2E")


def encode(text: str, what: str) -> str:
    """The file name *text* is stored under. Raises UsageError."""
    if not text:
        raise UsageError(f"the {what} is empty")
    try:
        name = _encoded(text)
    except UnicodeError:
        raise UsageError(f"the {what} is not valid text: {text!r}") from None
    if len(name) > MAX_ENCODED_BYTES:
        raise UsageError(
            f"the {what} is too long to store: {len(name)} bytes once encoded, "
            f"at most {MAX_ENCODED_BYTES}"
        )
    return name


def _decoded(name: str) -> str | None:
    """The text *name* stands for, or None when this verb would not have written it."""
    try:
        text = unquote(name, errors="strict")
        return text if text and len(name) <= MAX_ENCODED_BYTES and _encoded(text) == name else None
    except UnicodeError:
        return None


@contextlib.contextmanager
def _directory(path: Path) -> Iterator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


@contextlib.contextmanager
def _own_file(
    dir_fd: int, name: str, *, report_unreadable: bool = False
) -> Iterator[tuple[int, int, int, int] | None]:
    """(descriptor past the header, put time, end, size of the caller's bytes) of
    a file this verb wrote, or None for anything else and for nothing. A file that
    may not be opened cannot be recognised, so it is None too, unless
    *report_unreadable* asks for the PermissionError."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as exc:
        # A symlink, a socket, or gone meanwhile. Anything else is a real failure.
        unreadable = isinstance(exc, PermissionError) and not report_unreadable
        if not unreadable and exc.errno not in (errno.ELOOP, errno.ENOENT, errno.ENXIO):
            raise
        yield None
        return
    try:
        info = os.fstat(fd)
        match = _HEADER_RE.match(os.read(fd, _HEADER_BYTES)) if stat.S_ISREG(info.st_mode) else None
        if match is None:
            yield None
        else:
            os.lseek(fd, match.end(), os.SEEK_SET)
            yield fd, int(match[1]), int(match[2]), info.st_size - match.end()
    finally:
        os.close(fd)


class Store:
    def __init__(self, settings: Settings, *, clock: Callable[[], float] = time.time) -> None:
        self.settings = settings
        self.root = settings.root
        self._clock = clock

    # -- reading ------------------------------------------------------------

    def _exists(self) -> bool:
        """False when there is no store yet. Raises StoreError."""
        try:
            info = os.stat(self.root)
        except FileNotFoundError:
            return False
        except OSError as exc:
            raise self._unusable(exc) from exc
        if not stat.S_ISDIR(info.st_mode):
            raise StoreError(f"the working files directory {str(self.root)!r} is not a directory")
        return True

    def _unusable(self, exc: OSError) -> StoreError:
        return StoreError(f"the working files directory {str(self.root)!r} cannot be used: {exc}")

    def _key_dirs(self) -> Iterator[tuple[str, str]]:
        """(key, directory name) of each directory that may hold files of a key."""
        with os.scandir(self.root) as entries:
            found = sorted(e.name for e in entries if e.is_dir(follow_symlinks=False))
        for dir_name in found:
            key = _decoded(dir_name)
            if key is not None:
                yield key, dir_name

    def _ends(self, put_at: int, end: int) -> int:
        return min(end, put_at + self.settings.max_days * _DAY)

    def _ended(self, put_at: int, end: int) -> bool:
        return self._clock() >= self._ends(put_at, end)

    def entries(self, key: str | None = None) -> list[Entry]:
        """The live files, of *key* or of every key. Raises UsageError, StoreError."""
        wanted = None if key is None else encode(key, "key")
        if not self._exists():
            return []
        found: list[Entry] = []
        try:
            for owner, dir_name in self._key_dirs():
                if wanted is not None and dir_name != wanted:
                    continue
                with contextlib.suppress(FileNotFoundError), _directory(self.root / dir_name) as fd:
                    for file_name in os.listdir(fd):
                        name = _decoded(file_name)
                        if name is None:
                            continue
                        with _own_file(fd, file_name) as own:
                            if own is not None and not self._ended(own[1], own[2]):
                                found.append(Entry(owner, name, own[3], self._ends(own[1], own[2])))
        except OSError as exc:
            raise self._unusable(exc) from exc
        return sorted(found, key=lambda entry: (entry.key, entry.name))

    def read(self, key: str, name: str) -> bytes | None:
        """The bytes put under *key* and *name*, or None when no live file is
        there. Raises UsageError, StoreError."""
        dir_name, file_name = encode(key, "key"), encode(name, "name")
        if not self._exists():
            return None
        try:
            with _directory(self.root / dir_name) as fd, _own_file(fd, file_name) as own:
                if own is None or self._ended(own[1], own[2]):
                    return None
                with os.fdopen(os.dup(own[0]), "rb") as handle:
                    return handle.read()
        except OSError as exc:
            # No such key: nothing there, or something that is not its directory.
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                return None
            raise self._unusable(exc) from exc

    # -- changing -----------------------------------------------------------

    @contextlib.contextmanager
    def _locked(self) -> Iterator[None]:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        fd = os.open(self.root / _LOCK_NAME, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, _FILE_MODE)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise StoreError(
                            f"another call has held the lock of {str(self.root)!r} for "
                            f"{LOCK_WAIT_SECONDS:g} seconds"
                        ) from None
                    time.sleep(0.02)
            yield
        finally:
            os.close(fd)

    def put(self, key: str, name: str, data: bytes, days: int) -> Entry:
        """Keep *data* under *key* and *name* for *days*, replacing what is there.
        Raises UsageError, FullError, StoreError."""
        # Imported here: the review package imports modules that sweep this store.
        from clagentic_loadout.review.atomic_io import (
            create_private_dir,
            ensure_private_dir,
            write_bytes_atomic,
        )

        dir_name, file_name = encode(key, "key"), encode(name, "name")
        directory = self.root / dir_name
        try:
            create_private_dir(self.root)
            with self._locked():
                self._sweep_locked()
                if os.path.lexists(directory):
                    if not stat.S_ISDIR(os.lstat(directory).st_mode):
                        raise StoreError(f"{str(directory)!r} is not a directory of this store")
                    self._refuse_foreign(directory, file_name)
                self._refuse_overfull(key, name, len(data))
                ensure_private_dir(directory)
                put_at = int(self._clock())
                end = put_at + days * _DAY
                header = b"%s %d %d\n" % (_MARK, put_at, end)
                write_bytes_atomic(directory / file_name, header + data, mode=_FILE_MODE)
        except OSError as exc:
            if exc.errno == errno.ENAMETOOLONG:
                raise UsageError(f"the key or name is too long to store: {exc}") from exc
            raise self._unusable(exc) from exc
        return Entry(key, name, len(data), self._ends(put_at, end))

    def _refuse_foreign(self, directory: Path, file_name: str) -> None:
        with _directory(directory) as fd, _own_file(fd, file_name) as own:
            if own is None and os.path.lexists(directory / file_name):
                raise StoreError(
                    f"{str(directory / file_name)!r} was not written by this verb; "
                    "it is left as it is"
                )

    def _refuse_overfull(self, key: str, name: str, size: int) -> None:
        live = self.entries()
        used = sum(e.size for e in live)
        freed = sum(e.size for e in live if (e.key, e.name) == (key, name))
        limit = self.settings.max_total_bytes
        if used - freed + size <= limit:
            return
        by_key: Counter[str] = Counter()
        for entry in live:
            by_key[entry.key] += entry.size
        largest = ", ".join(f"{json.dumps(k)} {n} bytes" for k, n in by_key.most_common(3))
        what = "the file is larger than the limit" if size > limit else f"{size} bytes do not fit"
        raise FullError(
            f"{what}; nothing was written. Limit {CONFIG_SECTION}.{KEY_MAX_TOTAL_MB} = "
            f"{self.settings.max_total_mb} ({limit} bytes), in use {used} bytes"
            f"{f' (replacing the file would free {freed})' if freed else ''}, "
            f"largest keys: {largest or 'none'}"
        )

    def remove(self, key: str, name: str | None = None) -> int:
        """Delete the file under *key* and *name*, or every file of *key*.
        Returns how many went. Raises UsageError, StoreError."""
        dir_name = encode(key, "key")
        wanted = None if name is None else encode(name, "name")
        if not self._exists():
            return 0
        directory = self.root / dir_name
        removed = 0
        try:
            with self._locked():
                if not os.path.lexists(directory) or not stat.S_ISDIR(os.lstat(directory).st_mode):
                    return 0
                with _directory(directory) as fd:
                    for file_name in os.listdir(fd) if wanted is None else [wanted]:
                        if _decoded(file_name) is None:
                            continue
                        with _own_file(fd, file_name) as own:
                            if own is not None:
                                os.unlink(file_name, dir_fd=fd)
                                removed += 1
                if removed:
                    self._drop_if_empty(directory)
        except OSError as exc:
            raise self._unusable(exc) from exc
        return removed

    def sweep(self) -> SweepResult:
        """Delete ended files, temp files of killed puts and emptied key
        directories. Creates no store. Raises StoreError."""
        if not self._exists():
            return SweepResult(0, ())
        try:
            with self._locked():
                return self._sweep_locked()
        except OSError as exc:
            raise self._unusable(exc) from exc

    def _sweep_locked(self) -> SweepResult:
        removed, failed = 0, []
        for _key, dir_name in self._key_dirs():
            directory = self.root / dir_name
            before = removed
            try:
                with _directory(directory) as fd:
                    for file_name in os.listdir(fd):
                        try:
                            removed += self._sweep_file(fd, file_name)
                        except OSError as exc:
                            failed.append(f"{directory / file_name}: {exc.strerror}")
                # An empty directory nothing was taken from may be somebody else's.
                if removed > before:
                    self._drop_if_empty(directory)
            except OSError as exc:
                failed.append(f"{directory}: {exc.strerror}")
        return SweepResult(removed, tuple(failed))

    def _sweep_file(self, fd: int, file_name: str) -> int:
        temp = _TEMP_RE.fullmatch(file_name)
        if temp is not None:
            # Under the lock no put is writing, so this one's put was killed.
            info = os.stat(file_name, dir_fd=fd, follow_symlinks=False)
            if _decoded(temp[1]) is None or not stat.S_ISREG(info.st_mode):
                return 0
        elif _decoded(file_name) is None:
            return 0
        else:
            with _own_file(fd, file_name, report_unreadable=True) as own:
                if own is None or not self._ended(own[1], own[2]):
                    return 0
        os.unlink(file_name, dir_fd=fd)
        return 1

    def _drop_if_empty(self, directory: Path) -> None:
        # Only a directory with the mode this verb gives its own.
        if stat.S_IMODE(os.lstat(directory).st_mode) != _DIR_MODE:
            return
        try:
            os.rmdir(directory)
        except OSError as exc:
            if exc.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                raise
