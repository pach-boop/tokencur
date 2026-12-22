"""The Claude Code status line and hooks in contrib/claude-code."""

import importlib.util
import io
import json
import os
import random
import subprocess
import sys
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokencur import budgets
from tokencur.budgets import Budget, RecordsUsage, Scope
from tokencur.records import MeterReading, UsageRecord

_PATH = Path(__file__).parent.parent / "contrib" / "claude-code" / "tokencur_hooks.py"
_SPEC = importlib.util.spec_from_file_location("tokencur_hooks", _PATH)
hooks = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(hooks)
in_background = hooks._refresh_in_background  # which no test starts unasked

FIGURES = {
    "windows": {
        "seven_day": {
            "percent": 68.1,
            "blocked": False,
            "resets_at": "2026-10-21T11:00:00Z",
            "projection": {"reaches_limit_at": "2026-10-21T02:21:56Z"},
        },
        "five_hour": {
            "percent": 13.1,
            "blocked": False,
            "resets_at": "2026-10-19T00:30:00Z",
        },
    }
}


def _local(moment):
    return datetime.fromisoformat(moment).astimezone().strftime("%a %H:%M")


@pytest.fixture(autouse=True)
def _state(tmp_path, monkeypatch):
    for name in ("CONTEXT_CUT", "CONTEXT_WARN", "BUDGETS", "BUDGET_EVERY"):
        monkeypatch.delenv(f"TOKENCUR_{name}", raising=False)
    monkeypatch.setenv("TOKENCUR_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setattr(hooks, "_refresh_in_background", lambda *_: None)
    return tmp_path / "state"


def _cache(state, figures=FIGURES):
    state.mkdir(parents=True, exist_ok=True)
    (state / "limits.json").write_text(json.dumps(figures), encoding="utf-8")


def _call(tokens, sidechain=False):
    return json.dumps(
        {
            "type": "assistant",
            "isSidechain": sidechain,
            "message": {
                "usage": {
                    "input_tokens": 10,
                    "cache_read_input_tokens": tokens,
                    "cache_creation_input_tokens": 990,
                    "output_tokens": 500,
                }
            },
        }
    )


# Context


def test_the_context_is_the_main_threads_last_call(tmp_path):
    transcript = tmp_path / "s.jsonl"
    lines = [_call(100_000), _call(150_000), _call(5_000, sidechain=True), "{oops"]
    transcript.write_text("\n".join(lines), encoding="utf-8")

    assert hooks.transcript_context(transcript) == 151_000
    assert hooks.transcript_context(tmp_path / "missing.jsonl") is None


def _compaction():
    return json.dumps(
        {
            "type": "system",
            "subtype": "compact_boundary",
            "isSidechain": False,
            "compactMetadata": {"trigger": "auto", "preTokens": 223_000},
        }
    )


def _said(text):
    return json.dumps({"type": "user", "message": {"content": text}})


def test_a_compaction_after_the_last_call_leaves_no_figure(tmp_path):
    transcript = tmp_path / "s.jsonl"
    transcript.write_text("\n".join([_call(222_000), _compaction()]), encoding="utf-8")
    assert hooks.transcript_context(transcript) is None

    with transcript.open("a", encoding="utf-8") as more:
        more.write("\n" + _call(62_000))
    assert hooks.transcript_context(transcript) == 63_000


def test_only_a_real_compaction_counts(tmp_path):
    transcript = tmp_path / "s.jsonl"
    lines = [_call(150_000), _said('what does "compact_boundary" mean?')]
    transcript.write_text("\n".join(lines), encoding="utf-8")

    assert hooks.transcript_context(transcript) == 151_000


def test_a_session_is_found_by_its_id_prefix(tmp_path):
    projects = tmp_path / "projects"
    (projects / "home").mkdir(parents=True)
    (projects / "home" / "abc123-1.jsonl").write_text(_call(310_000), "utf-8")
    (projects / "home" / "abd999-2.jsonl").write_text(_call(10_000), "utf-8")

    assert hooks.context_report("abc", projects) == (
        "context: 311k tokens · past the 300k cut: start a new session at the "
        "next break"
    )
    assert "289k left" in hooks.context_report("abd", projects)
    assert hooks.find_transcript("abc123-1", projects).name == "abc123-1.jsonl"
    for prefix in ("ab", "*", "", "-", "abc*-1", "../home/abc"):
        with pytest.raises(LookupError):
            hooks.find_transcript(prefix, projects)


def test_transcripts_are_looked_up_where_claude_config_dir_says(tmp_path, monkeypatch):
    (tmp_path / "projects" / "home").mkdir(parents=True)
    (tmp_path / "projects" / "home" / "abc123-1.jsonl").write_text(
        _call(10_000), "utf-8"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))

    assert hooks.find_transcript("abc").name == "abc123-1.jsonl"


