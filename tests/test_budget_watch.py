"""`tokencur budget --watch`: each alert once, at next to no cost (ADR 0026)."""

import functools
import json
import os
import sqlite3
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import pytest

from tokencur import budget_watch, budgets, cli, sources
from tokencur.budgets import Budget, Scope
from tokencur.ingest import claude_code

MINE, OTHER = "aaaa1111-0000", "bbbb2222-0000"
EACH = Budget("each session", "session", 10.0)
ONE = Budget("one", "session", 10.0, Scope(session="aaaa1111"))


@pytest.fixture
def projects(tmp_path, monkeypatch):
    """An empty Claude Code directory, read as the only source."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    root = tmp_path / "projects"
    monkeypatch.setattr(
        sources, "DEFAULT_SOURCES", ((root, claude_code.iter_usage_records),)
    )
    return root


@pytest.fixture
def log(projects):
    """Logs a call of a session, worth some dollars, as of now."""
    calls = iter(range(1000))

    def _log(dollars, session=MINE, file=None):
        path = projects / "app" / f"{file or session}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        call = next(calls)
        entry = {
            "type": "assistant",
            "sessionId": session,
            "requestId": f"req_{call}",
            "timestamp": (datetime.now(UTC) - timedelta(seconds=9)).isoformat(),
            "message": {
                "id": f"msg_{call}",
                "model": "claude-opus-4-8",
                "stop_reason": "end_turn",
                "usage": {"input_tokens": round(dollars * 200_000), "output_tokens": 0},
            },
        }
        with path.open("a", encoding="utf-8") as lines:
            lines.write(json.dumps(entry) + "\n")

    return _log


class _Rests:
    """What happens while the watch rests: one step for each rest, and then
    nothing. The clock moves only here."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.taken = []
        self.now = 0.0

    def sleep(self, seconds):
        self.taken.append(seconds)
        self.now += seconds
        if self.steps:
            step = self.steps.pop(0)
            if step is not None:
                step()

    def watch(self, *watched, every=60, idle=1800):
        found = budget_watch.watch(
            watched, every, idle, sleep=self.sleep, clock=lambda: self.now
        )
        return [(a.kind, a.level, a.session) for a in found]


@pytest.fixture
def measures(monkeypatch):
    """How many times the watch measured."""
    counted = []
    measured = budget_watch._measured

    def count(watched):
        counted.append(1)
        return measured(watched)

    monkeypatch.setattr(budget_watch, "_measured", count)
    return counted


def test_a_watch_tells_each_crossing_once_as_it_happens(log, measures):
    log(5)
    rests = _Rests(
        lambda: log(2.5),  # 75%
        None,
        lambda: log(1),  # 85%
        lambda: (log(2), log(9.5, OTHER)),  # 105%, and another session at 95%
        lambda: log(1),
    )

    told = rests.watch(EACH)

    assert told == [
        ("spent", 0.7, MINE),
        ("spent", 0.9, OTHER),
        ("spent", 1.0, MINE),
    ]
    assert len(measures) == 5


def test_nothing_is_measured_while_no_log_changes(log, measures, capsys):
    log(5)
    rests = _Rests()

    assert rests.watch(EACH, every=1, idle=1800) == []

    assert len(measures) == 1
    assert len(rests.taken) == 1800
    assert (
        "nothing logged for 30 minutes and no session open" in capsys.readouterr().err
    )


def test_only_a_log_wakes_the_watch(log, measures, projects):
    log(5)
    notes = projects / "app" / "memory.md"
    rests = _Rests(lambda: notes.write_text("not a log", encoding="utf-8"))

    assert rests.watch(EACH) == []

    assert len(measures) == 1


def test_several_budgets_are_watched_together(log, capsys):
    log(5)

    told = _Rests(lambda: log(8, OTHER)).watch(ONE, EACH)

    assert told == [("spent", 0.7, OTHER)]  # though ONE is about another session
    assert "waiting on 2 budgets" in capsys.readouterr().err


