"""Budgets for coding agents: what is spent, at what pace, and the alerts
crossed (ADR 0026)."""

import json
import ntpath
import re
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokencur import budgets, cli, ledger, limits
from tokencur.budgets import Budget, RecordsUsage, Scope
from tokencur.ingest import claude_code
from tokencur.pricing import CallValue, ConfigError, Estimate, value_or_estimate
from tokencur.records import LimitHit, MeterReading, UsageRecord

#: A Wednesday, at noon in Mexico City.
NOW = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
MEXICO_CITY = timezone(timedelta(hours=-6), "CST")
#: A model with no price here, and nothing to say what it is related to.
UNPRICED = "claude-novel-9"


def _call(
    ago: float,
    dollars: float = 1.0,
    session: str = "aaaa1111-0000",
    model: str = "claude-opus-4-8",
    context: int = 0,
    cwd: str = "/work/app",
    source: str = "claude-code",
    now: datetime = NOW,
) -> UsageRecord:
    """A call made ``ago`` minutes before NOW, worth ``dollars`` of output
    (claude-opus-4-8 writes at $25/MTok) plus what its context costs to read."""
    moment = now - timedelta(minutes=ago)
    return UsageRecord(
        timestamp=moment.isoformat(),
        workspace="w",
        session_id=session,
        model=model,
        input_tokens=0,
        output_tokens=round(dollars * 40_000),
        cache_read_tokens=context,
        cache_write_5m_tokens=0,
        cache_write_1h_tokens=0,
        source=source,
        record_id=f"{session}:{moment.isoformat()}:{dollars}:{context}",
        cwd=cwd,
    )


def _budget(period: str = "session", usd: float = 10.0, name="b", **fields) -> Budget:
    scope = {k: fields.pop(k) for k in ("session", "directory", "model") if k in fields}
    return Budget(name, period, usd, Scope(**scope), **fields)


def _measure(budget, records, now=NOW, tz=MEXICO_CITY):
    return budgets.measure([budget], RecordsUsage(records), now, tz)


def _one(budget, records, now=NOW, tz=MEXICO_CITY):
    (status,) = _measure(budget, records, now, tz)
    return status


def _told(status):
    return [(alert.kind, alert.level) for alert in status.alerts]


# Budgets as data


def _file(tmp_path, content) -> Path:
    path = tmp_path / "budgets.json"
    text = content if isinstance(content, str) else json.dumps(content)
    path.write_text(text, encoding="utf-8")
    return path


def test_each_budget_is_read_by_name(tmp_path):
    path = _file(
        tmp_path,
        {
            "budgets": {
                "five hours": {"period": "5h", "usd": 150},
                "each session": {"period": "session", "usd": 12, "context": 300000},
                "Fable": {
                    "period": "week",
                    "usd": 90.5,
                    "model": "fable",
                    "alerts": [0.9, 0.5],
                    "note": "the plan's own limit is about $100",
                },
                "one": {"period": "session", "usd": 5, "session": "aaaa", "alerts": []},
                "late": {"period": "day", "usd": 5, "alerts": [1]},
            }
        },
    )

    assert budgets.load_budgets(path) == [
        Budget("five hours", "5h", 150.0, alerts=(0.7, 0.9)),
        Budget("each session", "session", 12.0, context=300_000),
        Budget("Fable", "week", 90.5, Scope(model="fable"), (0.5, 0.9)),
        Budget("one", "session", 5.0, Scope(session="aaaa"), ()),
        Budget("late", "day", 5.0, alerts=(1.0,)),
    ]


def test_the_readmes_example_can_be_used_as_it_is(tmp_path):
    readme = Path(__file__).parent.parent.joinpath("README.md").read_text("utf-8")
    blocks = re.findall(r"```json\n(.*?)```", readme, re.DOTALL)
    (example,) = (block for block in blocks if '"budgets"' in block)

    found = budgets.load_budgets(_file(tmp_path, example))

    assert [b.period for b in found] == ["5h", "session", "month", "week"]


def test_a_directory_starts_at_home_or_at_the_file(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))  # Windows
    fields = {"period": "day", "usd": 1}
    path = _file(
        tmp_path,
        {
            "budgets": {
                "home": {**fields, "directory": "~/work"},
                "here": {**fields, "directory": "."},
                "next to it": {**fields, "directory": "../other"},
                "nobody's": {**fields, "directory": "~no-such-user/x"},
            }
        },
    )

    found = {b.name: b.scope.directory for b in budgets.load_budgets(path)}

    assert found == {
        "home": str(home / "work"),
        "here": str(tmp_path),
        "next to it": str(tmp_path.parent / "other"),
        "nobody's": str(tmp_path / "~no-such-user" / "x"),  # matches nothing
    }