# Status line


@pytest.mark.parametrize(
    ("tokens", "color", "words"),
    [
        (100_000, hooks.GREEN, "ctx 101k"),
        (260_000, hooks.YELLOW, "ctx 261k · new session after this task"),
        (300_000, hooks.RED, "ctx 301k · past the cut: new session"),
    ],
)
def test_the_status_line_colors_the_context_by_the_cut(tokens, color, words):
    usage = json.loads(_call(tokens))["message"]["usage"]
    data = {"context_window": {"current_usage": usage}}

    assert hooks.statusline(data).startswith(f"{color}{words}{hooks.RESET}")


def test_the_status_line_shows_the_cached_limits_and_their_age(_state, tmp_path):
    transcript = tmp_path / "s.jsonl"
    transcript.write_text(_call(50_000), encoding="utf-8")
    _cache(_state)
    written = (_state / "limits.json").stat().st_mtime

    line = hooks.statusline({"transcript_path": str(transcript)}, now=written + 7200)

    assert "ctx 51k" in line
    assert "week 68% · 5h 13% (2 h ago)" in line
    assert "at this pace" not in line  # too long for the status line
    assert hooks.statusline({}).startswith(f"{hooks.DIM}ctx —")


def test_the_cut_and_the_warning_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("TOKENCUR_CONTEXT_CUT", "200000")
    monkeypatch.setenv("TOKENCUR_CONTEXT_WARN", "not a number")
    usage = {"input_tokens": 210_000}

    assert hooks.RED in hooks.statusline({"context_window": {"current_usage": usage}})


# Plan limits


def test_the_summary_names_a_blocked_window_and_the_weeks_projection():
    blocked = json.loads(json.dumps(FIGURES))
    blocked["windows"]["five_hour"]["blocked"] = True

    line = hooks.summary(blocked)

    assert line == (
        f"week 68% · 5h at its limit until {_local('2026-10-19T00:30:00Z')} · at "
        f"this pace the week reaches its limit {_local('2026-10-21T02:21:56Z')}"
    )
    assert hooks.summary({"windows": {"seven_day": None}}) == "no limit measured yet"


@pytest.mark.parametrize(
    ("figures", "shown"),
    [
        ({}, "week 68%"),  # a tokencur that gives no estimates
        ({"usage_value": 700.0, "usage_value_estimated": 0.0}, "week 68%"),
        ({"usage_value": 700.0, "usage_value_estimated": 5.0}, "week 68%"),
        ({"usage_value": 700.0, "usage_value_estimated": 6.0}, "week ~68%"),
        ({"usage_value": 700.0, "usage_value_estimated": 700.0}, "week ~68%"),
        ({"usage_value": 0.9, "usage_value_estimated": 0.9}, "week ~68%"),
        ({"usage_value": 0.9, "usage_value_estimated": 0.0}, "week 68%"),
        (
            {
                "usage_value": 700.0,
                "usage_value_estimated": 700.0,
                "percent_of": "meter_reading",
            },
            "week 68%",
        ),
        ({"usage_value": 0.0, "usage_value_estimated": 0.0}, "week 68%"),
    ],
)
def test_a_percentage_that_an_estimate_moves_is_marked(figures, shown):
    week = {**FIGURES["windows"]["seven_day"], **figures}

    line = hooks.summary({"windows": {"seven_day": week}}, projection=False)

    assert line == shown


