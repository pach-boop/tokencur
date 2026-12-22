"""The incremental scan leaves the ledger a full scan would leave (ADR 0024)."""

import json
import os
import sqlite3
import subprocess
import sys
import time
from collections import Counter
from contextlib import closing, contextmanager
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tokencur import incremental, ledger, sources
from tokencur.ingest import cache, claude_code, codex, kimi_code
from tokencur.ingest.reader import link
from tokencur.records import LONG_PROMPT_TOKENS, UsageRecord, parse_timestamp

START = datetime(2026, 11, 17, 9, 30, tzinfo=UTC)
OPUS, FABLE = "claude-opus-5-5", "claude-fable-5-2"


def _at(minutes: float) -> str:
    moment = START + timedelta(minutes=minutes)
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json_lines(entries) -> str:
    return "".join(json.dumps(entry) + "\n" for entry in entries)


# Lines of a Claude Code transcript.


def _call(session, name, output, at=0, final=False, model=OPUS, read=10, cwd="/work"):
    return {
        "type": "assistant",
        "sessionId": session,
        "requestId": f"req_{name}",
        **({} if at is None else {"timestamp": _at(at)}),
        "cwd": cwd,
        "message": {
            "id": f"msg_{name}",
            "model": model,
            "stop_reason": "end_turn" if final else None,
            "usage": {
                "input_tokens": 5,
                "output_tokens": output,
                "cache_read_input_tokens": read,
            },
        },
    }


def _prompt(session, at):
    message = {"role": "user", "content": "[redacted]"}
    return {
        "type": "user",
        "sessionId": session,
        "timestamp": _at(at),
        "message": message,
    }


