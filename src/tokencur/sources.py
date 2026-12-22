"""Where usage records come from — and the one loader every command uses.

``DEFAULT_SOURCES`` lists the local logs tokencur knows how to read.
``update_ledger()`` takes what is new in them into the ledger, and every
command reads the ledger, so its totals never shrink when an agent deletes
old logs (see ``tokencur.ledger``): ``load_records()`` gives the full
history call by call, ``load_hourly()`` the same history added up by hour.
"""

from __future__ import annotations

import sys
from collections.abc import Callable, Iterator
from pathlib import Path

from tokencur import incremental, ledger
from tokencur.ingest import claude_code, codex, kimi_code
from tokencur.records import UsageRecord, UsageSum

Source = tuple[Path, Callable[[Path], Iterator[UsageRecord]]]

DEFAULT_SOURCES: tuple[Source, ...] = (
    (claude_code.projects_path(), claude_code.iter_usage_records),
    (Path.home() / ".codex" / "sessions", codex.iter_usage_records),
    (Path.home() / ".kimi-code" / "sessions", kimi_code.iter_usage_records),
)


def scan(sources: tuple[Source, ...] | None = None) -> list[UsageRecord]:
    """Every record the logs on disk still hold, all of them read."""
    records: list[UsageRecord] = []
    for root, iter_records in DEFAULT_SOURCES if sources is None else sources:
        if root.exists():
            records.extend(iter_records(root))
    return records


def update_ledger(
    sources: tuple[Source, ...] | None = None, ledger_path: Path | None = None
) -> int:
    """Take what is new in ``sources`` into the ledger (see
    ``tokencur.incremental``); return how many records it holds.

    Prints one status line to stderr — how many records the ledger holds
    and how many this scan added — so a CLI run shows where its numbers
    come from.
    """
    path = ledger_path or ledger.default_path()
    taken = incremental.take_in(DEFAULT_SOURCES if sources is None else sources, path)
    print(
        f"ledger: {taken.calls} records ({taken.added} new) — {path}", file=sys.stderr
    )
    return taken.calls


def load_records(
    sources: tuple[Source, ...] | None = None, ledger_path: Path | None = None
) -> list[UsageRecord]:
    """Update the ledger from ``sources`` and return its full history."""
    update_ledger(sources, ledger_path)
    return ledger.read(ledger_path)


def load_hourly(
    sources: tuple[Source, ...] | None = None, ledger_path: Path | None = None
) -> list[UsageSum]:
    """Update the ledger from ``sources`` and return its full history added
    up by hour, for figures that need no single call."""
    update_ledger(sources, ledger_path)
    return ledger.read_hourly(ledger_path)
