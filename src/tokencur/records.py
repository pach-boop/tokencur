"""The record types every layer shares.

An ingester turns one source's log lines into ``UsageRecord`` values;
the ledger stores them; pricing, the FOCUS normalizer, reports and
recommendations read them. The type lives here, not inside any one
ingester, so no layer depends on how a particular agent logs. Billed
charges, subscription fees, CI runs, plan limit hits and usage meter
readings live here for the same reason.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime

#: A prompt over this many tokens pays another price on a model priced by
#: prompt length (Claude Haiku 5.5). The ledger's hourly rollup is split by
#: it, so another threshold needs a migration that adds it up again.
LONG_PROMPT_TOKENS = 100_000


# slots: no per-instance __dict__. A full history is held in memory as
# a list of these; most of its size is the strings themselves.
@dataclass(frozen=True, slots=True)
class UsageRecord:
    """Token usage for one billable model call, before pricing."""

    timestamp: str  # ISO 8601, as logged
    workspace: str  # project directory the session ran in
    session_id: str
    model: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_5m_tokens: int
    cache_write_1h_tokens: int
    #: Which ingester produced the record. Defaults to Claude Code, the
    #: first source, so records built before multi-source support keep
    #: their meaning; every ingester sets it explicitly.
    source: str = "claude-code"
    #: Identity of the usage event across scans, built by each ingester
    #: from raw source fields (see ``tokencur.ingest.identity``). The
    #: ledger deduplicates on (source, record_id).
    record_id: str = ""
    #: Request options that change the call's price, "+"-joined in
    #: alphabetical order: "batch" (Batch API), "fast" (fast mode), "us"
    #: (US-only inference). Empty for a standard call. See
    #: ``tokencur.pricing.MODIFIER_FACTORS``.
    price_modifiers: str = ""
    #: The directory the agent was working in when it made the call, as
    #: logged (an absolute path), or "" when the log does not say. It
    #: attributes usage to a repository (see ``tokencur.outcomes``); it is
    #: kept in the local ledger only, never exported or published.
    cwd: str = ""

    @property
    def date(self) -> str:
        """UTC calendar day of the call, as logged (``YYYY-MM-DD``)."""
        return self.timestamp[:10]

    @property
    def calls(self) -> int:
        """How many model calls this is: one (see ``UsageSum``)."""
        return 1

    @property
    def prompt_tokens(self) -> int:
        """The call's prompt length: every input token, cache reads and
        writes included, which is what a price by prompt length counts."""
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_5m_tokens
            + self.cache_write_1h_tokens
        )


@dataclass(frozen=True, slots=True)
class UsageSum(UsageRecord):
    """Calls of one hour, or a part of it, that pay the same price, added
    up: alike in source, model, request options and side of the long-prompt
    threshold.

    Rates move by the day at most, so the sum costs what its calls cost
    one by one, and it is priced as if it were one. Its timestamp is where
    that time begins, "" when the calls are undated; it names no session,
    workspace or directory.
    """

    calls: int = 0
    long_prompt: bool = False

    @property
    def prompt_tokens(self) -> int:
        """A length on the side of ``LONG_PROMPT_TOKENS`` where each of the
        calls is, which is all a price asks: the sum of theirs says nothing."""
        return LONG_PROMPT_TOKENS + 1 if self.long_prompt else 0


@dataclass(frozen=True, slots=True)
class BilledCharge:
    """Money a provider billed for one resource over one period.

    A UsageRecord is valued by tokencur at list price (showback); a charge
    is what the provider actually took: real outlay, never mixed with
    showback (see ADR 0009).
    """

    source: str  # the ingester, e.g. "runpod"
    record_id: str  # identity within the source, stable across imports
    period_start: str  # ISO 8601 UTC, inclusive
    period_end: str  # ISO 8601 UTC, exclusive
    provider: str  # FOCUS ProviderName
    service: str  # FOCUS ServiceName
    resource_id: str  # what was billed, e.g. a pod id
    resource_type: str  # FOCUS ResourceType, e.g. "GPU pod"
    quantity: float  # usage billed, in `unit`
    unit: str  # FOCUS ConsumedUnit: "Hours", or "GB" when only disk was billed
    amount_usd: float  # what was billed
    detail: str = ""  # a note for people, e.g. "50 GB disk"
    list_usd: float | None = None  # at list price, when the bill states it
    # The bill gave no usage: `quantity` is the period's length in hours,
    # which FOCUS needs on a usage row, not usage measured (ADR 0018).
    quantity_stated: bool = False


@dataclass(frozen=True, slots=True)
class SubscriptionFee:
    """One billing cycle of a flat-fee plan, as the user declared it.

    It is billed whole, whatever the agent did in the cycle, and it covers
    every call the agent made in it (see ``tokencur.fees`` and ADR 0027).
    """

    source: str  # the usage it covers, as in UsageRecord.source
    start: date  # first UTC day of the cycle
    end: date  # first UTC day after it
    amount_usd: float
    unused: bool = False  # the cycle ended with no usage to carry the fee


@dataclass(frozen=True, slots=True)
class CIRun:
    """One attempt of a CI run, as the forge listed it: which code it
    tested and how that went (see ADR 0013).

    ``tree`` is the git tree hash of the commit the run checked out. It
    names the code itself, so a change still matches the run that tested
    it after a rebase gave the change a new commit hash.
    """

    repo: str  # owner/name on the forge
    workflow: str  # the workflow named at capture, e.g. "ci.yml"
    run_id: int
    attempt: int  # 1 for the first run, 2 and up for re-runs
    event: str  # what started it, e.g. "push", "pull_request"
    status: str  # e.g. "completed", "in_progress"
    conclusion: str  # e.g. "success", "failure"; "" while it runs
    head_sha: str  # the commit it checked out
    tree: str  # that commit's tree hash
    created_at: str  # ISO 8601 UTC
    updated_at: str  # ISO 8601 UTC
    captured_at: str  # when the capture listing it was made, ISO 8601 UTC


@dataclass(frozen=True, slots=True)
class LimitHit:
    """A subscription usage limit that turned a request away, as the agent
    logged it: which limit, and when it resets (see ADR 0014).

    Claude Code logs these as structured metadata next to the notice it
    shows; tokencur reads that metadata and never the notice's text.
    """

    source: str  # the ingester, e.g. "claude-code"
    record_id: str  # identity within the source, stable across scans
    timestamp: str  # when the request was turned away, ISO 8601 UTC
    session_id: str
    kind: str  # the limit, as logged: "five_hour", "seven_day", ...
    resets_at: str  # when that limit resets, ISO 8601 UTC


@dataclass(frozen=True, slots=True)
class MeterReading:
    """How much of one plan limit the provider says is used, as an agent
    last fetched it: Claude Code's own usage meter (``/usage``; ADR 0015)."""

    source: str  # the agent that fetched it, e.g. "claude-code"
    kind: str  # the limit: "five_hour", "seven_day", or "seven_day:<model>"
    fetched_at: str  # when the agent fetched it, ISO 8601 UTC
    percent: float  # share of the limit used, 0-100
    resets_at: str  # when that limit resets, ISO 8601 UTC


def parse_timestamp(timestamp: str) -> datetime | None:
    """A logged timestamp as an aware UTC datetime; None if missing or malformed.

    None means *undated*: callers surface it and never substitute a date,
    the same way unpriced usage is never valued at $0.
    """
    if not timestamp:
        return None
    try:
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):  # OverflowError: year 1 or 9999, in UTC
        return None


def in_period(
    records: Iterable, since: date | None, until: date | None, when=None
) -> list:
    """Records whose UTC day is in ``[since, until)``; either bound optional.

    Billing convention: ``until`` is the first day *not* included. With a
    bound set, undated records are left out, since no period can hold
    them; with no bounds, every record is kept, undated ones included.
    ``when`` picks the timestamp (default ``record.timestamp``; a billed
    charge uses its ``period_start``).
    """
    if since is None and until is None:
        return list(records)
    when = when or (lambda record: record.timestamp)
    kept = []
    for record in records:
        moment = parse_timestamp(when(record))
        if moment is None:
            continue
        day = moment.date()
        if (since is None or day >= since) and (until is None or day < until):
            kept.append(record)
    return kept