def test_refresh_keeps_only_a_good_answer(_state, monkeypatch):
    answers = iter(
        [
            subprocess.CompletedProcess([], 0, json.dumps(FIGURES), ""),
            subprocess.CompletedProcess([], 0, "not json", ""),
            subprocess.CompletedProcess([], 1, "{}", "no usage"),
        ]
    )
    calls = []

    def run(command, **_):
        calls.append(command)
        return next(answers)

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("TOKENCUR_BIN", "/opt/tokencur")
    monkeypatch.setenv("TOKENCUR_PLANS", "/plans.json")

    assert hooks.refresh() == 0
    assert hooks.refresh() == 1
    assert hooks.refresh() == 1
    assert calls[0] == ["/opt/tokencur", "limits", "--json", "--plans", "/plans.json"]
    assert hooks.read_cache()[0] == FIGURES  # the bad answers left it alone


# Hooks


def test_a_new_session_is_told_the_limits_and_how_to_measure_itself(_state):
    _cache(_state)
    data = {"session_id": "c541bcc1-7f08", "source": "startup", "cwd": "/w"}

    notice = hooks.session_start(data)["hookSpecificOutput"]

    assert notice["hookEventName"] == "SessionStart"
    text = notice["additionalContext"]
    assert text.startswith("[tokencur] Plan limits: week 68% · 5h 13% · at this pace")
    assert "(measured 0 min ago)" in text
    assert "Context cut: 300k tokens" in text
    assert text.endswith("tokencur_hooks.py context c541bcc1")
    assert "\tstart\tc541bcc1-7f08\t/w\tstartup" in (_state / "sessions.tsv").read_text(
        encoding="utf-8"
    )


def test_a_stale_or_missing_cache_is_refreshed_in_the_background(_state, monkeypatch):
    started = []
    monkeypatch.setattr(hooks, "_refresh_in_background", lambda: started.append(1))

    first = hooks.session_start({"source": "startup"})
    _cache(_state)
    written = (_state / "limits.json").stat().st_mtime
    hooks.session_start({"source": "startup"}, now=written + 60)
    hooks.session_start({"source": "startup"}, now=written + hooks.STALE_SECONDS + 1)

    assert "not measured yet" in first["hookSpecificOutput"]["additionalContext"]
    assert len(started) == 2


def test_a_resumed_session_is_logged_but_not_told_again(_state):
    assert hooks.session_start({"session_id": "s", "source": "resume"}) is None
    assert "\tresume" in (_state / "sessions.tsv").read_text(encoding="utf-8")


def test_the_watch_tells_each_step_once_and_rearms_after_a_reset(_state):
    notices = []
    shares = iter([70.0, 86.0, 90.0, 96.0, 10.0, 88.0])

    def measure():
        figures = json.loads(json.dumps(FIGURES))
        figures["windows"]["seven_day"]["percent"] = next(shares)
        figures["windows"]["five_hour"] = None
        _cache(_state, figures)

    def watch():
        return hooks.watch(lambda: True, lambda t, _: notices.append(t), measure)

    for _ in range(6):
        assert watch() == 0

    assert notices == [
        "tokencur: week at 86%",
        "tokencur: week at 96%",
        "tokencur: week at 88%",
    ]
    assert hooks.watch(lambda: False, notices.append, measure) == 0
    assert len(notices) == 3


