"""Persistent usage ledger: history that survives log cleanup.

Coding agents treat their logs as disposable — Claude Code deletes
session transcripts after ``cleanupPeriodDays`` (30 by default) — so a
report computed only from the logs on disk forgets old usage and its
totals *shrink* over time. The ledger is a local SQLite file that keeps
every usage record tokencur has ever seen:

- Deduplicated on ``(source, record_id)`` (see
  ``tokencur.ingest.identity``): re-scanning the same logs adds nothing.
- Upserted: an event still on disk is refreshed from the latest parse;
  an event whose log is gone keeps its last known values.
- Metadata only, like the logs it mirrors: token counts, models,
  timestamps, workspace and session ids, working directories — never
  message content. The file is created readable by its owner only.

Location: ``$TOKENCUR_LEDGER`` if set, else
``$XDG_DATA_HOME/tokencur/ledger.sqlite3`` (``~/.local/share/...``).
Deleting the file resets history to whatever the logs still hold.

Billed charges (``charges``) and CI runs (``ci_runs``) are imported
from captures into tables of their own, never mixed with usage, and so
are the plan limits that turned requests away (``limit_hits``) and the
readings of an agent's own usage meter (``meter_readings``).

So that a run costs what is new and not the whole history (ADR 0024), the
ledger also keeps its calls added up by hour (``usage_hourly``), which
``roll_up`` brings up to date wherever rows changed, and which log files
it already took in (``scanned_files``, see ``tokencur.incremental``).

The schema is versioned (``PRAGMA user_version``) and migrated in place,
one step at a time, after a backup copy (see ``_upgrade``). Rows a later
version finds were not usage are moved to the ``superseded`` table with
when and why, never deleted.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from collections.abc import Iterable
from contextlib import closing
from dataclasses import asdict, dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from tokencur.ingest.identity import COPYABLE_SOURCES, content_key, fingerprint
from tokencur.records import (
    LONG_PROMPT_TOKENS,
    BilledCharge,
    CIRun,
    LimitHit,
    MeterReading,
    UsageRecord,
    UsageSum,
    parse_timestamp,
)

SCHEMA_VERSION = 11

#: How long a run waits, in seconds, for another that is writing the ledger.
#: Hooks and watchers run tokencur at the same time as a person does, and
#: the first run over years of logs writes for some seconds.
BUSY_S = 60.0


class LedgerError(RuntimeError):
    """The ledger file cannot be used: damaged, or from a newer tokencur."""


def is_busy(exc: sqlite3.Error) -> bool:
    """Whether ``exc`` only says that another run was writing for longer
    than this one waits: nothing is wrong with the ledger."""
    code = getattr(exc, "sqlite_errorcode", None)
    return code is not None and code & 0xFF == sqlite3.SQLITE_BUSY


# One column per UsageRecord field; the round-trip test fails if the
# dataclass gains a field the ledger does not store.
_FIELDS = (
    "source",
    "record_id",
    "timestamp",
    "workspace",
    "session_id",
    "model",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_5m_tokens",
    "cache_write_1h_tokens",
    "price_modifiers",
    "cwd",
)

# Each schema's DDL is frozen as of its version: a migration must build
# the shape of the step it implements, never today's. The live table and
# the audit table share these columns.
_V1_COLUMNS = """
    source                TEXT    NOT NULL,
    record_id             TEXT    NOT NULL,
    timestamp             TEXT    NOT NULL,
    workspace             TEXT    NOT NULL,
    session_id            TEXT    NOT NULL,
    model                 TEXT    NOT NULL,
    input_tokens          INTEGER NOT NULL,
    output_tokens         INTEGER NOT NULL,
    cache_read_tokens     INTEGER NOT NULL,
    cache_write_5m_tokens INTEGER NOT NULL,
    cache_write_1h_tokens INTEGER NOT NULL,
    first_seen            TEXT    NOT NULL,  -- when the ledger first stored it
