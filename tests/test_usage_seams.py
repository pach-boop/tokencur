"""``limits``, ``report`` and ``budget`` on the ledger's calls added up by hour
(ADR 0024) say what they say from every call: the first is how they are read,
the second how they are defined."""

import re
import tempfile
from contextlib import closing
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from random import Random

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tokencur import budgets, ledger, limits
from tokencur.budgets import Budget, Scope
from tokencur.records import LimitHit, MeterReading, UsageRecord
from tokencur.report import summarize

T0 = datetime(2026, 12, 9, 14, tzinfo=UTC)  # after Claude Haiku 5.5's prices
MODELS = [
    "claude-opus-4-8",
    "claude-fable-5-2",  # with a weekly limit of its own
    "claude-haiku-5-5",  # priced by prompt length
    "claude-opus-4-9",  # no published price: valued at an older relative's
    "someone-elses-model",  # no price at all
]
PLANS = {
    "Claude Code": [
        {"plan": "Pro", "monthly_usd": 20, "until": "2026-12-04"},
        {"plan": "Max 5x", "monthly_usd": 100, "from": "2026-12-04"},
    ]
}

NOWS = [
    T0,
    T0 + timedelta(microseconds=1),
    T0 + timedelta(minutes=30),
    T0 + timedelta(hours=1) - timedelta(microseconds=1),
    T0 + timedelta(hours=10),  # midnight
]
#: Drawn as a seed: what makes a line or a mix of the meter's readings takes
#: a scenario of a realistic size, which Hypothesis's own draws rarely are.
SCENARIOS = st.integers(0, 2**32).map(Random)


def _ago(random: Random) -> timedelta:
    """Up to ten days, more often recent, and often a round time."""
    ago = timedelta(days=random.choice([0.3, 1, 3, 10]) * random.random())
    grain = random.choice([timedelta(hours=1), timedelta(minutes=1), None])
    return ago if grain is None else ago // grain * grain


