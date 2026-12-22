"""Export local AI usage, provider bills and plan fees as a FOCUS CSV.

Usage:
    python -m tokencur.export OUTPUT.csv [ROOT]

With no ROOT, the full history is exported: every known local source is
scanned into the ledger, same as the report. An explicit ROOT is read as
Claude Code logs and never stored. Unpriced and undated usage is
skipped and reported on stderr — never exported as $0 or under an
invented date.
"""

from __future__ import annotations

import csv
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date
from itertools import chain
from operator import itemgetter
from pathlib import Path

from tokencur.focus import (
    FOCUS_COLUMNS,
    charge_rows,
    fee_rows,
    to_focus_rows,
)
from tokencur.records import BilledCharge, SubscriptionFee, UsageRecord


def export_csv(
    records: list[UsageRecord],
    output: Path,
    discounts: dict[str, float] | None = None,
    charges: Iterable[BilledCharge] = (),
    fees: Iterable[SubscriptionFee] = (),
    fee_rates: Mapping[tuple[str, date], float] | None = None,
    columns: Sequence[str] = FOCUS_COLUMNS,
) -> int:
    """Write FOCUS rows to ``output``; return the number of rows.

    ``fees`` become Purchase rows, and ``fee_rates`` (``fees.fee_rates``)
    give each usage row its share of them. ``columns`` picks some of
    ``FOCUS_COLUMNS``: what they hold does not depend on the choice.
    """
    values = _picker(columns)
    rows = 0
    with output.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(columns)
        for row in chain(
            to_focus_rows(records, discounts, fee_rates),
            charge_rows(charges),
            fee_rows(fees),
        ):
            writer.writerow(values(row))
            rows += 1
    return rows


def _picker(columns: Sequence[str]) -> Callable[[dict], Sequence]:
    """What pulls a row's values in column order: itemgetter, in C. A row
    missing a column raises KeyError. (csv.DictWriter checked each row in
    Python and was most of an export's time.)"""
    if len(columns) == 1:  # itemgetter would give the lone value bare
        return lambda row: (row[columns[0]],)
    return itemgetter(*columns)


def main(argv: list[str]) -> int:
    """``python -m tokencur.export OUTPUT [ROOT]`` — kept; see ``tokencur.cli``."""
    from tokencur.cli import main as cli

    return cli(["export", *argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