@pytest.mark.parametrize(
    ("content", "said"),
    [
        ("{oops", "is not valid JSON"),
        ([], 'needs a "budgets" object'),
        ({"budgets": {}}, 'needs a "budgets" object'),
        ({"budgets": {"b": 5}}, "the budget 'b' must be an object"),
        ({"budgets": {"b": {"usd": 5}}}, 'needs a "period" of session, 5h, day'),
        ({"budgets": {"b": {"period": "year", "usd": 5}}}, "not 'year'"),
        ({"budgets": {"b": {"period": ["day"], "usd": 5}}}, "not ['day']"),
        ({"budgets": {"b": {"period": "day"}}}, 'needs "usd", an amount above 0'),
        ({"budgets": {"b": {"period": "day", "usd": 0}}}, "not 0"),
        ({"budgets": {"b": {"period": "day", "usd": "12"}}}, "not '12'"),
        ({"budgets": {"b": {"period": "day", "usd": True}}}, "not True"),
        ('{"budgets": {"b": {"period": "day", "usd": 1e999}}}', "not inf"),
        ('{"budgets": {"b": {"period": "day", "usd": NaN}}}', "not nan"),
        (
            {"budgets": {"b": {"period": "day", "usd": 5, "amount": 5}}},
            "has 'amount', which is none of period, usd, session",
        ),
        (
            {"budgets": {"b": {"period": "day", "usd": 5, "model": " "}}},
            "has a \"model\" that names nothing: ' '",
        ),
        (
            {"budgets": {"b": {"period": "day", "usd": 5, "session": None}}},
            'has a "session" that names nothing: None',
        ),
        (
            {"budgets": {"b": {"period": "day", "usd": 5, "alerts": [70]}}},
            "([0.7] = at 70%), not [70]",
        ),
        ({"budgets": {"b": {"period": "day", "usd": 5, "alerts": [0]}}}, "not [0]"),
        ({"budgets": {"b": {"period": "day", "usd": 5, "alerts": [1.5]}}}, "not [1.5]"),
        ({"budgets": {"b": {"period": "day", "usd": 5, "alerts": 0.7}}}, "not 0.7"),
        ({"budgets": {"b": {"period": "day", "usd": 5, "context": 300}}}, "not 300"),
        ({"budgets": {"b": {"period": "day", "usd": 5, "context": 3e5}}}, "in tokens"),
        (
            '{"budgets": {"a": {"period": "day", "usd": 1}, '
            '"b": {"period": "day", "usd": 5}, "b": {"period": "day", "usd": 9}}}',
            "has 'b' twice: only one would count",
        ),
    ],
)
def test_a_budget_that_cannot_be_used_says_why(tmp_path, content, said):
    path = _file(tmp_path, content)

    with pytest.raises(ConfigError) as error:
        budgets.load_budgets(path)

    assert str(error.value).startswith(str(path))
    assert said in str(error.value)


def test_budgets_are_looked_for_here_then_in_the_config_directory(
    tmp_path, monkeypatch
):
    here, config = tmp_path / "here", tmp_path / "config" / "tokencur"
    here.mkdir()
    config.mkdir(parents=True)
    monkeypatch.chdir(here)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))

    assert budgets.budgets_path() is None
    (config / "budgets.json").touch()
    assert budgets.budgets_path() == config / "budgets.json"
    (here / "budgets.json").touch()
    assert budgets.budgets_path() == Path("budgets.json")
    assert budgets.budgets_path(tmp_path / "mine.json") == tmp_path / "mine.json"


# What a budget counts


@pytest.mark.parametrize(
    ("scope", "worth"),
    [
        ({}, 15.0),
        ({"session": "aaaa1111-0000"}, 3.0),
        ({"session": "aaaa"}, 7.0),  # two sessions start so
        ({"directory": "/work/app"}, 3.0),  # itself and below, not app-old
        ({"directory": "/work/app/"}, 3.0),
        ({"directory": "/"}, 7.0),  # the fourth call's log names no directory
        ({"model": "opus"}, 1.0),
        ({"model": "Opus 4.8"}, 1.0),
        ({"model": "opus 5"}, 0.0),
        ({"model": "claude"}, 7.0),
        ({"model": "gpt-5"}, 8.0),
        ({"session": "aaaa1111", "model": "sonnet"}, 2.0),
        ({"directory": "/work/app", "model": "gpt-5"}, 0.0),
    ],
)
def test_a_scope_counts_the_calls_that_meet_all_of_it(scope, worth, monkeypatch):
    records = [
        _call(40, model="claude-opus-4-8"),
        _call(30, model="claude-sonnet-5-5", cwd="/work/app/src"),
        _call(20, model="claude-haiku-4-5", cwd="/work/app-old", session="aaaa2222"),
        _call(10, model="gpt-5.4", cwd="", session="bbbb3333", source="codex"),
    ]
    values = {r.record_id: CallValue(2.0**i) for i, r in enumerate(records)}
    monkeypatch.setattr(budgets, "value_of", lambda r: values[r.record_id])

    assert _one(_budget("day", **scope), records).spent.usd == worth


def test_a_directory_on_windows_is_known_in_either_case(monkeypatch):
    monkeypatch.setattr(budgets, "os", SimpleNamespace(path=ntpath))

    assert budgets._ran_in("c:\\Work\\app\\src", "C:\\work\\App")
    assert budgets._ran_in("C:/Work/App", "C:\\work\\App")
    assert not budgets._ran_in("C:\\Work\\app-old", "C:\\work\\App")
    assert not budgets._ran_in("D:\\Work\\app", "C:\\work\\App")


def test_a_directory_is_known_by_its_link_and_by_its_real_path(tmp_path):
    real, link = tmp_path / "real", tmp_path / "link"
    (real / "src").mkdir(parents=True)
    try:
        link.symlink_to(real, target_is_directory=True)
    except OSError:
        pytest.skip("no symbolic links here")
    records = [_call(5, cwd=str(real / "src")), _call(4, cwd=str(link))]

    status = _one(_budget("day", directory=str(link)), records)

    assert status.spent.calls == 2


def test_what_is_spent_runs_from_one_moment_up_to_another():
    usage = RecordsUsage([_call(3, 1.0), _call(2, 2.0), _call(1, 4.0), _call(0, 8.0)])
    start, end = NOW - timedelta(minutes=3), NOW - timedelta(minutes=1)

    assert usage.spent(Scope(), start, end).usd == pytest.approx(3.0)


def test_a_call_that_names_no_session_counts_in_the_shared_budgets():
    records = [_call(5, 1.0, session=""), _call(4, 2.0)]

    assert _one(_budget("day"), records).spent.usd == pytest.approx(3.0)
    assert _one(_budget(), records).session == "aaaa1111-0000"


# Periods


def _at(text: str, tz: tzinfo = MEXICO_CITY) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=tz)


