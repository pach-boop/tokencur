"""Plan limits: how close a subscription's usage limits are (ADR 0014).

A subscription such as Claude Max caps usage in windows, five hours and
seven days, but never states the cap, nor how much of it is left, in
tokens or dollars. What the logs do show is each time a limit turned a
request away and when that limit resets (``LimitHit``). tokencur
measures every window in the one unit it has for all usage,
API-equivalent usage value:

- The value used from a window's start to a hit is a ceiling observed
  on the plan in force that day. It is a reference for the current plan
  only when its whole window ran on that plan and these logs hold its
  usage.
- The value used in the current window, set against those ceilings, says
  how close the next hit is; the last seven days' pace says when it
  would come.
- When Claude Code's own usage meter was read in the current window
  (``MeterReading``), its percent is the provider's figure, shown as read;
  set against the value used by then, it also says what the whole limit
  is worth (ADR 0015). Several readings in one window place the meter on
  a line, which it follows more closely than a share of a single reading.
- A model can have a weekly limit of its own on top of the plan's (Fable,
  since 2026-11). The meter reads it as ``seven_day:<model>``; it is set
  against that model's usage value only.
- Such a model also draws more of the five-hour limit per dollar of usage
  value than the others. Without a fresh reading, the five-hour window is
  set against the lowest ceiling at its own model mix: every dollar of
  those models counts a factor fit on the hits and readings of past
  windows (ADR 0022).

These are estimates by nature. Limits are not priced like the API, and
usage the logs do not hold (claude.ai chat, Claude Code's own background
calls) draws on the same limits. Only Claude Code usage is measured.

A gauge that leaves calls out reads low, and says there is room when
there is none. So a model without a published price counts here at the
rates of its older relative, and every figure it enters says how much of
it is that (ADR 0025).
"""

from __future__ import annotations

import os
import re
import sqlite3
from abc import ABC, abstractmethod
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from copy import copy
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, date, datetime, timedelta, tzinfo
from pathlib import Path

from tokencur import ledger
from tokencur.observatory import plans_of
from tokencur.pricing import Estimate, add_up, provenance, value_or_estimate
from tokencur.records import (
    LimitHit,
    MeterReading,
    UsageRecord,
    UsageSum,
    parse_timestamp,
)

#: The windows tokencur knows, by the ``rateLimitType`` Claude Code logs.
WINDOWS = {"five_hour": timedelta(hours=5), "seven_day": timedelta(days=7)}
_LABELS = {"five_hour": "5 hours", "seven_day": "week"}
_PACE_DAYS = 7
#: How far back five-hour windows are rebuilt from call times: long enough
#: for a gap of five hours or more to have set the boundaries right.
_LOOKBACK = timedelta(days=2)
#: A five-hour window opens at its first call rounded down to ten minutes:
#: all five resets Claude Code logged up to 2026-10-14 (02:50, 21:00,
#: 02:00, 01:40, 21:00 UTC) match that rule, and none match the exact
#: call time or the hour.
_GRAIN_SECONDS = 600
#: Below this, a ceiling's window holds almost no usage these logs see:
#: the subscription was used elsewhere, so it is no reference.
_MEASURED = 1.0
#: The meter reports whole percents: below this, rounding alone moves the
#: limit it implies by more than a tenth, so none is derived.
_METER_FLOOR = 10.0
#: The meter's reset and a window's end can differ by a rounding second.
_SAME_RESET = timedelta(minutes=2)
#: Readings in one window fall on a line, percent = base + usage value /
#: value per point, and the base is not zero: the week to 2026-10-21 read
#: 5.7 points ahead of the usage these logs hold, and its nine readings
#: (20% to 93%) sat within 0.4 points of one line, while a single
#: reading's share put the whole limit anywhere from $1,063 to $1,412.
#: A line takes this many readings, spread over this many points, or
#: whole-percent rounding tilts it.
_LINE_READINGS = 3
_LINE_SPREAD = 20.0
#: Usage values this close, as a share, are one: the same calls added up in
#: another order. A line through them would be drawn by rounding alone.
_SAME_VALUE = 1e-9
#: Within one week the meter only rises, give or take rounding. A reading
#: this many points under the one before it, with the same reset, means the
#: limit was reset early: on 2026-11-28 a full reset took the week from 94%
#: to 11% and left ``resets_at`` on 2026-12-02, so one line through both put
#: it at 79%. The week then counts from the last reading before the drop.
_RESET_DROP = 5.0
#: A model with a weekly limit of its own drew about twice as much of the
#: five-hour limit per dollar: in November 2026 the limit was hit at $87 to
#: $105 with 62-94% Fable, and the meter put it at $163 to $194 with Opus
#: alone. The factor is fit only when the share of those models
#: differs this much among the hits and readings it is fit on.
_MIX_SPREAD = 0.5
_SHOWN_HITS = 3
_SOURCE = "claude-code"


@dataclass(frozen=True)
class Ceiling:
    """The usage value a window had used when its limit turned a request away."""

    kind: str
    hit_at: datetime
    resets_at: datetime
    value: float
    plan: str  # the plan in force that day, "" when unknown
    spans_plans: bool = False  # the window began under another plan
    own_limit_value: float = 0.0  # of ``value``, models with a limit of their own
    value_estimated: float = 0.0  # of ``value``, models without a published price


@dataclass(frozen=True)
class Window:
    """The window ``now`` falls in, and the usage value it has used so far."""

    kind: str
    start: datetime
    end: datetime
    value: float
    blocked: bool  # a limit hit in this window: requests wait for ``end``
    estimated: bool  # bounds inferred from call times, not from a logged reset
    meter_percent: float | None = None  # Claude Code's meter, when read here
    meter_at: datetime | None = None  # when it was read
    meter_since: float = 0.0  # usage value logged since then (five hours)
    meter_limit: float | None = None  # the limit's usage value it implies
    meter_base: float = 0.0  # the meter's percent before any usage logged here
    meter_readings: int = 0  # readings behind meter_limit: 1, or a line's points
    own_limit_value: float = 0.0  # of ``value``, models with a limit of their own
    reset_early: bool = False  # starts at the meter's last reading before a reset
    meter_carried: bool = False  # value per point from the line before that reset
    value_estimated: float = 0.0  # of ``value``, models without a published price


