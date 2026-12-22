"""The scan cache: a rescan reads only the files that changed (ADR 0019)."""

import json
import os
import sqlite3
import time
from contextlib import closing
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from tokencur.ingest import cache, claude_code, codex
from tokencur.ingest.stats import ScanStats

HOUR_AGO = time.time() - 3600
SECRET = "words a person typed"


def _line(**fields) -> str:
    return json.dumps(fields) + "\n"


def _transcript(session: str, request: str, output: int) -> str:
    return "".join(
        [
            _line(
                type="user",
                sessionId=session,
                timestamp="2026-11-17T10:00:00.000Z",
                message={"role": "user", "content": SECRET},
            ),
            _line(
                type="assistant",
                sessionId=session,
                requestId=request,
                timestamp="2026-11-17T10:00:01.000Z",
                cwd="/work",
                message={
                    "id": f"msg_{request}",
                    "model": "claude-opus-4-8",
                    "stop_reason": "end_turn",
                    "content": [{"type": "text", "text": SECRET}],
                    "usage": {"input_tokens": 100, "output_tokens": output},
                },
            ),
            _line(
                type="assistant",
                sessionId=session,
                requestId=f"{request}_limit",
                timestamp="2026-11-17T10:00:02.000Z",
                error="rate_limit",
                message={"id": f"msg_{request}_limit", "model": "<synthetic>"},
                quotaLimits={
                    "rateLimitType": "five_hour",
                    "status": "rejected",
                    "resetsAt": 1795000000,
                },
            ),
            _line(
                type="cost-state",
                sessionId=session,
                startTime=1794996000000,
                modelUsage={"claude-opus-4-8": {"costUSD": 0.5, "outputTokens": 900}},
            ),
        ]
    )


def _write(path, content: str, mtime: float = HOUR_AGO) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.utime(path, (mtime, mtime))


@pytest.fixture
def logs(tmp_path):
    root = tmp_path / "projects"
    _write(root / "ws" / "a.jsonl", _transcript("a", "req_1", 10))
    _write(root / "ws" / "b.jsonl", _transcript("b", "req_2", 20))
    return root


@pytest.fixture
def reads(monkeypatch):
    """The transcripts read in full, in order."""
    read, seen = claude_code._read_file, []

    def spy(path, workspace):
        seen.append(path.name)
        return read(path, workspace)

    monkeypatch.setattr(claude_code, "_read_file", spy)
    return seen


def _records(root):
    return list(claude_code.iter_usage_records(root))


def _scan(root):
    stats = ScanStats()
    records = list(claude_code.iter_usage_records(root, stats))
    stubs = claude_code.limit_stubs(root)
    return records, asdict(stats), claude_code.session_counters(root), stubs


def test_an_unchanged_file_is_not_read_again(logs, reads):
    first = _scan(logs)
    assert reads == ["a.jsonl", "b.jsonl"]
    assert _scan(logs) == first
    assert reads == ["a.jsonl", "b.jsonl"]  # every part came from the cache


def test_the_cache_gives_what_reading_the_files_gives(logs, monkeypatch):
    cached = _scan(logs)  # filled
    assert _scan(logs) == cached  # from the cache
    monkeypatch.setenv("TOKENCUR_CACHE", "off")
    records, stats, counters, stubs = _scan(logs)
    assert (records, stats, counters, stubs) == cached
    assert [r.output_tokens for r in records] == [10, 20]
    assert counters.prompts == {"a": 1, "b": 1}
    assert len(stubs.hits) == 2 and stubs.stubs == 2


def test_a_grown_file_is_read_again(logs, reads):
    _scan(logs)
    path = logs / "ws" / "b.jsonl"
    _write(path, path.read_text(encoding="utf-8") + _transcript("b", "req_3", 30))
    records, *_ = _scan(logs)
    assert reads == ["a.jsonl", "b.jsonl", "b.jsonl"]
    assert [r.record_id for r in records] == [
        "req_1:msg_req_1",
        "req_2:msg_req_2",
        "req_3:msg_req_3",
    ]


def test_a_file_written_just_now_is_not_kept(logs, reads):
    _write(logs / "ws" / "b.jsonl", _transcript("b", "req_2", 20), mtime=time.time())
    _records(logs)
    _records(logs)
    assert reads.count("a.jsonl") == 1
    assert reads.count("b.jsonl") == 2  # same size, maybe the same clock tick


def test_a_deleted_file_is_forgotten(logs, tmp_path):
    _scan(logs)
    (logs / "ws" / "a.jsonl").unlink()
    records, *_ = _scan(logs)
    assert [r.session_id for r in records] == ["b"]
    assert _in_cache("SELECT path FROM parts") == [(str(logs / "ws" / "b.jsonl"),)]