@pytest.mark.parametrize(
    ("period", "start", "end"),
    [
        ("day", "2026-12-16", "2026-12-17"),
        ("week", "2026-12-14", "2026-12-21"),  # Monday to Monday
        ("month", "2026-12-01", "2027-01-01"),
    ],
)
def test_a_period_runs_from_midnight_to_midnight_where_the_machine_is(
    period, start, end
):
    start, end = _at(start), _at(end)
    before, first = start - timedelta(seconds=1), start
    records = [_call(0, 1.0, now=before), _call(0, 2.0, now=first), _call(1, 4.0)]

    status = _one(_budget(period, 100), records)

    assert (status.start, status.end) == (start, end)
    assert status.spent.usd == 6.0


def test_an_evening_belongs_to_the_day_the_machine_is_in():
    evening = _at("2026-12-16T21:30")  # already the 17th in UTC
    status = _one(_budget("day"), [_call(60, now=evening)], now=evening)

    assert status.start == _at("2026-12-16")
    assert status.spent.calls == 1


class _Berlin2026(tzinfo):
    """UTC+1, and UTC+2 from Sunday 2026-03-29 at 02:00: a clock change that
    needs no time zone database, which Windows does not have."""

    def dst(self, moment):
        summer = moment.replace(tzinfo=None) >= datetime(2026, 3, 29, 2)
        return timedelta(hours=1 if summer else 0)

    def utcoffset(self, moment):
        return timedelta(hours=1) + self.dst(moment)

    def tzname(self, moment):
        return "CEST" if self.dst(moment) else "CET"


def test_a_week_with_a_clock_change_ends_at_midnight_too():
    status = _one(
        _budget("week"),
        [_call(5, now=datetime(2026, 3, 27, 12, tzinfo=UTC))],
        now=datetime(2026, 3, 27, 12, tzinfo=UTC),
        tz=_Berlin2026(),
    )

    assert status.start == datetime(2026, 3, 22, 23, tzinfo=UTC)
    assert status.end == datetime(2026, 3, 29, 22, tzinfo=UTC)  # 167 hours


def test_days_are_this_machines_unless_told(monkeypatch):
    status = _one(_budget("day"), [_call(1)], tz=None)

    assert status.start.astimezone().time() == datetime.min.time()
    assert status.start <= NOW < status.end


def test_every_session_at_work_has_the_budget_to_itself():
    records = [
        _call(60 * 30, 5.0),  # yesterday: a session's budget knows no days
        _call(30, 1.0),
        _call(10, 2.0, session="bbbb2222-0000"),
        _call(61, 9.0, session="cccc3333-0000"),  # not at work any more
    ]

    mine, other = _measure(_budget(), records)[::-1]

    assert (mine.session, mine.spent.usd) == ("aaaa1111-0000", 6.0)
    assert mine.start == NOW - timedelta(hours=30)
    assert mine.end is None
    assert (other.session, other.spent.usd) == ("bbbb2222-0000", 2.0)
    assert (mine.label, other.label) == ("b · aaaa1111", "b · bbbb2222")


def test_a_named_session_is_measured_however_old():
    records = [_call(60 * 50, 4.0), _call(1, 1.0, session="bbbb2222-0000")]

    status = _one(_budget(session="aaaa"), records)

    assert (status.session, status.spent.usd) == ("aaaa1111-0000", 4.0)
    assert status.sessions == ()  # nobody to tell


def test_with_no_session_at_work_there_is_nothing_to_count():
    status = _one(_budget(), [_call(90)])

    assert (status.start, status.spent.calls, status.matched) == (None, 0, True)
    assert status.share == 0  # nothing spent, which is not the same as unknown
    assert not status.alerts
    (figures,) = budgets.as_dict([status], NOW)["budgets"]
    assert figures["usage_value"] == 0
    assert figures["pace"] == {"usd_per_hour": 0, "hours": 0}


def test_kimi_codes_sessions_are_told_apart():
    # Every id of its starts with the same word.
    session = "session_a1b2c3d4-0000"
    records = [_call(1, session=session, source="kimi-code")]

    label = _one(_budget(), records).label

    assert label == "b · session_a1b2c3d4"
    assert session.startswith(label.removeprefix("b · "))  # what --session takes


# The five-hour window


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _reading(at: datetime, resets: datetime) -> MeterReading:
    return MeterReading("claude-code", "five_hour", _iso(at), 40.0, _iso(resets))


def _hit(at: datetime, resets: datetime) -> LimitHit:
    return LimitHit("claude-code", "r", _iso(at), "s", "five_hour", _iso(resets))


@pytest.mark.parametrize("anchor", ["calls", "reading", "hit"])
def test_the_five_hours_are_the_window_the_plan_limits_place(anchor):
    records = [_call(ago) for ago in (400, 200, 100, 7)]
    resets = NOW + timedelta(minutes=30)
    hits = [_hit(NOW - timedelta(minutes=5), resets)] if anchor == "hit" else []
    readings = (
        [_reading(NOW - timedelta(hours=1), resets)] if anchor == "reading" else []
    )
    placed = limits.limits(records, hits, None, NOW, readings=readings)
    window = placed.current["five_hour"]
    usage = RecordsUsage(records, hits, readings)

    (status,) = budgets.measure([_budget("5h")], usage, NOW, MEXICO_CITY)

    assert (status.start, status.end) == (window.start, window.end)
    assert status.spent.usd == pytest.approx(window.value)
    if anchor != "calls":
        assert status.end == resets


def test_the_five_hours_close_with_the_plans_window():
    # Without the meter, the call 280 minutes ago would seem to hold one open.
    records = [_call(ago) for ago in (900, 280)]
    closed = [_reading(NOW - timedelta(hours=5), NOW - timedelta(minutes=5))]

    (status,) = budgets.measure(
        [_budget("5h")], RecordsUsage(records, (), closed), NOW, MEXICO_CITY
    )

    assert status.start is None
    assert not status.spent.calls