@dataclass(frozen=True)
class Mix:
    """How the five-hour limit weighs the models with a weekly limit of
    their own: a dollar of their usage value draws ``factor`` dollars of
    the others'. Fit on ``points`` five-hour hits and meter readings."""

    models: tuple[str, ...]
    factor: float
    points: int


@dataclass(frozen=True)
class Limits:
    now: datetime
    plan: str
    ceilings: list[Ceiling]
    current: dict[str, Window | None]
    pace_per_day: float
    other_kinds: list[str] = field(default_factory=list)
    plans_known: bool = False  # the plans file names Claude Code plans
    plans_from: str = ""  # where the plans were read, for the view
    implausible: int = 0  # hits left out: their reset does not fit the window
    unpriced: dict[str, int] = field(default_factory=dict)  # model -> calls
    #: calls valued at an older relative's rates, and counted in the figures
    estimates: list[Estimate] = field(default_factory=list)
    #: a model's own weekly limit, by the model's name in the meter
    models: dict[str, Window] = field(default_factory=dict)
    mix: Mix | None = None  # how the five-hour limit weighs those models


def plans_path(explicit: Path | None = None) -> Path | None:
    """The plans file to read: ``explicit`` when given; else
    ``subscriptions.json`` in the current directory (a tokencur checkout);
    else ``$XDG_CONFIG_HOME/tokencur/subscriptions.json``
    (``~/.config/tokencur/...``), so the command finds it from anywhere.
    None when there is none."""
    if explicit is not None:
        return explicit
    for candidate in (Path("subscriptions.json"), user_plans_path()):
        if candidate.is_file():
            return candidate
    return None


def user_plans_path() -> Path:
    """Where the user's own plans file goes, whether or not there is one."""
    config = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(config) / "tokencur" / "subscriptions.json"


class Usage(ABC):
    """Claude Code's usage over time: all that ``limits`` asks of it. Every
    span is ``[start, end)``."""

    @abstractmethod
    def value(self, start: datetime, end: datetime) -> float:
        """Usage value of the calls in the span, a model without a
        published price counted at its older relative's (ADR 0025)."""

    @abstractmethod
    def estimates(self, start: datetime, end: datetime) -> list[Estimate]:
        """The part of ``value`` at an older relative's rates, by model."""

    @abstractmethod
    def unpriced(self, start: datetime, end: datetime) -> dict[str, int]:
        """The calls in the span that ``value`` leaves out, by model."""

    @abstractmethod
    def first_call(self, start: datetime, end: datetime) -> datetime | None:
        """When the first of the calls that ``value`` counts was made."""

    @abstractmethod
    def only(self, keep: Callable[[str], bool]) -> Usage:
        """The part of this usage by the models that ``keep`` accepts."""

    def value_estimated(self, start: datetime, end: datetime) -> float:
        return sum((e.usd for e in self.estimates(start, end)), 0.0)


class _Timeline(Usage):
    """Usage from records in memory: single calls, or sums of them."""

    def __init__(self, records: Iterable[UsageRecord]) -> None:
        points = []
        self._records = []
        self._unpriced: list[tuple[datetime, str, int]] = []
        self._estimated: list[tuple[datetime, Estimate]] = []
        for r in records:
            moment = parse_timestamp(r.timestamp)
            if r.source != _SOURCE or moment is None:
                continue
            self._records.append(r)
            worth = value_or_estimate(r)
            if worth is None:
                self._unpriced.append((moment, r.model, r.calls))
                continue
            points.append((moment, worth.usd))
            if worth.relative:
                estimate = Estimate(r.model, worth.relative, r.calls, worth.usd)
                self._estimated.append((moment, estimate))
        points.sort(key=lambda p: p[0])
        self._times = [t for t, _ in points]
        self._sums = [0.0]
        for _, cost in points:
            self._sums.append(self._sums[-1] + cost)

    def value(self, start: datetime, end: datetime) -> float:
        if end <= start:
            return 0.0
        lo, hi = bisect_left(self._times, start), bisect_left(self._times, end)
        return self._sums[hi] - self._sums[lo]

    def estimates(self, start: datetime, end: datetime) -> list[Estimate]:
        return add_up(e for moment, e in self._estimated if start <= moment < end)

    def unpriced(self, start: datetime, end: datetime) -> dict[str, int]:
        found: Counter[str] = Counter()
        for moment, model, calls in self._unpriced:
            if start <= moment < end:
                found[model] += calls
        return dict(found)

    def first_call(self, start: datetime, end: datetime) -> datetime | None:
        i = bisect_left(self._times, start)
        return self._times[i] if i < len(self._times) and self._times[i] < end else None

    def only(self, keep: Callable[[str], bool]) -> _Timeline:
        return _Timeline(r for r in self._records if keep(r.model))


_HOUR, _DAY = timedelta(hours=1), timedelta(days=1)


