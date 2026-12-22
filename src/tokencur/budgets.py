"""Budgets: what you meant to spend, set against what the agents are
spending while they spend it (ADR 0026).

A budget is an amount of usage value for some of the calls, over a period:
each session, the plan's five-hour window, a day, a week or a month.
``measure`` says for each one how much is spent, at what pace, when it runs
out at that pace and which of its alerts are crossed. ``budget_watch`` waits
and tells each crossing once.

- Usage value is list-price showback, not money paid (ADR 0001).
- A call whose model has no price yet counts at its older relative's, and
  the figure says how much of it is an estimate (ADR 0025): like the plan's
  limits, a budget that reads low invites the work that passes it. With no
  such relative a call is named, never valued at $0 (ADR 0002), in an alert
  of its own.
- Every read goes through ``Usage``, four questions about the calls on
  record. ``load_usage`` is the one place that picks who answers them, and
  ``value_of`` the one that values a call.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
from bisect import bisect_left
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from functools import lru_cache
from operator import itemgetter
from pathlib import Path
from typing import Protocol, TypeGuard

from tokencur import ledger, limits
from tokencur.ingest import claude_code
from tokencur.pricing import (
    CallValue,
    ConfigError,
    Estimate,
    add_up,
    provenance,
    value_or_estimate,
)
from tokencur.records import LimitHit, MeterReading, UsageRecord, parse_timestamp
from tokencur.sources import update_ledger
from tokencur.terminal import table

#: A budget's periods. ``session`` gives every session the amount, from its
#: first call on. ``5h`` is the plan's window, where `tokencur limits` places
#: it. Days are this machine's, and a week starts on Monday.
PERIODS = ("session", "5h", "day", "week", "month")
#: The shares that warn before the amount runs out, unless a budget sets its
#: own. The amount itself always alerts.
ALERTS = (0.7, 0.9)
#: What `tokencur budget` exits with, for scripts: an alert is crossed, or
#: none is but some calls have no price. 1 is an error and 2 bad arguments.
CROSSED, BLIND = 3, 4

_WEEK = timedelta(days=7)
#: A session is at work when it called this recently: the ones a budget per
#: session lists, and the ones an alert concerns.
_AT_WORK = timedelta(hours=1)
#: A session's context is the longest prompt of the ten minutes up to its
#: last call. The last call alone is often a subagent's, with a short context
#: of its own: on 255 sessions with subagents, looked at once a minute, the
#: main thread's crossing showed up to 13 minutes late that way, and within a
#: minute this way.
_RECENT = timedelta(minutes=10)
#: A scope younger than what its pace is taken over (``_PACES``) has it taken
#: over its age, but never over less than this: one call is not a pace.
_YOUNG = timedelta(minutes=5)
#: A session has no set end, so at any pace its budget runs out some day.
#: Past a year, when that is says nothing.
_FAR_HOURS = 365 * 24


# Budgets as data


@dataclass(frozen=True)
class Scope:
    """The calls a budget counts: those that meet every condition set. With
    none set, every call."""

    session: str = ""  # a session id, or how it starts
    directory: str = ""  # an absolute path: calls made in it or below it
    model: str = ""  # a model family, such as "fable", "opus 5.5" or "gpt-5"

    def covers(self, record: UsageRecord) -> bool:
        return (
            record.session_id.startswith(self.session)
            and (not self.directory or _ran_in(record.cwd, self.directory))
            and (not self.model or _in_family(record.model, self.model))
        )

    def __str__(self) -> str:
        parts = [f"{name} {value}" for name, value in asdict(self).items() if value]
        return ", ".join(parts) or "every call"


@lru_cache(maxsize=4096)
def _ran_in(cwd: str, directory: str) -> bool:
    """Whether a call made in ``cwd`` ran in ``directory`` or below it. An
    agent may log the real path of a directory named here through a link."""
    here = os.path.normcase(os.path.normpath(cwd)) if cwd else ""
    for name in (directory, os.path.realpath(directory)):
        root = os.path.normcase(os.path.normpath(name))
        if here == root or here.startswith(os.path.join(root, "")):
            return True
    return False


@lru_cache(maxsize=4096)
def _in_family(model: str, family: str) -> bool:
    """Whether the model id is of ``family``, as `limits.of_model` tells it.
    Other signs in the id count as dashes: "gpt-5" covers ``gpt-5.4``."""
    return limits.of_model(family, re.sub(r"[^a-z0-9]+", "-", model.lower()))


@dataclass(frozen=True)
class Budget:
    """An amount of usage value for the calls of ``scope`` over a period."""

    name: str
    period: str  # one of PERIODS
    usd: float
    scope: Scope = Scope()
    alerts: tuple[float, ...] = ALERTS
    context: int | None = None  # tokens a call reads that also alert


def budgets_path(explicit: Path | None = None) -> Path | None:
    """The budgets file to read, looked for where ``limits.plans_path`` looks
    for the plans: ``explicit`` when given, else ``budgets.json`` in the
    current directory, else in ``~/.config/tokencur``. None when there is
    none."""
    if explicit is not None:
        return explicit
    config = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    for candidate in (Path("budgets.json"), Path(config) / "tokencur" / "budgets.json"):
        if candidate.is_file():
            return candidate
    return None


_SCOPES = ("session", "directory", "model")
_KNOWN = ("period", "usd", *_SCOPES, "alerts", "context", "note")


def load_budgets(path: Path) -> list[Budget]:
    """The budgets in ``path``, a JSON object of each one by name::

        {"budgets": {
          "five hours":     {"period": "5h", "usd": 150},
          "each session":   {"period": "session", "usd": 12, "context": 300000},
          "client x":       {"period": "month", "usd": 400, "directory": "~/client-x"},
          "Fable per week": {"period": "week", "usd": 90, "model": "fable",
                             "alerts": [0.5, 0.9]}
        }}

    ``period`` and ``usd`` are required. ``session``, ``directory`` (a
    relative one starts from the file's own) and ``model`` narrow what
    counts, and ``note`` is yours. Anything else raises ConfigError with a
    readable message: a budget that is not what you meant would only be
    noticed by the alert that never came.
    """

    def once(pairs: list[tuple[str, object]]) -> dict:
        found = dict(pairs)
        if len(found) < len(pairs):
            names = [name for name, _ in pairs]
            twice = next(name for name in names if names.count(name) > 1)
            raise ConfigError(f"{path} has {twice!r} twice: only one would count")
        return found

    try:
        data = json.loads(
            Path(path).read_text(encoding="utf-8"), object_pairs_hook=once
        )
    except ConfigError:
        raise
    except ValueError as exc:
        raise ConfigError(f"{path} is not valid JSON ({exc})") from None
    budgets = data.get("budgets") if isinstance(data, dict) else None
    if not isinstance(budgets, dict) or not budgets:
        raise ConfigError(f'{path} needs a "budgets" object of name: budget')
    base = Path(path).absolute().parent
    return [
        parse_budget(name, entry, f"{path}: the budget {name!r}", base)
        for name, entry in budgets.items()
    ]


def parse_budget(name: str, entry: object, said: str, base: Path) -> Budget:
    """One budget from its fields. ``said`` names it in an error, and
    ``base`` is where a relative directory starts."""

    def wrong(problem: str) -> ConfigError:
        return ConfigError(f"{said} {problem}")

    if not isinstance(entry, dict):
        raise wrong(
            f'must be an object like {{"period": "day", "usd": 50}}, not {entry!r}'
        )
    if unknown := sorted(entry.keys() - set(_KNOWN)):
        raise wrong(f"has {unknown[0]!r}, which is none of {', '.join(_KNOWN)}")
    period, usd = entry.get("period"), entry.get("usd")
    if period not in PERIODS:
        raise wrong(f'needs a "period" of {", ".join(PERIODS)}, not {period!r}')
    if not _is_number(usd) or not 0 < usd < math.inf:
        raise wrong(f'needs "usd", an amount above 0, not {usd!r}')
    for key in _SCOPES:
        value = entry.get(key)
        if key in entry and not (isinstance(value, str) and value.strip()):
            raise wrong(f'has a "{key}" that names nothing: {value!r}')
    alerts = entry.get("alerts", list(ALERTS))
    if not isinstance(alerts, list) or not all(
        _is_number(share) and 0 < share <= 1 for share in alerts
    ):
        raise wrong(
            'needs its "alerts" as fractions of the amount, above 0 and up to 1 '
            f"([0.7] = at 70%), not {alerts!r}"
        )
    context = entry.get("context")
    if context is not None and (type(context) is not int or context < 1000):
        raise wrong(f'needs its "context" in tokens (300000), not {context!r}')
    directory = entry.get("directory", "")
    if directory:
        directory = os.path.normpath(base / os.path.expanduser(directory))
    return Budget(
        name=name,
        period=period,
        usd=float(usd),
        scope=Scope(entry.get("session", ""), directory, entry.get("model", "")),
        alerts=tuple(sorted(float(share) for share in alerts)),
        context=context,
    )


def _is_number(value: object) -> TypeGuard[float]:
    """A number as JSON has them: Python would also take true for 1."""
    return type(value) in (int, float)


# Reading usage


def value_of(record: UsageRecord) -> CallValue | None:
    """The usage value of one call: at its model's price, or at the one of an
    older relative, which it then names. None when it has neither. Every
    figure of a budget is a sum of these."""
    return value_or_estimate(record)


@dataclass(frozen=True)
class Spent:
    """What some calls add up to."""

    usd: float = 0.0  # the calls with a price or an estimate
    calls: int = 0  # all of them
    estimates: tuple[Estimate, ...] = ()  # in ``usd``, by model
    unpriced: dict[str, int] = field(default_factory=dict)  # model -> calls left out

    @property
    def value(self) -> float | None:
        """The usage value, at least; None when no call could be valued,
        which is not the same as nothing spent."""
        blind = self.calls > 0 and sum(self.unpriced.values()) == self.calls
        return None if blind else self.usd

    @property
    def estimated(self) -> float:
        """How much of ``usd`` is an estimate."""
        return sum(estimate.usd for estimate in self.estimates)


@dataclass(frozen=True)
class Extent:
    """When a scope's calls began, and the context they last read."""

    first: datetime
    context: int  # tokens in the longest prompt of late (see ``_RECENT``)


class Usage(Protocol):
    """Every question a budget asks about the calls on record. A scope's
    session is a whole id, or how the ids of several start."""

    def spent(self, scope: Scope, start: datetime, end: datetime) -> Spent:
        """What the scope's calls in ``[start, end)`` add up to."""

    def extent(self, scope: Scope) -> Extent | None:
        """The scope's calls over all time; None when it has none."""

    def sessions(self, scope: Scope, since: datetime | None) -> list[str]:
        """The ids of the sessions with a call in the scope since a moment
        (None: ever), the last to call first."""

    def five_hours(
        self, scope: Scope, now: datetime
    ) -> tuple[datetime, datetime] | None:
        """The five-hour window ``now`` is in, on the plan of the agent whose
        calls the scope covers; None when none is open."""


def _added_up(records: Iterable[UsageRecord]) -> Spent:
    """What ``records`` come to: single calls, or sums of them by hour."""
    usd, calls = 0.0, 0
    estimates: list[Estimate] = []
    unpriced: dict[str, int] = {}
    for record in records:
        calls += record.calls
        worth = value_of(record)
        if worth is None:
            unpriced[record.model] = unpriced.get(record.model, 0) + record.calls
            continue
        usd += worth.usd
        if worth.relative:
            estimates.append(
                Estimate(record.model, worth.relative, record.calls, worth.usd)
            )
    return Spent(usd, calls, tuple(add_up(estimates)), unpriced)


_Call = tuple[datetime, UsageRecord]


class RecordsUsage:
    """``Usage`` from records held in memory, which takes the whole ledger.
    An undated call fits no period and is left out."""

    def __init__(
        self,
        records: Iterable[UsageRecord],
        hits: Sequence[LimitHit] = (),
        readings: Sequence[MeterReading] = (),
    ) -> None:
        dated = ((parse_timestamp(r.timestamp), r) for r in records)
        self._calls: list[_Call] = sorted(
            ((moment, r) for moment, r in dated if moment), key=itemgetter(0)
        )
        self._by_session: dict[str, list[_Call]] = {}
        for call in self._calls:
            if call[1].session_id:
                self._by_session.setdefault(call[1].session_id, []).append(call)
        self._hits, self._readings = list(hits), readings

    def _in(
        self, scope: Scope, start: datetime | None = None, end: datetime | None = None
    ) -> list[_Call]:
        # A whole session id finds its calls without a look at the others'.
        calls = self._by_session.get(scope.session, self._calls)
        lo = 0 if start is None else bisect_left(calls, start, key=itemgetter(0))
        hi = None if end is None else bisect_left(calls, end, key=itemgetter(0))
        return [call for call in calls[lo:hi] if scope.covers(call[1])]

    def spent(self, scope: Scope, start: datetime, end: datetime) -> Spent:
        return _added_up(record for _, record in self._in(scope, start, end))

    def extent(self, scope: Scope) -> Extent | None:
        calls = self._in(scope)
        if not calls:
            return None
        of_late = calls[-1][0] - _RECENT
        return Extent(
            calls[0][0], max(r.prompt_tokens for at, r in calls if at >= of_late)
        )

    def sessions(self, scope: Scope, since: datetime | None) -> list[str]:
        ids = (record.session_id for _, record in reversed(self._in(scope, since)))
        return [session for session in dict.fromkeys(ids) if session]

    def five_hours(
        self, scope: Scope, now: datetime
    ) -> tuple[datetime, datetime] | None:
        # `limits` looks back two days at most to place this window.
        recent = [r for _, r in self._in(Scope(), now - _WEEK, now)]
        return _open_window(
            {r.source for _, r in self._in(scope, now - _WEEK, now)},
            recent,
            lambda agent: (r for r in recent if r.source == agent),
            self._hits,
            self._readings,
            now,
        )


class LedgerUsage:
    """``Usage`` as the ledger that ``conn`` has open holds it, at the cost of
    the calls asked about and not of the whole history (ADR 0024).

    A session's calls are found by its id, a directory's by looking at each
    call of the span, and those of a model, or all of them, come added up by
    hour. The figures are those of ``RecordsUsage``, which defines them.
    """

    def __init__(
        self,
        conn: sqlite3.Connection,
        hits: Sequence[LimitHit] = (),
        readings: Sequence[MeterReading] = (),
    ) -> None:
        ledger.begin_reading(conn)
        conn.create_function("ran_in", 2, _ran_in, deterministic=True)
        conn.create_function("in_family", 2, _in_family, deterministic=True)
        self._conn, self._hits, self._readings = conn, list(hits), readings

    def _which(self, scope: Scope) -> ledger.Which:
        """``scope.covers``, as the ledger is asked it."""
        conditions, values = ["1"], []
        if scope.session:
            whole = ledger.Which("session_id = ?", (scope.session,), by_hour=False)
            if ledger.first_and_last(self._conn, whole):
                conditions.append(whole.condition)
                values.append(scope.session)
            else:
                conditions.append("session_id >= ? AND session_id < ?")
                values += [scope.session, scope.session + "\U0010ffff"]
        if scope.directory:
            conditions.append("ran_in(cwd, ?)")
            values.append(scope.directory)
        if scope.model:
            conditions.append("in_family(model, ?)")
            values.append(scope.model)
        by_hour = not (scope.session or scope.directory)
        return ledger.Which(" AND ".join(conditions), tuple(values), by_hour)

    def spent(self, scope: Scope, start: datetime, end: datetime) -> Spent:
        return _added_up(ledger.added_up(self._conn, self._which(scope), start, end))

    def extent(self, scope: Scope) -> Extent | None:
        which = self._which(scope)
        span = ledger.first_and_last(self._conn, which)
        if span is None:
            return None
        first, last = span
        return Extent(first, ledger.longest_prompt(self._conn, which, last - _RECENT))

    def sessions(self, scope: Scope, since: datetime | None) -> list[str]:
        return ledger.sessions(self._conn, self._which(scope), since)

    def five_hours(
        self, scope: Scope, now: datetime
    ) -> tuple[datetime, datetime] | None:
        since = now - _WEEK
        recent = ledger.added_up(self._conn, self._which(scope), since, now)
        return _open_window(
            {each.source for each in recent},
            limits.LedgerUsage(self._conn),
            lambda agent: ledger.calls_between(self._conn, agent, since, now),
            self._hits,
            self._readings,
            now,
        )


def _open_window(
    agents: set[str],
    claude_codes: list[UsageRecord] | limits.Usage,
    calls_of: Callable[[str], Iterable[UsageRecord]],
    hits: list[LimitHit],
    readings: Sequence[MeterReading],
    now: datetime,
) -> tuple[datetime, datetime] | None:
    """The five-hour window ``now`` is in on the plan of one of ``agents``,
    Claude Code's first."""
    window = None
    if "claude-code" in agents:
        found = limits.limits(claude_codes, hits, None, now, readings=readings)
        window = found.current["five_hour"]
    if window is None:
        # `limits` places Claude Code's window only. Another agent's calls
        # open one by the same rule, or its budget would never count.
        calls = [
            replace(call, source="claude-code")
            for agent in agents - {"claude-code"}
            for call in calls_of(agent)
        ]
        window = limits.limits(calls, [], None, now).current["five_hour"]
    return None if window is None else (window.start, window.end)


@contextmanager
def load_usage(budgets: Iterable[Budget]) -> Iterator[Usage]:
    """The usage ``budgets`` are measured on, the logs' latest calls taken
    in: the one place that picks an implementation of ``Usage``. It reads the
    ledger, as it was then, until the ``with`` it is used in ends.

    A five-hour budget also takes in Claude Code's own meter, which says
    where its window falls. The limit hits came in with the logs.
    """
    if not update_ledger():
        yield RecordsUsage([])
        return
    hits, readings = [], []
    if any(budget.period == "5h" for budget in budgets):
        ledger.record_meter_readings(claude_code.meter_readings())
        hits, readings = ledger.read_limit_hits(), ledger.read_meter_readings()
    with closing(ledger.connect(ledger.default_path())) as conn:
        yield LedgerUsage(conn, hits, readings)


# Measuring


@dataclass(frozen=True)
class _Pace:
    """What a pace is measured over, and how it is told."""

    over: timedelta
    said: str
    unit: str
    hours: int  # in a unit


# One step under the period: near enough to follow a change of rhythm, and
# long enough to hold the nights of a week and the weekend of a month.
_HOURLY = _Pace(timedelta(hours=1), "the last hour's pace", "h", 1)
_PACES = {
    "session": _HOURLY,
    "5h": _HOURLY,
    "day": _HOURLY,
    "week": _Pace(timedelta(days=1), "the last day's pace", "day", 24),
    "month": _Pace(timedelta(days=7), "the last 7 days' pace", "day", 24),
}


@dataclass(frozen=True)
class Alert:
    """Something a budget has to say. ``id`` names it: tell it once, until
    its period ends or its budget is seen short of it (``news`` does)."""

    id: str
    budget: str  # its name
    kind: str  # "spent", "context" or "unpriced"
    level: float | int | str  # the share crossed, the tokens set, or the model
    session: str  # the one it concerns, "" for all that draw on the budget
    until: datetime | None  # when the period it was crossed in ends
    message: str


@dataclass(frozen=True)
class Status:
    """Where one budget stands."""

    budget: Budget
    session: str = ""  # whose it is, for a budget per session
    start: datetime | None = None  # None: no session at work, or no window open
    end: datetime | None = None  # None: a session has no set end
    spent: Spent = Spent()
    per_hour: float = 0.0  # USD, over the last ``paced_over``
    paced_over: timedelta = timedelta(0)
    runs_out: datetime | None = None  # at that pace, within the period
    ends_near: float | None = None  # at that pace, when it does not run out
    sessions: tuple[str, ...] = ()  # that drew on it in the last hour
    matched: bool = True  # some call on record, of any date, is in its scope
    alerts: tuple[Alert, ...] = ()

    @property
    def share(self) -> float | None:
        """The share of the amount spent, at least; None when it is unknown."""
        value = self.spent.value
        return None if value is None else value / self.budget.usd

    @property
    def label(self) -> str:
        name = self.budget.name
        return f"{name} · {short_id(self.session)}" if self.session else name


def short_id(session: str) -> str:
    """Enough of a session id to know it by, and to find it again with
    ``--session``. Kimi Code's all start with the word ``session_``."""
    word, mark, rest = session.rpartition("_")
    return f"{word}{mark}{rest[:8]}"


def measure(
    budgets: Iterable[Budget],
    usage: Usage,
    now: datetime | None = None,
    tz: tzinfo | None = None,
) -> list[Status]:
    """Where each budget stands, in the order given.

    A budget per session has a status for each session at work, or for every
    session its scope names; with none, a single status that has nothing to
    count. ``tz`` is where days begin (default: this machine's time zone).
    """
    now = now or datetime.now(UTC)
    found = []
    for budget in budgets:
        sessions = [""]
        if budget.period == "session":
            since = None if budget.scope.session else now - _AT_WORK
            sessions = usage.sessions(budget.scope, since) or [""]
        found += [_status(budget, session, usage, now, tz) for session in sessions]
    return found


def _status(
    budget: Budget, session: str, usage: Usage, now: datetime, tz: tzinfo | None
) -> Status:
    scope = replace(budget.scope, session=session) if session else budget.scope
    extent = usage.extent(scope)
    period: tuple[datetime, datetime | None] | None = None
    if budget.period == "5h":
        period = usage.five_hours(scope, now)
    elif budget.period != "session":
        period = _calendar(budget.period, now, tz)
    elif session and extent:
        period = extent.first, None
    if extent is None or period is None:
        return Status(budget, session, matched=extent is not None)
    start, end = period
    spent = usage.spent(scope, start, now)
    over = max(min(_PACES[budget.period].over, now - extent.first), _YOUNG)
    per_hour = usage.spent(scope, now - over, now).usd / (over / timedelta(hours=1))
    runs_out, adds = _projected(budget.usd - spent.usd, per_hour, now, end)
    status = Status(
        budget,
        session,
        start,
        end,
        spent,
        per_hour,
        over,
        runs_out=runs_out,
        ends_near=None if adds is None else spent.usd + adds,
        sessions=tuple(usage.sessions(scope, max(start, now - _AT_WORK))),
    )
    contexts = {}
    if budget.context is not None:
        for each in status.sessions or ((session,) if session else ()):
            seen = usage.extent(replace(scope, session=each))
            contexts[each] = seen.context if seen else 0
    return replace(status, alerts=tuple(_alerts(status, contexts, tz)))


def _calendar(
    period: str, now: datetime, tz: tzinfo | None
) -> tuple[datetime, datetime]:
    """The day, week or month ``now`` is in, midnight to midnight in ``tz``."""
    today = now.astimezone(tz).date()
    if period == "day":
        first, after = today, today + timedelta(days=1)
    elif period == "week":
        first = today - timedelta(days=today.weekday())
        after = first + timedelta(days=7)
    else:
        first = today.replace(day=1)
        after = (first + timedelta(days=32)).replace(day=1)
    return _midnight(first, tz), _midnight(after, tz)


def _midnight(day: date, tz: tzinfo | None) -> datetime:
    # A naive datetime is read as this machine's local time, and with the
    # offset of its own day: a week with a clock change in it is not 168 h.
    return datetime.combine(day, time.min, tzinfo=tz).astimezone(UTC)


def _projected(
    left: float, per_hour: float, now: datetime, end: datetime | None
) -> tuple[datetime | None, float | None]:
    """Where the pace leads: when the amount runs out, or what the rest of
    the period adds when it does not. Neither without a pace or once the
    amount is spent."""
    if per_hour <= 0 or left <= 0:
        return None, None
    hours = min(left / per_hour, _FAR_HOURS)
    runs_out = now + timedelta(hours=hours)
    if end is not None and runs_out >= end:
        return None, per_hour * ((end - now) / timedelta(hours=1))
    return (runs_out if hours < _FAR_HOURS else None), None


def _alerts(
    status: Status, contexts: dict[str, int], tz: tzinfo | None
) -> Iterator[Alert]:
    """Every alert the budget has crossed, the shares in rising order."""
    budget, spent, share = status.budget, status.spent, status.share

    def alert(kind: str, level: float | int | str, session: str, message: str) -> Alert:
        # The amount is in the id: raising it is a new budget to cross.
        parts = (budget.name, session, kind, level, budget.usd)
        until = None if kind == "context" else status.end
        return Alert(
            id="|".join(str(part) for part in parts),
            budget=budget.name,
            kind=kind,
            level=level,
            session=session,
            until=until,
            message=f"{status.label} {message}",
        )

    if share is not None:
        figure = (
            f"{_spent(spent)} of ${budget.usd:,.2f} ({_used(spent, share)}), "
            "usage value at API list prices"
        )
        for level in sorted({*budget.alerts, 1.0}):
            if share < level:
                break
            said = (
                "has spent its budget"
                if level == 1
                else f"is past {level * 100:g}% of its budget"
            )
            text = f"{said}: {figure}{_outlook(status, tz)}"
            yield alert("spent", level, status.session, text)
    for model, calls in sorted(spent.unpriced.items()):
        text = (
            f"does not count {model} x{calls}: it has no price here, so the "
            "budget has spent more than it says"
        )
        yield alert("unpriced", model, status.session, text)
    if budget.context is not None:
        for session, context in contexts.items():
            if context >= budget.context:
                whose = (
                    "" if status.session else f"has {short_id(session)} in it, which "
                )
                text = (
                    f"{whose}reads {context // 1000}k tokens of context a call, "
                    f"past the {budget.context // 1000}k set: the longer it "
                    "gets, the more each call costs"
                )
                yield alert("context", budget.context, session, text)


def _outlook(status: Status, tz: tzinfo | None) -> str:
    """Where the pace takes the budget, as the end of an alert's message."""
    usual = _PACES[status.budget.period]
    said = usual.said if status.paced_over == usual.over else "its pace so far"
    pace = f". At {said} ({_pace(status)}) it "
    if status.runs_out is not None:
        return f"{pace}runs out around {_at(status.runs_out, tz)}"
    if status.ends_near is not None:
        return f"{pace}ends near ${status.ends_near:,.2f}"
    return ""


def news(
    statuses: Iterable[Status], told: dict[str, Alert], now: datetime
) -> list[Alert]:
    """The alerts to tell now, and ``told`` brought up to date.

    None is told twice while it holds: until its period ends, or its budget
    is seen short of it again. A context was compacted then, or a five-hour
    window reset early, and what is crossed next is news. An alert about a
    session holds while its budget sees no work of that session. Of several
    shares crossed since the last look only the highest is told: it says what
    the others would.
    """
    statuses = list(statuses)
    standing = {alert.id for status in statuses for alert in status.alerts}
    seen = {
        (status.budget.name, session)
        for status in statuses
        for session in (status.session, *status.sessions)
    }
    for alert in list(told.values()):
        ended = alert.until is not None and alert.until <= now
        if ended or (
            (alert.budget, alert.session) in seen and alert.id not in standing
        ):
            del told[alert.id]
    fresh = []
    for status in statuses:
        new = [alert for alert in status.alerts if alert.id not in told]
        told.update((alert.id, alert) for alert in new)
        fresh += [alert for alert in new if alert.kind == "spent"][-1:]
        fresh += [alert for alert in new if alert.kind != "spent"]
    return fresh


def exit_code(alerts: Iterable[Alert]) -> int:
    """0 when there is nothing to say, CROSSED when an amount or a context
    was crossed, BLIND when the only alerts are calls without a price."""
    kinds = {alert.kind for alert in alerts}
    if kinds - {"unpriced"}:
        return CROSSED
    return BLIND if kinds else 0


# Showing


def _at(moment: datetime, tz: tzinfo | None) -> str:
    return moment.astimezone(tz).strftime("%a %Y-%m-%d %H:%M %Z")


def _spent(spent: Spent) -> str:
    """The usage value, with how much of it is an estimate, and marked as a
    floor when some calls are left out."""
    value = spent.value
    if value is None:
        return "no price"
    figure = f"{'at least ' if spent.unpriced else ''}${value:,.2f}"
    if spent.estimated < 0.005:
        return figure
    return f"{figure} (${spent.estimated:,.2f} of it estimated)"


def _used(spent: Spent, share: float) -> str:
    # Rounded down, so it never shows a share the budget has not reached.
    return f"{math.floor(share * 100 + 1e-9):,}%{' or more' if spent.unpriced else ''}"


def _pace(status: Status) -> str:
    pace = _PACES[status.budget.period]
    return f"${status.per_hour * pace.hours:,.2f}/{pace.unit}"


def render(
    statuses: Sequence[Status],
    now: datetime,
    source: str = "",
    tz: tzinfo | None = None,
) -> str:
    """The terminal view: a line per budget, then what a line cannot say.
    Times read in ``tz`` (default: this machine's)."""

    def short(moment: datetime) -> str:
        return moment.astimezone(tz).strftime("%a %m-%d %H:%M")

    rows, notes = [], []
    for status in statuses:
        spent, share = status.spent, status.share
        ahead = "—"
        if status.runs_out is not None:
            ahead = f"runs out {short(status.runs_out)}"
        elif status.ends_near is not None:
            ahead = f"ends near ${status.ends_near:,.2f}"
        crossed = [
            f"{alert.level * 100:g}%" if isinstance(alert.level, float) else alert.kind
            for alert in news([status], {}, now)
        ]
        rows.append(
            (
                status.label,
                short(status.start) if status.start else "—",
                _spent(spent),
                f"${status.budget.usd:,.2f}",
                "?" if share is None else _used(spent, share),
                _pace(status) if status.per_hour else "—",
                ahead,
                ", ".join(dict.fromkeys(crossed)) or "—",
            )
        )
        notes += [a.message for a in status.alerts if a.kind != "spent"]
        if not status.matched:
            notes.append(
                f"{status.label} has no call on record in its scope: {status.budget.scope}"
            )
        elif status.start is None:
            idle = {
                "session": "has no session with a call in the last hour",
                "5h": "has no five-hour window open",
            }
            notes.append(f"{status.label} {idle[status.budget.period]}")
    # Budgets overlap, so what each model adds to them is not summed here.
    stand_ins = {(e.model, e.relative) for s in statuses for e in s.spent.estimates}
    if stand_ins:
        pairs = ", ".join(f"{model} at {old} rates" for model, old in sorted(stand_ins))
        notes.append(
            f"estimated, no published price: {pairs} (counted in these figures)"
        )
    header = (
        "budget",
        "since",
        "spent",
        "of",
        "used",
        "pace",
        "at that pace",
        "alerts crossed",
    )
    return "\n".join(
        [
            "tokencur budget — usage value at API list prices (showback, not money paid)",
            *([f"budgets: {source}"] if source else []),
            f"now: {_at(now, tz)}",
            "",
            *table(header, rows, left=2),
            "",
            *notes,
            "A session still open reads low by what its subagents wrote: Claude "
            "Code counts it when the session closes (ADR 0017).",
            f"reproducible with {provenance()}",
        ]
    )


def as_dict(statuses: Iterable[Status], now: datetime, source: str = "") -> dict:
    """The figures behind the view, for scripts (``tokencur budget --json``).

    Times are UTC ISO 8601. A budget's ``usage_value`` is a floor when
    ``unpriced`` names models, and null, like ``share``, when none of its
    calls could be valued. ``estimates`` are the calls valued at the rates of
    an older relative, and ``usage_value_estimated`` their part of the value
    (ADR 0025). ``start`` is null while there is nothing to count: no
    session at work, or no five-hour window open. ``pace`` is in USD per hour
    over the last ``hours``; ``runs_out_at`` is null when the period ends
    first, and ``ends_near`` is then what it ends at. ``sessions`` drew on
    the budget in the last hour. ``matched`` is false when no call on record,
    of any date, is in its ``scope``: most likely a misspelling.

    ``alerts`` lists every one crossed, the shares in rising order: ``id``
    names it, ``session`` the session it concerns (null: all of
    ``sessions``), and ``until`` when its period ends (null: a session has
    no set end, nor does a context). Tell it once until then, or until it is
    gone from the list: ``news`` has the rule.
    """
    return {
        "unit": "API-equivalent USD: usage value, not money paid",
        "now": _iso(now),
        "budgets_from": source or None,
        "budgets": [_status_dict(status) for status in statuses],
        "provenance": asdict(provenance()),
    }


def _status_dict(status: Status) -> dict:
    budget, value, share = status.budget, status.spent.value, status.share
    return {
        "name": budget.name,
        "period": budget.period,
        "scope": {k: v for k, v in asdict(budget.scope).items() if v},
        "session": status.session or None,
        "start": _iso(status.start),
        "end": _iso(status.end),
        "usd": budget.usd,
        "usage_value": None if value is None else round(value, 2),
        "usage_value_estimated": round(status.spent.estimated, 2),
        "share": None if share is None else round(share, 4),
        "calls": status.spent.calls,
        "estimates": [
            {
                "model": estimate.model,
                "relative": estimate.relative,
                "calls": estimate.calls,
                "usage_value": round(estimate.usd, 2),
            }
            for estimate in status.spent.estimates
        ],
        "unpriced": status.spent.unpriced,
        "pace": {
            "usd_per_hour": round(status.per_hour, 4),
            "hours": round(status.paced_over / timedelta(hours=1), 2),
        },
        "runs_out_at": _iso(status.runs_out),
        "ends_near": None if status.ends_near is None else round(status.ends_near, 2),
        "sessions": list(status.sessions),
        "matched": status.matched,
        "alerts": [alert_dict(alert) for alert in status.alerts],
    }


def alert_dict(alert: Alert) -> dict:
    """An alert for scripts, as ``as_dict`` lists it and a watch prints it."""
    return {
        **asdict(alert),
        "session": alert.session or None,
        "until": _iso(alert.until),
    }


def _iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