def test_another_agents_five_hours_follow_its_own_calls():
    claude = [_call(ago) for ago in (290, 5)]
    codex = [
        _call(ago, 2.0, session="cx", model="gpt-5.4", source="codex")
        for ago in (120, 60)
    ]

    alone = _one(_budget("5h"), codex)
    by_model = _one(_budget("5h", model="gpt-5"), claude + codex)
    together = _one(_budget("5h"), claude + codex)

    first = NOW - timedelta(minutes=120)
    assert alone.start == by_model.start == first
    assert alone.spent.calls == by_model.spent.calls == 2
    assert together.start == NOW - timedelta(minutes=290)  # Claude Code's
    assert together.spent.calls == 4


# Pace


def test_the_pace_says_when_the_amount_runs_out():
    records = [_call(60 * 5, 3.0), _call(50, 1.0), _call(10, 1.0)]

    status = _one(_budget("day", 7.0), records)

    assert status.per_hour == pytest.approx(2.0)  # of the last hour alone
    assert status.runs_out == NOW + timedelta(hours=1)
    assert status.ends_near is None


def test_a_period_that_ends_first_says_what_it_ends_near():
    status = _one(_budget("day", 100.0), [_call(30, 2.0)])  # 12 hours to go

    assert status.runs_out is None
    assert status.ends_near == pytest.approx(2.0 + 12 * 4.0)  # $2 in its first 30 min
    (figures,) = budgets.as_dict([status], NOW)["budgets"]
    assert (figures["runs_out_at"], figures["ends_near"]) == (None, 50.0)


def test_small_amounts_run_out_too():
    status = _one(_budget(usd=0.5), [_call(30, 0.3)])  # at $0.60 an hour

    assert status.runs_out == NOW + timedelta(minutes=20)


def test_a_spent_budget_has_nothing_left_to_run_out():
    status = _one(_budget("day", 10.0), [_call(30, 10.0)])

    assert status.runs_out is status.ends_near is None


@pytest.mark.parametrize(
    ("period", "span", "beyond"), [("week", 24, 25), ("month", 24 * 7, 24 * 7 + 1)]
)
def test_a_long_period_is_paced_over_more_than_an_hour(period, span, beyond):
    records = [
        _call(60 * 24 * 40, 50.0),
        _call(60 * beyond, 7.0),
        _call(60 * (span - 1), 6.0),
        _call(20, 6.0),
    ]

    status = _one(_budget(period, 1000.0), records)

    assert status.per_hour == pytest.approx(12.0 / span)


@pytest.mark.parametrize(
    ("ago", "per_hour"),
    [(20, 6.0), (1, 24.0)],  # over its 20 minutes; over 5, not over 1
)
def test_a_session_younger_than_an_hour_is_paced_over_its_age(ago, per_hour):
    status = _one(_budget(), [_call(ago, 2.0)])

    assert status.per_hour == pytest.approx(per_hour)


def test_a_pace_says_what_it_was_taken_over():
    asked = _budget("week", 40.0, alerts=(0.1,))
    young = [_call(60 * 6, 6.0)]
    old = [*young, _call(60 * 24 * 3, 1.0)]

    def said(records):
        status = _one(asked, records)
        return status.alerts[0].message, budgets.as_dict([status], NOW)

    message, figures = said(young)
    assert "At its pace so far ($24.00/day) it runs out" in message
    assert figures["budgets"][0]["pace"] == {"usd_per_hour": 1.0, "hours": 6.0}
    message, figures = said(old)
    assert "At the last day's pace ($6.00/day) it ends near" in message
    assert figures["budgets"][0]["pace"] == {"usd_per_hour": 0.25, "hours": 24.0}


def test_a_quiet_budget_has_no_pace():
    status = _one(_budget("day"), [_call(90, 2.0)])

    assert status.per_hour == 0
    assert status.runs_out is status.ends_near is None


def test_at_a_crawl_when_it_runs_out_is_not_said():
    status = _one(_budget(usd=1_000_000.0, session="aaaa"), [_call(30, 0.001)])

    assert status.per_hour > 0
    assert status.runs_out is None  # it would be in the year 56,000


# Alerts


@pytest.mark.parametrize(
    ("spent", "levels"),
    [
        (6.9, []),
        (7.0, [0.7]),
        (8.99, [0.7]),
        (9.5, [0.7, 0.9]),
        (10.0, [0.7, 0.9, 1.0]),
        (25.0, [0.7, 0.9, 1.0]),
    ],
)
def test_the_shares_crossed_and_the_amount_itself_alert(spent, levels):
    status = _one(_budget(usd=10.0), [_call(1, spent)])

    assert _told(status) == [("spent", level) for level in levels]


def test_the_amount_alerts_whatever_shares_were_asked_for():
    asked = _budget(alerts=(0.5,))

    assert _told(_one(asked, [_call(1, 7.0)])) == [("spent", 0.5)]
    assert _told(_one(asked, [_call(1, 10.0)])) == [("spent", 0.5), ("spent", 1.0)]
    assert _told(_one(_budget(alerts=()), [_call(1, 9.9)])) == []


def test_an_alert_says_what_is_spent_and_where_it_is_going():
    records = [_call(60 * 3, 5.0), _call(30, 2.5)]

    early = _one(_budget(name="client x", session="aaaa"), records).alerts
    late = _one(_budget(usd=7.0, name="client x", session="aaaa"), records).alerts
    day = _one(_budget("day", 40.0, alerts=(0.1,)), records).alerts

    assert [alert.message for alert in early] == [
        "client x · aaaa1111 is past 70% of its budget: $7.50 of $10.00 (75%), "
        "usage value at API list prices. At the last hour's pace ($2.50/h) it runs "
        "out around Wed 2026-12-16 13:00 CST"
    ]
    assert late[-1].message == (
        "client x · aaaa1111 has spent its budget: $7.50 of $7.00 (107%), usage "
        "value at API list prices"
    )
    assert day[0].message.endswith(
        "At the last hour's pace ($2.50/h) it ends near $37.50"
    )


def test_a_share_is_shown_rounded_down():
    # 69.99% shown as 70% would look like an alert that did not come.
    status = _one(_budget(usd=10.0), [_call(1, 6.999)])

    assert " 69% " in budgets.render([status], NOW, tz=MEXICO_CITY)
    assert not status.alerts