def _use(monkeypatch, module, version: int) -> None:
    """Go on as the tokencur whose reader of these logs is ``version``."""
    reader = replace(module.READER, read_version=version)
    monkeypatch.setattr(module, "READER", reader)


def _in_cache(sql: str, *values) -> list[tuple]:
    with closing(sqlite3.connect(os.environ["TOKENCUR_CACHE"])) as conn, conn:
        return conn.execute(sql, values).fetchall()


def test_a_long_read_keeps_what_it_has_as_it_goes(logs, monkeypatch):
    """A hook's timeout kills it halfway: the next run goes on from there."""
    monkeypatch.setattr(cache, "_SAVE_EVERY_S", 0)
    read, kept = claude_code._read_file, []

    def spy(path, workspace):
        kept.append(_in_cache("SELECT COUNT(*) FROM parts")[0][0])
        return read(path, workspace)

    monkeypatch.setattr(claude_code, "_read_file", spy)

    _scan(logs)

    assert kept == [0, 1]


def test_a_new_version_of_the_reader_reads_every_file(logs, reads, monkeypatch):
    _scan(logs)
    _use(monkeypatch, claude_code, 2)
    _scan(logs)
    assert reads == ["a.jsonl", "b.jsonl"] * 2


def test_two_versions_side_by_side_do_not_discard_each_others_parts(
    logs, reads, monkeypatch
):
    """An installed tokencur and a checkout, or a hook of the older one."""
    for version in 1, 2, 1, 2, 1:
        _use(monkeypatch, claude_code, version)
        _scan(logs)
    assert reads == ["a.jsonl", "b.jsonl"] * 2  # once for each


def test_a_version_that_no_longer_runs_is_forgotten(logs, reads, monkeypatch):
    _scan(logs)
    _in_cache("UPDATE readers SET used_on = '2026-01-01'")
    _use(monkeypatch, claude_code, 2)
    _scan(logs)
    assert _in_cache("SELECT DISTINCT reader FROM parts") == [("claude-code 2",)]
    assert _in_cache("SELECT reader FROM readers") == [("claude-code 2",)]


OLD_KEY = min(claude_code.READER.first_keys)


def _run_before_0_19(logs, key: str = OLD_KEY) -> None:
    """Leave the cache as tokencur 0.18 and older do after reading ``logs``."""
    _in_cache("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    _in_cache(
        "CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, size INTEGER,"
        " mtime_ns INTEGER, part TEXT)"
    )
    _in_cache("INSERT OR REPLACE INTO meta VALUES (?, ?)", f"code:{logs}", key)
    for path in logs.rglob("*.jsonl"):
        stat, part = path.stat(), claude_code.READER.read(logs, path)
        kept = str(path), stat.st_size, stat.st_mtime_ns, json.dumps(part.to_json())
        _in_cache("INSERT OR REPLACE INTO files VALUES (?, ?, ?, ?)", *kept)


def test_an_upgrade_from_before_0_19_starts_with_what_it_had_read(logs, reads):
    _run_before_0_19(logs)
    reads.clear()
    records, *_ = _scan(logs)
    assert [r.output_tokens for r in records] == [10, 20]
    assert reads == []


def test_the_parts_of_code_that_gave_others_are_read_again(logs, reads):
    _run_before_0_19(logs, key="0.16's")
    reads.clear()
    _scan(logs)
    assert reads == ["a.jsonl", "b.jsonl"]


def _tables() -> set[str]:
    found = _in_cache("SELECT name FROM sqlite_master WHERE type = 'table'")
    return {name for (name,) in found}


def test_what_older_code_keeps_goes_once_it_no_longer_runs(logs):
    _run_before_0_19(logs)
    _scan(logs)
    assert {"files", "meta"} <= _tables()  # it may still run: a hook, say
    _in_cache(
        "UPDATE readers SET used_on = '2026-01-01' WHERE reader LIKE '%before 0.19%'"
    )
    _in_cache(
        "UPDATE readers SET used_on = '2026-01-02' WHERE reader NOT LIKE '%before 0.19%'"
    )
    _write(logs / "ws" / "c.jsonl", _transcript("c", "req_3", 30))
    _run_before_0_19(logs)  # and it did
    _scan(logs)
    assert {"files", "meta"} <= _tables()
    _in_cache("UPDATE readers SET used_on = '2026-01-01'")
    _scan(logs)
    assert not {"files", "meta"} & _tables()
    assert len(_in_cache("SELECT 1 FROM parts")) == 3


def test_the_cache_keeps_no_message_content(logs):
    _scan(logs)
    kept = Path(os.environ["TOKENCUR_CACHE"]).read_bytes()
    assert b"msg_req_1" in kept  # it holds the parts...
    assert SECRET.encode() not in kept  # ...and no text


