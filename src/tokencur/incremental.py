"""Taking logs into the ledger file by file: a run costs what is new.

Agents write a few log files at a time, and joining every file again to
learn what those few say made each run cost the whole history (ADR 0024).
The ledger remembers the files it took in, each with its size and
modification time then, so a scan lists the files, finds the ones that
changed, and joins only those and the ones they can affect: every file
they link to, directly or through others (``tokencur.ingest.reader``).
The ledger ends as a full scan would leave it.

A file is taken in again when its size or modification time moved, when it
had been written less than two seconds before (ADR 0019), when an older
version of the code that reads it took it in, and when something other than
a scan wrote to its source's rows. A file that is gone has the files it
linked to joined again without it. A new ledger has taken in no file, so
its first scan is a full one, and an ingester without a ``Reader`` is
always read in full.

Two versions of tokencur can share a ledger, as an installed one and a
checkout do. What the newer took in stands: the older adds what is new
since, and the newer takes that in again, so neither undoes the other's
work each time it runs.

Several runs can be at it at once: hooks and watchers do that. Reading the
files that changed, the slow part, holds no lock. The rest is one
transaction, and a run that finds the ledger was written since it listed
the files lists them again, so it never puts back what an older version of
a file said.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Callable, Container, Iterable, Iterator
from contextlib import ExitStack, closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tokencur import ledger
from tokencur.ingest import cache, claude_code, codex, kimi_code
from tokencur.ingest.reader import Reader, link
from tokencur.records import UsageRecord

#: The ingesters whose logs can be followed file by file.
READERS: dict[Any, Reader] = {
    claude_code.iter_usage_records: claude_code.READER,
    codex.iter_usage_records: codex.READER,
    kimi_code.iter_usage_records: kimi_code.READER,
}

#: What ``scanned_files`` holds as the size of a file to take in again.
_AGAIN = -1


@dataclass(frozen=True)
class Taken:
    """What a scan leaves in the ledger."""

    calls: int  # the ledger holds
    added: int  # of them by this scan


def take_in(
    sources: Iterable[tuple[Path, Callable[[Path], Iterator[UsageRecord]]]],
    path: Path,
) -> Taken:
    """Bring the ledger at ``path`` up to date with the logs of ``sources``,
    each a directory and its ingester. A directory that is not there changes
    nothing: what its logs gave stays on record."""
    present = [(root, ingest) for root, ingest in sources if root.exists()]
    logs: list[_Logs | list[UsageRecord]] = [
        _Logs(root, READERS[ingest]) if ingest in READERS else list(ingest(root))
        for root, ingest in present
    ]
    followed = [each for each in logs if isinstance(each, _Logs)]
    read_in_full = [each for each in logs if isinstance(each, list) and each]
    if not (path.exists() or read_in_full or any(each.any() for each in followed)):
        return Taken(0, 0)  # nothing to keep: don't create an empty ledger
    # An ingester without a Reader can give a record of a source that has
    # one. Which of the two stays depends on their order, in every scan.
    foreign = {r.source for each in read_in_full for r in each}
    with closing(ledger.connect(path)) as conn, ExitStack() as after:
        for each in followed:
            after.callback(each.close)
        version = _data_version(conn)
        touched = ledger.touched_sources(conn) | foreign
        changed = bool(touched or read_in_full)
        for each in followed:
            each.list_files()
            changed |= each.compare(conn, touched)
            each.read_ahead()
        if not changed:
            return Taken(ledger.count(conn), 0)
        with conn:
            ledger.begin_writing(conn)
            if _data_version(conn) != version:
                for each in followed:
                    each.list_files()
            before = ledger.count(conn)
            ledger.distrust(conn, ledger.touched_sources(conn) | foreign)
            _write(conn, logs)
            calls = ledger.count(conn)
    return Taken(calls, calls - before)


def limit_stubs(root: Path, path: Path) -> claude_code.LimitStubs:
    """How many of the ``rate_limit`` stubs under ``root`` could be read (see
    ``claude_code.limit_stubs``), from what the ledger at ``path`` kept of
    each transcript. The hits themselves are in the ledger, not here."""
    with closing(ledger.connect(path)) as conn:
        kept = conn.execute(
            "SELECT stubs FROM scanned_files "
            "WHERE source = ? AND root = ? AND stubs != '{}'",
            (claude_code.READER.source, cache.file_name(root)),
        ).fetchall()
    return claude_code.stub_counts((json.loads(stubs) for (stubs,) in kept), [])


def _write(conn: sqlite3.Connection, logs: list[_Logs | list[UsageRecord]]) -> None:
    """Take in the files that changed and what they can affect, in the
    transaction ``conn`` is in."""
    followed = [each for each in logs if isinstance(each, _Logs)]
    for each in followed:
        each.mark(conn)
    affected = {file for each in followed for file in each.reached(conn)}
    for log in logs:
        if isinstance(log, _Logs):
            log.join(conn, affected)
        else:
            ledger.upsert(conn, log)
    for each in followed:
        each.settle(conn)
    _leave_open(conn, affected)
    ledger.roll_up(conn)


def _leave_open(conn: sqlite3.Connection, files: Iterable[int]) -> None:
    """Have every scan take in again those of ``files`` that share something
    with a file of another log directory. Which version of a call they both
    hold stays depends on the directories a scan covers (CLAUDE_CONFIG_DIR
    names another one) and on their order, not only on the files."""
    [directories] = conn.execute(
        "SELECT MAX(roots) FROM (SELECT COUNT(DISTINCT root) AS roots "
        "FROM scanned_files GROUP BY source)"
    ).fetchone()
    if (directories or 0) < 2:
        return
    conn.executemany(
        f"""UPDATE scanned_files SET size = {_AGAIN} WHERE id = ? AND EXISTS (
            SELECT 1 FROM file_links AS own
            CROSS JOIN file_links AS other ON other.link = own.link
            CROSS JOIN scanned_files AS theirs ON theirs.id = other.file
            WHERE own.file = scanned_files.id AND theirs.root != scanned_files.root
        )""",
        [(file,) for file in files],
    )


class _Logs:
    """One log directory during a scan: its files as they are, as the
    ledger took them in, and what the ones that are needed give."""

    def __init__(self, root: Path, reader: Reader) -> None:
        self._root = root
        self._reader = reader
        #: The files there, by name, in the order they are joined, with
        #: their stat and whether it can tell a later version apart.
        self._files: dict[Any, tuple[Path, os.stat_result, bool]] = {}
        self._parts: dict[Any, tuple[tuple[int, int], Any]] = {}
        self._cache: cache.FileCache | None = None
        #: The rows of ``scanned_files``, by name: those of files that are
        #: gone too, until ``settle``.
        self.rows: dict[Any, int] = {}
        self._again: list[Any] = []  # files to take in again, by name
        self._joined: list[Any] = []  # those and the others they affect
        self._old_links: list[tuple[int, int]] = []  # (link, file) no longer there

    def any(self) -> bool:
        return bool(self._reader.files(self._root))

    def list_files(self) -> None:
        self._files = {}
        for path in self._reader.files(self._root):
            try:
                stat = path.stat()
            except FileNotFoundError:
                continue  # deleted while they were being listed
            self._files[cache.file_name(path)] = path, stat, cache.settled(stat)

    def compare(self, conn: sqlite3.Connection, touched: Container[str] = ()) -> bool:
        """Find the files that are not as the ledger took them in, which are
        all of them when their source is ``touched``; say whether there is
        any, or any is gone."""
        kept = {
            name: (row, code, version)
            for row, name, code, *version in conn.execute(
                "SELECT id, path, reader, size, mtime_ns FROM scanned_files "
                "WHERE source = ? AND root = ?",
                (self._reader.source, cache.file_name(self._root)),
            )
        }
        self.rows = {name: row for name, (row, *_) in kept.items()}

        def taken_in(name: Any, stat: os.stat_result) -> bool:
            if name not in kept or self._reader.source in touched:
                return False
            _, code, version = kept[name]
            return code >= self._reader.version and version == [
                stat.st_size,
                stat.st_mtime_ns,
            ]

        self._again = [
            name
            for name, (_, stat, _) in self._files.items()
            if not taken_in(name, stat)
        ]
        return bool(self._again or self.rows.keys() - self._files.keys())

    def read_ahead(self) -> None:
        """Read the files to take in again, before anything is locked."""
        for name in self._again:
            self._part(name)

    def mark(self, conn: sqlite3.Connection) -> None:
        """Mark in the ledger the files to take in again and those that are
        gone, and add what links them now to what linked them before."""
        self.compare(conn)
        source, root = self._reader.source, cache.file_name(self._root)
        for name in self._again:
            part = self._part(name)
            if part is None:
                continue
            if name not in self.rows:
                new = conn.execute(
                    "INSERT INTO scanned_files "
                    "(source, root, path, size, mtime_ns, reader, stubs) "
                    f"VALUES (?, ?, ?, {_AGAIN}, 0, 0, '{{}}')",
                    (source, root, name),
                )
                assert new.lastrowid is not None
                self.rows[name] = new.lastrowid
            file = self.rows[name]
            links = {link(source, each) for each in self._reader.links(part)}
            before = {
                each
                for (each,) in conn.execute(
                    "SELECT link FROM file_links WHERE file = ?", (file,)
                )
            }
            conn.executemany(
                "INSERT INTO file_links (link, file) VALUES (?, ?)",
                [(each, file) for each in links - before],
            )
            self._old_links += [(each, file) for each in before - links]
        gone = self.rows.keys() - self._files.keys()
        conn.executemany(
            f"UPDATE scanned_files SET size = {_AGAIN} WHERE id = ?",
            [(self.rows[name],) for name in (*self._again, *gone) if name in self.rows],
        )

    def reached(self, conn: sqlite3.Connection) -> set[int]:
        """Every file, of any directory, that the marked ones link to,
        directly or through others; themselves included."""
        found = conn.execute(
            f"""WITH RECURSIVE reached (file) AS (
                SELECT id FROM scanned_files
                WHERE source = ? AND root = ? AND size = {_AGAIN}
                UNION
                SELECT other.file FROM reached
                CROSS JOIN file_links AS own ON own.file = reached.file
                CROSS JOIN file_links AS other ON other.link = own.link
            ) SELECT file FROM reached""",
            (self._reader.source, cache.file_name(self._root)),
        )
        return {file for (file,) in found}

    def join(self, conn: sqlite3.Connection, affected: set[int]) -> None:
        """Join this directory's files among the ``affected``, and write
        what they give."""
        parts = {}
        for name in [n for n in self._files if self.rows[n] in affected]:
            if (part := self._part(name)) is not None:
                parts[name] = part
        self._joined = [*parts]
        if not parts:
            return
        joined = self._reader.join(self._root, [*parts.values()])
        ledger.upsert(conn, joined.records)
        ledger.keep_limit_hits(conn, joined.hits)

    def settle(self, conn: sqlite3.Connection) -> None:
        """Keep each file taken in as it was, and forget those gone."""
        conn.executemany(
            "DELETE FROM file_links WHERE link = ? AND file = ?", self._old_links
        )
        for name in self._again:
            if name not in self._files:
                continue
            _, stat, settled = self._files[name]
            conn.execute(
                "UPDATE scanned_files SET size = ?, mtime_ns = ?, stubs = ? WHERE id = ?",
                (
                    stat.st_size if settled else _AGAIN,
                    stat.st_mtime_ns,
                    json.dumps(self._reader.stubs(self._part(name))),
                    self.rows[name],
                ),
            )
        # Whatever version took in the others, what they gave is now what
        # this one's join makes of it.
        code = self._reader.version
        conn.executemany(
            "UPDATE scanned_files SET reader = ? WHERE id = ? AND reader != ?",
            [(code, self.rows[name], code) for name in self._joined],
        )
        gone = [(self.rows[name],) for name in self.rows.keys() - self._files.keys()]
        conn.executemany("DELETE FROM file_links WHERE file = ?", gone)
        conn.executemany("DELETE FROM scanned_files WHERE id = ?", gone)

    def close(self) -> None:
        """Keep in the scan cache what was read, and only for files there."""
        if self._cache is not None:
            self._cache.keep_only(self._files)
            self._cache.close()

    def _part(self, name: Any) -> Any:
        """What a listed file gives, read once per version of it; None, and
        no longer listed, when the file is gone by now."""
        path, stat, _ = self._files[name]
        version = stat.st_size, stat.st_mtime_ns
        if name in self._parts and self._parts[name][0] == version:
            return self._parts[name][1]
        try:
            part = self._read(path, stat)
        except FileNotFoundError:
            del self._files[name]
            return None
        self._parts[name] = version, part
        return part

    def _read(self, path: Path, stat: os.stat_result) -> Any:
        if self._reader.load is None:
            return self._reader.read(self._root, path)
        if self._cache is None:
            self._cache = cache.FileCache(self._root, self._reader)
        return self._cache.part(path, stat)


def _data_version(conn: sqlite3.Connection) -> int:
    """A number that moves when another connection writes to the ledger."""
    return conn.execute("PRAGMA data_version").fetchone()[0]