# A long context


def test_a_long_context_alerts_though_a_subagent_called_last():
    records = [
        _call(9, context=310_000),
        _call(2, context=20_000),  # a subagent's, in the same session
    ]

    status = _one(_budget(usd=100.0, context=300_000), records)

    (alert,) = status.alerts
    assert (alert.kind, alert.level) == ("context", 300_000)
    assert alert.session == "aaaa1111-0000"
    assert alert.message.startswith(
        "b · aaaa1111 reads 310k tokens of context a call, past the 300k set"
    )


def test_a_context_that_shrank_ten_minutes_ago_no_longer_alerts():
    records = [_call(12.5, context=310_000), _call(2, context=60_000)]

    assert not _one(_budget(usd=100.0, context=300_000), records).alerts


def test_a_shared_budget_names_the_session_with_the_long_context():
    records = [
        _call(9, context=310_000),
        _call(3, context=20_000, session="bbbb2222-0000"),
        _call(70, context=500_000, session="cccc3333-0000"),  # not at work
    ]

    (alert,) = _one(_budget("day", 100.0, context=300_000), records).alerts

    assert alert.session == "aaaa1111-0000"
    assert "b has aaaa1111 in it, which reads 310k tokens" in alert.message


def test_a_long_context_alerts_while_its_session_is_the_one_asked_about():
    quiet = [_call(90, context=310_000)]

    assert _told(_one(_budget(session="aaaa", context=300_000), quiet)) == [
        ("context", 300_000)
    ]
    # Nobody drew on this one in the last hour, so there is nobody to tell.
    assert not _one(_budget("day", 100.0, context=300_000), quiet).alerts


# Calls without a price


@pytest.mark.parametrize("dollars", [6.0, 0.02])
def test_a_new_model_counts_at_its_older_relatives_rates_and_says_so(dollars):
    new = _call(5, dollars, model="claude-opus-99")
    worth = value_or_estimate(new)
    assert worth is not None and worth.relative.startswith("claude-opus-")
    total = worth.usd + 1.0

    status = _one(_budget(usd=total / 0.8), [new, _call(1, 1.0)])

    assert status.spent.usd == pytest.approx(total)
    assert status.spent.estimates == (
        Estimate("claude-opus-99", worth.relative, 1, worth.usd),
    )
    assert _told(status) == [("spent", 0.7)]  # it is seen: no alert for that
    said = f"${total:,.2f} (${worth.usd:,.2f} of it estimated) of ${total / 0.8:,.2f}"
    assert said in status.alerts[0].message
    text = budgets.render([status], NOW)
    assert (
        f"estimated, no published price: claude-opus-99 at {worth.relative} rates "
        "(counted in these figures)"
    ) in text
    (figures,) = budgets.as_dict([status], NOW)["budgets"]
    assert figures["usage_value_estimated"] == round(worth.usd, 2)
    assert figures["estimates"] == [
        {
            "model": "claude-opus-99",
            "relative": worth.relative,
            "calls": 1,
            "usage_value": round(worth.usd, 2),
        }
    ]
    assert figures["unpriced"] == {}


def test_a_budget_that_cannot_see_its_calls_never_reads_zero():
    status = _one(_budget(), [_call(5, model=UNPRICED), _call(1, model=UNPRICED)])

    assert (status.spent.value, status.share) == (None, None)
    assert _one(_budget(), [_call(5, model=UNPRICED)]).share is None
    assert _told(status) == [("unpriced", UNPRICED)]
    assert budgets.exit_code(status.alerts) == budgets.BLIND == 4
    text = budgets.render([status], NOW, tz=MEXICO_CITY)
    row = next(line for line in text.splitlines() if line.startswith("b · aaaa1111 "))
    assert "no price" in row
    assert "$0.00" not in row
    assert f"b · aaaa1111 does not count {UNPRICED} x2: it has no price here" in text
    figures = budgets.as_dict([status], NOW)["budgets"][0]
    assert (figures["usage_value"], figures["share"]) == (None, None)
    assert figures["unpriced"] == {UNPRICED: 2}


def test_a_budget_that_sees_part_of_its_calls_says_at_least():
    status = _one(_budget(), [_call(5, 8.0), _call(1, model=UNPRICED)])

    assert status.spent.value == 8.0
    assert _told(status) == [("spent", 0.7), ("unpriced", UNPRICED)]
    assert budgets.exit_code(status.alerts) == budgets.CROSSED == 3
    assert "at least $8.00 of $10.00 (80% or more)" in status.alerts[0].message


def test_one_function_values_every_call(monkeypatch):
    monkeypatch.setattr(budgets, "value_of", lambda record: CallValue(2.5))

    status = _one(_budget(), [_call(5, model=UNPRICED), _call(1)])

    assert status.spent == budgets.Spent(5.0, 2)
    assert status.per_hour == pytest.approx(5.0 * 12)


def test_an_undated_call_fits_no_period():
    records = [_call(1), replace(_call(1, 9.0), timestamp="")]

    assert _one(_budget("month"), records).spent.calls == 1


# Told once


def _news(told, records, budget, now=NOW):
    statuses = budgets.measure([budget], RecordsUsage(records), now, MEXICO_CITY)
    alerts = budgets.news(statuses, told, now)
    return [(alert.kind, alert.level) for alert in alerts]


def test_each_crossing_is_told_once():
    told = {}
    budget = _budget()

    assert _news(told, [_call(1, 5.0)], budget) == []
    assert _news(told, [_call(1, 7.5)], budget) == [("spent", 0.7)]
    assert _news(told, [_call(1, 8.0)], budget) == []
    assert _news(told, [_call(1, 9.1)], budget) == [("spent", 0.9)]
    assert _news(told, [_call(1, 10.0)], budget) == [("spent", 1.0)]
    assert _news(told, [_call(1, 30.0)], budget) == []