def test_a_watch_of_one_session_sleeps_through_the_others(log, measures):
    log(5)
    log(5, OTHER)
    rests = _Rests(lambda: log(5, OTHER), lambda: log(2.5), lambda: log(5, OTHER))

    assert rests.watch(ONE) == [("spent", 0.7, MINE)]

    assert len(measures) == 2


def test_a_session_whose_log_is_not_named_after_it_is_watched_too(log, measures):
    log(5, file="rollout")

    assert _Rests(lambda: log(4, file="rollout")).watch(ONE) == [("spent", 0.9, MINE)]
    assert len(measures) == 2


def test_a_session_that_has_not_called_yet_is_waited_for(log, projects):
    projects.mkdir()

    assert _Rests(None, lambda: log(8)).watch(ONE) == [("spent", 0.7, MINE)]


def test_a_watch_ends_once_a_sessions_amount_is_spent(log, measures, capsys):
    log(5)
    rests = _Rests(lambda: log(6), lambda: log(6))

    assert rests.watch(ONE) == [("spent", 1.0, MINE)]

    assert len(rests.taken) == 1
    assert "nothing left to tell" in capsys.readouterr().err


def test_a_spent_budget_for_any_session_waits_for_the_next(log):
    log(12)

    told = _Rests(None, lambda: log(8, OTHER)).watch(EACH)

    assert told == [("spent", 1.0, MINE), ("spent", 0.7, OTHER)]


def test_a_spent_session_is_still_watched_for_its_context(log):
    # $15 of input is a prompt of 3M tokens, past the context asked for.
    asked = Budget("one", "session", 10.0, Scope(session="aaaa1111"), context=2_900_000)
    log(12)

    told = _Rests(lambda: log(15)).watch(asked)

    assert told == [("spent", 1.0, MINE), ("context", 2_900_000, MINE)]


def _open(projects, pid, session=MINE):
    directory = projects.parent / "sessions"
    directory.mkdir(exist_ok=True)
    path = directory / f"{pid}.json"
    path.write_text(json.dumps({"pid": pid, "sessionId": session}), encoding="utf-8")
    return path


def test_a_quiet_session_still_open_keeps_its_watch(log, projects):
    log(5)
    running = _open(projects, os.getpid())
    rests = _Rests(*[None] * 99, lambda: log(3), running.unlink)

    # An hour and a half at 50% and then on past 70%: the alert still comes.
    assert rests.watch(ONE) == [("spent", 0.7, MINE)]


@pytest.mark.parametrize(("watched", "rests"), [(ONE, 30), (EACH, 90)])
def test_an_open_session_keeps_the_watch_of_what_it_may_spend_from(
    log, projects, watched, rests
):
    log(5)
    other = _open(projects, os.getpid(), session=OTHER)
    played = _Rests(*[None] * 60, other.unlink)  # it closes a minute after a check

    played.watch(watched)

    assert len(played.taken) == rests


def test_a_session_file_that_cannot_be_read_holds_nothing_up(log, projects):
    log(5)
    # As one removed since it was listed: its session has just ended.
    (projects.parent / "sessions" / "7.json").mkdir(parents=True)
    rests = _Rests()

    assert rests.watch(ONE) == []

    assert len(rests.taken) == 30


on_posix = pytest.mark.skipif(
    sys.platform == "win32", reason="no process is asked there"
)


@on_posix
def test_a_session_that_crashed_does_not_keep_its_watch(log, projects):
    log(5)
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    _open(projects, gone.pid)
    rests = _Rests()

    rests.watch(ONE)

    assert len(rests.taken) == 30


@on_posix
@pytest.mark.parametrize("pid", [None, "12", True, 0, -1])
def test_no_process_is_asked_about_a_pid_that_is_not_one(pid, monkeypatch):
    # 0 and -1 would ask about a whole group of them.
    monkeypatch.setattr(os, "kill", lambda *_: pytest.fail("asked"))

    assert not budget_watch._running(pid)


@on_posix
def test_a_pid_too_large_to_be_one_is_not_running():
    assert not budget_watch._running(10**30)