class LedgerUsage(Usage):
    """Usage as the ledger that ``conn`` has open holds it, at the cost of
    the spans asked about and not of the whole history (ADR 0024).

    A span is cut into whole hours, which come from the hourly rollup a day
    at a time, and what is left of an hour at either end, which is added up
    from its calls. Both are kept, since the spans overlap.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        ledger.begin_reading(conn)
        self._conn = conn
        self._keep: Callable[[str], bool] = lambda model: True
        self._sums: dict[tuple[datetime, datetime], list[UsageSum]] = {}
        self._timelines: dict[tuple[datetime, datetime], _Timeline] = {}

    def value(self, start: datetime, end: datetime) -> float:
        return sum((t.value(a, b) for t, a, b in self._cut(start, end)), 0.0)

    def estimates(self, start: datetime, end: datetime) -> list[Estimate]:
        return add_up(
            each for t, a, b in self._cut(start, end) for each in t.estimates(a, b)
        )

    def unpriced(self, start: datetime, end: datetime) -> dict[str, int]:
        found: Counter[str] = Counter()
        for timeline, a, b in self._cut(start, end):
            found.update(timeline.unpriced(a, b))
        return dict(found)

    def first_call(self, start: datetime, end: datetime) -> datetime | None:
        for timeline, a, b in self._cut(start, end):
            begins = timeline.first_call(a, b)
            if begins is not None:  # in the hour that begins then
                ends = min(begins + _HOUR, b)
                calls = ledger.calls_between(self._conn, _SOURCE, begins, ends)
                return _Timeline(calls).only(self._keep).first_call(begins, ends)
        return None

    def only(self, keep: Callable[[str], bool]) -> LedgerUsage:
        part, kept = copy(self), self._keep
        part._keep = lambda model: kept(model) and keep(model)
        part._timelines = {}  # of other calls, from the same sums
        return part

    def _cut(
        self, start: datetime, end: datetime
    ) -> Iterator[tuple[_Timeline, datetime, datetime]]:
        """The span in pieces, each with a timeline that can tell it."""
        start, end = start.astimezone(UTC), end.astimezone(UTC)
        while start < end:
            hour = start.replace(minute=0, second=0, microsecond=0)
            if start == hour and end - start >= _HOUR:
                day = start.replace(hour=0)
                last = end.replace(minute=0, second=0, microsecond=0)
                stop = min(day + _DAY, last)
                yield self._timeline(day, day + _DAY), start, stop
            else:
                stop = min(hour + _HOUR, end)
                yield self._timeline(start, stop), start, stop
            start = stop

    def _timeline(self, start: datetime, end: datetime) -> _Timeline:
        """The usage of a day by the hour, or of a part of an hour."""
        span = start, end
        if span not in self._timelines:
            if span not in self._sums:
                read = (
                    ledger.hours_between if end - start == _DAY else ledger.sums_between
                )
                self._sums[span] = read(self._conn, _SOURCE, start, end)
            kept = (s for s in self._sums[span] if self._keep(s.model))
            self._timelines[span] = _Timeline(kept)
        return self._timelines[span]


def limits(
    records: list[UsageRecord] | Usage,
    hits: list[LimitHit],
    subscriptions: dict | None,
    now: datetime | None = None,
    tz: tzinfo | None = None,
    plans_from: str = "",
    readings: Sequence[MeterReading] = (),
) -> Limits:
    """Ceilings seen at each hit, and where the current windows stand.

    A plan's ``from`` and ``until`` days in subscriptions.json are the days
    a person lived, so they are read in ``tz`` (default: this machine's
    time zone): an evening hit in Mexico City is already the next UTC day,
    and would otherwise land on the next plan.
    """
    now = now or datetime.now(UTC)
    timeline = records if isinstance(records, Usage) else _Timeline(records)
    plans = plans_of(subscriptions).get("Claude Code", [])
    own_limits = sorted(
        {r.kind.split(":", 1)[1] for r in readings if r.kind.startswith("seven_day:")}
    )
    own_timeline = timeline.only(lambda m: any(of_model(n, m) for n in own_limits))
    first: dict[tuple[str, datetime], datetime] = {}
    other_kinds = set()
    implausible = 0
    for hit in hits:
        moment, resets = parse_timestamp(hit.timestamp), parse_timestamp(hit.resets_at)
        if moment is None or resets is None:
            continue
        if hit.kind not in WINDOWS:
            other_kinds.add(hit.kind)
            continue
        if not timedelta(0) < resets - moment <= WINDOWS[hit.kind]:
            implausible += 1  # a reset outside the window it closes
            continue
        key = (hit.kind, resets)  # retries after a hit share its reset
        first[key] = min(first.get(key, moment), moment)
    ceilings = []
    for (kind, resets), hit_at in first.items():
        start = resets - WINDOWS[kind]
        plan = _plan_at(plans, hit_at.astimezone(tz).date())
        ceilings.append(
            Ceiling(
                kind=kind,
                hit_at=hit_at,
                resets_at=resets,
                value=timeline.value(start, hit_at),
                plan=plan,
                spans_plans=plan != _plan_at(plans, start.astimezone(tz).date()),
                own_limit_value=own_timeline.value(start, hit_at),
                value_estimated=timeline.value_estimated(start, hit_at),
            )
        )
    ceilings.sort(key=lambda c: c.hit_at)
    plan_now = _plan_at(plans, now.astimezone(tz).date())
    plan_start = _plan_start(plans, now.astimezone(tz).date())
    meter = _meter_now(readings, now, plan_start, tz)
    weekly_resets, five_hour_resets = (
        [
            moment
            for r in readings
            if r.kind == kind and (moment := parse_timestamp(r.resets_at))
        ]
        for kind in ("seven_day", "five_hour")
    )
    current = {
        "seven_day": _week(
            ceilings, timeline, now, meter.get("seven_day"), weekly_resets
        ),
        "five_hour": _five_hours(
            ceilings, timeline, now, meter.get("five_hour"), five_hour_resets
        ),
    }
    current = {
        kind: _with_meter(window, meter.get(kind), timeline)
        for kind, window in current.items()
    }
    for kind, window in current.items():
        if window is not None:
            estimated = timeline.value_estimated(window.start, now)
            current[kind] = replace(window, value_estimated=estimated)
    if (five := current["five_hour"]) is not None:
        current["five_hour"] = replace(
            five,
            own_limit_value=own_timeline.value(five.start, now),
            meter_since=timeline.value(five.meter_at or now, now),
        )
    mix = None
    if own_limits:
        points = [
            (c.value - c.own_limit_value, c.own_limit_value, 1.0)
            for c in _on_plan(ceilings, plan_now, "five_hour")[1]
        ]
        points += _reading_points(readings, timeline, own_timeline, now, plan_start, tz)
        if (factor := _mix_factor(points)) is not None:
            mix = Mix(tuple(own_limits), factor, len(points))
    models = {
        kind.split(":", 1)[1]: _model_week(kind, reading, timeline, now)
        for kind, reading in sorted(meter.items())
        if kind.startswith("seven_day:")
    }
    # Everything shown is measured from the earliest of these on.
    starts = [now - timedelta(days=_PACE_DAYS)]
    starts += [c.resets_at - WINDOWS[c.kind] for c in ceilings]
    starts += [w.start for w in current.values() if w is not None]
    shown_from = min(starts)
    return Limits(
        now=now,
        plan=plan_now,
        ceilings=ceilings,
        current=current,
        pace_per_day=timeline.value(now - timedelta(days=_PACE_DAYS), now) / _PACE_DAYS,
        other_kinds=sorted(other_kinds),
        plans_known=bool(plans),
        plans_from=plans_from,
        implausible=implausible,
        unpriced=timeline.unpriced(shown_from, now),
        estimates=timeline.estimates(shown_from, now),
        models=models,
        mix=mix,
    )


def of_model(name: str, model: str) -> bool:
    """Whether the model id ``model`` is the model the meter calls ``name``:
    "Fable" is ``claude-fable-5-2`` and every other Fable, "Fable 5.2" only
    ``claude-fable-5-2``. Ids are compared by their dash-separated parts."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return bool(slug) and f"-{slug}-" in f"-{model.lower()}-"