"""

_V1_USAGE = f"CREATE TABLE usage ({_V1_COLUMNS}    PRIMARY KEY (source, record_id)\n)"
_V2_USAGE = _V1_USAGE  # schema 2 left the live table as it was

# Rows a later tokencur found were not usage after all. They leave the
# totals but are never deleted: each keeps when and why it was retired,
# so a restatement can be audited and undone.
_V2_SUPERSEDED = f"""CREATE TABLE IF NOT EXISTS superseded ({_V1_COLUMNS}
    superseded_at         TEXT    NOT NULL,
    reason                TEXT    NOT NULL,
    PRIMARY KEY (source, record_id)
)"""
_V1_FIELDS = (*_FIELDS[:11], "first_seen")

# Billed charges (schema 4): real money from provider bills, kept apart
# from usage, which tokencur values itself (ADR 0009).
_CHARGE_FIELDS = tuple(f.name for f in fields(BilledCharge))
_V4_CHARGES = """CREATE TABLE IF NOT EXISTS charges (
    source        TEXT NOT NULL,
    record_id     TEXT NOT NULL,
    period_start  TEXT NOT NULL,
    period_end    TEXT NOT NULL,
    provider      TEXT NOT NULL,
    service       TEXT NOT NULL,
    resource_id   TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    quantity      REAL NOT NULL,
    unit          TEXT NOT NULL,
    amount_usd    REAL NOT NULL,
    detail        TEXT NOT NULL,
    first_seen    TEXT NOT NULL,
    PRIMARY KEY (source, record_id)
)"""
# A later bill of the same charge replaces the money. Its usage replaces
# the stored usage unless the stored usage was measured and the new one is
# only stated over the period: RunPod's API v1 gave GPU time, and v2 gave
# none until late 2026.
_USAGE_FIELDS = ("quantity", "unit", "detail", "quantity_stated")
_KEEP_MEASURED = "excluded.quantity_stated AND NOT charges.quantity_stated"
_UPSERT_CHARGE = (
    f"INSERT INTO charges ({', '.join(_CHARGE_FIELDS)}, first_seen) "
    f"VALUES ({', '.join('?' * (len(_CHARGE_FIELDS) + 1))}) "
    "ON CONFLICT (source, record_id) DO UPDATE SET "
    + ", ".join(
        f"{f} = CASE WHEN {_KEEP_MEASURED} THEN charges.{f} ELSE excluded.{f} END"
        if f in _USAGE_FIELDS
        else f"{f} = excluded.{f}"
        for f in _CHARGE_FIELDS[2:]
    )
)

# CI runs (schema 6): which code a forge's CI tested and how that went,
# from captures a script outside the package makes (ADR 0013). A capture
# refreshes a run an earlier capture listed, which may have been running;
# importing an older capture after a newer one changes nothing.
_CI_FIELDS = tuple(f.name for f in fields(CIRun))
_V6_CI_RUNS = """CREATE TABLE IF NOT EXISTS ci_runs (
    repo        TEXT    NOT NULL,
    workflow    TEXT    NOT NULL,
    run_id      INTEGER NOT NULL,
    attempt     INTEGER NOT NULL,
    event       TEXT    NOT NULL,
    status      TEXT    NOT NULL,
    conclusion  TEXT    NOT NULL,
    head_sha    TEXT    NOT NULL,
    tree        TEXT    NOT NULL,
    created_at  TEXT    NOT NULL,
    updated_at  TEXT    NOT NULL,
    captured_at TEXT    NOT NULL,
    first_seen  TEXT    NOT NULL,
    PRIMARY KEY (repo, run_id, attempt)
)"""
_CI_KEY = ("repo", "run_id", "attempt")
_UPSERT_CI_RUN = (
    f"INSERT INTO ci_runs ({', '.join(_CI_FIELDS)}, first_seen) "
    f"VALUES ({', '.join('?' * (len(_CI_FIELDS) + 1))}) "
    f"ON CONFLICT ({', '.join(_CI_KEY)}) DO UPDATE SET "
    + ", ".join(f"{f} = excluded.{f}" for f in _CI_FIELDS if f not in _CI_KEY)
    + " WHERE excluded.captured_at >= ci_runs.captured_at"
)

# Plan limit hits (schema 7): when a subscription limit turned a request
# away, and when that limit reset (ADR 0014). A hit never changes, so a
# rescan adds only hits not yet on record.
_LIMIT_FIELDS = tuple(f.name for f in fields(LimitHit))
_V7_LIMIT_HITS = """CREATE TABLE IF NOT EXISTS limit_hits (
    source      TEXT NOT NULL,
    record_id   TEXT NOT NULL,
    timestamp   TEXT NOT NULL,
    session_id  TEXT NOT NULL,
    kind        TEXT NOT NULL,
    resets_at   TEXT NOT NULL,
    first_seen  TEXT NOT NULL,
    PRIMARY KEY (source, record_id)
)"""
_INSERT_LIMIT_HIT = (
    f"INSERT INTO limit_hits ({', '.join(_LIMIT_FIELDS)}, first_seen) "
    f"VALUES ({', '.join('?' * (len(_LIMIT_FIELDS) + 1))}) "
    "ON CONFLICT (source, record_id) DO NOTHING"
)

# Meter readings (schema 8): how much of a plan limit the provider said
# was used, each time an agent fetched it (ADR 0015). A reading never
# changes; one fetch is one row per limit.
_READING_FIELDS = tuple(f.name for f in fields(MeterReading))
_V8_METER_READINGS = """CREATE TABLE IF NOT EXISTS meter_readings (
    source      TEXT NOT NULL,
    kind        TEXT NOT NULL,
    fetched_at  TEXT NOT NULL,
    percent     REAL NOT NULL,
    resets_at   TEXT NOT NULL,
    first_seen  TEXT NOT NULL,
    PRIMARY KEY (source, kind, fetched_at)
)"""
_INSERT_READING = (
    f"INSERT INTO meter_readings ({', '.join(_READING_FIELDS)}, first_seen) "
    f"VALUES ({', '.join('?' * (len(_READING_FIELDS) + 1))}) "
    "ON CONFLICT (source, kind, fetched_at) DO NOTHING"
)

# When each call happened, as numbers SQLite can index, compare and add up
# by (schema 11, ADR 0024): a timestamp is kept as logged, which is text in
# more than one format. Both are NULL for an undated call.
_V11_CLOCK = (
    "moment INTEGER",  # microseconds since 1970, UTC
    "hour INTEGER",  # hours since 1970, UTC
)

# The calls added up by hour (schema 11), as ``UsageSum`` holds them. The
# rows of ``usage`` are the record; this is what they come to, so a total
# costs the hours it covers and not the calls. Triggers note the hours any
# write to ``usage`` touches, whatever code or hand makes it, and
# ``roll_up`` adds those up again: no write can leave the sums behind.
_V11_HOURLY = """CREATE TABLE usage_hourly (
    hour                  INTEGER,           -- NULL: undated calls
    source                TEXT    NOT NULL,
    model                 TEXT    NOT NULL,
    price_modifiers       TEXT    NOT NULL,
    long_prompt           INTEGER NOT NULL,  -- 1: over LONG_PROMPT_TOKENS
    calls                 INTEGER NOT NULL,
    input_tokens          INTEGER NOT NULL,
    output_tokens         INTEGER NOT NULL,
    cache_read_tokens     INTEGER NOT NULL,
    cache_write_5m_tokens INTEGER NOT NULL,
    cache_write_1h_tokens INTEGER NOT NULL
)"""
_V11_DIRTY_HOURS = """CREATE TABLE dirty_hours (
    source TEXT NOT NULL,
    hour   INTEGER,
    UNIQUE (source, hour)
)"""


def _note_hour(row: str) -> str:
    # IS, not a unique key, tells two NULL hours alike.
    return (
        f"INSERT INTO dirty_hours SELECT {row}.source, {row}.hour WHERE NOT EXISTS "
        f"(SELECT 1 FROM dirty_hours WHERE source = {row}.source AND hour IS {row}.hour);"
    )


_V11_TRIGGERS = tuple(
    f"CREATE TRIGGER usage_{event.lower()} AFTER {event} ON usage "
    f"BEGIN {' '.join(_note_hour(row) for row in rows)} END"
    for event, rows in (
        ("INSERT", ("NEW",)),
        ("UPDATE", ("OLD", "NEW")),
        ("DELETE", ("OLD",)),
    )
)

# The log files this ledger took in (schema 11), each as it was then, and
# what ties it to other files when they are joined, as 64-bit hashes (see
# ``tokencur.ingest.reader``). They are kept here and not in the scan cache
# because a new ledger, or another one, has taken in none of them.
_V11_SCANNED_FILES = """CREATE TABLE scanned_files (
    id       INTEGER PRIMARY KEY,
    source   TEXT    NOT NULL,
    root     TEXT    NOT NULL,  -- the log directory it was found under
    path     TEXT    NOT NULL,
    size     INTEGER NOT NULL,  -- -1: take it in again
    mtime_ns INTEGER NOT NULL,
    reader   INTEGER NOT NULL,  -- the version of the code that took it in
    stubs    TEXT    NOT NULL,  -- its rate_limit stubs, as JSON
    UNIQUE (source, root, path)
)"""
_V11_FILE_LINKS = """CREATE TABLE file_links (
    link INTEGER NOT NULL,
    file INTEGER NOT NULL,
    PRIMARY KEY (link, file)
) WITHOUT ROWID"""

# What ``content_key`` gives for a record id, in SQL: what follows its last
# "@". An index on it finds the call a copy repeats (``_without_copies``).
# Built-in functions only, so SQLite keeps it right whoever writes the row.
_CONTENT_KEY = "replace(record_id, rtrim(record_id, replace(record_id, '@', '')), '')"
_V11_COPYABLE = (
    f"CREATE INDEX usage_copyable ON usage ({_CONTENT_KEY}) WHERE source = 'codex'"
)

_TOKENS = (
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_5m_tokens",
    "cache_write_1h_tokens",
)
_ONE_SUM = "hour, source, model, price_modifiers, long_prompt"
_SUM_FIELDS = f"{_ONE_SUM}, calls, {', '.join(_TOKENS)}"
_HOURLY = f"SELECT {_SUM_FIELDS} FROM usage_hourly"
_PROMPT = " + ".join(f for f in _TOKENS if f != "output_tokens")
# TOTAL and not SUM, which fails past 2**63 and would let one corrupted
# count stop every command; TOTAL is exact up to 2**53 tokens an hour.
_ADD_UP = (
    f"SELECT hour, source, model, price_modifiers, {_PROMPT} > {LONG_PROMPT_TOKENS}, "
    f"COUNT(*), {', '.join(f'CAST(TOTAL({f}) AS INTEGER)' for f in _TOKENS)} "
    "FROM usage WHERE {} GROUP BY 1, 2, 3, 4, 5"
)

# A rescan refreshes a stored row from the latest parse, except that a
# working directory, once known, is never forgotten by a parse that
# cannot see it. A row that would stay as it was is not written at all:
# joining a few files again must not cost their hours too.
_REFRESHED = (*(f for f in _FIELDS[2:] if f != "cwd"), "moment", "hour")
_UPSERT = (
    f"INSERT INTO usage ({', '.join(_FIELDS)}, moment, hour, first_seen) "
    f"VALUES ({', '.join('?' * (len(_FIELDS) + 3))}) "
    "ON CONFLICT (source, record_id) DO UPDATE SET "
    + ", ".join(f"{f} = excluded.{f}" for f in _REFRESHED)
    + ", cwd = COALESCE(NULLIF(excluded.cwd, ''), cwd) WHERE "
    + " OR ".join(f"usage.{f} IS NOT excluded.{f}" for f in _REFRESHED)
    + " OR excluded.cwd NOT IN ('', usage.cwd)"
)


def default_path() -> Path:
    """Where the ledger lives unless a caller passes an explicit path."""
    override = os.environ.get("TOKENCUR_LEDGER")
    if override:
        return Path(override).expanduser()
    data_home = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(data_home) / "tokencur" / "ledger.sqlite3"


def record(records: Iterable[UsageRecord], path: Path | None = None) -> int:
    """Upsert ``records`` into the ledger; return how many were new."""
    records = list(records)
    if not records:
        return 0  # nothing to keep: don't create an empty ledger
    with closing(connect(path or default_path())) as conn, conn:
        begin_writing(conn)
        before = count(conn)
        upsert(conn, records)
        return count(conn) - before


def begin_writing(conn: sqlite3.Connection) -> None:
    """Start a transaction that writes many rows of ``usage``: no other run
    writes until it ends."""
    # Because of the triggers SQLite journals each row by itself, and once a
    # row takes over 64 KB of journal, all the rest go through a file: nine
    # writes to disk a row, which made a first run take twice as long.
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("BEGIN IMMEDIATE")


def upsert(conn: sqlite3.Connection, records: Iterable[UsageRecord]) -> None:
    """Write ``records`` in the transaction ``conn`` is in: new calls are
    added, and calls on record are refreshed."""
    first_seen = _utc_now()
    rows = []
    for r in records:
        moment = _moment(r.timestamp)
        rows.append((*_key_fields(r), moment, _hour(moment), first_seen))
    conn.executemany(_UPSERT, _without_copies(conn, rows))


def count(conn: sqlite3.Connection) -> int:
    """How many calls the ledger holds."""
    return conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0]


def read(path: Path | None = None) -> list[UsageRecord]:
    """Every record in the ledger, oldest first."""
    target = path or default_path()
    if not target.exists():
        return []
    with closing(connect(target)) as conn:
        cursor = conn.execute(
            f"SELECT {', '.join(_FIELDS)} FROM usage "
            "ORDER BY timestamp, source, record_id"
        )
        return [_usage_record(row) for row in cursor]


def _usage_record(row: tuple) -> UsageRecord:
    return UsageRecord(**dict(zip(_FIELDS, row, strict=True)))


def read_hourly(path: Path | None = None) -> list[UsageSum]:
    """Every call in the ledger added up by hour, oldest first: what
    ``read`` gives, for totals that need no single call."""
    target = path or default_path()
    if not target.exists():
        return []
    with closing(connect(target)) as conn:
        begin_reading(conn)
        rows = conn.execute(f"{_HOURLY} ORDER BY {_ONE_SUM}")
        return [_usage_sum(_hour_start(hour), row) for hour, *row in rows]


def hours_between(
    conn: sqlite3.Connection, source: str, start: datetime, end: datetime
) -> list[UsageSum]:
    """The calls of ``source`` from ``start`` to ``end``, both the start of
    an hour, added up by hour, oldest first. They come from the rollup:
    ``begin_reading`` goes before."""
    rows = conn.execute(
        f"{_HOURLY} WHERE hour >= ? AND hour < ? AND source = ? ORDER BY {_ONE_SUM}",
        (_hour(moment_of(start)), _hour(moment_of(end)), source),
    )
    return [_usage_sum(_hour_start(hour), row) for hour, *row in rows]


def sums_between(
    conn: sqlite3.Connection, source: str, start: datetime, end: datetime
) -> list[UsageSum]:
    """The calls of ``source`` in ``[start, end)``, a part of one hour,
    added up from the calls themselves."""
    rows = conn.execute(_ADD_UP.format(_BETWEEN), _between(source, start, end))
    return [_usage_sum(start, row) for _, *row in rows]


def calls_between(
    conn: sqlite3.Connection, source: str, start: datetime, end: datetime
) -> list[UsageRecord]:
    """The calls of ``source`` in ``[start, end)``, oldest first."""
    rows = conn.execute(
        f"SELECT {', '.join(_FIELDS)} FROM usage WHERE {_BETWEEN} "
        "ORDER BY moment, record_id",
        _between(source, start, end),
    )
    return [_usage_record(row) for row in rows]


# The plus keeps SQLite from choosing the source, which is most of the
# table, over the hours.
_SPAN = "hour >= ? AND hour <= ? AND moment >= ? AND moment < ?"
_BETWEEN = f"{_SPAN} AND +source = ?"


def _span(first: int, after: int) -> tuple:
    return _hour(first), _hour(after - 1), first, after


def _between(source: str, start: datetime, end: datetime) -> tuple:
    return *_span(moment_of(start), moment_of(end)), source


@dataclass(frozen=True)
class Which:
    """Some of the calls on record, of any source: the dated ones that meet
    ``condition``, SQL on the fields of a ``UsageRecord`` with ``values`` for
    its marks. ``by_hour`` when it asks about the model alone, which the
    hourly rollup can tell as well."""

    condition: str
    values: tuple[str, ...]
    by_hour: bool


def added_up(
    conn: sqlite3.Connection, which: Which, start: datetime, end: datetime
) -> list[UsageSum]:
    """The calls of ``which`` in ``[start, end)``, added up by hour: whole
    hours from the rollup when it can tell them, the rest from the calls."""
    first, after = moment_of(start), moment_of(end)
    whole = range(-(-first // _HOUR_US), after // _HOUR_US)
    rows: list[tuple] = []
    from_calls = [(first, after)]
    if which.by_hour and whole:
        rows += conn.execute(
            f"{_HOURLY} WHERE hour >= ? AND hour < ? AND {which.condition}",
            (whole.start, whole.stop, *which.values),
        )
        from_calls = [
            (first, whole.start * _HOUR_US),
            (whole.stop * _HOUR_US, after),
        ]
    for a, b in from_calls:
        rows += conn.execute(
            _ADD_UP.format(f"{_SPAN} AND {which.condition}"),
            (*_span(a, b), *which.values),
        )
    return [_usage_sum(_hour_start(hour), row) for hour, *row in rows]


def first_and_last(
    conn: sqlite3.Connection, which: Which
) -> tuple[datetime, datetime] | None:
    """When the first and the last of the calls of ``which`` were made."""
    hours = conn.execute(
        "SELECT MIN(hour), MAX(hour) "
        f"FROM {'usage_hourly' if which.by_hour else 'usage'} WHERE {which.condition}",
        which.values,
    ).fetchone()
    first, last = conn.execute(
        "SELECT MIN(moment), MAX(moment) FROM usage "
        f"WHERE hour IN (?, ?) AND {which.condition}",
        (*hours, *which.values),
    ).fetchone()
    if first is None:
        return None
    return (
        _EPOCH + timedelta(microseconds=first),
        _EPOCH + timedelta(microseconds=last),
    )


def longest_prompt(conn: sqlite3.Connection, which: Which, since: datetime) -> int:
    """The tokens in the longest prompt of ``which`` since a moment."""
    first = moment_of(since)
    [longest] = conn.execute(
        f"SELECT MAX({_PROMPT}) FROM usage "
        f"WHERE hour >= ? AND moment >= ? AND {which.condition}",
        (_hour(first), first, *which.values),
    ).fetchone()
    return longest or 0


def sessions(
    conn: sqlite3.Connection, which: Which, since: datetime | None
) -> list[str]:
    """The ids of the sessions with a call of ``which`` since a moment (None:
    ever), the last to call first."""
    dated = "moment IS NOT NULL"
    values: list = [*which.values]
    if since is not None:
        first = moment_of(since)
        dated, values = "hour >= ? AND moment >= ?", [_hour(first), first, *values]
    rows = conn.execute(
        f"SELECT session_id FROM usage WHERE {dated} AND session_id != '' "
        f"AND {which.condition} "
        "ORDER BY moment DESC, timestamp DESC, source DESC, record_id DESC",
        values,
    )
    return [*dict.fromkeys(session for (session,) in rows)]


def _hour_start(hour: int | None) -> datetime | None:
    return None if hour is None else _EPOCH + timedelta(hours=hour)


def _usage_sum(start: datetime | None, group: Iterable) -> UsageSum:
    source, model, price_modifiers, long_prompt, calls, *tokens = group
    return UsageSum(
        timestamp="" if start is None else start.isoformat(),
        workspace="",
        session_id="",
        model=model,
        source=source,
        price_modifiers=price_modifiers,
        calls=calls,
        long_prompt=bool(long_prompt),
        **dict(zip(_TOKENS, tokens, strict=True)),
    )


def roll_up(conn: sqlite3.Connection) -> None:
    """Add up again the hours whose rows changed since the last time, in
    the transaction ``conn`` is in."""
    _add_up_dirty_hours(conn)
    if not _adds_up(conn):
        conn.execute(
            "INSERT OR IGNORE INTO dirty_hours SELECT source, hour FROM usage "
            "UNION SELECT source, hour FROM usage_hourly"
        )
        _add_up_dirty_hours(conn)


def begin_reading(conn: sqlite3.Connection) -> None:
    """Start a transaction that reads the ledger as it is now, whatever other
    runs write meanwhile, with the hourly rollup up to date. A scan leaves it
    so; what something else has written since is added up here. A connection
    that is reading already goes on with what it reads."""
    if conn.in_transaction:
        return
    conn.execute("BEGIN")
    while touched_sources(conn):
        conn.rollback()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            distrust(conn, touched_sources(conn))
            roll_up(conn)
        conn.execute("BEGIN")


def touched_sources(conn: sqlite3.Connection) -> set[str]:
    """The sources whose rows something other than a scan wrote since the
    last one: a script, a fix by hand, ``record``. A scan and a reader both
    leave the rollup up to date, so hours that wait to be added up tell."""
    waiting = "SELECT DISTINCT source FROM dirty_hours"
    touched = {source for (source,) in conn.execute(waiting)}
    if touched or _adds_up(conn):
        return touched
    kept = "SELECT source FROM usage UNION SELECT source FROM usage_hourly"
    return {source for (source,) in conn.execute(kept)}


def distrust(conn: sqlite3.Connection, sources: Iterable[str]) -> None:
    """Deal with what something other than a scan wrote to ``sources``,
    before a scan or ``roll_up`` writes: put each row in the hour of its
    timestamp, which a correction by hand leaves behind, and have the next
    scan take in again every log of theirs. A scan puts back what the logs
    say, and that must not wait for a log to change."""
    for (hour,) in _dirty_hours(conn):
        # The triggers note the right hour as this puts a row there.
        conn.execute(
            "UPDATE usage SET moment = moment_of(timestamp), hour = hour_of(timestamp) "
            "WHERE hour IS ? AND moment IS NOT moment_of(timestamp)",
            (hour,),
        )
    conn.executemany(
        "UPDATE scanned_files SET size = -1 WHERE source = ?",
        [(source,) for source in sorted(sources)],
    )


def _adds_up(conn: sqlite3.Connection) -> bool:
    """Whether the rollup holds as many calls as there are rows. With no
    dirty hour left, a difference means rows were deleted around the
    triggers: INSERT OR REPLACE deletes one without saying so."""
    calls = conn.execute("SELECT TOTAL(calls) FROM usage_hourly").fetchone()[0]
    return calls == count(conn)


def _dirty_hours(conn: sqlite3.Connection) -> list[tuple[int | None]]:
    return conn.execute("SELECT DISTINCT hour FROM dirty_hours").fetchall()


def _add_up_dirty_hours(conn: sqlite3.Connection) -> None:
    for (hour,) in _dirty_hours(conn):
        conn.execute("DELETE FROM usage_hourly WHERE hour IS ?", (hour,))
        conn.execute(
            f"INSERT INTO usage_hourly ({_SUM_FIELDS}) " + _ADD_UP.format("hour IS ?"),
            (hour,),
        )
    conn.execute("DELETE FROM dirty_hours")


def record_charges(charges: Iterable[BilledCharge], path: Path | None = None) -> int:
    """Upsert billed charges into the ledger; return how many were new."""
    first_seen = _utc_now()
    rows = [(*(getattr(c, f) for f in _CHARGE_FIELDS), first_seen) for c in charges]
    if not rows:
        return 0  # nothing to keep: don't create an empty ledger
    with closing(connect(path or default_path())) as conn, conn:
        before = conn.execute("SELECT COUNT(*) FROM charges").fetchone()[0]
        conn.executemany(_UPSERT_CHARGE, rows)
        after = conn.execute("SELECT COUNT(*) FROM charges").fetchone()[0]
    return after - before


def read_charges(path: Path | None = None) -> list[BilledCharge]:
    """Every billed charge in the ledger, oldest period first."""
    target = path or default_path()
    if not target.exists():
        return []
    with closing(connect(target)) as conn:
        cursor = conn.execute(
            f"SELECT {', '.join(_CHARGE_FIELDS)} FROM charges "
            "ORDER BY period_start, source, record_id"
        )
        charges = [BilledCharge(*row) for row in cursor]
    # SQLite keeps the flag as an integer.
    return [replace(c, quantity_stated=bool(c.quantity_stated)) for c in charges]


def record_ci_runs(runs: Iterable[CIRun], path: Path | None = None) -> int:
    """Upsert CI runs into the ledger; return how many were new."""
    first_seen = _utc_now()
    rows = [(*(getattr(r, f) for f in _CI_FIELDS), first_seen) for r in runs]
    if not rows:
        return 0  # nothing to keep: don't create an empty ledger
    with closing(connect(path or default_path())) as conn, conn:
        before = conn.execute("SELECT COUNT(*) FROM ci_runs").fetchone()[0]
        conn.executemany(_UPSERT_CI_RUN, rows)
        after = conn.execute("SELECT COUNT(*) FROM ci_runs").fetchone()[0]
    return after - before


def read_ci_runs(path: Path | None = None) -> list[CIRun]:
    """Every CI run in the ledger, oldest first."""
    target = path or default_path()
    if not target.exists():
        return []
    with closing(connect(target)) as conn:
        cursor = conn.execute(
            f"SELECT {', '.join(_CI_FIELDS)} FROM ci_runs "
            "ORDER BY created_at, repo, run_id, attempt"
        )
        return [CIRun(*row) for row in cursor]


def record_limit_hits(hits: Iterable[LimitHit], path: Path | None = None) -> int:
    """Keep plan limit hits in the ledger; return how many were new."""
    hits = list(hits)
    if not hits:
        return 0  # nothing to keep: don't create an empty ledger
    with closing(connect(path or default_path())) as conn, conn:
        before = conn.execute("SELECT COUNT(*) FROM limit_hits").fetchone()[0]
        keep_limit_hits(conn, hits)
        after = conn.execute("SELECT COUNT(*) FROM limit_hits").fetchone()[0]
    return after - before


def keep_limit_hits(conn: sqlite3.Connection, hits: Iterable[LimitHit]) -> None:
    """Add the hits not yet on record, in the transaction ``conn`` is in."""
    first_seen = _utc_now()
    conn.executemany(
        _INSERT_LIMIT_HIT,
        [(*(getattr(h, f) for f in _LIMIT_FIELDS), first_seen) for h in hits],
    )


def read_limit_hits(path: Path | None = None) -> list[LimitHit]:
    """Every plan limit hit in the ledger, oldest first."""
    target = path or default_path()
    if not target.exists():
        return []
    with closing(connect(target)) as conn:
        cursor = conn.execute(
            f"SELECT {', '.join(_LIMIT_FIELDS)} FROM limit_hits "
            "ORDER BY timestamp, source, record_id"
        )
        return [LimitHit(*row) for row in cursor]


def record_meter_readings(
    readings: Iterable[MeterReading], path: Path | None = None
) -> int:
    """Keep usage meter readings in the ledger; return how many were new."""
    first_seen = _utc_now()
    rows = [(*(getattr(r, f) for f in _READING_FIELDS), first_seen) for r in readings]
    if not rows:
        return 0  # nothing to keep: don't create an empty ledger
    with closing(connect(path or default_path())) as conn, conn:
        before = conn.execute("SELECT COUNT(*) FROM meter_readings").fetchone()[0]
        conn.executemany(_INSERT_READING, rows)
        after = conn.execute("SELECT COUNT(*) FROM meter_readings").fetchone()[0]
    return after - before


def read_meter_readings(path: Path | None = None) -> list[MeterReading]:
    """Every usage meter reading in the ledger, oldest first."""
    target = path or default_path()
    if not target.exists():
        return []
    with closing(connect(target)) as conn:
        cursor = conn.execute(
            f"SELECT {', '.join(_READING_FIELDS)} FROM meter_readings "
            "ORDER BY fetched_at, source, kind"
        )
        return [MeterReading(*row) for row in cursor]


def _without_copies(conn: sqlite3.Connection, rows: list[tuple]) -> list[tuple]:
    """Drop rows that copy a call already on record under another session.

    A forked Codex session can re-copy earlier calls under its own session
    id, so the same call arrives with a new record id. The scan already
    skips copies whose original log is still on disk (see
    ``tokencur.ingest.codex``); this catches the case where the original
    log is gone and only the fork remains.
    """
    owners: dict[tuple[str, str], str] = {}
    kept = []
    for row in rows:
        source, record_id = row[0], row[1]
        if source in COPYABLE_SOURCES:
            key = (source, content_key(record_id))
            if key not in owners:
                owners[key] = _on_record(conn, *key) or record_id
            if owners[key] != record_id:
                continue  # a copy of a call already on record
        kept.append(row)
    return kept


def _on_record(conn: sqlite3.Connection, source: str, key: str) -> str | None:
    """The id under which a call of a copyable source is on record."""
    # The index is named because SQLite would rather read every id of the
    # source, and so that a new copyable source without one fails its tests.
    return conn.execute(
        "SELECT MAX(record_id) FROM usage INDEXED BY usage_copyable "
        f"WHERE source = '{source}' AND {_CONTENT_KEY} = ?",
        (key,),
    ).fetchone()[0]


def _key_fields(r: UsageRecord) -> tuple:
    # A record without an id (a third-party ingester, a hand-built test
    # record) falls back to a hash of its content, so distinct records
    # never collapse into one row under an empty id.
    record_id = r.record_id or "content:" + _content_id(r)
    return (
        r.source,
        record_id,
        r.timestamp,
        r.workspace,
        r.session_id,
        r.model,
        r.input_tokens,
        r.output_tokens,
        r.cache_read_tokens,
        r.cache_write_5m_tokens,
        r.cache_write_1h_tokens,
        r.price_modifiers,
        r.cwd,
    )


def _content_id(r: UsageRecord) -> str:
    """Hash of a record's fields, for records without a source id.

    A field added after schema 1 joins the hash only when it is set, so a
    record's content id never changes just because the dataclass grew.
    The working directory never joins it: it says where a call ran, not
    which call it was.
    """
    fields = asdict(r)
    del fields["cwd"]
    if not fields["price_modifiers"]:
        del fields["price_modifiers"]
    return fingerprint(fields)


def connect(path: Path) -> sqlite3.Connection:
    """The ledger at ``path``, first created or brought up to this schema."""
    created = not path.exists()
    if created:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    conn = sqlite3.connect(path, timeout=BUSY_S)
    try:
        if created:
            os.chmod(path, 0o600)
        conn.create_function("moment_of", 1, _moment, deterministic=True)
        conn.create_function(
            "hour_of", 1, lambda logged: _hour(_moment(logged)), deterministic=True
        )
        if _schema(conn, path) < SCHEMA_VERSION:
            _upgrade(conn, path)
    except BaseException:
        conn.close()
        raise
    return conn


def _schema(conn: sqlite3.Connection, path: Path) -> int:
    """The ledger's schema version (0: a new file); a LedgerError when this
    tokencur cannot use it."""
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        if is_busy(exc):
            raise
        raise LedgerError(
            f"{path} is not a readable tokencur ledger ({exc}). Restore a "
            f"backup kept next to it ({path.name}.schema-N.bak), or move it "
            "aside to start a new ledger; `tokencur doctor` shows the details."
        ) from exc
    if version > SCHEMA_VERSION:
        raise LedgerError(
            f"{path} uses ledger schema {version}; this tokencur reads up "
            f"to {SCHEMA_VERSION}. Upgrade tokencur to keep using it."
        )
    return version


def _upgrade(conn: sqlite3.Connection, path: Path) -> None:
    """Create a new ledger's tables, or bring an older ledger up to
    ``SCHEMA_VERSION`` one step at a time.

    An older file is first copied next to itself as ``<name>.schema-<N>.bak``
    through SQLite's backup API, so an upgrade can always be undone, and
    each step says on stderr what it changed. All of it is one transaction,
    taken before looking at the version again: of two runs that find the
    same old ledger, one upgrades it and the other waits and finds it done,
    and a run cut short leaves it as it was.
    """
    changes: list[str] = []
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        version = _schema(conn, path)
        if version == 0:
            # A new ledger starts from schema 2 and takes the later steps
            # silently: there is nothing to back up or announce.
            conn.execute(_V2_USAGE)
            conn.execute(_V2_SUPERSEDED)
            for step in range(2, SCHEMA_VERSION):
                _MIGRATIONS[step](conn)
            return
        if version < SCHEMA_VERSION:
            backup = path.with_name(f"{path.name}.schema-{version}.bak")
            # Read through a second connection: this one's lock would stop it.
            with (
                closing(sqlite3.connect(path, timeout=BUSY_S)) as stored,
                closing(sqlite3.connect(backup)) as copy,
            ):
                stored.backup(copy)
            os.chmod(backup, 0o600)
        changes.extend(
            f"tokencur: ledger upgraded to schema {step + 1}: "
            f"{_MIGRATIONS[step](conn)} (previous version kept at {backup})"
            for step in range(version, SCHEMA_VERSION)
        )
    for change in changes:
        print(change, file=sys.stderr)


_CODEX_RESEND = "codex re-sent report: running total unchanged, call already counted"


def _v1_to_v2(conn: sqlite3.Connection) -> str:
    """Schema 2: the superseded table, and the Codex re-send correction.

    Up to tokencur 0.2, every Codex ``token_count`` event was counted, but
    Codex re-sends an unchanged report under a new timestamp, so about
    half of the stored Codex rows repeat a call already counted. The
    parser now skips them (see ``tokencur.ingest.codex``); this step
    retires the ones already stored. Running totals are not in the
    ledger, so a stored row counts as a re-send when its raw-usage
    fingerprint (the end of its record id) equals the previous row's in
    the same session, or when it carries no tokens at all. On the
    maintainer's ledger that selects exactly the rows the corrected
    parser no longer yields.
    """
    conn.execute(_V2_SUPERSEDED)
    rows = conn.execute(
        "SELECT record_id, session_id, input_tokens, output_tokens, "
        "cache_read_tokens, cache_write_5m_tokens, cache_write_1h_tokens "
        "FROM usage WHERE source = 'codex' ORDER BY session_id, timestamp, record_id"
    ).fetchall()
    resent: list[tuple[str]] = []
    previous: tuple[str, str] | None = None
    for record_id, session_id, *tokens in rows:
        key = (session_id, record_id.rpartition("#")[2])
        if not any(tokens) or key == previous:
            resent.append((record_id,))
        previous = key
    stamp = _utc_now()
    columns = ", ".join(_V1_FIELDS)
    conn.executemany(
        f"INSERT OR REPLACE INTO superseded ({columns}, superseded_at, reason) "
        f"SELECT {columns}, ?, ? FROM usage WHERE source = 'codex' AND record_id = ?",
        [(stamp, _CODEX_RESEND, record_id) for (record_id,) in resent],
    )
    conn.executemany(
        "DELETE FROM usage WHERE source = 'codex' AND record_id = ?", resent
    )
    conn.execute("PRAGMA user_version = 2")
    return f"retired {len(resent):,} re-sent Codex reports to the superseded table"


def _v2_to_v3(conn: sqlite3.Connection) -> str:
    """Schema 3: ``price_modifiers``, the request options that change a
    call's price (fast mode, US-only inference, Batch API; see
    ``tokencur.pricing.MODIFIER_FACTORS``). Existing rows read as standard
    calls, which is what every logged call was until now; a rescan
    refreshes rows whose logs are still on disk."""
    for table in ("usage", "superseded"):
        _add_column(conn, table, "price_modifiers TEXT NOT NULL DEFAULT ''")
    conn.execute("PRAGMA user_version = 3")
    return "added price_modifiers (fast mode, US-only, batch); stored rows read as standard"


def _add_column(conn: sqlite3.Connection, table: str, ddl: str) -> None:
    """ALTER TABLE ADD COLUMN, skipped when a crashed run already added it."""
    name = ddl.split()[0]
    if name not in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def _v3_to_v4(conn: sqlite3.Connection) -> str:
    """Schema 4: the ``charges`` table, for money providers actually billed
    (RunPod first), kept apart from usage valued at list price."""
    conn.execute(_V4_CHARGES)
    conn.execute("PRAGMA user_version = 4")
    return "added the charges table for billed costs"


def _v4_to_v5(conn: sqlite3.Connection) -> str:
    """Schema 5: ``cwd``, the directory each call ran in, which attributes
    usage to a repository (``tokencur outcomes``). Stored rows have none
    until a rescan of logs still on disk fills it in."""
    for table in ("usage", "superseded"):
        _add_column(conn, table, "cwd TEXT NOT NULL DEFAULT ''")
    conn.execute("PRAGMA user_version = 5")
    return (
        "added cwd (the directory each call ran in, for cost per commit); "
        "rows whose logs are still on disk get it on the next scan"
    )


def _v5_to_v6(conn: sqlite3.Connection) -> str:
    """Schema 6: the ``ci_runs`` table, for the CI results a forge reports
    (``tokencur import github-ci``), kept apart from usage (ADR 0013)."""
    conn.execute(_V6_CI_RUNS)
    conn.execute("PRAGMA user_version = 6")
    return "added the ci_runs table for CI results (tokencur import github-ci)"


def _v6_to_v7(conn: sqlite3.Connection) -> str:
    """Schema 7: the ``limit_hits`` table, for the subscription limits that
    turned requests away (``tokencur limits``, ADR 0014)."""
    conn.execute(_V7_LIMIT_HITS)
    conn.execute("PRAGMA user_version = 7")
    return "added the limit_hits table for plan limits (tokencur limits)"


def _v7_to_v8(conn: sqlite3.Connection) -> str:
    """Schema 8: the ``meter_readings`` table, for the plan usage an agent's
    own meter reported (``tokencur limits``, ADR 0015)."""
    conn.execute(_V8_METER_READINGS)
    conn.execute("PRAGMA user_version = 8")
    return "added the meter_readings table for Claude Code's usage meter"


def _v8_to_v9(conn: sqlite3.Connection) -> str:
    """Schema 9: ``list_usd`` on charges, the list price a bill states next
    to what it billed (Anthropic's cost report, ADR 0018). Stored charges
    keep none: their bills did not state one."""
    _add_column(conn, "charges", "list_usd REAL")
    conn.execute("PRAGMA user_version = 9")
    return "added list_usd to billed charges (list price, when a bill states it)"


def _v9_to_v10(conn: sqlite3.Connection) -> str:
    """Schema 10: ``quantity_stated`` on charges, set when a bill gave no
    usage and the quantity is the period's length (ADR 0020). Stored
    charges stated that way say so in their detail, as ADR 0018 wrote it."""
    _add_column(conn, "charges", "quantity_stated INTEGER NOT NULL DEFAULT 0")
    conn.execute(
        "UPDATE charges SET quantity_stated = 1 "
        "WHERE detail LIKE '%stated over the period%'"
    )
    conn.execute("PRAGMA user_version = 10")
    return "added quantity_stated to billed charges (usage the bill did not give)"


def _v10_to_v11(conn: sqlite3.Connection) -> str:
    """Schema 11: when each call happened as a number, the calls added up by
    hour, and which log files the ledger took in (ADR 0024). Stored rows get
    their time and sums here; the first scan takes every log in once."""
    for column in _V11_CLOCK:
        _add_column(conn, "usage", column)
    conn.execute(
        "UPDATE usage SET moment = moment_of(timestamp), hour = hour_of(timestamp)"
    )
    conn.execute("CREATE INDEX usage_hour ON usage (hour)")
    conn.execute("CREATE INDEX usage_session ON usage (session_id)")
    conn.execute(_V11_COPYABLE)
    conn.execute(_V11_HOURLY)
    conn.execute("CREATE INDEX usage_hourly_hour ON usage_hourly (hour)")
    conn.execute(f"INSERT INTO usage_hourly ({_SUM_FIELDS}) {_ADD_UP.format('1')}")
    conn.execute(_V11_DIRTY_HOURS)
    for trigger in _V11_TRIGGERS:
        conn.execute(trigger)
    conn.execute(_V11_SCANNED_FILES)
    conn.execute(_V11_FILE_LINKS)
    conn.execute("CREATE INDEX file_links_file ON file_links (file)")
    conn.execute("PRAGMA user_version = 11")
    return (
        "added the calls of each hour and the log files already taken in, "
        "so a run reads only what changed; the next scan goes through every log once"
    )


# Step from version N to N + 1, keyed by N. Each runs in the transaction of
# ``_upgrade`` and must not commit it.
_MIGRATIONS = {
    1: _v1_to_v2,
    2: _v2_to_v3,
    3: _v3_to_v4,
    4: _v4_to_v5,
    5: _v5_to_v6,
    6: _v6_to_v7,
    7: _v7_to_v8,
    8: _v8_to_v9,
    9: _v9_to_v10,
    10: _v10_to_v11,
}


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_HOUR_US = 3_600_000_000


def moment_of(when: datetime) -> int:
    """A time as ``usage.moment`` holds it: microseconds since 1970, UTC."""
    return (when - _EPOCH) // timedelta(microseconds=1)


def _moment(timestamp: str) -> int | None:
    when = parse_timestamp(timestamp)
    return None if when is None else moment_of(when)


def _hour(moment: int | None) -> int | None:
    return None if moment is None else moment // _HOUR_US


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
