"""Waiting for a budget's alerts at next to no cost (ADR 0026).

Measuring reads the ledger, which takes seconds on a long history, while an
open session may sit quiet for hours. So a watch looks at the logs' sizes and
times first, and measures only once something was logged: no log, no call, so
nothing can have been crossed. It ends by itself when the logs go quiet and
no session that could still spend is open.
"""

from __future__ import annotations

import contextlib
import io
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime

from tokencur import sources
from tokencur.budgets import Alert, Budget, Status, load_usage, measure, news
from tokencur.ingest import claude_code
from tokencur.ingest.fields import entry, text

#: After measuring, a watch rests for this many times what it took. However
#: long the history and however busy the logs, it never takes more than a
#: tenth of one core.
_REST = 10


def watch(
    budgets: Sequence[Budget],
    every: float,
    idle: float,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> Iterator[Alert]:
    """Each alert once, as it is crossed (see ``budgets.news``).

    Looks at the logs every ``every`` seconds. Ends once every budget is
    about a session whose amount is spent, or when nothing was logged for
    ``idle`` seconds and no session the budgets cover is still open. What it
    waits for, and why it ended, go to stderr: with nothing crossed it says
    nothing else for hours.
    """
    count = "1 budget" if len(budgets) == 1 else f"{len(budgets)} budgets"
    _say(f"waiting on {count}, with a look at the logs every {every:g} s")
    told: dict[str, Alert] = {}
    seen, quiet_since = None, clock()
    while True:
        rest, logs = every, log_state(budgets)
        if logs != seen:
            began = clock()
            try:
                statuses = _measured(budgets)
            except sqlite3.OperationalError as exc:
                # Another tokencur is writing the ledger. A watch that died of
                # it would leave its budgets with nobody looking.
                _say(f"not measured ({exc}); trying again")
            else:
                seen = logs
                yield from news(statuses, told, datetime.now(UTC))
                if all(_over(status) for status in statuses):
                    _say("the amount is spent: nothing left to tell")
                    return
            quiet_since = clock()
            rest = max(every, _REST * (quiet_since - began))
        elif clock() - quiet_since >= idle:
            if not _may_go_on(budgets):
                _say(f"nothing logged for {idle / 60:g} minutes and no session open")
                return
            # Open counts as not quiet: a session that restarts now, or is
            # resumed in a while, finds its watch still here.
            quiet_since = clock()
        sleep(rest)


def _say(what: str) -> None:
    print(f"budget watch: {what}", file=sys.stderr)


def _measured(budgets: Sequence[Budget]) -> list[Status]:
    # The scan's status line is for a command a person runs once.
    with contextlib.redirect_stderr(io.StringIO()), load_usage(budgets) as usage:
        return measure(budgets, usage)


def _over(status: Status) -> bool:
    """Whether a budget has told all it can: it is one session's, its amount
    is spent and it has no context to look out for."""
    budget = status.budget
    named = budget.period == "session" and budget.scope.session
    return bool(named) and budget.context is None and (status.share or 0) >= 1


def log_state(budgets: Sequence[Budget]) -> tuple[int, int, int]:
    """The logs that can hold the budgets' calls: how many, their size
    together and when the newest was written. While none of it moves, nothing
    was logged.

    With every budget about some session, only the logs that carry its id in
    their path count, so the other sessions at work do not wake the watch.
    When none does, all of them count: not every agent names its logs so.
    """
    ids = {budget.scope.session for budget in budgets}
    logs = []
    for root, _ in sources.DEFAULT_SOURCES:
        for folder, _, names in os.walk(root):
            for name in names:
                if name.endswith(".jsonl"):
                    path = os.path.join(folder, name)
                    with contextlib.suppress(OSError):  # deleted since listed
                        found = os.stat(path)
                        logs.append((path, found.st_size, found.st_mtime_ns))
    logs = [log for log in logs if any(each in log[0] for each in ids)] or logs
    size = sum(size for _, size, _ in logs)
    return len(logs), size, max((written for *_, written in logs), default=0)


def _may_go_on(budgets: Sequence[Budget]) -> bool:
    """Whether a Claude Code session the budgets cover is open, however long
    it has been quiet: it may be waiting for a person and then spend the rest.

    Claude Code keeps a small file for each running session in ``sessions/``
    and removes it when the session ends. One that crashed leaves it behind,
    so its process has to be running too. Only the session's id and process
    are read.
    """
    ids = tuple(budget.scope.session for budget in budgets)
    for path in (claude_code.projects_path().parent / "sessions").glob("*.json"):
        try:
            session = entry(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            continue  # it ended since it was listed
        if text(session.get("sessionId")).startswith(ids) and _running(
            session.get("pid")
        ):
            return True
    return False


def _running(pid: object) -> bool:
    if type(pid) is not int or pid <= 0:
        return False
    if os.name == "nt":
        return True  # os.kill(pid, 0) is Ctrl+C there, not a question
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True  # another user's, so it exists
    return True
