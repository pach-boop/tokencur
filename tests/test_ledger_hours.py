"""The ledger's calls added up by hour (ADR 0024): whatever writes to the
rows, the sums a reader gets are those of the rows."""

import sqlite3
import tempfile
from collections import Counter
from contextlib import closing, suppress
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tokencur import ledger
from tokencur.ingest.identity import COPYABLE_SOURCES, content_key
from tokencur.pricing import record_cost_usd
from tokencur.records import (
    LONG_PROMPT_TOKENS,
    UsageRecord,
    UsageSum,
    parse_timestamp,
)

T0 = datetime(2026, 12, 1, 10, tzinfo=UTC)
TOKENS = ledger._TOKENS


def _call(record_id: str, when: datetime | str = T0, **overrides) -> UsageRecord:
    values = dict(
        timestamp=when if isinstance(when, str) else when.isoformat(),
        workspace="w",
        session_id="s",
        model="claude-opus-4-8",
        input_tokens=1,
        output_tokens=10,
        cache_read_tokens=100,
        cache_write_5m_tokens=1_000,
        cache_write_1h_tokens=10_000,
        record_id=record_id,
    )
    return UsageRecord(**{**values, **overrides})


def _added_up(records) -> dict[tuple, Counter]:
    """What the rollup must say of ``records``, worked out call by call."""
    sums: dict[tuple, Counter] = {}
    for r in records:
        moment = parse_timestamp(r.timestamp)
        hour = moment and moment.replace(minute=0, second=0, microsecond=0)
        long_prompt = r.prompt_tokens > LONG_PROMPT_TOKENS
        key = hour, r.source, r.model, r.price_modifiers, long_prompt
        sums.setdefault(key, Counter()).update(
            {"calls": r.calls, **{field: getattr(r, field) for field in TOKENS}}
        )
    return sums


@pytest.fixture
def path(tmp_path):
    return tmp_path / "ledger.sqlite3"


# Whoever writes the rows

IDS = st.sampled_from(["a", "b", "c"])
TIMES = st.sampled_from(
    [
        "2026-12-01T10:00:00Z",
        "2026-12-01T10:59:59.999999Z",
        "2026-12-01T11:00:00Z",
        "2026-12-01T13:30:00+02:00",  # 11:30 UTC
        "2026-12-02T10:00:00Z",
        "",
        "not a time",
        "0001-01-01T00:00:00+23:59",  # before year 1 in UTC
    ]
)
CALLS = st.builds(
    _call,
    record_id=IDS,
    when=TIMES,
    model=st.sampled_from(["claude-opus-4-8", "claude-haiku-5-5"]),
    # With the 11,100 other tokens of its prompt: short, as long as a short
    # one can be, long.
    input_tokens=st.sampled_from([0, LONG_PROMPT_TOKENS - 11_100, 90_000, 2**50]),
    price_modifiers=st.sampled_from(["", "fast"]),
)
BY_HAND = st.one_of(
    st.tuples(st.just("DELETE FROM usage WHERE record_id = ?"), st.tuples(IDS)),
    st.tuples(
        st.just("UPDATE usage SET timestamp = ? WHERE record_id = ?"),
        st.tuples(TIMES, IDS),
    ),
    st.tuples(
        st.just("UPDATE usage SET record_id = ?, input_tokens = 7 WHERE record_id = ?"),
        st.tuples(st.sampled_from(["x", "y"]), IDS),
    ),
    st.tuples(
        st.just("UPDATE usage SET model = 'other', source = 'mine'"), st.just(())
    ),
    st.tuples(st.just("DELETE FROM usage"), st.just(())),
)
REPLACE = (
    f"INSERT OR REPLACE INTO usage ({', '.join(ledger._FIELDS)}, first_seen) "
    f"VALUES ({', '.join('?' * (len(ledger._FIELDS) + 1))})"
)


def _row(r: UsageRecord) -> tuple:
    return *ledger._key_fields(r), "2026-12-01T00:00:00Z"


