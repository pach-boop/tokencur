"""Reproducible throughput benchmark on synthetic logs.

Usage:
    python scripts/benchmark.py [--messages N] [--files F]

Writes N synthetic Claude Code messages (usage metadata only, no
content) across F session files in a temporary directory, then times
each stage of the real pipeline on them: the first run, which reads every
log; a run with nothing new and one after a session grew, which is what
every later run is; the plan limits and the report from the ledger's sums
by hour; and what needs every call, the ledger read and the FOCUS export.
Each stage runs in a process of its own, as a command does, so the peak
memory in its row is its own. Never touches the real logs, ledger or scan
cache.
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import platform
import random
import sys
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from tokencur import incremental, ledger, limits
from tokencur.export import export_csv
from tokencur.ingest import claude_code
from tokencur.report import summarize

MODELS = ("claude-opus-5-5", "claude-fable-5-1", "claude-sonnet-5", "claude-haiku-4-5")
NOW = datetime(2026, 9, 28, 18, tzinfo=UTC)  # in the last days of the logs below
LEDGER = "ledger.sqlite3"


def message(rng: random.Random, f: int, m: int) -> str:
    """The line of one model call, shaped like a real transcript's."""
    request = f"req_{f:05d}_{m:06d}"
    entry = {
        "type": "assistant",
        "sessionId": f"session-{f:05d}",
        "requestId": request,
        "timestamp": f"2026-{1 + f % 9:02d}-{1 + m % 28:02d}T"
        f"{m % 24:02d}:{m % 60:02d}:{m % 59:02d}.000Z",
        "message": {
            "id": f"msg_{request}",
            "model": MODELS[m % len(MODELS)],
            "content": [{"type": "text", "text": "[redacted]"}],
            "usage": {
                "input_tokens": rng.randint(1, 50),
                "output_tokens": rng.randint(1, 4_000),
                "cache_read_input_tokens": rng.randint(0, 900_000),
                "cache_creation_input_tokens": rng.randint(0, 20_000),
            },
        },
    }
    return json.dumps(entry) + "\n"


def session(root: Path, f: int) -> Path:
    return root / f"workspace-{f % 20:02d}" / f"session-{f:05d}.jsonl"


def write_logs(root: Path, messages: int, files: int) -> int:
    """Synthetic sessions; returns bytes written."""
    rng = random.Random(20261002)  # same logs on every run
    per_file = max(1, messages // files)
    written = 0
    for f in range(files):
        count = per_file if f < files - 1 else messages - per_file * (files - 1)
        text = "".join(message(rng, f, m) for m in range(count))
        path = session(root, f)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        # As left some time ago: a file just written is read again (ADR 0019).
        os.utime(path, (time.time() - 3600,) * 2)
        written += len(text.encode("utf-8"))
    return written


def peak_memory_mb() -> float | None:
    try:
        import resource
    except ImportError:  # Windows
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024) if sys.platform == "darwin" else peak / 1024


def scan(tmp: Path) -> str:
    logs = [(tmp / "logs", claude_code.iter_usage_records)]
    taken = incremental.take_in(logs, tmp / LEDGER)
    return f"{taken.added:,} new of {taken.calls:,} calls"


def plan_limits(tmp: Path) -> str:
    with closing(ledger.connect(tmp / LEDGER)) as conn:
        result = limits.limits(limits.LedgerUsage(conn), [], None, NOW)
    return f"${result.pace_per_day:,.0f} a day"


def report(tmp: Path) -> str:
    text = summarize(ledger.read_hourly(tmp / LEDGER))
    return text.splitlines()[0].split(",")[0]


def every_call(tmp: Path) -> str:
    calls = ledger.read(tmp / LEDGER)
    return f"{len(calls):,} calls, {megabytes(tmp / LEDGER)} file"


def focus_export(tmp: Path) -> str:
    rows = export_csv(ledger.read(tmp / LEDGER), tmp / "focus.csv")
    return f"{rows:,} rows, {megabytes(tmp / 'focus.csv')}"


def megabytes(path: Path) -> str:
    return f"{path.stat().st_size / 1e6:,.0f} MB"


Stage = Callable[[Path], str]


def measured(stage: Stage, tmp: Path) -> tuple[float, float | None, str]:
    start = time.perf_counter()
    result = stage(tmp)
    return time.perf_counter() - start, peak_memory_mb(), result


def alone(stage: Stage, tmp: Path) -> tuple[float, float | None, str]:
    """``stage`` in a new process: how long it took, without the start of
    Python, the most memory it held and what it said."""
    spawn = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(max_workers=1, mp_context=spawn) as process:
        return process.submit(measured, stage, tmp).result()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--messages", type=int, default=100_000)
    parser.add_argument("--files", type=int, default=500)
    args = parser.parse_args()
    print(
        f"tokencur benchmark — {args.messages:,} messages, Python {platform.python_version()}, "
        f"{platform.machine()} {platform.system()}"
    )
    with tempfile.TemporaryDirectory() as name:
        tmp = Path(name)
        os.environ["TOKENCUR_CACHE"] = str(tmp / "scan-cache.sqlite3")
        size = write_logs(tmp / "logs", args.messages, args.files)

        def show(title: str, stage: Stage) -> None:
            seconds, peak, result = alone(stage, tmp)
            memory = "n/a" if peak is None else f"{peak:,.0f} MB"
            print(f"  {title:<28}{seconds:>8.2f} s  {memory:>9} peak   {result}")

        show(f"first run, reads {size / 1e6:,.0f} MB", scan)
        show("run, nothing new", scan)
        with open(session(tmp / "logs", 0), "a", encoding="utf-8") as log:
            log.write(message(random.Random(1), 0, args.messages))
        show("run, a session grew", scan)
        show("plan limits", plan_limits)
        show("report", report)
        show("ledger read, every call", every_call)
        show("FOCUS export, with its read", focus_export)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