def test_on_windows_no_process_is_asked(monkeypatch):
    # os.kill(pid, 0) would interrupt it there.
    monkeypatch.setattr(os, "kill", lambda *_: pytest.fail("asked"))
    monkeypatch.setattr(budget_watch, "os", type("nt", (), {"name": "nt"}))

    assert budget_watch._running(1234)


@on_posix
def test_another_users_process_is_running(monkeypatch):
    def kill(pid, signal):
        raise PermissionError

    monkeypatch.setattr(os, "kill", kill)

    assert budget_watch._running(1234)


def test_a_busy_ledger_is_tried_again(log, monkeypatch, capsys):
    log(8)
    load = budget_watch.load_usage
    answers = iter([sqlite3.OperationalError("database is locked")])

    def busy(watched):
        if (error := next(answers, None)) is not None:
            raise error
        return load(watched)

    monkeypatch.setattr(budget_watch, "load_usage", busy)

    assert _Rests().watch(EACH) == [("spent", 0.7, MINE)]
    assert "not measured (database is locked); trying again" in capsys.readouterr().err


def test_a_slow_measure_is_followed_by_a_long_rest(log, monkeypatch):
    log(5)
    rests = _Rests(lambda: log(1))
    measured = budget_watch._measured

    def slow(watched):
        rests.now += 9
        return measured(watched)

    monkeypatch.setattr(budget_watch, "_measured", slow)
    rests.watch(EACH)

    assert rests.taken[:3] == [90, 90, 60]  # a tenth of one core at most


# The command


@pytest.fixture
def played(monkeypatch):
    """The command's watch, with its rests played by the test."""

    def play(rests):
        watch = functools.partial(
            budget_watch.watch, sleep=rests.sleep, clock=lambda: rests.now
        )
        monkeypatch.setattr(budget_watch, "watch", watch)
        return rests

    return play


def test_the_command_prints_each_alert_and_ends(log, played, capsys):
    log(5)
    rests = played(_Rests(lambda: log(2.5), None, lambda: log(3)))

    code = cli.main(
        ["budget", "--session", "aaaa", "--usd", "10", "--watch", "--every", "5"]
    )

    out, err = capsys.readouterr()
    first, last = out.splitlines()
    assert code == budgets.CROSSED
    assert first.startswith("session · aaaa1111 is past 70% of its budget: $7.50")
    assert last.startswith("session · aaaa1111 has spent its budget: $10.50 of $10.00")
    assert rests.taken[1] == 5
    assert "ledger:" not in err


def test_the_command_prints_json_lines(log, played, capsys):
    log(8)
    played(_Rests())

    code = cli.main(["budget", "--session", "aaaa", "--usd", "10", "--watch", "--json"])

    (line,) = capsys.readouterr().out.splitlines()
    alert = json.loads(line)
    assert code == 3
    assert (alert["kind"], alert["level"], alert["session"]) == ("spent", 0.7, MINE)
    assert alert["message"].startswith("session · aaaa1111 is past 70%")


def test_the_command_waits_as_long_as_it_is_told(log, played, capsys):
    log(1)
    rests = played(_Rests())

    asked = ["--session", "aaaa", "--usd", "10", "--every", "30", "--idle", "2"]
    assert cli.main(["budget", *asked, "--watch"]) == 0

    assert rests.taken == [30] * 4
    assert capsys.readouterr().err.splitlines() == [
        "budget watch: waiting on 1 budget, with a look at the logs every 30 s",
        "budget watch: nothing logged for 2 minutes and no session open",
    ]


@pytest.mark.parametrize(("spent", "code"), [(1, 0), (8, 3)])
def test_an_interrupted_watch_ends_quietly(log, played, capsys, spent, code):
    log(spent)

    def interrupt():
        raise KeyboardInterrupt

    played(_Rests(None, interrupt))

    assert cli.main(["budget", "--session", "a", "--usd", "10", "--watch"]) == code
    assert "Traceback" not in capsys.readouterr().err