def test_off_turns_the_cache_off(logs, reads, monkeypatch, tmp_path):
    monkeypatch.setenv("TOKENCUR_CACHE", "off")
    _records(logs)
    _records(logs)
    assert reads == ["a.jsonl", "b.jsonl"] * 2
    assert not list(tmp_path.glob("**/*.sqlite3"))


def test_an_unreadable_cache_only_means_a_full_read(
    logs, reads, tmp_path, monkeypatch, capsys
):
    broken = tmp_path / "broken.sqlite3"
    broken.write_text("not a database", encoding="utf-8")
    monkeypatch.setenv("TOKENCUR_CACHE", str(broken))
    records, *_ = _scan(logs)
    assert [r.session_id for r in records] == ["a", "b"]
    assert "scan cache" in capsys.readouterr().err


def _rollout(session: str, calls: list[tuple[str, int]]) -> str:
    """A Codex rollout: ``calls`` are (timestamp, output tokens), each
    moving the session's running total."""
    lines = [
        _line(
            type="session_meta",
            payload={"id": session, "cwd": "/work", "cli_version": "0.80.0"},
        )
    ]
    total = 0
    for timestamp, output in calls:
        total += output
        usage = {"input_tokens": 100, "cached_input_tokens": 40}
        lines.append(
            _line(
                type="event_msg",
                timestamp=timestamp,
                payload={
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {**usage, "output_tokens": output},
                        "total_token_usage": {**usage, "output_tokens": total},
                    },
                },
            )
        )
    return "".join(lines)


@pytest.fixture
def rollouts(tmp_path):
    """An original session and a fork that copies its call, then makes one."""
    root = tmp_path / "sessions"
    first = ("2026-11-17T10:00:00.000Z", 10)
    _write(root / "2026/11/17/rollout-a.jsonl", _rollout("a", [first]))
    _write(
        root / "2026/11/18/rollout-b.jsonl",
        _rollout("b", [first, ("2026-11-18T10:00:00.000Z", 20)]),
    )
    return root


@pytest.fixture
def rollout_reads(monkeypatch):
    """The rollouts read in full, in order."""
    read, seen = codex._read_file, []

    def spy(path):
        seen.append(path.name)
        return read(path)

    monkeypatch.setattr(codex, "_read_file", spy)
    return seen


def _codex_scan(root):
    stats = ScanStats()
    records = list(codex.iter_usage_records(root, stats))
    return records, stats


def test_an_unchanged_rollout_is_not_read_again(rollouts, rollout_reads):
    first = _codex_scan(rollouts)
    assert _codex_scan(rollouts) == first
    assert rollout_reads == ["rollout-a.jsonl", "rollout-b.jsonl"]


def test_the_cache_gives_what_reading_the_rollouts_gives(rollouts, monkeypatch):
    _codex_scan(rollouts)  # filled
    cached = _codex_scan(rollouts)
    monkeypatch.setenv("TOKENCUR_CACHE", "off")
    records, stats = _codex_scan(rollouts)
    assert (records, stats) == cached
    # The fork's copy of the first call is counted once, as in a full read.
    assert [(r.session_id, r.output_tokens) for r in records] == [("a", 10), ("b", 20)]
    assert stats.files == 2 and stats.versions == {"0.80.0": 2}


def test_a_grown_rollout_is_read_again(rollouts, rollout_reads):
    _codex_scan(rollouts)
    path = rollouts / "2026/11/17/rollout-a.jsonl"
    _write(
        path,
        _rollout(
            "a", [("2026-11-17T10:00:00.000Z", 10), ("2026-11-17T11:00:00.000Z", 5)]
        ),
    )
    records, _ = _codex_scan(rollouts)
    assert rollout_reads == ["rollout-a.jsonl", "rollout-b.jsonl", "rollout-a.jsonl"]
    assert [r.output_tokens for r in records] == [10, 5, 20]


def test_each_source_keeps_its_own_part_of_the_cache(
    logs, rollouts, reads, rollout_reads, monkeypatch
):
    _scan(logs)
    _codex_scan(rollouts)
    _scan(logs)
    _codex_scan(rollouts)
    assert reads == ["a.jsonl", "b.jsonl"]
    assert rollout_reads == ["rollout-a.jsonl", "rollout-b.jsonl"]
    # Another version of one source's reader reads only its files again.
    _use(monkeypatch, codex, codex.READER.read_version + 1)
    _codex_scan(rollouts)
    _scan(logs)
    assert rollout_reads == ["rollout-a.jsonl", "rollout-b.jsonl"] * 2
    assert reads == ["a.jsonl", "b.jsonl"]