def _counters(session, output):
    """What Claude Code counted for a session that began at START."""
    counted = {OPUS: output, FABLE: output // 2}
    return {
        "type": "cost-state",
        "sessionId": session,
        "startTime": START.timestamp() * 1000,
        "modelUsage": {
            model: {"costUSD": 1.0, "outputTokens": n} for model, n in counted.items()
        },
    }


def _continued(session, into):
    return {"type": "continued-in", "sessionId": session, "continuedInSessionId": into}


def _stub(session, name, at, readable=True):
    """The line a plan limit that turned a request away leaves."""
    quota = {
        "rateLimitType": "five_hour",
        "status": "rejected",
        "resetsAt": (START + timedelta(hours=4)).timestamp(),
    }
    return {
        "type": "assistant",
        "sessionId": session,
        "error": "rate_limit",
        "requestId": f"req_{name}",
        "timestamp": _at(at),
        "message": {"id": f"msg_{name}", "model": "<synthetic>"},
        "quotaLimits": quota if readable else {"kind": "another shape"},
    }


#: What each transcript may hold: any of its lines, in this order. They are
#: chosen to depend on one another across files in every way the scan
#: follows, and through a third file too: sessions a to d continue in the
#: next one, messages are copied from session to session, counters of one
#: file fill in the calls of others.
TRANSCRIPTS = {
    "projects/w1/a.jsonl": (
        _prompt("a", 0),
        _prompt("a", 90),
        _call("a", "a0", 3),
        _call("a", "a1", 5, at=90, final=True),
        _counters("a", 200),
        _continued("a", "b"),
        _stub("a", "limit", 5),
    ),
    "projects/w1/a/subagents/agent-1.jsonl": (
        _call("a", "a2", 2, model=FABLE),
        _call("a", "a0", 4, cwd=""),  # the same message, further on
        _call("a", "a3", 1, at=None),  # undated
        _prompt("b", 0),  # names another session, before its own file does
        _counters("a", 500),
        _stub("a", "limit", 6, readable=False),
    ),
    "projects/w1/b.jsonl": (
        _call("b", "a0", 6, at=90, cwd="/elsewhere"),  # a resumed session's copy
        _call("b", "b0", 2, read=LONG_PROMPT_TOKENS),
        _prompt("b", 90),
        _counters("b", 400),
        _continued("b", "c"),
        _call("b", "b1", 1, at=90, model="unheard-of"),
    ),
    "projects/w2/c.jsonl": (
        _call("c", "b0", 7, at=90, final=True, cwd=""),
        _call("c", "c0", 1),
        _counters("c", 900),
        _continued("c", "d"),
        _prompt("c", 0),
        _counters("c", 0),  # the last counters of a session win
    ),
    "projects/w2/d.jsonl": (
        _call("d", "d0", 2, at=5),
        _counters("d", 2000),
        _continued("d", "a"),  # round in a circle
        _call("", "x0", 2),  # names no session
        _stub("d", "another", 5),
    ),
    # Another log directory, with messages of the first one.
    "other/w1/a.jsonl": (
        _call("a", "a0", 8, at=90, cwd=""),
        _call("a", "e0", 1),
        _counters("a", 300),
        _stub("a", "limit", 7),
    ),
}
#: The calls each Codex rollout may hold, as (minute, output tokens): two
#: with one same call are a session and its fork.
ROLLOUTS = ("codex/2026/11/16/0.jsonl", "codex/2026/11/17/1.jsonl", "codex/17/2.jsonl")
ROLLOUT_CALLS = ((0, 10), (0, 20), (5, 10), (90, 10))
KIMI_SESSIONS = (
    "kimi/wd_app/session_0",
    "kimi/wd_app/session_1",
    "kimi/wd_b/session_2",
)

some = st.lists(st.booleans(), min_size=7, max_size=7)  # which lines a file holds
directories = st.sampled_from([None, "/work", "/elsewhere"])
transcript_changes = st.tuples(st.sampled_from([*TRANSCRIPTS]), some | some | st.none())
rollout_changes = st.tuples(st.sampled_from(ROLLOUTS), some | some | st.none())
wire_changes = st.tuples(st.sampled_from(KIMI_SESSIONS), st.none() | st.integers(0, 2))
state_changes = st.tuples(
    st.sampled_from([f"{session}/state.json" for session in KIMI_SESSIONS]), directories
)
#: The logs when the first scan comes: every file is there, so that what
#: happens next to one of them has others to matter to.
beginnings = st.fixed_dictionaries(
    {
        **dict.fromkeys([*TRANSCRIPTS, *ROLLOUTS], some),
        **dict.fromkeys(KIMI_SESSIONS, st.integers(0, 2)),
        f"{KIMI_SESSIONS[0]}/state.json": directories,
    }
)
#: What a person may do to the ledger itself.
BY_HAND = (
    "UPDATE usage SET output_tokens = output_tokens + 1 WHERE output_tokens % 2 = 0",
    "DELETE FROM usage WHERE output_tokens % 2 = 0",
    "UPDATE usage SET timestamp = '2026-11-17T23:59:00Z' WHERE output_tokens % 2 = 0",
    "INSERT OR REPLACE INTO usage (first_seen, {fields}) SELECT first_seen, "
    + ", ".join(ledger._FIELDS).replace("timestamp", "'2026-11-17T22:59:00Z'")
    + " FROM usage WHERE output_tokens % 2 = 0",
    "DELETE FROM usage_hourly WHERE output_tokens % 2 = 0",
)
changes = st.one_of(
    transcript_changes,
    transcript_changes,
    transcript_changes,
    rollout_changes,
    wire_changes | state_changes,
    st.tuples(st.just("by hand"), st.sampled_from(BY_HAND))
    | st.tuples(st.just("upgrade"), st.sampled_from(["read_version", "join_version"])),
)
#: Most scans cover every log directory; some, a few of them or in another
#: order, as with another CLAUDE_CONFIG_DIR.
EVERY = ("projects", "other", "codex", "kimi")
scopes = st.sampled_from(
    [EVERY] * 5 + [("projects", "codex"), ("other",), ("other", "projects")]
)


class _Machine:
    """Logs that change, and two ledgers that follow them: one with the
    incremental scan, and one with a full scan every time."""

    def __init__(self, home: Path, patch: pytest.MonkeyPatch, cached: bool) -> None:
        self.home, self.patch = home, patch
        self.cache = str(home / "scan-cache.sqlite3") if cached else "off"
        self.incremental = home / "incremental.sqlite3"
        self.full = home / "full.sqlite3"
        self.stamp = time.time_ns() - 3600 * 10**9
        self.upgrades = 0
        self.logs: tuple = ()

    def write(self, name: str, content: str | None, just_now: bool = False) -> None:
        path = self.home / name
        if content is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        # All of one size, so only the time tells two versions apart...
        path.write_text(content + " " * (8000 - len(content)) + "\n", encoding="utf-8")
        # ...unless it was written just now: then the clock did not move.
        self.stamp += 10**6
        stamp = 2 * 10**18 if just_now else self.stamp
        os.utime(path, ns=(stamp, stamp))

    def change(self, what: str, how, just_now: bool = False) -> None:
        if what == "by hand":
            for path in (self.incremental, self.full):
                if path.exists():
                    with closing(sqlite3.connect(path)) as conn, conn:
                        conn.execute(how.format(fields=", ".join(ledger._FIELDS)))
        elif what == "upgrade":
            self.upgrade(**{how: self.upgrades + 2})
        elif what in TRANSCRIPTS:
            self.write(what, _held(TRANSCRIPTS[what], how), just_now)
        elif what in ROLLOUTS:
            calls = None if how is None else _chosen(ROLLOUT_CALLS, how)
            cwd = "/work" if how is None or how[-1] else "/elsewhere"
            self.write(what, _rollout(f"session-{what[-7]}", calls, cwd), just_now)
        elif what in KIMI_SESSIONS:
            self.write(f"{what}/agents/main/wire.jsonl", _wire(how), just_now)
        else:
            state = None if how is None else json.dumps({"cwd": how})
            self.write(what, state, just_now)

    def upgrade(self, **versions: int) -> None:
        """Go on with other code: another version of what reads a file, or
        of what the files' join makes of the same parts."""
        self.upgrades += 1
        name, lead = f"workspace-{self.upgrades}", timedelta(hours=self.upgrades)
        if "read_version" in versions:
            self.patch.setattr(claude_code, "_workspace", lambda root, path: name)
        else:  # counters now cover the sessions that began ``lead`` later
            self.patch.setattr(claude_code, "_COUNTERS_LEAD", lead)
        reader = replace(claude_code.READER, **versions)
        self.patch.setattr(claude_code, "READER", reader)
        self.patch.setitem(incremental.READERS, claude_code.iter_usage_records, reader)

    def scan(self, scope: tuple[str, ...] = EVERY) -> None:
        ingesters = {
            "projects": claude_code.iter_usage_records,
            "other": claude_code.iter_usage_records,
            "codex": codex.iter_usage_records,
            "kimi": kimi_code.iter_usage_records,
        }
        self.logs = tuple((self.home / name, ingesters[name]) for name in scope)
        self.take_in()
        # As every scan was before: join all the files, write every record.
        self.patch.setenv("TOKENCUR_CACHE", "off")
        ledger.record(sources.scan(self.logs), self.full)
        ledger.read_hourly(self.full)  # puts right the hour of a hand-made row
        for root, ingest in self.logs:
            if ingest is claude_code.iter_usage_records and root.exists():
                stubs = claude_code.limit_stubs(root)
                ledger.record_limit_hits(stubs.hits, self.full)
                kept = incremental.limit_stubs(root, self.incremental)
                assert (kept.stubs, kept.unreadable) == (stubs.stubs, stubs.unreadable)

    def take_in(self) -> incremental.Taken:
        """The incremental scan alone, of the directories scanned before."""
        self.patch.setenv("TOKENCUR_CACHE", self.cache)
        return incremental.take_in(self.logs, self.incremental)

    def check(self) -> None:
        """Both ledgers hold the same, and the rollup what their rows do."""
        fields = ", ".join((*ledger._FIELDS, "moment", "hour"))
        hit_fields = ", ".join(ledger._LIMIT_FIELDS)
        for table, columns in ("usage", fields), ("limit_hits", hit_fields):
            assert _rows(self.incremental, table, columns) == _rows(
                self.full, table, columns
            )
        assert _rolled_up(self.incremental) == _added_up(self.incremental)
        assert self._links_kept() == self._links_held()

    def _links_kept(self) -> set[tuple]:
        if not self.incremental.exists():
            return set()
        roots = [cache.file_name(root) for root, _ in self.logs]
        with closing(sqlite3.connect(self.incremental)) as conn:
            of_no_file = "file NOT IN (SELECT id FROM scanned_files)"
            assert not _all(conn, f"SELECT * FROM file_links WHERE {of_no_file}")
            links = conn.execute(
                "SELECT source, path, link FROM scanned_files JOIN file_links "
                f"ON file = id WHERE root IN ({', '.join('?' * len(roots))})",
                roots,
            )
            return set(links)

    def _links_held(self) -> set[tuple]:
        return {
            (reader.source, cache.file_name(path), link(reader.source, each))
            for root, ingest in self.logs
            for reader in [incremental.READERS[ingest]]
            for path in reader.files(root)
            for each in reader.links(reader.read(root, path))
        }


def _all(conn: sqlite3.Connection, query: str) -> list[tuple]:
    return conn.execute(query).fetchall()


def _chosen(items: tuple, which: list[bool]) -> list:
    return [item for item, chosen in zip(items, which, strict=False) if chosen]


def _held(lines: tuple, which: list[bool] | None) -> str | None:
    return None if which is None else _json_lines(_chosen(lines, which))


def _rollout(session: str, calls: list | None, cwd: str = "/work") -> str | None:
    if calls is None:
        return None
    entries = [{"type": "session_meta", "payload": {"id": session, "cwd": cwd}}]
    total = 0
    for at, output in calls:
        total += output
        usage = {"input_tokens": 100, "cached_input_tokens": 40}
        info = {
            "last_token_usage": {**usage, "output_tokens": output},
            "total_token_usage": {**usage, "output_tokens": total},
        }
        payload = {"type": "token_count", "info": info}
        entries.append({"type": "event_msg", "timestamp": _at(at), "payload": payload})
    return _json_lines(entries)


def _wire(calls: int | None) -> str | None:
    if calls is None:
        return None
    return _json_lines(
        {
            "type": "usage.record",
            "usageScope": "turn",
            "model": "kimi-k2.7-code-highspeed",
            "time": int((START + timedelta(minutes=n)).timestamp() * 1000),
            "usage": {"inputOther": 10, "output": n + 1},
        }
        for n in range(calls)
    )


def _rows(path: Path, table: str, columns: str) -> list[tuple]:
    if not path.exists():
        return []
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(
            f"SELECT {columns} FROM {table} ORDER BY source, record_id"
        ).fetchall()


def _added_up(path: Path) -> dict[tuple, Counter]:
    """The ledger's rows added up by hour here, one by one."""
    sums: dict[tuple, Counter] = {}
    for r in ledger.read(path):
        moment = parse_timestamp(r.timestamp)
        hour = moment and moment.replace(minute=0, second=0, microsecond=0)
        long_prompt = r.prompt_tokens > LONG_PROMPT_TOKENS
        key = (hour, r.source, r.model, r.price_modifiers, long_prompt)
        tokens = {f: getattr(r, f) for f in ledger._TOKENS}
        sums.setdefault(key, Counter()).update({"calls": 1, **tokens})
    return sums


def _rolled_up(path: Path) -> dict[tuple, Counter]:
    """The same from the hourly rollup, as a scan left it."""
    if not path.exists():
        return {}
    with closing(ledger.connect(path)) as conn:
        assert not ledger.touched_sources(conn)
    return {
        (
            parse_timestamp(s.timestamp),
            s.source,
            s.model,
            s.price_modifiers,
            s.long_prompt,
        ): Counter({"calls": s.calls, **{f: getattr(s, f) for f in ledger._TOKENS}})
        for s in ledger.read_hourly(path)
    }


@contextmanager
def _machine(cached: bool = True):
    """Logs and ledgers of their own for one example."""
    with TemporaryDirectory() as home, pytest.MonkeyPatch.context() as patch:
        yield _Machine(Path(home), patch, cached)


@settings(deadline=None, max_examples=40)
@given(
    beginnings,
    st.lists(st.tuples(changes, st.booleans(), scopes), min_size=3, max_size=8),
    st.booleans(),
)
def test_the_ledger_is_the_one_a_full_scan_leaves(beginning, steps, cached):
    """Whatever the logs do: a file grows, appears, is rewritten or deleted,
    a session is resumed into another file, counters arrive late, a rollout
    is a fork, someone edits the ledger by hand or tokencur is upgraded."""
    with _machine(cached) as logs:
        for what, how in beginning.items():
            logs.change(what, how)
        logs.scan()
        logs.check()
        for change, just_now, scope in steps:
            logs.change(*change, just_now)
            logs.scan(scope)
            logs.check()


A, B, C = (f"projects/w/{name}.jsonl" for name in "abc")
OTHER = "other/w/a.jsonl"
ORIGINAL, FORK = ROLLOUTS[:2]
WIRES = [f"{session}/agents/main/wire.jsonl" for session in KIMI_SESSIONS]
STATES = [f"{session}/state.json" for session in KIMI_SESSIONS]

#: Each way a file that changed can matter to what another one gives: the
#: files written (None: deleted) before each scan.
REACHES = {
    "a copied message, gone": [
        {A: [_call("a", "m", 3)], B: [_call("b", "m", 6)]},
        {B: None},
    ],
    "a copied message, no longer in it": [
        {A: [_call("a", "m", 3)], B: [_call("b", "m", 6)]},
        {B: [_call("b", "n", 1)]},
    ],
    "a copied message, new": [
        {A: [_call("a", "m", 3)]},
        {B: [_call("b", "m", 6)]},
    ],
    "a session's counters": [
        {A: [_call("a", "m", 3)]},
        {B: [_counters("a", 200)]},
    ],
    "an undated call's counters": [
        {A: [_call("a", "m", 3, at=None)]},
        {B: [_prompt("a", 0), _counters("a", 200)]},
    ],
    "a session's first line": [
        {A: [_call("a", "m", 3, at=90)], B: [_counters("a", 200)]},
        {C: [_prompt("a", 0)]},
    ],
    "the session it continued in": [
        {A: [_call("a", "m", 3), _continued("a", "b")]},
        {B: [_counters("b", 200)]},
    ],
    "a chain through a third file": [
        {
            A: [_call("a", "m", 3), _continued("a", "b")],
            B: [_counters("b", 10), _continued("b", "c")],
        },
        {C: [_counters("c", 200)]},
    ],
    "another log directory": [
        {OTHER: [_call("a", "m", 8)]},
        {A: [_call("a", "m", 3)]},
    ],
    "a forked rollout": [
        {FORK: _rollout("fork", [(0, 10)])},
        {ORIGINAL: _rollout("original", [(0, 10)])},
        {FORK: _rollout("fork", [(0, 10)], cwd="/elsewhere")},
    ],
    "a working directory of its neighbours": [
        {
            **{wire: _wire(1) for wire in WIRES[:2]},
            STATES[0]: json.dumps({"cwd": "/work"}),
            STATES[1]: json.dumps({"cwd": "/elsewhere"}),
        },
        {STATES[1]: None},
    ],
}


def _play(logs: _Machine, steps: list[dict]) -> None:
    for files in steps:
        for name, content in files.items():
            logs.write(name, _json_lines(content) if type(content) is list else content)
        logs.scan()
        logs.check()


@pytest.mark.parametrize("steps", REACHES.values(), ids=REACHES)
def test_a_change_reaches_the_files_it_matters_to(steps):
    with _machine() as logs:
        _play(logs, steps)


@pytest.mark.parametrize("steps", REACHES.values(), ids=REACHES)
def test_joining_only_what_changed_would_get_it_wrong(steps):
    """So every case above is one that the links have to tell."""

    def only_marked(self, conn):
        marked = conn.execute("SELECT id FROM scanned_files WHERE size = -1")
        return {file for (file,) in marked}

    with _machine() as logs:
        logs.patch.setattr(incremental._Logs, "reached", only_marked)
        with pytest.raises(AssertionError):
            _play(logs, steps)


def test_a_call_of_two_directories_is_the_one_of_the_last_one_scanned():
    """Which of two versions stays depends on the directories a scan covers,
    so with no file changed another scan can still change the ledger."""
    with _machine() as logs:
        logs.write(A, _json_lines([_call("a", "m", 3)]))
        logs.write(OTHER, _json_lines([_call("a", "m", 8)]))
        for scope in EVERY, ("projects",), EVERY, ("other", "projects"), ("other",):
            logs.scan(scope)
            logs.check()


def test_a_file_written_just_before_a_scan_is_read_again():
    """A second write in the same tick of the clock, of the same size,
    leaves no trace in the file's stat (ADR 0019)."""
    with _machine() as logs:
        for output in 3, 6:
            logs.write(A, _json_lines([_call("a", "m", output)]), just_now=True)
            logs.scan()
            logs.check()


def _reads(logs: _Machine) -> list[str]:
    """The transcripts read from now on, in order."""
    read, seen = claude_code._read_file, []

    def spy(path, workspace):
        seen.append(path.name)
        return read(path, workspace)

    logs.patch.setattr(claude_code, "_read_file", spy)
    return seen


def _joins(logs: _Machine) -> list[int]:
    """How many transcripts each join takes, from now on."""
    reader, seen = claude_code.READER, []

    def spy(root, parts):
        seen.append(len(parts))
        return reader.join(root, parts)

    logs.patch.setitem(
        incremental.READERS,
        claude_code.iter_usage_records,
        replace(reader, join=spy),
    )
    return seen


def test_a_run_costs_what_changed_and_what_that_affects():
    with _machine() as logs:
        logs.write(A, _json_lines([_call("a", "m", 3), _continued("a", "b")]))
        logs.write(B, _json_lines([_call("b", "n", 1), _counters("b", 200)]))
        logs.write(C, _json_lines([_call("c", "o", 1)]))
        logs.scan()
        reads, joins = _reads(logs), _joins(logs)

        logs.write(C, _json_lines([_call("c", "o", 2), _call("c", "p", 1)]))
        assert logs.take_in() == incremental.Taken(calls=4, added=1)
        assert (reads, joins) == (["c.jsonl"], [1])

        logs.write(B, _json_lines([_call("b", "n", 2), _counters("b", 300)]))
        assert logs.take_in() == incremental.Taken(calls=4, added=0)
        assert (reads, joins) == (["c.jsonl", "b.jsonl"], [1, 2])
        logs.scan()
        logs.check()


def test_a_run_with_nothing_new_writes_nothing():
    with _machine() as logs:
        logs.write(A, _json_lines([_call("a", "m", 3), _stub("a", "limit", 5)]))
        logs.write(ORIGINAL, _rollout("original", [(0, 10)]))
        logs.write(WIRES[0], _wire(1))
        logs.scan()
        reads, joins = _reads(logs), _joins(logs)
        before = logs.incremental.read_bytes()

        assert logs.take_in() == incremental.Taken(calls=3, added=0)

        assert logs.incremental.read_bytes() == before
        assert (reads, joins) == ([], [])


@pytest.mark.skipif(sys.platform != "linux", reason="file names are text there")
def test_a_file_whose_name_is_no_text_is_followed_too():
    odd = "projects/w/" + os.fsdecode(b"caf\xe9.jsonl")
    with _machine() as logs:
        logs.write(A, _json_lines([_call("a", "m", 3)]))
        logs.write(odd, _json_lines([_call("b", "m", 6)]))
        logs.scan()
        logs.check()
        reads = _reads(logs)

        logs.take_in()
        assert reads == []

        logs.write(odd, None)
        logs.scan()
        logs.check()


def test_a_new_ledger_takes_every_file_in_without_reading_it_again():
    with _machine() as logs:
        logs.write(A, _json_lines([_call("a", "m", 3)]))
        logs.write(B, _json_lines([_call("b", "m", 6)]))
        logs.scan()
        reads = _reads(logs)
        logs.incremental.unlink()

        assert logs.take_in() == incremental.Taken(calls=1, added=1)

        assert reads == []
        logs.check()


@pytest.mark.parametrize("last", ["the logs", "the other ingester"])
def test_an_ingester_without_a_reader_is_read_every_time(last):
    """One of a person's own, which may give calls of a source that has a
    reader: which of the two versions stays depends on their order, whether
    or not a file changed."""
    given = [
        UsageRecord(**{**asdict(r), "workspace": "mine", "output_tokens": 77})
        for r in _records_of([_call("a", "m", 3), _call("a", "n", 1)])
    ]

    def ingest(root: Path):
        assert root.exists()
        yield from given

    with _machine() as logs:
        for name, output in (A, 3), (B, 5):
            logs.write(name, _json_lines([_call(name[-7], "m", output)]))
        sources_ = [(logs.home / "projects", claude_code.iter_usage_records)]
        sources_.insert(last == "the other ingester", (logs.home, ingest))
        logs.logs = tuple(sources_)

        for change in None, None, (A, 4), None, (B, None):
            if change is not None:
                name, output = change
                logs.write(name, output and _json_lines([_call(name[-7], "m", output)]))
            logs.take_in()
            ledger.record(sources.scan(logs.logs), logs.full)
            assert ledger.read(logs.incremental) == ledger.read(logs.full)
            given[1] = replace(given[1], output_tokens=given[1].output_tokens + 1)


def _records_of(lines: list[dict]) -> list[UsageRecord]:
    with TemporaryDirectory() as home:
        path = Path(home) / "w" / "a.jsonl"
        path.parent.mkdir()
        path.write_text(_json_lines(lines), encoding="utf-8")
        return [*claude_code.iter_usage_records(Path(home))]


@pytest.mark.parametrize("when", ["listed", "read"])
def test_a_file_deleted_during_a_scan_is_one_that_is_gone(when):
    with _machine() as logs:
        logs.write(A, _json_lines([_call("a", "m", 3)]))
        logs.scan()
        for name in A, B, C:
            logs.write(name, _json_lines([_call(name[-7], "m", 4)]))
        reader, read = claude_code.READER, claude_code._read_file

        def list_and_delete(root):
            files = reader.files(root)
            (logs.home / B).unlink(missing_ok=True)
            return files

        def read_and_delete(path, workspace):
            (logs.home / B).unlink(missing_ok=True)
            return read(path, workspace)

        if when == "listed":
            logs.patch.setitem(
                incremental.READERS,
                claude_code.iter_usage_records,
                replace(reader, files=list_and_delete),
            )
        else:
            logs.patch.setattr(claude_code, "_read_file", read_and_delete)

        logs.scan()

        logs.check()


@pytest.mark.parametrize("last", [3, 4])
def test_a_run_overtaken_by_another_does_not_put_back_what_it_read(last):
    """Two runs at once: the one that listed the files first writes last. The
    file may have grown once more since the other took it in."""
    with _machine() as logs:
        logs.write(A, _json_lines([_call("a", "m", 1)]))
        logs.scan()
        logs.write(A, _json_lines([_call("a", "m", 2)]))
        read_ahead = incremental._Logs.read_ahead

        def overtaken(self):
            read_ahead(self)
            logs.patch.setattr(incremental._Logs, "read_ahead", read_ahead)
            logs.write(A, _json_lines([_call("a", "m", 3)]))
            logs.write(B, _json_lines([_call("b", "n", 1)]))
            logs.take_in()
            if last != 3:
                logs.write(A, _json_lines([_call("a", "m", last)]))

        logs.patch.setattr(incremental._Logs, "read_ahead", overtaken)

        logs.scan()

        logs.check()
        assert [r.output_tokens for r in ledger.read(logs.incremental)] == [last, 1]


ONE_OF_MANY = """
import sys, time
from pathlib import Path
from tokencur import incremental
from tokencur.ingest import claude_code

home, me = Path(sys.argv[1]), sys.argv[2]
logs = ((home / "projects", claude_code.iter_usage_records),)
for i in range(40):
    line = (home / "line").read_text().replace("NAME", f"{me}-{i}")
    for name in me, "shared":
        with open(home / "projects" / "w" / f"{name}.jsonl", "a") as log:
            log.write(line.replace("SESSION", name))
    incremental.take_in(logs, home / "incremental.sqlite3")
"""


def test_several_processes_at_once_leave_what_a_full_scan_does(ledger_of_schema):
    """Hooks, watchers and a person run tokencur at the same time, here from
    the first run after an upgrade on."""
    with _machine() as logs:
        logs.write(A, _json_lines([_call("a", "m", 1)]))
        (logs.home / "line").write_text(
            json.dumps(_call("SESSION", "NAME", 1)) + "\n", encoding="utf-8"
        )
        ledger_of_schema(10).rename(logs.incremental)
        source = str(Path(incremental.__file__).parents[1])
        environment = {**os.environ, "PYTHONPATH": source, "TOKENCUR_CACHE": logs.cache}
        runs = [
            subprocess.Popen(
                [sys.executable, "-c", ONE_OF_MANY, str(logs.home), name],
                env=environment,
                stderr=subprocess.PIPE,
                text=True,
            )
            for name in ("one", "two", "three", "four")
        ]
        said = [run.communicate(timeout=60)[1] for run in runs]

        assert [run.returncode for run in runs] == [0] * 4, said
        assert "".join(said).count("upgraded to schema 11") == 1
        logs.scan()
        logs.check()
        assert len(ledger.read(logs.incremental)) == 1 + 4 * 40


def test_two_versions_sharing_a_ledger_do_not_undo_each_others_work():
    """An installed tokencur and a newer checkout, or an older one's hook."""
    with _machine() as logs:
        logs.write(A, _json_lines([_call("a", "m", 3), _continued("a", "b")]))
        logs.write(B, _json_lines([_call("b", "n", 1), _counters("b", 200)]))
        logs.write(C, _json_lines([_call("c", "o", 1)]))
        logs.scan()
        reads = _reads(logs)
        older, its_name = claude_code.READER, claude_code._workspace

        def names() -> dict[str, str]:
            return {r.session_id: r.workspace for r in ledger.read(logs.incremental)}

        def scan_as_the_older() -> None:
            with pytest.MonkeyPatch.context() as patch:
                patch.setitem(
                    incremental.READERS, claude_code.iter_usage_records, older
                )
                patch.setattr(claude_code, "_workspace", its_name)
                patch.setenv("TOKENCUR_CACHE", logs.cache)
                incremental.take_in(logs.logs, logs.incremental)

        logs.upgrade(read_version=2)  # which names every workspace itself
        logs.scan()
        logs.check()
        reads.clear()

        # The older one takes the newer one's word for what did not change.
        before = logs.incremental.read_bytes()
        scan_as_the_older()
        assert logs.incremental.read_bytes() == before
        assert reads == []

        # What did, it takes in with all it affects; the newer one does that
        # again, and only that.
        logs.write(B, _json_lines([_call("b", "n", 2), _counters("b", 300)]))
        scan_as_the_older()
        assert names() == {"a": "w", "b": "w", "c": "workspace-1"}
        assert reads == ["b.jsonl"]
        reads.clear()
        logs.take_in()
        assert set(names().values()) == {"workspace-1"}
        assert reads == ["b.jsonl"]
        logs.scan()
        logs.check()

        # So with what a file that is gone affected, which nothing marks now.
        logs.write(B, None)
        scan_as_the_older()
        assert names()["a"] == "w"
        logs.take_in()
        assert names()["a"] == "workspace-1"
        logs.scan()
        logs.check()
