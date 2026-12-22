"""How a source's logs are read file by file, so a scan can take in only
what changed (ADR 0024).

Joining the files is part of reading them: a resumed session copies
messages into another file, a subagent's output is filled in from counters
its parent's file holds, a forked session repeats calls. So a file that
changed can alter what others gave. A ``Reader`` says which files those can
be: two files *link* when they name one same thing the join looks up, such
as a message, a session or a copied call. Files that do not link, directly
or through others, never affect each other's records, so joining every file
a changed one reaches gives what joining all of them gives for those files.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tokencur.records import LimitHit, UsageRecord


@dataclass(frozen=True)
class Joined:
    """What a group of log files gives the ledger once they are joined."""

    records: list[UsageRecord]
    hits: list[LimitHit] = field(default_factory=list)


def _no_stubs(part: Any) -> dict[str, bool]:
    return {}


@dataclass(frozen=True)
class Reader:
    """One source's logs, for a scan that takes in only what changed.

    ``files`` lists the logs under a root in the order they are joined, and
    has to name every file the records depend on. ``read`` gives one file's
    part, which ``load`` rebuilds from the scan cache (None: a part is not
    worth keeping); ``links`` names what ties a part to others; ``join``
    turns the parts of files that link, in ``files`` order, into records.
    ``stubs`` gives a part's ``rate_limit`` stubs (see
    ``claude_code.limit_stubs``).

    The versions say when to read and join again what did not change. Raise
    ``read_version`` when some file could give another part than before, and
    ``join_version`` when the same parts could give the ledger something
    else. The first makes every user's logs be read again, minutes for a
    long history, and the second only be joined again, so a change that
    alters neither, such as a new property of a record, must raise none.
    ``tests/test_reader_versions.py`` fails when the code behind one
    changes, and asks.
    """

    source: str  # of every record it gives
    read_version: int
    join_version: int
    files: Callable[[Path], list[Path]]
    read: Callable[[Path, Path], Any]  # (root, path)
    load: Callable[[Any], Any] | None
    links: Callable[[Any], set[str]]
    join: Callable[[Path, list[Any]], Joined]
    stubs: Callable[[Any], dict[str, bool]] = _no_stubs
    #: The keys under which tokencur 0.17 and 0.18 cached parts equal to
    #: version 1's.
    first_keys: frozenset[str] = frozenset()

    @property
    def version(self) -> int:
        """How recent the code is that turns these logs into records: it
        grows whenever one of the two versions does."""
        return self.read_version + self.join_version


def link(source: str, name: str) -> int:
    """``name`` as the 64-bit number the ledger files it under. Two names
    that shared a number would only join two files that did not need it."""
    data = f"{source}:{name}".encode("utf-8", "surrogatepass")
    digest = hashlib.blake2b(data, digest_size=8).digest()
    return int.from_bytes(digest, "big", signed=True)