def test_of_several_shares_crossed_at_once_only_the_highest_is_told():
    told = {}

    assert _news(told, [_call(1, 9.5)], _budget()) == [("spent", 0.9)]
    assert _news(told, [_call(1, 9.6)], _budget()) == []


def test_a_new_period_tells_again():
    told = {}
    budget = _budget("day")
    tomorrow = NOW + timedelta(days=1)

    assert _news(told, [_call(1, 7.5)], budget) == [("spent", 0.7)]
    # Nobody looked in between, so nothing showed it below the share.
    later = [_call(1, 7.5), _call(1, 7.6, now=tomorrow)]
    assert _news(told, later, budget, tomorrow) == [("spent", 0.7)]


def test_five_hours_that_were_reset_early_tell_again():
    """The provider did it once: the old window's end says nothing then."""
    budget = _budget("5h")
    told: dict = {}

    def news(records, now, *readings):
        usage = RecordsUsage(records, [], readings)
        found = budgets.news(budgets.measure([budget], usage, now), told, now)
        return [alert.level for alert in found]

    before = [_call(60, 7.5)]
    assert news(before, NOW) == [0.7]
    later = NOW + timedelta(minutes=30)
    reset = _reading(later, later + timedelta(hours=5))
    after = [*before, _call(-31, 1.0)]
    assert news(after, NOW + timedelta(minutes=35), reset) == []
    after += [_call(-60, 6.5)]
    # Two hours before the first window would have ended.
    assert news(after, NOW + timedelta(minutes=65), reset) == [0.7]


def test_a_session_that_worked_elsewhere_for_a_while_is_not_told_again():
    chosen = [
        _budget(name="app", directory="/work/app"),
        _budget(name="lib", directory="/work/lib"),
    ]
    told: dict = {}

    def news(records, now):
        statuses = budgets.measure(chosen, RecordsUsage(records), now)
        return [alert.budget for alert in budgets.news(statuses, told, now)]

    calls = [_call(5, 8.0)]
    assert news(calls, NOW) == ["app"]
    calls += [_call(-90, 1.0, cwd="/work/lib")]
    assert news(calls, NOW + timedelta(minutes=91)) == []
    calls += [_call(-100, 0.1)]
    assert news(calls, NOW + timedelta(minutes=101)) == []


def test_a_raised_amount_tells_again():
    told = {}

    assert _news(told, [_call(1, 7.5)], _budget()) == [("spent", 0.7)]
    assert _news(told, [_call(1, 7.5)], _budget(usd=20.0)) == []
    assert _news(told, [_call(1, 14.5)], _budget(usd=20.0)) == [("spent", 0.7)]


def test_a_context_is_told_again_once_it_shrank_and_grew_back():
    told = {}
    budget = _budget(usd=100.0, context=300_000)
    crossed = [("context", 300_000)]

    assert _news(told, [_call(1, context=310_000)], budget) == crossed
    assert _news(told, [_call(1, context=320_000)], budget) == []
    assert _news(told, [_call(1, context=60_000)], budget) == []  # compacted
    assert _news(told, [_call(1, context=305_000)], budget) == crossed
    # A session that went quiet did not shrink.
    assert _news(told, [_call(90, context=305_000)], budget) == []
    assert _news(told, [_call(1, context=306_000)], budget) == []


def test_a_context_is_not_told_again_because_a_day_ended():
    told = {}
    budget = _budget("day", 100.0, context=300_000)
    midnight = _at("2026-12-17")
    calls = [_call(5, context=310_000, now=midnight)]

    before, after = midnight - timedelta(minutes=4), midnight + timedelta(minutes=6)
    assert _news(told, calls, budget, before) == [("context", 300_000)]
    calls += [_call(-5, context=320_000, now=midnight)]
    assert _news(told, calls, budget, after) == []


# The seam


class _Rollup:
    """Another implementation of ``Usage``: whatever answers its four
    questions can be measured."""

    def spent(self, scope, start, end):
        return budgets.Spent(8.0, 3)

    def extent(self, scope):
        return budgets.Extent(NOW - timedelta(days=40), 1000)

    def sessions(self, scope, since):
        return ["aaaa1111-0000"]

    def five_hours(self, scope, now):
        return now - timedelta(hours=1), now + timedelta(hours=4)


@pytest.mark.parametrize("period", budgets.PERIODS)
def test_usage_can_come_from_anywhere(period):
    (status,) = budgets.measure([_budget(period)], _Rollup(), NOW)

    assert status.share == 0.8
    assert status.per_hour == 8.0 / (budgets._PACES[period].over / timedelta(hours=1))


@pytest.fixture
def both(tmp_path):
    """The same calls through each implementation of ``Usage`` there is;
    random ones go through both in ``test_usage_seams.py``."""
    with ExitStack() as opened:

        def usages(*calls):
            path = tmp_path / "ledger.sqlite3"
            ledger.record(calls, path)
            conn = opened.enter_context(closing(ledger.connect(path)))
            return RecordsUsage(calls), budgets.LedgerUsage(conn)

        yield usages


def test_a_context_is_looked_for_in_ten_minutes_to_the_last(both):
    calls = [_call(ago, context=c) for ago, c in ((10.01, 9), (10, 7), (0, 5))]

    for usage in both(*calls):
        assert usage.extent(Scope()) == budgets.Extent(
            NOW - timedelta(minutes=10.01), 7
        )


def test_an_undated_call_puts_no_session_on_record(both):
    undated = replace(_call(0, session="cccc3333-0000"), timestamp="")

    for usage in both(undated, _call(5)):
        assert usage.sessions(Scope(), None) == ["aaaa1111-0000"]
        assert usage.sessions(Scope(session="cccc"), None) == []
        assert usage.extent(Scope(session="cccc3333-0000")) is None


# The view and the command