def _model_week(kind: str, meter: _Meter, usage: Usage, now: datetime) -> Window:
    """The open week of one model's own limit, valued by its calls only."""
    name = kind.split(":", 1)[1]
    timeline = usage.only(lambda model: of_model(name, model))
    start = meter.since or meter.resets - WINDOWS["seven_day"]
    window = Window(
        kind,
        start,
        meter.resets,
        timeline.value(start, now),
        blocked=meter.percent >= 100,
        estimated=False,
        reset_early=meter.since is not None,
        value_estimated=timeline.value_estimated(start, now),
    )
    return _with_meter(window, meter, timeline) or window


def _plan_at(plans: list[dict], day: date) -> str:
    """The Claude Code plan in force on ``day``, as a label; "" when none is."""
    plan = _plan_in_force(plans, day)
    if plan is None:
        return ""
    start = plan.get("from")
    label = f"${plan.get('monthly_usd', 0):,.0f}/month"
    return f"{label} since {start}" if start else label


def _plan_start(plans: list[dict], day: date) -> date | None:
    """The first day of the Claude Code plan in force on ``day``; None
    when no plan is, or it names no first day."""
    plan = _plan_in_force(plans, day)
    start = None if plan is None else plan.get("from")
    return None if start is None else date.fromisoformat(start)


def _plan_in_force(plans: list[dict], day: date) -> dict | None:
    """The Claude Code plan in force on ``day``, as subscriptions.json dates
    it (``from`` included, ``until`` excluded)."""
    for plan in plans:
        start, end = plan.get("from"), plan.get("until")
        if (start is None or date.fromisoformat(start) <= day) and (
            end is None or day < date.fromisoformat(end)
        ):
            return plan
    return None


@dataclass(frozen=True)
class _Meter:
    percent: float
    at: datetime
    resets: datetime
    #: every reading of this window on the plan in force, as (when, percent)
    points: tuple[tuple[datetime, float], ...] = ()
    #: the last reading before the meter dropped: the limit was reset early,
    #: somewhere between it and the next reading (only weekly limits)
    since: datetime | None = None
    #: the readings before that drop, back to any earlier one
    before: tuple[tuple[datetime, float], ...] = ()


def _meter_now(
    readings: Sequence[MeterReading],
    now: datetime,
    plan_start: date | None = None,
    tz: tzinfo | None = None,
) -> dict[str, _Meter]:
    """Per limit, the latest meter reading taken in the window still open
    at ``now`` (its limit resets after ``now``), with the window's other
    readings taken on the plan in force (from ``plan_start``, a day in
    ``tz``): another plan's readings follow another line."""
    open_now: dict[str, list[_Meter]] = {}
    for reading in readings:
        at, resets = (
            parse_timestamp(reading.fetched_at),
            parse_timestamp(reading.resets_at),
        )
        if at is None or resets is None or not at <= now < resets:
            continue
        span = WINDOWS.get(reading.kind.split(":", 1)[0])
        if span is not None and not resets - at > span:
            open_now.setdefault(reading.kind, []).append(
                _Meter(reading.percent, at, resets)
            )
    latest = {}
    for kind, seen in open_now.items():
        last = max(seen, key=lambda m: m.at)
        points = tuple(
            sorted(
                (m.at, m.percent)
                for m in seen
                if abs(m.resets - last.resets) <= _SAME_RESET
                and (plan_start is None or m.at.astimezone(tz).date() >= plan_start)
            )
        )
        since: datetime | None = None
        before: tuple[tuple[datetime, float], ...] = ()
        if kind.split(":", 1)[0] == "seven_day":
            points, before, since = _since_reset(points)
        latest[kind] = replace(last, points=points, since=since, before=before)
    return latest


def _since_reset(
    points: tuple[tuple[datetime, float], ...],
) -> tuple[
    tuple[tuple[datetime, float], ...],
    tuple[tuple[datetime, float], ...],
    datetime | None,
]:
    """``points`` (when, percent, in time order) from the meter's last early
    reset on, those before it back to any earlier reset, and the reading
    just before it; all of them, none and None when the meter never dropped
    ``_RESET_DROP`` points or more."""
    since, earlier, first = None, 0, 0
    for i in range(1, len(points)):
        if points[i][1] <= points[i - 1][1] - _RESET_DROP:
            since, earlier, first = points[i - 1][0], first, i
    return points[first:], points[earlier:first], since


def _measured(
    points: tuple[tuple[datetime, float], ...], timeline: Usage, start: datetime
) -> list[tuple[float, float]]:
    """``points`` as (usage value from ``start``, percent), leaving out the
    readings too low to tell or with almost no usage here."""
    return [
        (used, percent)
        for at, percent in points
        if percent >= _METER_FLOOR and (used := timeline.value(start, at)) >= _MEASURED
    ]


def _with_meter(
    window: Window | None, meter: _Meter | None, timeline: Usage
) -> Window | None:
    """``window`` with the meter reading taken in it, and the usage value
    of the whole limit that reading implies. After an early reset, until
    the readings since make a line, the line before it gives the value per
    point, anchored at the latest reading: the reset moves the meter, not
    its scale."""
    if window is None or meter is None or abs(window.end - meter.resets) > _SAME_RESET:
        return window
    measured = _measured(meter.points, timeline, window.start)
    line = _line(measured)
    used = timeline.value(window.start, meter.at)
    carried = None
    if line is None and meter.since is not None:
        week_start = meter.resets - WINDOWS["seven_day"]
        carried = _line(_measured(meter.before, timeline, week_start))
    if line is not None:
        base, per_point = line
        limit, count = per_point * (100 - base), len(measured)
    elif carried is not None:
        per_point = carried[1]
        base = meter.percent - used / per_point
        limit, count = per_point * (100 - base), len(meter.before)
    elif meter.percent >= _METER_FLOOR and used >= _MEASURED:
        base, limit, count = 0.0, used / (meter.percent / 100), 1
    else:
        base, limit, count = 0.0, None, 0
    return replace(
        window,
        meter_percent=meter.percent,
        meter_at=meter.at,
        meter_limit=limit,
        meter_base=base,
        meter_readings=count,
        meter_carried=carried is not None and line is None,
    )