def _calls(random: Random, now: datetime) -> list[UsageRecord]:
    def tokens(most: int) -> int:
        return random.randrange(random.choice([10, most // 20, most]))

    return [
        UsageRecord(
            timestamp=""
            if random.random() < 0.05
            else (now + timedelta(hours=1) - _ago(random)).isoformat(),
            workspace="w",
            session_id="s",
            model=random.choice(MODELS),
            input_tokens=tokens(1_000_000),
            output_tokens=tokens(300_000),
            cache_read_tokens=tokens(90_000),
            cache_write_5m_tokens=tokens(90_000),
            cache_write_1h_tokens=tokens(90_000),
            source="codex" if random.random() < 0.1 else "claude-code",
            record_id=f"s@{i}#{i}",
            price_modifiers=random.choice(["", "", "fast", "us"]),
        )
        for i in range(random.choice([0, 5, 40, 120]))
    ]


def _fable(model: str) -> bool:
    return limits.of_model("Fable", model)


def _limit_logs(
    random: Random, now: datetime, calls: list[UsageRecord]
) -> tuple[list[LimitHit], list[MeterReading]]:
    """Limits hit, and the meter as read: several times in a window, rising
    with the usage, twice as fast with Fable's, and now and then back at zero
    ahead of time."""
    used = limits._Timeline(calls)
    used_by_fable = used.only(_fable)
    weekly = T0 + timedelta(days=random.randrange(6), hours=3)
    ends = {
        "five_hour": now + timedelta(minutes=random.randrange(1, 299)),
        "seven_day": weekly,
        "seven_day:Fable": weekly,
    }
    hits, readings = [], []
    for i in range(random.randrange(4)):
        kind = random.choice(["five_hour", "five_hour", "seven_day", "other"])
        span = limits.WINDOWS.get(kind, timedelta(days=1))
        ends_at = ends.get(kind, weekly) - span * random.randrange(4)
        hits.append(
            LimitHit(
                "claude-code",
                f"hit{i}",
                (ends_at - span * random.random()).isoformat(),
                "s",
                kind,
                ends_at.isoformat(),
            )
        )
    how_often = random.choice([0, 0.4, 0.9])
    for kind, back in product(ends, range(3)):
        if random.random() > how_often:
            continue
        span = limits.WINDOWS[kind.split(":")[0]]
        ends_at = ends[kind] - span * back
        begins = ends_at - span
        open_for = min(ends_at, now) - begins
        base = random.randrange(20)
        per_point = random.choice([0.3, 1] if kind == "five_hour" else [2, 8])
        many = random.choice([1, 5, 12])
        for elapsed in sorted(random.random() for _ in range(many)):
            at = ends_at - span + open_for * elapsed
            if kind != "five_hour" and random.random() < 0.05:
                base, begins = 0, at
            value = used.value(begins, at) + used_by_fable.value(begins, at)
            readings.append(
                MeterReading(
                    "claude-code",
                    kind,
                    at.isoformat(),
                    float(min(round(base + value / per_point), 100)),
                    ends_at.isoformat(),
                )
            )
    return hits, readings


def _same(one, other) -> bool:
    """Equal, floats to the last few bits: sums in another order."""
    if isinstance(one, float) and isinstance(other, float):
        return one == pytest.approx(other, rel=1e-9, abs=1e-9)
    if isinstance(one, dict):
        return one.keys() == other.keys() and all(_same(one[k], other[k]) for k in one)
    if isinstance(one, list | tuple):
        return len(one) == len(other) and all(map(_same, one, other))
    return type(one) is type(other) and one == other


@settings(max_examples=400, deadline=None)
@given(SCENARIOS)
def test_limits_are_the_same_from_the_ledger_as_from_every_call(random):
    now = random.choice(NOWS)
    calls = _calls(random, now)
    hits, readings = _limit_logs(random, now, calls)
    about = hits, {"plans": PLANS}, now, UTC, "", readings

    with tempfile.TemporaryDirectory() as home:
        path = Path(home) / "ledger.sqlite3"
        ledger.record(calls, path)
        with closing(ledger.connect(path)) as conn:
            by_hour = limits.limits(limits.LedgerUsage(conn), *about)

    by_call = limits.limits(calls, *about)
    assert _same(asdict(by_hour), asdict(by_call))


@settings(max_examples=100, deadline=None)
@given(SCENARIOS)
def test_every_span_is_the_same_from_the_ledger_as_from_every_call(random):
    now = random.choice(NOWS)
    calls = _calls(random, now)
    # A span that starts or ends at a call holds it, or does not.
    moments = [datetime.fromisoformat(r.timestamp) for r in calls if r.timestamp]
    moments += [now + timedelta(hours=2) - _ago(random) for _ in range(10)]
    # Where half past is another hour's start.
    moments += [m.astimezone(timezone(timedelta(hours=5.5))) for m in moments]
    spans = [(random.choice(moments), random.choice(moments)) for _ in range(6)]

    def cheap(model: str) -> bool:
        return "haiku" in model or "someone" in model

    with tempfile.TemporaryDirectory() as home:
        path = Path(home) / "ledger.sqlite3"
        ledger.record(calls, path)
        with closing(ledger.connect(path)) as conn:
            by_hour, by_call = limits.LedgerUsage(conn), limits._Timeline(calls)
            for one, other in (
                (by_hour, by_call),
                (by_hour.only(_fable), by_call.only(_fable)),
                (by_hour.only(cheap), by_call.only(cheap)),
                (by_hour.only(cheap).only(_fable), limits._Timeline([])),
            ):
                for span in spans:
                    assert _same(_asked(one, *span), _asked(other, *span)), span


def _asked(usage: limits.Usage, start: datetime, end: datetime) -> dict:
    return {
        "value": usage.value(start, end),
        "estimated": usage.value_estimated(start, end),
        "estimates": sorted(usage.estimates(start, end)),
        "unpriced": usage.unpriced(start, end),
        "first": usage.first_call(start, end),
    }


@settings(max_examples=60, deadline=None)
@given(SCENARIOS)
def test_a_report_is_the_same_from_the_ledger_as_from_every_call(random):
    calls = _calls(random, T0)
    with tempfile.TemporaryDirectory() as home:
        path = Path(home) / "ledger.sqlite3"
        ledger.record(calls, path)
        by_hour = summarize(ledger.read_hourly(path))

    by_call = summarize(calls)

    # The amounts are rounded to cents: a half can go either way.
    number = re.compile(r"[\d,]*\.\d+")
    assert number.sub("#", by_hour) == number.sub("#", by_call)
    for one, other in zip(
        number.findall(by_hour), number.findall(by_call), strict=True
    ):
        assert float(one.replace(",", "")) == pytest.approx(
            float(other.replace(",", "")), abs=0.0101
        )


#: Ids that start the same, one of them all of another, and a call with none.
SESSIONS = ["aaaa1111", "aaaa2222", "aaaa22223333", "bbbb1111", ""]
DIRECTORIES = ["/work/app", "/work/app/sub", "/work/apple", "/elsewhere", ""]


def _budgets(random: Random) -> list[Budget]:
    def maybe(chance: float, values: list[str]) -> str:
        return random.choice(values) if random.random() < chance else ""

    return [
        Budget(
            f"b{i}",
            random.choice(budgets.PERIODS),
            random.choice([0.1, 1, 10, 300]),
            Scope(
                maybe(0.3, ["aaaa", "aaaa2222", "bbbb1111", "zzzz"]),
                maybe(0.3, ["/work/app", "/work", "/nowhere"]),
                maybe(0.4, ["opus", "fable", "opus 4.9", "someone-elses-model"]),
            ),
            context=random.choice([None, 1000, 200_000]),
        )
        for i in range(5)
    ]


@settings(max_examples=250, deadline=None)
@given(SCENARIOS)
def test_budgets_are_the_same_from_the_ledger_as_from_every_call(random):
    now = random.choice(NOWS)
    agents = random.choice([["claude-code"], ["claude-code", "codex", "kimi-code"]])
    calls = [
        replace(
            call,
            session_id=random.choice(SESSIONS),
            cwd=random.choice(DIRECTORIES),
            source=random.choice(agents),
        )
        for call in _calls(random, now)
    ]
    hits, readings = _limit_logs(random, now, calls)
    chosen = _budgets(random)
    tz = random.choice(
        [UTC, timezone(timedelta(hours=-6)), timezone(timedelta(hours=5.5))]
    )

    with tempfile.TemporaryDirectory() as home:
        path = Path(home) / "ledger.sqlite3"
        ledger.record(calls, path)
        with closing(ledger.connect(path)) as conn:
            usage = budgets.LedgerUsage(conn, hits, readings)
            by_hour = budgets.measure(chosen, usage, now, tz)
        by_call = budgets.RecordsUsage(ledger.read(path), hits, readings)

    for one, other in zip(
        by_hour, budgets.measure(chosen, by_call, now, tz), strict=True
    ):
        assert _same(asdict(one), asdict(other)), one.budget