def test_the_commands_answer_on_the_command_line(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(hooks.Path, "home", lambda: tmp_path)  # never the host's

    assert hooks.main(["context", "nosuchsession"]) == 1
    assert "0 transcripts start with" in capsys.readouterr().err
    assert hooks.main(["nonsense"]) == 2
    assert "statusline" in capsys.readouterr().err


def _with_fable(percent=76.0, blocked=False):
    figures = json.loads(json.dumps(FIGURES))
    figures["windows"]["seven_day"]["models"] = {
        "Fable": {
            "percent": percent,
            "blocked": blocked,
            "resets_at": "2026-10-21T11:00:00Z",
        }
    }
    return figures


def test_the_summary_adds_a_models_own_weekly_limit():
    assert hooks.summary(_with_fable(), projection=False) == (
        "week 68% · 5h 13% · Fable 76%"
    )
    assert hooks.summary(_with_fable(100.0, blocked=True), projection=False) == (
        f"week 68% · 5h 13% · Fable at its limit until {_local('2026-10-21T11:00:00Z')}"
    )


def test_the_watch_tells_a_models_limit_on_the_weeks_steps(_state):
    notices = []
    shares = iter([70.0, 86.0, 90.0])

    def measure():
        figures = _with_fable(next(shares))
        figures["windows"]["five_hour"] = None
        _cache(_state, figures)

    for _ in range(3):
        hooks.watch(lambda: True, lambda t, _: notices.append(t), measure)

    assert notices == ["tokencur: Fable at 86%"]
    assert (_state / ".watch_seven_day_Fable").read_text(encoding="utf-8") == "85"


# Budgets

NOW = datetime(2026, 12, 16, 18, 0, tzinfo=UTC)
MINE, OTHER = "aaaa1111-0000", "bbbb2222-0000"
EACH = Budget("each session", "session", 10.0)
DAY = Budget("a day", "day", 100.0)


def _spent(
    dollars,
    session=MINE,
    ago=30,
    context=0,
    model="claude-opus-4-8",
    now=NOW,
    cwd="/work",
):
    """A call made some minutes ago, worth some dollars of output."""
    at = (now - timedelta(minutes=ago)).isoformat()
    return UsageRecord(
        timestamp=at,
        workspace="w",
        session_id=session,
        model=model,
        input_tokens=0,
        output_tokens=round(dollars * 40_000),
        cache_read_tokens=context,
        cache_write_5m_tokens=0,
        cache_write_1h_tokens=0,
        source="claude-code",
        record_id=f"{session}:{at}:{dollars}",
        cwd=cwd,
    )


@pytest.fixture
def measured(_state, tmp_path, monkeypatch):
    """Leaves budgets as `tokencur budget --json` last measured them."""
    path = tmp_path / "budgets.json"
    path.write_text("{}", encoding="utf-8")  # only the command reads what it says
    monkeypatch.setenv("TOKENCUR_BUDGETS", str(path))

    def _measured(chosen, *calls, now=NOW, **more):
        figures = budgets.as_dict(
            budgets.measure(chosen, RecordsUsage(calls), now, UTC), now
        )
        _state.mkdir(exist_ok=True)
        answer = json.dumps({"figures": figures, **more})
        (_state / "budget.json").write_text(answer, encoding="utf-8")

    return _measured


def _hook_input(session=MINE, agent=None, event="PostToolBatch"):
    data = {"session_id": session, "hook_event_name": event, "tool_calls": []}
    return {**data, "agent_id": agent} if agent else data


def _heard(session=MINE, agent=None, now=NOW):
    """The lines a session gets after a batch of tools."""
    answer = hooks.budget_alert(_hook_input(session, agent), now.timestamp())
    said = answer["hookSpecificOutput"]["additionalContext"] if answer else ""
    return said.splitlines()


@pytest.mark.parametrize("event", ["PostToolBatch", "UserPromptSubmit"])
def test_a_session_is_told_an_alert_once(_state, measured, event):
    measured([EACH], _spent(7.5))

    answer = hooks.budget_alert(_hook_input(event=event), NOW.timestamp())

    said = (
        "[tokencur] Budget alert for this session, measured "
        f"{_local('2026-12-16T18:00:00Z')}: each session · aaaa1111 is past 70% of "
        "its budget: $7.50 of $10.00 (75%), usage value at API list prices. At its "
        "pace so far ($15.00/h) it runs out around Wed 2026-12-16 18:10 UTC."
    )
    assert answer == {
        "hookSpecificOutput": {"hookEventName": event, "additionalContext": said},
        "systemMessage": said,
    }
    assert hooks.budget_alert(_hook_input(event=event), NOW.timestamp()) is None
    assert _heard(OTHER) == []
    marks = [path.name for path in (_state / "budget-told").iterdir()]
    assert marks == [f"{MINE}.json"]  # none for a session that was told nothing


def test_a_shared_budget_tells_every_session_that_drew_on_it(measured):
    measured([DAY], _spent(50), _spent(25, OTHER))

    (mine,), (other,) = _heard(), _heard(OTHER)

    assert mine == other
    assert "a day is past 70% of its budget: $75.00 of $100.00" in mine
    assert mine.endswith("2 sessions drew on it in the last hour, this one included.")
    assert _heard("cccc3333-0000") == []


def test_in_a_shared_budget_a_context_is_told_to_its_session(measured):
    chosen = [replace(DAY, context=200_000)]
    measured(chosen, _spent(1), _spent(1, OTHER, context=250_000))

    assert _heard() == []
    (line,) = _heard(OTHER)
    assert "Budget alert for this session" in line
    assert "a day has bbbb2222 in it, which reads 250k tokens" in line


def test_only_the_highest_share_crossed_since_is_told(measured):
    measured([EACH], _spent(9.5))
    (line,) = _heard()
    assert "past 90%" in line

    measured([EACH], _spent(9.5), _spent(1, ago=1))
    (line,) = _heard()
    assert "has spent its budget: $10.50 of $10.00" in line


def test_a_subagent_hears_of_the_money_it_spends(measured):
    """It does not see what the main thread was told, and is told once too;
    the context and the prices are no matter of its own."""
    chosen = [replace(EACH, context=200_000)]
    measured(chosen, _spent(7, context=250_000), _spent(1, model="claude-novel-9"))

    answer = hooks.budget_alert(_hook_input(agent="a1"), NOW.timestamp())

    (line,) = answer["hookSpecificOutput"]["additionalContext"].splitlines()
    assert line.startswith("[tokencur] Budget alert for this agent's session, ")
    assert "past 70%" in line
    assert "systemMessage" not in answer  # the main thread's says it
    assert _heard(agent="a1") == []
    assert len(_heard(agent="a2")) == 1
    spent, unpriced, context = _heard()
    assert "past 70%" in spent
    assert "does not count claude-novel-9 x1" in unpriced
    assert "reads 250k tokens of context a call" in context


def test_an_alert_ends_with_its_period(measured):
    measured([DAY], _spent(75))
    late = NOW + timedelta(hours=6)  # midnight
    assert _heard(now=late) == []

    (line,) = _heard()
    assert "drew on it" not in line  # no other session did
    tomorrow = NOW + timedelta(days=1)
    measured([DAY], _spent(80, now=tomorrow), now=tomorrow)
    (line,) = _heard(now=tomorrow)
    assert "$80.00 of $100.00" in line


def test_the_hook_tells_what_a_watch_would():
    """The rules are written twice, since the hook does not load the package:
    that would cost each batch of tools a tenth of a second more. Here both
    follow one session for twelve days, with five-hour windows that are reset
    early and a ledger that is corrected now and then."""
    chosen = [
        Budget("each session", "session", 400.0, context=200_000),
        Budget("app", "session", 150.0, Scope(directory="/app"), (0.1, 0.2, 0.4)),
        Budget("five hours", "5h", 12.0),
        Budget("a day", "day", 40.0, context=230_000),
        Budget("a week", "week", 150.0, alerts=(0.25, 0.5)),
    ]
    dice = random.Random(26)
    calls, readings, watch, hook, heard = [], [], {}, {}, []
    now = NOW
    for _ in range(400):
        now += timedelta(minutes=dice.choice([2, 9, 45, 130]))
        if dice.random() < 0.05:
            del calls[-4:]
        if dice.random() < 0.05:
            at, resets = now.isoformat(), (now + timedelta(hours=5)).isoformat()
            readings.append(MeterReading("claude-code", "five_hour", at, 1.0, resets))
        if dice.random() < 0.8:
            call = _spent(
                dice.uniform(0, 4),
                ago=0.1,
                context=dice.choice([90_000, 150_000, 210_000, 240_000]),
                model=dice.choice(["claude-opus-4-8"] * 9 + ["claude-novel-9"]),
                now=now,
                cwd=dice.choice(["/app", "/lib"]),
            )
            calls.append(call)
        statuses = budgets.measure(chosen, RecordsUsage(calls, [], readings), now, UTC)
        expected = budgets.news(statuses, watch, now)
        figures = json.loads(json.dumps(budgets.as_dict(statuses, now)))

        told = hooks._news(figures["budgets"], MINE, hook, now.timestamp())

        assert [alert["id"] for _, alert in told] == [alert.id for alert in expected]
        assert hook.keys() == watch.keys()
        heard += [(alert.budget, alert.kind) for alert in expected]
    for budget in chosen:
        assert heard.count((budget.name, "spent")) > 1, budget.name
    for kind in ("context", "unpriced"):
        assert sum(1 for _, found in heard if found == kind) > 5, kind


def test_without_budgets_the_hook_does_nothing(_state, tmp_path):
    assert _heard() == []
    assert not _state.exists()

    (tmp_path / "config" / "tokencur").mkdir(parents=True)
    (tmp_path / "config" / "tokencur" / "budgets.json").touch()
    assert hooks.budget_alert({"session_id": MINE, "hook_event_name": "Stop"}) is None
    assert hooks.budget_alert({}) is None
    assert not _state.exists()

    _heard()
    assert _state.exists()  # the default place is looked at


@pytest.mark.parametrize(
    ("began", "ended", "due"),
    [
        (None, None, True),  # never measured
        (100, None, False),  # the first is running
        (59, 55, False),
        (61, 57, True),
        (119, 107, False),  # it took 12 seconds, so it rests for two minutes
        (121, 109, True),
        (100, 160, False),  # the next is running
        (151, 211, True),  # it was killed
        (-7200, -7196, True),  # the clock was set back since
    ],
)
def test_one_measure_serves_every_session(
    _state, measured, monkeypatch, began, ended, due
):
    started = []
    monkeypatch.setattr(hooks, "_refresh_in_background", started.append)
    _state.mkdir()
    for name, ago in ((".budget.began", began), ("budget.json", ended)):
        if ago is not None:
            (_state / name).write_text("{}", encoding="utf-8")
            moment = NOW.timestamp() - ago
            os.utime(_state / name, (moment, moment))

    _heard()

    assert started == (["refresh-budget"] if due else [])


def test_the_first_session_to_ask_starts_the_measure(measured, monkeypatch):
    started = []
    monkeypatch.setattr(hooks, "_refresh_in_background", started.append)

    for session in (MINE, OTHER, MINE):
        _heard(session, now=datetime.now(UTC))

    assert started == ["refresh-budget"]


def test_the_measure_left_for_later_is_really_made(
    _state, measured, tmp_path, monkeypatch
):
    started, popen = [], subprocess.Popen

    def start(*args, **options):
        started.append(popen(*args, **options))

    monkeypatch.setattr(hooks, "_refresh_in_background", in_background)
    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setenv("TOKENCUR_BIN", str(tmp_path / "no tokencur here"))

    assert _heard() == []  # it is not waited for

    (measure,) = started
    assert measure.wait(timeout=60) == 1
    kept = json.loads((_state / "budget.json").read_text(encoding="utf-8"))
    assert kept["figures"] is None
    assert kept["failing"]["error"]  # in the system's own words


@pytest.mark.parametrize("command", ["refresh", "refresh-budget"])
def test_background_work_never_competes_with_the_sessions(command, monkeypatch):
    nice = []
    monkeypatch.setattr(os, "nice", nice.append, raising=False)  # not on Windows
    monkeypatch.setitem(hooks.BACKGROUND, command, lambda: 7)

    assert hooks.main([command]) == 7
    assert nice == [19]


@pytest.mark.parametrize("where", ["XDG_CONFIG_HOME", "home"])
def test_the_hook_and_the_command_read_the_same_file(where, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)  # no budgets.json here
    config = tmp_path / "config"
    if where == "home":
        config = tmp_path / ".config"
        monkeypatch.delenv("XDG_CONFIG_HOME")
        monkeypatch.setattr(Path, "home", lambda: tmp_path)
    (config / "tokencur").mkdir(parents=True)
    (config / "tokencur" / "budgets.json").touch()

    assert hooks.budgets_file() == budgets.budgets_path()


def test_a_failed_measure_leaves_the_last_figures(_state, measured, monkeypatch):
    figures = json.dumps({"budgets": []})
    answers = iter(
        [
            subprocess.CompletedProcess([], 3, figures, ""),
            subprocess.CompletedProcess([], 1, "", "scan: 2 new\nerror: locked\n"),
            OSError("no tokencur"),
            subprocess.CompletedProcess([], 4, figures, ""),
            subprocess.CompletedProcess([], 2, figures, ""),
        ]
    )
    calls = []

    def run(command, **_):
        calls.append(command)
        answer = next(answers)
        if isinstance(answer, OSError):
            raise answer
        return answer

    def kept():
        return json.loads((_state / "budget.json").read_text(encoding="utf-8"))

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("TOKENCUR_BIN", "/opt/tokencur")

    assert hooks.refresh_budget() == 0  # an alert crossed is an answer
    assert kept() == {"figures": {"budgets": []}}
    assert hooks.refresh_budget() == 1
    first = kept()
    assert first["figures"] == {"budgets": []}
    assert first["failing"]["error"] == "error: locked"
    assert hooks.refresh_budget() == 1
    second = kept()["failing"]
    assert second["error"] == "no tokencur"
    assert second["since"] == first["failing"]["since"] <= second["last"]
    assert hooks.refresh_budget() == 0  # calls without a price: one too
    assert kept() == {"figures": {"budgets": []}}
    assert hooks.refresh_budget() == 1  # a tokencur that has no such command
    assert kept()["failing"]["error"] == "exit code 2"
    file = os.environ["TOKENCUR_BUDGETS"]
    assert calls[0] == ["/opt/tokencur", "budget", "--json", "--budgets", file]


@pytest.mark.skipif(hooks.fcntl is None, reason="nothing keeps them apart there")
def test_sessions_that_ask_together_run_each_job_once(monkeypatch):
    calls, answers = [], []

    def run(command, **_):
        calls.append(command[1])
        if len(calls) < 9:  # meanwhile another session asks for both
            answers.extend([hooks.refresh(), hooks.refresh_budget()])
        return subprocess.CompletedProcess([], 0, json.dumps(FIGURES), "")

    monkeypatch.setattr(subprocess, "run", run)

    assert hooks.refresh() == 0
    assert calls == ["limits", "budget"]  # neither job waits for the other
    assert set(answers) == {0}  # left to the one at it, which is no failure

    hooks.refresh()
    assert calls[2:] == ["limits", "budget"]  # and it is free again afterwards


def test_marks_are_cleared_after_a_month(_state, measured, monkeypatch):
    measured([EACH], _spent(8))
    for agent, days in ((None, 29), ("a1", 31)):
        _heard(agent=agent)
        name = f"{MINE}_{agent}.json" if agent else f"{MINE}.json"
        written = time.time() - days * 24 * 3600
        os.utime(_state / "budget-told" / name, (written, written))
    monkeypatch.setattr(hooks, "_tokencur", lambda *_, **__: ("{}", ""))

    hooks.refresh_budget()

    names = [path.name for path in (_state / "budget-told").iterdir()]
    assert names == [f"{MINE}.json"]


def test_a_failure_that_lasts_is_told_once(measured):
    now = NOW.timestamp()
    lasts = {"since": now - 400, "last": now - 20, "error": "error: bad budgets.json"}
    measured([EACH], _spent(1), failing=lasts)

    (line,) = _heard()

    since = time.strftime("%a %H:%M", time.localtime(now - 400))
    assert line == (
        f"[tokencur] Budget alerts are not working since {since}: "
        "error: bad budgets.json"
    )
    assert _heard() == []
    assert _heard(agent="a1") == []
    # Hours ago, but only once: nothing was measured since.
    measured([EACH], _spent(1), failing={**lasts, "last": now - 390})
    assert _heard(OTHER) == []


def _run(monkeypatch, data, command="budget-alert"):
    raw = data if isinstance(data, bytes) else json.dumps(data).encode()
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(buffer=io.BytesIO(raw)))
    return hooks.main([command])