def _line(points: list[tuple[float, float]]) -> tuple[float, float] | None:
    """The least-squares line percent = base + usage value / value per
    point through ``points`` (usage value, percent), as (base, value per
    point); None when the points are too few or too close to place it."""
    percents = [percent for _, percent in points]
    if len(points) < _LINE_READINGS or max(percents) - min(percents) < _LINE_SPREAD:
        return None
    values = [value for value, _ in points]
    if max(values) - min(values) <= _SAME_VALUE * max(values):
        return None  # the meter moved while no usage logged here did
    mean_value = sum(values) / len(points)
    mean_percent = sum(percents) / len(points)
    spread = sum((value - mean_value) ** 2 for value in values)
    slope = (
        sum((value - mean_value) * (p - mean_percent) for value, p in points) / spread
    )
    base = mean_percent - slope * mean_value
    if slope <= 0 or base >= 100:
        return None
    return base, 1 / slope


def _reading_points(
    readings: Sequence[MeterReading],
    timeline: Usage,
    own_timeline: Usage,
    now: datetime,
    plan_start: date | None,
    tz: tzinfo | None,
) -> list[tuple[float, float, float]]:
    """The five-hour readings taken by ``now`` on the plan in force (from
    ``plan_start``, a day in ``tz``), each as (the other models' usage
    value, that of the models with a limit of their own, the share read),
    from the window's start to the reading. Readings too low to tell, or
    with almost no usage here, are left out."""
    points = []
    for reading in readings:
        at, resets = (
            parse_timestamp(reading.fetched_at),
            parse_timestamp(reading.resets_at),
        )
        if (
            reading.kind != "five_hour"
            or reading.percent < _METER_FLOOR
            or at is None
            or resets is None
            or at > now
            or (plan_start is not None and at.astimezone(tz).date() < plan_start)
        ):
            continue
        start = resets - WINDOWS["five_hour"]
        used, own = timeline.value(start, at), own_timeline.value(start, at)
        if used >= _MEASURED:
            points.append((used - own, own, reading.percent / 100))
    return points


def _mix_factor(points: list[tuple[float, float, float]]) -> float | None:
    """The factor that fits ``points`` best, each (the other models'
    usage value, the value of the models with a limit of their own, the
    share of the limit used), by least squares on share = others / per
    dollar + own / per dollar of theirs, through zero: their dollars over
    the others'. None when the points are too few, the share of those
    models too even among them to tell, or the fit puts either at no cost."""
    shares = [own / (others + own) for others, own, _ in points]
    if len(points) < _LINE_READINGS or max(shares) - min(shares) < _MIX_SPREAD:
        return None
    oo = sum(others * others for others, _, _ in points)
    ff = sum(own * own for _, own, _ in points)
    of = sum(others * own for others, own, _ in points)
    op = sum(others * share for others, _, share in points)
    fp = sum(own * share for _, own, share in points)
    determinant = oo * ff - of * of  # above zero: the share is not even
    per_other = (op * ff - fp * of) / determinant
    per_own = (oo * fp - of * op) / determinant
    if per_other <= 0 or per_own <= 0:
        return None
    return per_own / per_other


def meter_share(window: Window) -> float | None:
    """The share of the limit ``window`` has used by Claude Code's meter:
    the meter's base, then straight on to the whole limit; None when the
    meter says nothing of the whole limit."""
    if window.meter_limit is None:
        return None
    base = window.meter_base
    return (base + (100 - base) * window.value / window.meter_limit) / 100


