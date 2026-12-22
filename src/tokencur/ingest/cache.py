"""Scan cache: what each log file gave, so a rescan reads only what changed.

Every command scans the agents' logs, and Claude Code's grow to gigabytes:
reading them all again each time took most of a run (2026-11-17: 13 of
17 s for 3.2 GB). Transcripts only grow while a session is open and are
left alone after it, so what a file gave is kept here with the file's size
and modification time, and reused while both still match (ADR 0019).

- What is kept per file is what an ingester already takes from it:
  usage metadata, counters, ids and times, never message content.
- A file modified within ``SETTLED`` of being read is not kept: a later
  rewrite in the same tick of the file system's clock, at the same size,
  would look unchanged (the "racy git" case).
- Parts are kept for each version of the code that reads a source's logs
  (``Reader.read_version``), so two versions of tokencur on one machine
  each find theirs instead of discarding the other's (ADR 0024). A version
  no run has used for two weeks is forgotten.
- It is a cache: deleting it costs one full read, and an error reading or
  writing it only means the logs are read instead.
- A long read saves what it has as it goes, so one cut short (a hook's
  timeout) goes on from there the next time instead of starting over.

Location: ``$TOKENCUR_CACHE`` if set (``off`` turns the cache off), else
``$XDG_CACHE_HOME/tokencur/scan-cache.sqlite3`` (``~/.cache/...``).
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from collections.abc import Container
from contextlib import suppress
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from tokencur.ingest.reader import Reader

#: How long a file must have stood unmodified before what it gave is kept.
SETTLED_NS = 2_000_000_000
#: How often a scan saves the parts it has read.
_SAVE_EVERY_S = 5.0
#: How long the parts of a version that no run uses are kept.
_KEEP_UNUSED = timedelta(days=14)

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS parts (path TEXT NOT NULL, reader TEXT NOT NULL,"
    " size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, part TEXT NOT NULL,"
    " PRIMARY KEY (path, reader))",
    # Whose parts there are, and the last day each was used.
    "CREATE TABLE IF NOT EXISTS readers (reader TEXT PRIMARY KEY, used_on TEXT NOT NULL)",
)


def default_path() -> Path | None:
    """Where the cache lives, or None when ``TOKENCUR_CACHE=off``."""
    override = os.environ.get("TOKENCUR_CACHE")
    if override == "off":
        return None
    if override:
        return Path(override).expanduser()
    cache_home = os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache"
    return Path(cache_home) / "tokencur" / "scan-cache.sqlite3"


def settled(stat: os.stat_result) -> bool:
    """Whether a file has stood unmodified long enough for its size and
    modification time to tell a later version of it apart. Ask before
    reading it: what matters is what the file did until its ``stat``."""
    return time.time_ns() - stat.st_mtime_ns >= SETTLED_NS


def file_name(path: Path) -> str | bytes:
    """A path as a database can keep it: its text, or its bytes when it
    holds some that are no text, which SQLite would refuse."""
    name = str(path.absolute())
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return os.fsencode(name)
    return name


def log_files(root: Path) -> list[Path]:
    """The ``.jsonl`` logs under ``root``, in the order they are joined."""
    return sorted(root.rglob("*.jsonl"))


def file_parts(root: Path, reader: Reader) -> list[Any]:
    """The part of each of ``reader``'s logs under ``root``, in the order
    they are joined: kept from the cache when the file is unchanged, read
    otherwise."""
    paths = reader.files(root)
    with FileCache(root, reader) as files:
        # Each stat comes before its read: a later write makes it stale.
        parts = [files.part(path, path.stat()) for path in paths]
        files.keep_only({file_name(path) for path in paths})
    return parts


class FileCache:
    """The parts that ``reader`` got from the files under one root.

    ``part`` gives a file's part, kept while its size and modification time
    still match and read again otherwise; ``keep_only`` forgets the files
    that are gone. Parts are kept as JSON values. ``close`` saves the parts
    read, and so does leaving a ``with`` block.
    """

    def __init__(self, root: Path, reader: Reader, path: Path | None = None) -> None:
        self._root = root
        self._reader = reader
        self._name = f"{reader.source} {reader.read_version}"
        self._path = default_path() if path is None else path
        self._new: dict[str | bytes, tuple[int, int, str]] = {}
        self._saved = time.monotonic()
        self._conn: sqlite3.Connection | None = None
        if self._path is not None:
            self._open(self._path)

    def __enter__(self) -> FileCache:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        self._save()
        self._close()

    def part(self, path: Path, stat: os.stat_result) -> Any:
        """The part of the file ``path``, which ``stat`` describes."""
        kept = self.get(path, stat)
        if kept is not None and self._reader.load is not None:
            try:
                return self._reader.load(kept)
            except (KeyError, TypeError, ValueError):
                pass  # not a part this code kept: read the file again
        keep = self._conn is not None and settled(stat)
        part = self._reader.read(self._root, path)
        if keep:  # else still being written, or racy: read it again next time
            self._new[file_name(path)] = (
                stat.st_size,
                stat.st_mtime_ns,
                json.dumps(part.to_json()),
            )
            if time.monotonic() - self._saved >= _SAVE_EVERY_S:
                self._save()
        return part

    def get(self, path: Path, stat: os.stat_result) -> Any:
        if self._conn is None:
            return None
        try:
            row = self._conn.execute(
                "SELECT part FROM parts "
                "WHERE path = ? AND reader = ? AND size = ? AND mtime_ns = ?",
                (file_name(path), self._name, stat.st_size, stat.st_mtime_ns),
            ).fetchone()
        except sqlite3.Error as exc:
            self._give_up(exc)
            return None
        try:
            return None if row is None else json.loads(row[0])
        except ValueError:
            return None

    def keep_only(self, names: Container[str | bytes]) -> None:
        """Forget the files under the root whose ``file_name`` is not one of
        ``names``."""
        if self._conn is None:
            return
        try:
            kept = self._conn.execute(
                f"SELECT DISTINCT path FROM parts WHERE {_UNDER}", _under(self._root)
            ).fetchall()
            gone = [row for row in kept if row[0] not in names]
            if gone:
                with self._conn as conn:
                    conn.executemany("DELETE FROM parts WHERE path = ?", gone)
        except sqlite3.Error as exc:
            self._give_up(exc)

    def _save(self) -> None:
        self._saved = time.monotonic()
        rows = [(name, self._name, *part) for name, part in self._new.items()]
        self._new = {}
        if self._conn is None or not rows:
            return
        try:
            with self._conn as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO parts VALUES (?, ?, ?, ?, ?)", rows
                )
        except sqlite3.Error as exc:
            self._give_up(exc)

    def _open(self, path: Path) -> None:
        today = date.today()
        used_on = "SELECT used_on FROM readers WHERE reader = ?"
        try:
            self._conn = conn = _connect(path)
            used = conn.execute(used_on, (self._name,)).fetchone()
            if used == (today.isoformat(),):
                return
            with conn:  # the first run of the day
                conn.execute("BEGIN IMMEDIATE")
                if used is None:
                    _take_over(conn, self._reader, self._name)
                conn.execute(
                    "INSERT OR REPLACE INTO readers VALUES (?, ?)",
                    (self._name, today.isoformat()),
                )
                dropped = _forget_unused(conn, today)
            if dropped:
                with suppress(sqlite3.OperationalError):  # another run is at it
                    conn.execute("VACUUM")
        except (OSError, sqlite3.Error) as exc:
            self._give_up(exc)

    def _give_up(self, exc: Exception) -> None:
        """Go on without the cache: this run reads the logs instead."""
        assert self._path is not None
        _warn(self._path, exc)
        self._close()

    def _close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None


# Compared as bytes, which a name kept as text and one that is not share.
_UNDER = "substr(CAST(path AS BLOB), 1, ?) = ?"


def _under(root: Path) -> tuple[int, bytes]:
    prefix = os.fsencode(f"{root.absolute()}{os.sep}")
    return len(prefix), prefix


#: How ``readers`` names the parts of tokencur 0.18 and older, which keep them
#: in two tables of their own, ``files`` and ``meta``, and do not say when they
#: run: they do while what those hold changes.
_BEFORE = "tokencur before 0.19"


def _take_over(conn: sqlite3.Connection, reader: Reader, name: str) -> None:
    """Start with what an older tokencur read, where that is what ``reader``
    gives: an upgrade then reads only the files that changed since."""
    if reader.read_version != 1 or not _has_old_tables(conn):
        return
    for key, code in conn.execute("SELECT key, value FROM meta").fetchall():
        if code in reader.first_keys and key.startswith("code:"):
            conn.execute(
                "INSERT OR IGNORE INTO parts "
                f"SELECT path, ?, size, mtime_ns, part FROM files WHERE {_UNDER}",
                (name, *_under(Path(key.removeprefix("code:")))),
            )


def _forget_unused(conn: sqlite3.Connection, today: date) -> bool:
    """Drop the parts of every version that has not run for a while; say
    whether there were any."""
    if _has_old_tables(conn):
        held = conn.execute("SELECT COUNT(*), MAX(mtime_ns) FROM files").fetchone()
        now = f"{_BEFORE}: {held}"
        conn.execute(
            "DELETE FROM readers WHERE reader LIKE ? AND reader != ?",
            (f"{_BEFORE}:%", now),
        )
        conn.execute(
            "INSERT OR IGNORE INTO readers VALUES (?, ?)", (now, today.isoformat())
        )
    unused = conn.execute(
        "SELECT reader FROM readers WHERE used_on < ?",
        ((today - _KEEP_UNUSED).isoformat(),),
    ).fetchall()
    for (reader,) in unused:
        if reader.startswith(f"{_BEFORE}:"):
            conn.execute("DROP TABLE files")
            conn.execute("DROP TABLE meta")
        conn.execute("DELETE FROM parts WHERE reader = ?", (reader,))
        conn.execute("DELETE FROM readers WHERE reader = ?", (reader,))
    return bool(unused)


def _has_old_tables(conn: sqlite3.Connection) -> bool:
    names = "SELECT COUNT(*) FROM sqlite_master WHERE name IN ('files', 'meta')"
    return conn.execute(names).fetchone() == (2,)


def _connect(path: Path) -> sqlite3.Connection:
    created = not path.exists()
    if created:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(path, timeout=5)
    try:
        if created:
            os.chmod(path, 0o600)
        for statement in _SCHEMA:
            conn.execute(statement)
    except (OSError, sqlite3.Error):
        conn.close()
        raise
    return conn


def _warn(path: Path, exc: Exception) -> None:
    print(
        f"tokencur: scan cache {path} not usable ({exc}); reading the logs instead",
        file=sys.stderr,
    )