@settings(max_examples=150, deadline=None)
@given(
    st.lists(
        st.one_of(
            st.tuples(st.just("record"), st.lists(CALLS, max_size=4)),
            st.tuples(st.just("replace"), CALLS),
            st.tuples(st.just("sql"), BY_HAND),
        ),
        min_size=1,
        max_size=6,
    )
)
def test_the_sums_are_those_of_the_rows_whatever_wrote_them(writes):
    with tempfile.TemporaryDirectory() as home:
        path = Path(home) / "ledger.sqlite3"
        ledger.record([_call("a"), _call("b", T0 + timedelta(hours=1))], path)
        ledger.read_hourly(path)
        for how, what in writes:
            if how == "record":
                ledger.record(what, path)
            else:
                # Another program: it knows neither the times nor the sums.
                # Of an id already taken it writes nothing.
                sql, values = (REPLACE, _row(what)) if how == "replace" else what
                with (
                    closing(sqlite3.connect(path)) as conn,
                    suppress(sqlite3.IntegrityError),
                    conn,
                ):
                    conn.execute(sql, values)
            assert _added_up(ledger.read_hourly(path)) == _added_up(ledger.read(path))


def _hand(path, sql, *values) -> None:
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(sql, values)


def test_a_replaced_row_leaves_the_hour_it_was_in(path):
    """INSERT OR REPLACE deletes the old row without telling the triggers."""
    ledger.record([_call("a"), _call("b")], path)
    _hand(path, REPLACE, *_row(_call("a", T0 + timedelta(hours=3))))

    calls = {s.timestamp: s.calls for s in ledger.read_hourly(path)}

    assert calls == {T0.isoformat(): 1, (T0 + timedelta(hours=3)).isoformat(): 1}


def test_an_absurd_count_stops_no_command(path):
    huge = 2**63 - 1
    ledger.record([_call("a", input_tokens=huge), _call("b", input_tokens=huge)], path)

    (total,) = ledger.read_hourly(path)

    assert total.calls == 2 and total.input_tokens > 2**62


def test_sums_that_do_not_add_up_are_worked_out_again(path):
    """Whatever broke them, and whether or not a trigger saw it."""
    ledger.record([_call("a"), _call("b", T0 + timedelta(hours=1))], path)
    ledger.read_hourly(path)
    _hand(path, "DELETE FROM usage_hourly WHERE hour = (SELECT MAX(hour) FROM usage)")

    assert _added_up(ledger.read_hourly(path)) == _added_up(ledger.read(path))


def test_a_row_moved_to_another_source_tells_on_both(path):
    """A scan has to put back what the logs of the first one say."""
    ledger.record([_call("a"), _call("b")], path)
    ledger.read_hourly(path)
    _hand(path, "UPDATE usage SET source = 'mine' WHERE record_id = 'a'")

    with closing(ledger.connect(path)) as conn:
        assert ledger.touched_sources(conn) == {"claude-code", "mine"}


def test_reading_the_sums_writes_nothing_when_they_are_right(path):
    ledger.record([_call("a")], path)
    ledger.read_hourly(path)  # ``record`` left its hour to be added up
    before = path.read_bytes()

    ledger.read_hourly(path)

    assert path.read_bytes() == before


def test_a_call_on_record_as_it_is_is_not_written_again(path):
    """Or a file taken in again would have all its hours added up again."""
    calls = [_call("a", cwd="/work"), _call("b", "")]
    ledger.record(calls, path)
    ledger.read_hourly(path)

    ledger.record([replace(calls[0], cwd=""), calls[1]], path)

    with closing(ledger.connect(path)) as conn:
        assert ledger.touched_sources(conn) == set()


def test_a_reader_sees_one_state_of_the_ledger(path):
    """A run that writes while another reads must not mix the two."""
    ledger.record([_call("a")], path)
    with closing(ledger.connect(path)) as conn:
        ledger.begin_reading(conn)

        with (
            closing(sqlite3.connect(path, timeout=0)) as other,
            pytest.raises(sqlite3.OperationalError, match="locked"),
            other,
        ):
            other.execute("DELETE FROM usage")

        assert ledger.count(conn) == 1


# What a reader asks for

HISTORY = [
    _call(f"{i}", T0 + timedelta(minutes=17 * i), output_tokens=i) for i in range(40)
] + [
    _call("s@1#1", T0 + timedelta(minutes=30), source="codex"),
    _call("s@2#2", T0 + timedelta(hours=3), source="codex"),
    _call("undated", ""),
]