def _week(
    ceilings: list[Ceiling],
    timeline: Usage,
    now: datetime,
    meter: _Meter | None = None,
    readings: Sequence[datetime] = (),
) -> Window | None:
    """The seven-day window ``now`` is in. A limit hit still in force
    blocks its week. Otherwise a meter reading taken in this week places it;
    else weekly limits reset on a fixed schedule, so the latest reset on
    record, from a hit or a reading, places every later week. With none the
    week cannot be placed."""
    hits = [c.resets_at for c in ceilings if c.kind == "seven_day"]
    week = WINDOWS["seven_day"]
    blocking = max(hits, default=None)
    if meter is not None and (blocking is None or now >= blocking):
        start = meter.since or meter.resets - week
        return Window(
            "seven_day",
            start,
            meter.resets,
            timeline.value(start, now),
            False,
            False,
            reset_early=meter.since is not None,
        )
    resets = [*hits, *(r for r in readings if r <= now)]  # past weeks' ends
    if not resets:
        return None
    latest = max(resets)
    if now < latest:
        start, end, blocked = latest - week, latest, True
    else:
        start = latest + week * ((now - latest) // week)
        end, blocked = start + week, False
    return Window("seven_day", start, end, timeline.value(start, now), blocked, False)


def _five_hours(
    ceilings: list[Ceiling],
    timeline: Usage,
    now: datetime,
    meter: _Meter | None = None,
    readings: Sequence[datetime] = (),
) -> Window | None:
    """The five-hour window ``now`` is in, if one is open. A window opens
    with the first call after the previous one closed, rounded down to ten
    minutes, and lasts five hours. A logged reset fixes where a window
    ends, and so does a meter reading taken in it; past the latest of them,
    a hit's or a reading's (``readings``, their resets), windows are rebuilt
    from call times. Without one they are rebuilt from two days back, and
    with calls around the clock where they fall depends on that point, so
    the open window moves from one run to the next."""
    span = WINDOWS["five_hour"]
    hits = [c.resets_at for c in ceilings if c.kind == "five_hour"]
    blocking = max(hits, default=None)
    if blocking is not None and now < blocking:
        start = blocking - span
        return Window(
            "five_hour", start, blocking, timeline.value(start, now), True, False
        )
    if meter is not None:
        start = meter.resets - span
        return Window(
            "five_hour", start, meter.resets, timeline.value(start, now), False, False
        )
    latest = max([*hits, *(r for r in readings if r <= now)], default=None)
    since, end = now - _LOOKBACK, None
    if latest is not None and latest >= since:
        since = end = latest
    opened = None
    while (moment := timeline.first_call(end or since, now)) is not None:
        opened = _floor(moment) if end is None else max(_floor(moment), end)
        end = opened + span
    if opened is None or end is None or now >= end:
        return None
    return Window("five_hour", opened, end, timeline.value(opened, now), False, True)


def _floor(moment: datetime) -> datetime:
    """``moment`` rounded down to the window grain (ten minutes)."""
    seconds = moment.timestamp() // _GRAIN_SECONDS * _GRAIN_SECONDS
    return datetime.fromtimestamp(seconds, UTC)


def render(result: Limits, tz: tzinfo | None = None) -> str:
    """The terminal view. Times read in ``tz`` (default: this machine's)."""

    def at(moment: datetime) -> str:
        return moment.astimezone(tz).strftime("%a %Y-%m-%d %H:%M %Z")

    lines = [
        "tokencur limits — Claude Code plan limits in API-equivalent usage value "
        "(not money paid)",
        _plan_line(result),
        f"now: {at(result.now)}",
        "",
    ]
    for kind in ("seven_day", "five_hour"):
        lines.extend(_section(result, kind, at))
    if result.other_kinds:
        lines.append(
            f"other limits logged, not measured: {', '.join(result.other_kinds)}"
        )
    if result.implausible:
        lines.append(
            f"limit hits left out: {result.implausible}, their reset does not "
            "fit the window it closes"
        )
    if result.estimates:
        lines.append(
            "estimated, no published price: "
            f"{'; '.join(map(str, result.estimates))} (counted in these figures)"
        )
    if result.unpriced:
        pairs = ", ".join(f"{m} x{n}" for m, n in sorted(result.unpriced.items()))
        lines.append(f"left out, no price: {pairs} (these figures read low)")
    lines += [
        "A ceiling is the usage value these logs show when a limit turned a "
        "request away. Usage they do not hold (claude.ai chat, Claude Code's "
        "background calls) counted too, and limits are not priced like the "
        "API: read this as a gauge, not a balance (ADR 0014). Claude Code's "
        "meter is the provider's own figure, as Claude Code last fetched it "
        "(ADR 0015).",
        f"reproducible with {provenance()}",
    ]
    return "\n".join(lines)


def _amount(value: float, estimated: float) -> str:
    """Usage value in dollars, saying how much of it is an estimate."""
    if estimated < 0.005:
        return f"${value:,.2f}"
    return f"${value:,.2f} (${estimated:,.2f} of it estimated)"


def _plan_line(result: Limits) -> str:
    source = f" (from {result.plans_from})" if result.plans_from else ""
    if result.plan:
        return f"plan in force: {result.plan}{source}"
    if result.plans_known:
        return f"plan in force: none of the plans{source} covers today"
    return (
        "plan in force: unknown; put your plans in "
        "~/.config/tokencur/subscriptions.json (or pass --plans FILE) to tell "
        "ceilings of different plans apart"
    )


def _ceilings(result: Limits, kind: str) -> tuple[list[Ceiling], list[Ceiling]]:
    return _on_plan(result.ceilings, result.plan, kind)


def _on_plan(
    ceilings: list[Ceiling], plan: str, kind: str
) -> tuple[list[Ceiling], list[Ceiling]]:
    """The ceilings of ``kind`` on ``plan``, and those that are a
    reference for it: their whole window ran on it and these logs hold its
    usage."""
    seen = [c for c in ceilings if c.kind == kind]
    mine = [c for c in seen if c.plan == plan] if plan else seen
    return mine, [c for c in mine if not c.spans_plans and c.value >= _MEASURED]


def _lowest(result: Limits, kind: str) -> float | None:
    return min((c.value for c in _ceilings(result, kind)[1]), default=None)


def _own_share(window: Window) -> float:
    """The share of ``window``'s usage value spent on the models with a
    limit of their own; none when it has used nothing."""
    return window.own_limit_value / window.value if window.value else 0.0


def _lowest_by_mix(result: Limits) -> float | None:
    """The lowest five-hour ceiling at the open window's model mix: each
    ceiling with the dollars of the models with a limit of their own
    counted ``factor`` times, the lowest, and back in dollars at the share
    those models have in the open window. None without a fitted mix, an
    open window or a reference ceiling."""
    window, mix = result.current["five_hour"], result.mix
    references = _ceilings(result, "five_hour")[1]
    if mix is None or window is None or not references:
        return None
    lowest = min(c.value + (mix.factor - 1) * c.own_limit_value for c in references)
    return lowest / (1 + (mix.factor - 1) * _own_share(window))


def _carried(window: Window, ceiling: float | None) -> float | None:
    """The percent of a five-hour reading too low to tell what the whole
    limit is worth, carried on to now: the percent read, plus the usage
    value logged since in points of ``ceiling`` (the lowest ceiling at the
    window's model mix, else in dollars alone). The meter read 78% with
    $129.86 used on 2026-11-28, $1.66 a point, and the lowest ceiling at
    that window's mix was $168: $1.68 a point. None when the window has no
    such reading, or there is no ceiling."""
    if (
        window.kind != "five_hour"
        or window.meter_percent is None
        or window.meter_limit is not None
        or not ceiling
    ):
        return None
    return window.meter_percent + 100 * window.meter_since / ceiling


@dataclass(frozen=True)
class Projection:
    """Where the last seven days' pace takes the week, against one limit."""

    limit: float
    reference: str  # "meter" (Claude Code's meter) or "lowest_ceiling"
    already_past: bool = False
    reaches_at: datetime | None = None  # it gets there before the reset
    ends_near: float | None = None  # it stays under: the value at the reset


def project(result: Limits) -> Projection | None:
    """The week's projection the view prints, or None when there is no
    open week, its limit already turned requests away, or nothing to set
    it against. Without usage in the last seven days only ``limit`` and
    ``reference`` are known."""
    window = result.current["seven_day"]
    if window is None or window.blocked:
        return None
    if window.meter_limit is not None:
        limit, reference = window.meter_limit, "meter"
    else:
        lowest = _lowest(result, "seven_day")
        if not lowest:
            return None
        limit, reference = lowest, "lowest_ceiling"
    if window.value >= limit:
        return Projection(limit, reference, already_past=True)
    pace = result.pace_per_day
    if pace <= 0:
        return Projection(limit, reference)
    eta = result.now + timedelta(days=(limit - window.value) / pace)
    if eta >= window.end:
        left = (window.end - result.now) / timedelta(days=1)
        return Projection(limit, reference, ends_near=window.value + pace * left)
    return Projection(limit, reference, reaches_at=eta)


def as_dict(result: Limits) -> dict:
    """The figures behind the view, for scripts (``tokencur limits --json``).

    Times are UTC ISO 8601. ``percent`` is the share of the limit used:
    by Claude Code's meter when it says what the whole limit is worth
    (``"meter"``); for five hours, when the reading was too low to say, that
    reading plus the usage value logged since against the lowest ceiling at
    the window's model mix (``"meter_reading_and_lowest_ceiling_by_mix"``)
    or in dollars alone (``"meter_reading_and_lowest_ceiling"``); the
    meter's own reading when there is no ceiling to carry it on
    (``"meter_reading"``); else, for five hours, against the lowest ceiling
    at the window's model mix (``"lowest_ceiling_by_mix"``, ADR 0022), else
    against the lowest ceiling seen on this plan (``"lowest_ceiling"``);
    null when there is nothing to set it against. ``lowest_ceiling`` stays
    in dollars alone; the five-hour ``mix``, when fit, says how it weighs
    the models with a weekly limit of their own and what that ceiling is
    worth at the window's mix. Such a model has the same figures as the
    week under the week's ``models``, keyed by the model's name in the
    meter and valued by that model's calls only. ``reset_early`` says a
    weekly window starts at the meter's last reading before its limit was
    reset early (ADR 0015).

    ``estimates`` are the calls to models without a published price that
    these figures count at an older relative's rates, and
    ``usage_value_estimated`` is their part of a window's ``usage_value``;
    ``unpriced`` are the calls left out for want of even that, by model
    (ADR 0025). A window's ``estimated`` is something else: its bounds
    were inferred from call times."""

    by_mix = _lowest_by_mix(result)

    def iso(moment: datetime | None) -> str | None:
        if moment is None:
            return None
        return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def window(kind: str) -> dict | None:
        current = result.current[kind]
        if current is None:
            return None
        mixed = by_mix if kind == "five_hour" else None
        return figures(current, _lowest(result, kind), mixed)

    def figures(
        current: Window, lowest: float | None, by_mix: float | None = None
    ) -> dict:
        if (share := meter_share(current)) is not None:
            percent, reference = 100 * share, "meter"
        elif (carried := _carried(current, by_mix or lowest)) is not None:
            percent = carried
            reference = "meter_reading_and_" + (
                "lowest_ceiling_by_mix" if by_mix else "lowest_ceiling"
            )
        elif current.meter_percent is not None:
            percent, reference = current.meter_percent, "meter_reading"
        elif by_mix:
            percent, reference = 100 * current.value / by_mix, "lowest_ceiling_by_mix"
        elif lowest:
            percent, reference = 100 * current.value / lowest, "lowest_ceiling"
        else:
            percent, reference = None, None
        meter = None
        if current.meter_percent is not None:
            meter = {
                "percent": current.meter_percent,
                "read_at": iso(current.meter_at),
                "limit": (
                    None
                    if current.meter_limit is None
                    else round(current.meter_limit, 2)
                ),
                "base_percent": round(current.meter_base, 2),
                "readings": current.meter_readings,
                "carried_line": current.meter_carried,
            }
        return {
            "start": iso(current.start),
            "resets_at": iso(current.end),
            "usage_value": round(current.value, 2),
            "usage_value_estimated": round(current.value_estimated, 2),
            "percent": None if percent is None else round(percent, 1),
            "percent_of": reference,
            "blocked": current.blocked,
            "estimated": current.estimated,
            "reset_early": current.reset_early,
            "meter": meter,
            "lowest_ceiling": None if lowest is None else round(lowest, 2),
        }

    five, current, mix = window("five_hour"), result.current["five_hour"], result.mix
    if five is not None and current is not None:
        five["mix"] = None
        if mix is not None:
            five["mix"] = {
                "models": list(mix.models),
                "factor": round(mix.factor, 2),
                "points": mix.points,
                "share": round(_own_share(current), 3),
                "lowest_ceiling": None if by_mix is None else round(by_mix, 2),
            }
    week = window("seven_day")
    if week is not None:
        week["models"] = {
            name: figures(model, None) for name, model in result.models.items()
        }
    projection = project(result)
    if week is not None and projection is not None:
        week["projection"] = {
            "limit": round(projection.limit, 2),
            "limit_from": projection.reference,
            "already_past": projection.already_past,
            "reaches_limit_at": iso(projection.reaches_at),
            "ends_near": (
                None if projection.ends_near is None else round(projection.ends_near, 2)
            ),
        }
    return {
        "unit": "API-equivalent USD: usage value, not money paid",
        "now": iso(result.now),
        "plan": result.plan or None,
        "pace_per_day": round(result.pace_per_day, 2),
        "windows": {"seven_day": week, "five_hour": five},
        "estimates": [
            {
                "model": e.model,
                "relative": e.relative,
                "calls": e.calls,
                "usage_value": round(e.usd, 2),
            }
            for e in result.estimates
        ],
        "unpriced": dict(sorted(result.unpriced.items())),
        "provenance": asdict(provenance()),
    }


def _section(result: Limits, kind: str, at) -> list[str]:
    label = _LABELS[kind]
    window = result.current[kind]
    seen = [c for c in result.ceilings if c.kind == kind]
    mine, references = _ceilings(result, kind)
    lowest = _lowest(result, kind)
    by_mix = _lowest_by_mix(result) if kind == "five_hour" else None
    lines = []
    if window is None and kind == "seven_day":
        lines.append(
            f"{label}: no weekly limit hit on record yet, so the week cannot be placed"
        )
    elif window is None:
        lines.append(f"{label}: no window open; the next opens with your next call")
    else:
        state = "limit reached, requests wait until" if window.blocked else "resets"
        how = " (window inferred from call times)" if window.estimated else ""
        if window.reset_early:
            how = " (the meter's last reading before the limit was reset early)"
        if (by_meter := meter_share(window)) is not None:
            read = _read(window, at)
            share = f" = {by_meter:.0%} of the limit by Claude Code's meter ({read})"
        elif (carried := _carried(window, by_mix or lowest)) is not None:
            against = "at this window's model mix" if by_mix else "hit"
            share = (
                f" = {carried / 100:.0%} of the limit (the meter's last reading, "
                f"then ${window.meter_since:,.2f} more against the lowest ceiling "
                f"{against})"
            )
        elif window.meter_percent is not None:
            share = ""
        elif by_mix:
            share = (
                f" = {window.value / by_mix:.0%} of the lowest ceiling at this "
                "window's model mix"
            )
        else:
            share = (
                f" = {window.value / lowest:.0%} of the lowest ceiling"
                if lowest
                else ""
            )
        value = _amount(window.value, window.value_estimated)
        lines.append(
            f"{label}: {value}{share} since {at(window.start)}{how}; "
            f"{state} {at(window.end)} (in {_span(window.end - result.now)})"
        )
    if (
        window is not None
        and window.meter_percent is not None
        and window.meter_limit is None
    ):
        lines.append(
            f"  Claude Code's meter read {window.meter_percent:.0f}% at "
            f"{at(window.meter_at)}: too little to tell what the whole limit is worth"
        )
    if window is not None and window.meter_limit is not None:
        if by_mix:
            compare = (
                f"; by the lowest ceiling hit at this window's model mix "
                f"(${by_mix:,.2f}) it would read {window.value / by_mix:.0%}"
            )
        elif lowest:
            compare = (
                f"; by the lowest ceiling hit (${lowest:,.2f}) it would read "
                f"{window.value / lowest:.0%}"
            )
        else:
            compare = ""
        per_point = window.meter_limit / (100 - window.meter_base)
        line = (
            f" (a point per ${per_point:,.2f}, as on the line before the reset)"
            if window.meter_carried
            else f" (it starts at {window.meter_base:.1f}% and adds a point per "
            f"${per_point:,.2f})"
            if window.meter_readings > 1
            else ""
        )
        lines.append(
            f"  the meter puts the whole limit at about ${window.meter_limit:,.2f} "
            f"of usage value{line}{compare}"
        )
    if kind == "seven_day":
        lines += [_model_line(n, w, at) for n, w in result.models.items()]
    if window is not None and result.mix is not None and by_mix and lowest:
        lines.append("  " + _mix_line(result.mix, window, by_mix, lowest))
    on_plan = " on this plan" if result.plan else ""
    if references:
        recent = sorted(references, key=lambda c: c.hit_at, reverse=True)
        listed = ", ".join(
            f"{_amount(c.value, c.value_estimated)} ({at(c.hit_at)})"
            for c in recent[:_SHOWN_HITS]
        )
        more = len(recent) - _SHOWN_HITS
        tail = f", and {more} more" if more > 0 else ""
        lines.append(f"  limit hit{on_plan} at {listed}{tail}")
    for c in mine:
        if c.spans_plans:
            value = _amount(c.value, c.value_estimated)
            lines.append(
                f"  also hit at {value} ({at(c.hit_at)}), in a window that "
                "began on another plan: not a reference"
            )
        elif c.value < _MEASURED:
            lines.append(
                f"  also hit at {at(c.hit_at)} with ${c.value:,.2f} in these logs: "
                "the usage was elsewhere, not a reference"
            )
    projection = project(result) if kind == "seven_day" else None
    if projection is not None:
        lines.append("  " + _projection(result, projection, at))
    if not mine:
        earlier = len(seen)
        lines.append(
            f"  limit hit {earlier} times on other plans, never on this one"
            if earlier
            else "  no limit hit on record"
        )
    lines.append("")
    return lines


def _read(window: Window, at) -> str:
    """The meter reading behind ``window``'s share, and how it is placed."""
    read = f"{window.meter_percent:.0f}% at {at(window.meter_at)}"
    if window.meter_carried:
        return (
            f"{read}, on the line of the {window.meter_readings} readings before "
            "the reset"
        )
    if window.meter_readings > 1:
        return f"a line through {window.meter_readings} readings, the last {read}"
    return read


def _model_line(name: str, window: Window, at) -> str:
    """One model's own weekly limit, by Claude Code's meter."""
    read = _read(window, at)
    own = f"  {name} has a weekly limit of its own"
    if window.blocked:
        return (
            f"{own}, reached by Claude Code's meter ({read}): {name} waits until "
            f"{at(window.end)}, other models do not"
        )
    share = meter_share(window)
    if share is None or window.meter_limit is None:
        return (
            f"{own}: Claude Code's meter read {read}, too little to tell what it "
            "is worth"
        )
    left = max(window.meter_limit - window.value, 0.0)
    return (
        f"{own}: {_amount(window.value, window.value_estimated)} of {name}'s "
        f"usage value = {share:.0%} of it "
        f"by Claude Code's meter ({read}); the meter puts it at about "
        f"${window.meter_limit:,.2f}, ${left:,.2f} left"
    )


def _mix_line(mix: Mix, window: Window, by_mix: float, lowest: float) -> str:
    """How the five-hour limit weighs the models with a limit of their own,
    and what the lowest ceiling is worth at the open window's mix."""
    names = ", ".join(mix.models)
    return (
        f"a dollar of {names} draws {mix.factor:.2f} times what one of other "
        f"models does on this limit (fit on {mix.points} hits and meter "
        f"readings): at this window's mix ({_own_share(window):.0%} {names}) the "
        f"lowest ceiling hit is worth ${by_mix:,.2f}, against ${lowest:,.2f} in "
        "dollars alone"
    )


def _projection(result: Limits, projection: Projection, at) -> str:
    limit = projection.limit
    if projection.reference == "meter":
        named = f"the limit (about ${limit:,.2f} by the meter)"
    else:
        named = f"the lowest ceiling seen (${limit:,.2f})"
    pace = result.pace_per_day
    if projection.already_past:
        return f"already past {named}"
    week = result.current["seven_day"]
    if projection.reaches_at is not None and week is not None:
        eta = projection.reaches_at
        return (
            f"at the last 7 days' pace (${pace:,.2f}/day) the week reaches "
            f"{named} around {at(eta)}, {_span(week.end - eta)} before it resets"
        )
    if projection.ends_near is not None:
        return (
            f"at the last 7 days' pace (${pace:,.2f}/day) the week ends near "
            f"${projection.ends_near:,.2f}, under {named}"
        )
    return "no usage in the last 7 days to project from"


def _span(delta: timedelta) -> str:
    minutes = max(int(delta.total_seconds() // 60), 0)
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    return f"{hours}h {minutes:02d}m" if hours else f"{minutes}m"