@pytest.mark.parametrize(
    "kept", ['{"figures": {"budgets": [{}]}}', '{"figures": 3}', "[]", "{oops", "\0"]
)
def test_a_broken_cache_never_reaches_the_session(
    _state, measured, monkeypatch, capsys, kept
):
    measured([EACH], _spent(8))
    (_state / "budget.json").write_text(kept, encoding="utf-8")

    assert _run(monkeypatch, _hook_input()) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("marks", ["[]", "{oops", ""])
def test_marks_that_cannot_be_read_do_not_silence_a_session(_state, measured, marks):
    measured([EACH], _spent(8))
    (_state / "budget-told").mkdir()
    (_state / "budget-told" / f"{MINE}.json").write_text(marks, encoding="utf-8")

    assert len(_heard()) == 1
    assert _heard() == []


def test_an_alert_that_cannot_be_marked_is_not_told(
    tmp_path, measured, monkeypatch, capsys
):
    """It would come back after every batch of tools."""
    measured([EACH], _spent(8))

    def full(*_):
        raise OSError("No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(hooks, "_keep", full)
        assert _run(patch, _hook_input()) == 0
    out, err = capsys.readouterr()
    assert out == ""
    assert "No space left on device" in err

    assert _run(monkeypatch, _hook_input()) == 0
    assert "past 70%" in capsys.readouterr().out

    (tmp_path / "a file").touch()
    monkeypatch.setenv("TOKENCUR_STATE_DIR", str(tmp_path / "a file"))
    assert _run(monkeypatch, _hook_input()) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"\xff\xfe",
        b"[1]",
        b'{"hook_event_name": "PostToolBatch"}',
        b'{"hook_event_name": "Stop", "session_id": "aaaa1111-0000"}',
    ],
)
def test_an_input_that_says_nothing_gets_no_answer(measured, monkeypatch, capsys, data):
    measured([EACH], _spent(8))

    assert _run(monkeypatch, data) == 0
    assert capsys.readouterr() == ("", "")