def _between(records, start, end, source="claude-code"):
    return [
        r
        for r in records
        if r.source == source
        and (moment := parse_timestamp(r.timestamp)) is not None
        and start <= moment < end
    ]


@pytest.mark.parametrize("hours", [0, 1, 5])
def test_whole_hours_come_added_up(path, hours):
    ledger.record(HISTORY, path)
    start, end = T0 + timedelta(hours=2), T0 + timedelta(hours=2 + hours)
    with closing(ledger.connect(path)) as conn:
        ledger.begin_reading(conn)
        sums = ledger.hours_between(conn, "claude-code", start, end)

    assert _added_up(sums) == _added_up(_between(HISTORY, start, end))
    assert len(sums) == hours


def test_a_part_of_an_hour_comes_added_up_or_call_by_call(path):
    ledger.record(HISTORY, path)
    # 10:17 is a call: it is in what starts there, not in what ends there.
    first, last = T0 + timedelta(minutes=17), T0 + timedelta(minutes=51)
    with closing(ledger.connect(path)) as conn:
        (total,) = ledger.sums_between(conn, "claude-code", first, last)
        calls = ledger.calls_between(conn, "claude-code", first, last)

    assert calls == HISTORY[1:3]
    assert (total.calls, total.output_tokens) == (2, 1 + 2)
    assert parse_timestamp(total.timestamp) == first


# What a sum is worth


@settings(max_examples=100, deadline=None)
@given(
    st.lists(
        st.builds(
            _call,
            record_id=st.uuids().map(str),
            model=st.sampled_from(
                ["claude-opus-4-8", "claude-haiku-5-5", "claude-sonnet-5", "unknown"]
            ),
            input_tokens=st.integers(0, 2 * LONG_PROMPT_TOKENS),
            output_tokens=st.integers(0, 10_000),
            price_modifiers=st.sampled_from(["", "fast", "batch+us"]),
        ),
        max_size=12,
    )
)
def test_a_sum_costs_what_its_calls_cost(calls):
    """Above all with a model priced by prompt length (Claude Haiku 5.5):
    the length of a sum is no call's."""
    with tempfile.TemporaryDirectory() as home:
        path = Path(home) / "ledger.sqlite3"
        ledger.record(calls, path)
        sums = ledger.read_hourly(path)

    for model in {r.model for r in calls}:
        one_by_one = [record_cost_usd(r) for r in calls if r.model == model]
        added_up = [record_cost_usd(s) for s in sums if s.model == model]
        if None in one_by_one:
            assert {*one_by_one, *added_up} == {None}
        else:
            assert sum(added_up) == pytest.approx(sum(one_by_one), rel=1e-12)


def test_a_sum_says_which_side_of_the_threshold_its_calls_are():
    values = {f: getattr(_call("a"), f) for f in ("timestamp", *TOKENS)}
    a_sum = UsageSum(**values, workspace="", session_id="", model="m", calls=9)

    assert a_sum.prompt_tokens <= LONG_PROMPT_TOKENS
    assert replace(a_sum, long_prompt=True).prompt_tokens > LONG_PROMPT_TOKENS


# Whose call a copy is


@settings(max_examples=200, deadline=None)
@given(st.text(alphabet="ab@#'é", max_size=12))
def test_sqlite_finds_the_content_key_that_python_gives(record_id):
    with closing(sqlite3.connect(":memory:")) as conn:
        found = conn.execute(
            f"SELECT {ledger._CONTENT_KEY} FROM (SELECT ? AS record_id)", (record_id,)
        ).fetchone()[0]
    assert found == content_key(record_id)


@pytest.mark.parametrize("source", sorted(COPYABLE_SOURCES))
def test_a_copy_is_looked_up_by_an_index(path, source):
    """A source whose files copy each other's calls needs one: without it,
    each scan would read every id on record."""
    own = _call("one@10#aa", source=source)
    ledger.record([own], path)
    ledger.record([replace(own, record_id="two@10#aa")], path)

    assert ledger.read(path) == [own]