def test_the_view_in_full():
    records = [
        _call(60 * 24 * 9, 30.0),
        _call(60 * 26, 7.0),
        _call(90, 3.0, session="bbbb2222-0000"),
        _call(30, 4.5),
        _call(20, 3.0, context=320_000),  # $0.16 to read it
    ]
    chosen = [
        _budget("session", 10.0, "each session", context=300_000),
        _budget("5h", 100.0, "five hours"),
        _budget("day", 12.0, "today"),
        _budget("week", 40.0, "week"),
        _budget("month", 100.0, "month"),
        _budget("week", 5.0, "misspelt", model="fabel"),
    ]
    statuses = budgets.measure(chosen, RecordsUsage(records), NOW, MEXICO_CITY)

    lines = budgets.render(statuses, NOW, "~/budgets.json", MEXICO_CITY).splitlines()

    assert (
        lines[:-2]
        == """\
tokencur budget — usage value at API list prices (showback, not money paid)
budgets: ~/budgets.json
now: Wed 2026-12-16 12:00 CST

budget                   since             spent       of  used        pace              at that pace  alerts crossed
each session · aaaa1111  Mon 12-07 12:00  $44.66   $10.00  446%     $7.66/h                         —   100%, context
five hours               Wed 12-16 10:30  $10.66  $100.00   10%     $7.66/h          ends near $37.47               —
today                    Wed 12-16 00:00  $10.66   $12.00   88%     $7.66/h  runs out Wed 12-16 12:10             70%
week                     Mon 12-14 00:00  $17.66   $40.00   44%  $10.66/day  runs out Fri 12-18 14:17               —
month                    Tue 12-01 00:00  $47.66  $100.00   47%   $2.52/day          ends near $86.76               —
misspelt                 —                 $0.00    $5.00    0%           —                         —               —

each session · aaaa1111 reads 320k tokens of context a call, past the 300k set: the longer it gets, the more each call costs
misspelt has no call on record in its scope: model fabel""".splitlines()
    )
    assert "ADR 0017" in lines[-2]
    assert lines[-1].startswith("reproducible with tokencur")


def test_the_json_rounds_its_figures():
    status = _one(_budget("day"), [_call(7, 1 / 3)])

    (figures,) = budgets.as_dict([status], NOW)["budgets"]

    assert (figures["usage_value"], figures["share"]) == (0.33, 0.0333)
    assert figures["pace"] == {"usd_per_hour": 2.8571, "hours": 0.12}
    assert figures["runs_out_at"] == "2026-12-16T21:23:00Z"


@pytest.fixture
def recorded(monkeypatch):
    """Calls on record as of now, for the command to read."""

    def record(*calls):
        ledger.record(
            _call(*call[:2], **call[2], now=datetime.now(UTC)) for call in calls
        )

    monkeypatch.chdir(Path(__file__).parent)  # no budgets.json here
    return record


def _run(capsys, *args):
    code = cli.main(["budget", *map(str, args)])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_the_command_prints_a_line_per_budget(tmp_path, recorded, capsys):
    recorded((30, 8.0, {"context": 310_000}), (20, 1.0, {"session": "bbbb2222-0000"}))
    path = _file(
        tmp_path,
        {
            "budgets": {
                "each session": {"period": "session", "usd": 10, "context": 300000},
                "month": {"period": "month", "usd": 1000},
                "misspelt": {"period": "week", "usd": 5, "model": "fabel"},
            }
        },
    )

    code, out, _ = _run(capsys, "--budgets", path)

    assert code == 3
    lines = out.splitlines()
    assert "budgets.json" in lines[1]
    rows = {line.split("  ")[0]: line for line in lines[5:9]}
    assert set(rows) == {
        "each session · bbbb2222",
        "each session · aaaa1111",
        "month",
        "misspelt",
    }
    mine = re.split(r"\s{2,}", rows["each session · aaaa1111"])
    assert mine[2:5] == ["$8.15", "$10.00", "81%"]  # $0.15 to read the context
    assert mine[6].startswith("runs out ")
    assert mine[7] == "70%, context"
    assert rows["each session · bbbb2222"].endswith("—")
    assert "each session · aaaa1111 reads 310k tokens of context a call" in out
    assert "misspelt has no call on record in its scope: model fabel" in out
    assert "reproducible with tokencur" in out


def test_the_command_says_why_there_is_nothing_to_count(tmp_path, recorded, capsys):
    recorded((60 * 24 * 60, 8.0, {}))
    path = _file(
        tmp_path,
        {
            "budgets": {
                "each session": {"period": "session", "usd": 10},
                "five hours": {"period": "5h", "usd": 10},
            }
        },
    )

    code, out, _ = _run(capsys, "--budgets", path)

    assert code == 0
    assert "each session has no session with a call in the last hour" in out
    assert "five hours has no five-hour window open" in out


def test_one_session_needs_no_file(recorded, capsys):
    recorded((30, 8.0, {}), (20, 90.0, {"session": "bbbb2222-0000"}))

    code, out, _ = _run(capsys, "--session", "aaaa", "--usd", 12)
    assert code == 0
    assert "session · aaaa1111" in out
    assert "bbbb2222" not in out
    assert "budgets:" not in out

    asked = ("--session", "aaaa", "--usd", 12, "--alerts", "0.5,0.6")
    assert _run(capsys, *asked)[0] == 3


def test_a_context_can_be_asked_for_one_session(recorded, capsys):
    recorded((3, 1.0, {"context": 210_000}))

    code, out, _ = _run(capsys, "--session", "aaaa", "--usd", 99, "--context", 200000)

    assert code == 3
    assert "reads 210k tokens of context a call, past the 200k set" in out


def test_a_session_nobody_knows_is_an_error(recorded, capsys):
    recorded((30, 8.0, {}))

    code, out, err = _run(capsys, "--session", "zzzz", "--usd", 12)

    assert (code, out) == (1, "")
    assert "no call on record of a session that starts with 'zzzz'" in err