def test_an_input_that_makes_no_sense_reaches_only_the_debug_log(
    measured, monkeypatch, capsys
):
    measured([EACH], _spent(8))

    assert _run(monkeypatch, _hook_input(session=7)) == 0
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith("tokencur budget-alert: TypeError(")


def test_the_other_hooks_read_their_input_too(_state, monkeypatch, capsys):
    _cache(_state)
    data = {"session_id": "c541bcc1-7f08", "source": "startup", "reason": "clear"}

    assert _run(monkeypatch, data, "statusline") == 0
    assert "week 68%" in capsys.readouterr().out
    assert _run(monkeypatch, data, "session-start") == 0
    answer = json.loads(capsys.readouterr().out)
    assert answer["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert _run(monkeypatch, data | {"source": "resume"}, "session-start") == 0
    assert _run(monkeypatch, data, "session-end") == 0
    assert capsys.readouterr().out == ""
    logged = (_state / "sessions.tsv").read_text(encoding="utf-8")
    assert "\tend\tc541bcc1-7f08\t" in logged


@pytest.mark.parametrize("argv", [[], ["nonsense"], ["context"]])
def test_anything_else_shows_the_help(argv, capsys):
    assert hooks.main(argv) == 2
    assert "budget-alert" in capsys.readouterr().err


def test_the_hook_answers_claude_code_whatever_the_machines_encoding(_state, measured):
    measured([Budget("cada sesión", "session", 10.0)], _spent(7.5))
    (_state / ".budget.began").touch()  # one is running: no other is started
    data = _hook_input() | {"tool_calls": [{"tool_response": "ñandú " * 50_000}]}

    done = subprocess.run(
        [sys.executable, str(_PATH), "budget-alert"],
        input=json.dumps(data, ensure_ascii=False).encode(),
        capture_output=True,
        env={**os.environ, "PYTHONIOENCODING": "ascii", "PYTHONUTF8": "0"},
        timeout=60,
        check=False,
    )

    assert (done.returncode, done.stderr) == (0, b"")
    answer = json.loads(done.stdout)
    assert answer["hookSpecificOutput"]["hookEventName"] == "PostToolBatch"
    assert "cada sesión · aaaa1111 is past 70%" in answer["systemMessage"]


def test_the_example_settings_wire_commands_that_exist():
    text = _PATH.with_name("settings.example.json").read_text(encoding="utf-8")
    settings = json.loads(text)
    wired = {
        event: hook["command"].split()[-1]
        for event, groups in settings["hooks"].items()
        for group in groups
        for hook in group["hooks"]
    }

    assert {e for e, command in wired.items() if command == "budget-alert"} == set(
        hooks.BUDGET_EVENTS
    )
    for command in (*wired.values(), settings["statusLine"]["command"].split()[-1]):
        assert f"\n  {command} " in hooks.__doc__