def test_the_json_has_what_the_view_shows(tmp_path, recorded, capsys):
    recorded((30, 8.0, {}), (20, 1.0, {"model": UNPRICED}))
    path = _file(
        tmp_path,
        {"budgets": {"each session": {"period": "session", "usd": 10}}},
    )

    code, out, _ = _run(capsys, "--budgets", path, "--json")

    figures = json.loads(out)
    assert code == 3
    assert figures["unit"] == "API-equivalent USD: usage value, not money paid"
    assert figures["budgets_from"].endswith("budgets.json")
    (budget,) = figures["budgets"]
    assert budget["name"] == "each session"
    assert budget["session"] == "aaaa1111-0000"
    assert budget["sessions"] == ["aaaa1111-0000"]
    assert (budget["usd"], budget["usage_value"], budget["share"]) == (10.0, 8.0, 0.8)
    assert (budget["calls"], budget["unpriced"]) == (2, {UNPRICED: 1})
    assert budget["pace"]["hours"] == 0.5  # all the session has lived
    assert budget["pace"]["usd_per_hour"] == pytest.approx(16.0, rel=0.05)
    assert datetime.fromisoformat(budget["runs_out_at"]) > datetime.now(UTC)
    assert budget["end"] is None
    assert budget["matched"] is True
    spent, unpriced = budget["alerts"]
    assert (spent["kind"], spent["level"]) == ("spent", 0.7)
    assert (unpriced["kind"], unpriced["level"]) == ("unpriced", UNPRICED)
    assert spent["budget"] == "each session"
    assert spent["session"] == "aaaa1111-0000"
    assert spent["until"] is None
    assert spent["id"] != unpriced["id"]


@pytest.mark.parametrize(
    ("calls", "code"),
    [
        ([(5, 1.0, {})], 0),
        ([(5, 9.0, {})], 3),
        ([(5, 1.0, {}), (4, 1.0, {"model": UNPRICED})], 4),
        ([(5, 9.0, {}), (4, 1.0, {"model": UNPRICED})], 3),
    ],
)
def test_the_exit_code_says_whether_an_alert_was_crossed(recorded, capsys, calls, code):
    recorded(*calls)

    assert _run(capsys, "--session", "aaaa", "--usd", 10)[0] == code
    assert _run(capsys, "--session", "aaaa", "--usd", 10, "--json")[0] == code


def test_the_command_says_what_is_missing(tmp_path, recorded, monkeypatch, capsys):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    code, _, err = _run(capsys)
    assert code == 1
    assert "no budgets yet: put them in ~/.config/tokencur/budgets.json" in err

    code, _, err = _run(capsys, "--budgets", tmp_path / "none.json")
    assert code == 1
    assert "none.json does not exist" in err

    code, _, err = _run(capsys, "--budgets", _file(tmp_path, {"budgets": {"b": 1}}))
    assert code == 1
    assert "the budget 'b' must be an object" in err

    code, _, err = _run(capsys, "--session", "aaaa", "--usd", 5)
    assert code == 1
    assert "no usage in known log locations or the ledger" in err
    assert not ledger.default_path().exists()  # nor an empty one made to look


@pytest.mark.parametrize(
    "args",
    [
        ["--session", "aaaa"],
        ["--usd", "5"],
        ["--alerts", "0.5"],
        ["--context", "200000"],
        ["--context", "0"],
        ["--session", "aaaa", "--usd", "0"],
        ["--session", "aaaa", "--usd", "5", "--alerts", "half"],
        ["--session", "aaaa", "--usd", "5", "--budgets", "x.json"],
        ["--watch", "--every", "0"],
    ],
)
def test_options_that_do_not_fit_are_usage_errors(args, capsys):
    with pytest.raises(SystemExit) as exit_:
        cli.main(["budget", *args])

    assert exit_.value.code == 2
    assert "error" in capsys.readouterr().err


def test_an_alert_share_of_70_is_told_to_be_a_fraction(recorded, capsys):
    code, _, err = _run(capsys, "--session", "aaaa", "--usd", 5, "--alerts", 70)

    assert code == 1
    assert 'this budget needs its "alerts" as fractions of the amount' in err


def test_the_five_hours_read_claude_codes_meter(
    tmp_path, recorded, monkeypatch, capsys
):
    recorded((30, 8.0, {}))
    now = datetime.now(UTC)
    resets = (now + timedelta(hours=2)).replace(second=0, microsecond=0)
    state = {
        "cachedUsageUtilization": {
            "fetchedAtMs": int((now - timedelta(minutes=5)).timestamp() * 1000),
            "utilization": {
                "five_hour": {"utilization": 20, "resets_at": resets.isoformat()}
            },
        }
    }
    (tmp_path / ".claude.json").write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    fields = {"period": "5h", "usd": 100}
    path = _file(tmp_path, {"budgets": {"five hours": fields}})

    _, out, _ = _run(capsys, "--budgets", path, "--json")

    (budget,) = json.loads(out)["budgets"]
    assert datetime.fromisoformat(budget["end"]) == resets
    assert len(ledger.read_meter_readings()) == 1  # kept, as `limits` keeps it


def test_no_other_budget_reads_the_meter(recorded, monkeypatch, capsys):
    recorded((30, 1.0, {}))
    monkeypatch.setattr(
        claude_code, "meter_readings", lambda *_: pytest.fail("read the meter")
    )

    assert _run(capsys, "--session", "aaaa", "--usd", 10)[0] == 0


def test_the_figures_are_those_of_the_plan_limits():
    models = ("claude-opus-4-8", "claude-haiku-4-5", "claude-opus-99", UNPRICED)
    records = [
        _call(ago, ago / 100, context=ago * 1000, model=models[ago % 4])
        for ago in range(1, 280, 7)
    ]
    spent = _one(_budget("5h", 1000.0), records).spent
    found = limits.limits(records, [], None, NOW)
    window = found.current["five_hour"]

    assert spent.usd == pytest.approx(window.value)
    assert spent.estimated == pytest.approx(window.value_estimated)
    assert 0 < spent.estimated < spent.usd
    assert spent.unpriced == found.unpriced
