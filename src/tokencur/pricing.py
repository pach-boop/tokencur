"""Rate cards and cost computation.

Prices are USD per million tokens (MTok) at public API list rates.
Subscription usage (e.g. Claude Code plans) is not billed per token, so
costs computed here are *API-equivalent list costs* — the standard
showback approach: what this usage would cost at published rates.

Two layers, curated first:

1. ``RATE_CARD`` — the hand-maintained Anthropic card (dated, sourced):
   every model on Anthropic's pricing page as of ``AS_OF``. Writes cost
   1.25x the input rate (5-minute TTL) or 2x (1-hour TTL); reads 0.1x,
   except where the page says otherwise (Opus and Sonnet 5.5 and 5.6,
   Fable 5.1 and 5.2). Haiku 5.5 has a second set of rates for prompts
   over 100,000 tokens.
2. A vendored snapshot of the community-maintained LiteLLM price
   database (see ``scripts/update_pricing_snapshot.py``) as fallback,
   which extends coverage to OpenAI/Gemini and future models. Cache
   rates come from its explicit per-model fields because multipliers
   differ across providers (e.g. OpenAI cache reads are 0.5x).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import date
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import NamedTuple

from tokencur import __version__
from tokencur.records import LONG_PROMPT_TOKENS, UsageRecord, parse_timestamp

AS_OF = "2026-12-21"
SOURCE = "https://platform.claude.com/docs/en/about-claude/pricing"


@dataclass(frozen=True)
class ModelRates:
    """USD per MTok for each billable token type of one model."""

    input: float
    output: float
    cache_read: float
    cache_write_5m: float
    cache_write_1h: float
    #: What every token of a call costs instead when its prompt is over
    #: LONG_PROMPT_TOKENS, on a model priced by prompt length. None on
    #: every other model: one price, whatever the length.
    long_prompt: ModelRates | None = None

    @property
    def written_5m(self) -> float:
        """What a token written to the cache costs. On a model with no price
        for that it is an input token like any other, as on OpenAI's before
        GPT-5.6 and on Kimi's before K3: never $0 (ADR 0002)."""
        return self.cache_write_5m or self.input

    @property
    def written_1h(self) -> float:
        """The same for a token kept the longer time."""
        return self.cache_write_1h or self.input

    def at_length(self, long_prompt: bool) -> ModelRates:
        """The one set of rates a call pays, by whether its prompt is long."""
        if self.long_prompt is None:
            return self
        return self.long_prompt if long_prompt else replace(self, long_prompt=None)


def _anthropic_rates(
    input: float,
    output: float,
    read: float = 0.10,
    long_prompt: ModelRates | None = None,
) -> ModelRates:
    """Anthropic's published cache multipliers over the input rate."""
    return ModelRates(
        input=input,
        output=output,
        cache_read=input * read,
        cache_write_5m=input * 1.25,
        cache_write_1h=input * 2.00,
        long_prompt=long_prompt,
    )


RATE_CARD: dict[str, ModelRates] = {
    # Anthropic's pricing page on 2026-12-21 (SOURCE), top to bottom.
    # Cache hits cost 0.025x input on Fable 5.2 / Mythos 5.2 ($0.20)
    # and Fable 5.1 / Mythos 5.1 ($0.25), and 0.05x on Opus 5.6 and 5.5
    # ($0.20) and Sonnet 5.6 and 5.5 ($0.10; 5.5 since 2026-10-07); every
    # other model uses 0.1x.
    "claude-fable-5-2": _anthropic_rates(8.00, 40.00, read=0.025),
    "claude-mythos-5-2": _anthropic_rates(8.00, 40.00, read=0.025),
    "claude-fable-5-1": _anthropic_rates(10.00, 50.00, read=0.025),
    "claude-mythos-5-1": _anthropic_rates(10.00, 50.00, read=0.025),
    "claude-fable-5": _anthropic_rates(10.00, 50.00),
    "claude-mythos-5": _anthropic_rates(10.00, 50.00),
    "claude-opus-5-6": _anthropic_rates(4.00, 20.00, read=0.05),
    "claude-opus-5-5": _anthropic_rates(4.00, 20.00, read=0.05),
    "claude-opus-5": _anthropic_rates(5.00, 25.00),
    "claude-opus-4-8": _anthropic_rates(5.00, 25.00),
    "claude-opus-4-7": _anthropic_rates(5.00, 25.00),
    "claude-opus-4-6": _anthropic_rates(5.00, 25.00),
    "claude-opus-4-5": _anthropic_rates(5.00, 25.00),
    "claude-opus-4-1": _anthropic_rates(15.00, 75.00),
    "claude-sonnet-5-6": _anthropic_rates(2.00, 10.00, read=0.05),
    "claude-sonnet-5-5": _anthropic_rates(2.00, 10.00, read=0.05),
    # Launched at $2/$10 as an introductory price through 2026-08-31;
    # Anthropic made it the standard price and cancelled the scheduled
    # rise to $3/$15. (This card had valued Sonnet 5 at $3/$15: see
    # RATE_CARD_CORRECTIONS.)
    "claude-sonnet-5": _anthropic_rates(2.00, 10.00),
    "claude-sonnet-4-6": _anthropic_rates(3.00, 15.00),
    "claude-sonnet-4-5": _anthropic_rates(3.00, 15.00),
    # Priced by prompt length: "a request whose prompt is over 100,000
    # tokens pays higher prices", all input tokens counted, cache reads
    # and writes included, and the whole request at the higher price
    # (5x). The community snapshot holds only the lower one.
    "claude-haiku-5-5": _anthropic_rates(
        0.10, 0.50, long_prompt=_anthropic_rates(0.50, 2.50)
    ),
    "claude-haiku-4-5": _anthropic_rates(1.00, 5.00),
    # Retired models, keyed the way rates_for() resolves their dated ids
    # (claude-opus-4-20250514 -> claude-opus-4), so old logs stay priced.
    "claude-opus-4": _anthropic_rates(15.00, 75.00),
    "claude-sonnet-4": _anthropic_rates(3.00, 15.00),
    "claude-3-5-haiku": _anthropic_rates(0.80, 4.00),
    # Proxy rate (documented estimation, 2026-07-08): Kimi Code's
    # coding-plan alias has no published per-token price. Valued at
    # kimi-k2.6 list rates — the nearest published generation — so real
    # usage surfaces in showback instead of reading as $0. Moonshot's
    # automatic caching bills reads only (no write premium). Replace
    # with the official rate if Moonshot publishes one.
    "kimi-k2.7-code-highspeed": ModelRates(
        input=0.95,
        output=4.00,
        cache_read=0.16,
        cache_write_5m=0.0,
        cache_write_1h=0.0,
    ),
}

#: Card entries without a published price of their own, and the model
#: whose list rates stand in. They count in every total (ADR 0002), so
#: the price page and the report have to say what they are.
RATE_CARD_PROXIES = {"kimi-k2.7-code-highspeed": "kimi-k2.6"}

#: Rates the curated card held before a price move, per model, oldest
#: first: ``(until, rates)`` where ``until`` is the first day (UTC,
#: ``YYYY-MM-DD``) the next rate applied. When Anthropic moves a curated
#: price, the old rate comes here, never away: tests/test_rate_history.py
#: fails on a curated rate that leaves the card any other way (ADR 0011).
RATE_CARD_HISTORY: dict[str, tuple[tuple[str, ModelRates], ...]] = {
    # Release notes, 2026-10-07: cache reads on Sonnet 5.5 went from
    # $0.20 to $0.10 per MTok (0.1x to 0.05x input); nothing else moved.
    "claude-sonnet-5-5": (("2026-10-07", _anthropic_rates(2.00, 10.00)),),
}

#: Curated rates found wrong after they were published, per model: the
#: day the card was corrected, the (input, output) rates it wrongly held,
#: and why. A correction is not a price move, because the wrong rate
#: never applied: it stays out of RATE_CARD_HISTORY and is disclosed
#: here and in the changelog instead.
RATE_CARD_CORRECTIONS: dict[str, tuple[str, tuple[float, float], str]] = {
    "claude-sonnet-5": (
        "2026-10-02",
        (3.00, 15.00),
        "the card used a scheduled rise Anthropic cancelled; the $2/$10 "
        "launch price became the standard price",
    ),
}

_DATE_SUFFIX = re.compile(r"-20\d{6}$")
_PER_TOKEN_TO_MTOK = 1_000_000

History = tuple[tuple[str, ModelRates], ...]


def _from_entry(entry: dict) -> ModelRates:
    """Snapshot fields (USD per token) as rates per MTok.

    A missing cache field means the source doesn't price that dimension;
    the 1h write rate falls back to the 5m rate when absent (slight,
    documented underestimate — mirrors the ingest-side assumption).
    """
    write_5m = entry.get("cache_creation_input_token_cost", 0.0)
    return ModelRates(
        input=entry["input_cost_per_token"] * _PER_TOKEN_TO_MTOK,
        output=entry["output_cost_per_token"] * _PER_TOKEN_TO_MTOK,
        cache_read=entry.get("cache_read_input_token_cost", 0.0) * _PER_TOKEN_TO_MTOK,
        cache_write_5m=write_5m * _PER_TOKEN_TO_MTOK,
        cache_write_1h=entry.get("cache_creation_input_token_cost_above_1hr", write_5m)
        * _PER_TOKEN_TO_MTOK,
    )


_SNAPSHOT_FILE = "pricing_data/litellm_snapshot.json"


@lru_cache(maxsize=1)
def _snapshot() -> tuple[dict[str, ModelRates], dict[str, History]]:
    """Current rates and rate history from the vendored LiteLLM snapshot."""
    path = resources.files("tokencur").joinpath(_SNAPSHOT_FILE)
    return parse_snapshot(json.loads(path.read_text(encoding="utf-8"))["models"])


@dataclass(frozen=True)
class Provenance:
    """What a figure was computed with, so anyone can reproduce it: the
    tokencur version, the curated card's date, and the pricing snapshot
    by fetch date and SHA-256. Each release publishes and attests that
    same snapshot file, so the hash names data anyone can download."""

    tokencur: str
    curated_card: str
    snapshot_fetched: str
    snapshot_models: int
    snapshot_sha256: str

    def __str__(self) -> str:
        return (
            f"tokencur {self.tokencur}, curated card {self.curated_card}, "
            f"pricing snapshot {self.snapshot_sha256[:12]} "
            f"(fetched {self.snapshot_fetched})"
        )


@lru_cache(maxsize=1)
def provenance() -> Provenance:
    """The provenance of every figure this tokencur computes."""
    raw = resources.files("tokencur").joinpath(_SNAPSHOT_FILE).read_bytes()
    data = json.loads(raw)
    return Provenance(
        tokencur=__version__,
        curated_card=AS_OF,
        snapshot_fetched=data.get("_meta", {}).get("fetched", "unknown"),
        snapshot_models=len(data.get("models", {})),
        snapshot_sha256=hashlib.sha256(raw).hexdigest(),
    )


def parse_snapshot(
    models: dict[str, dict],
) -> tuple[dict[str, ModelRates], dict[str, History]]:
    """A snapshot's ``models`` as current rates and rate history."""
    rates = {name: _from_entry(entry) for name, entry in models.items()}
    history = {
        name: tuple((item["until"], _from_entry(item)) for item in entry["history"])
        for name, entry in models.items()
        if entry.get("history")
    }
    return rates, history


def _snapshot_rates() -> dict[str, ModelRates]:
    """Current rates from the vendored LiteLLM snapshot (per MTok)."""
    return _snapshot()[0]


@lru_cache(maxsize=8192)
def rates_for(model: str, on: date | None = None) -> ModelRates | None:
    """Resolve a model id to its rates; None if the model is unpriced.

    Vendor prefixes (``moonshot-ai/kimi-k2``) are stripped, matching
    how snapshot keys are stored. Dated ids
    (``claude-haiku-4-5-20251001``) resolve to their alias, falling
    back to the exact id — snapshot keys themselves can be dated. The
    curated card wins over the community snapshot. Unknown models
    return None so callers can surface unpriced usage instead of
    silently valuing it at zero.

    ``on`` asks for the rate in force on that UTC day (point-in-time
    list price): a model whose price moved is valued at the rate it had
    then. Without ``on``, or for a model with no recorded move, the
    current rate.
    """
    bare = model.split("/")[-1]
    base = _alias(model)
    if base in RATE_CARD:
        return _in_force(RATE_CARD[base], RATE_CARD_HISTORY.get(base, ()), on)
    rates, history = _snapshot()
    for key in (base, bare):
        if key in rates:
            return _in_force(rates[key], history.get(key, ()), on)
    return None


def _alias(model: str) -> str:
    """A model id without its vendor prefix and its date, as the curated
    card names it."""
    return _DATE_SUFFIX.sub("", model.split("/")[-1])


def proxy_for(model: str) -> str:
    """The model whose list rates stand in for one the card holds without
    a published price; "" for every other model."""
    return RATE_CARD_PROXIES.get(_alias(model), "")


def _in_force(current: ModelRates, history: History, on: date | None) -> ModelRates:
    if on is not None:
        day = on.isoformat()
        for until, rates in history:  # oldest first
            if day < until:
                return rates
    return current


#: Price multipliers for the request options Anthropic publishes, applied
#: to every rate of the call, cache rates included (cache multipliers
#: stack on them), and to either price of a model priced by prompt
#: length. Fast mode doubles the price (Opus 5.6 and 5.5 $8/$40, Fable
#: 5.2 $16/$80, Opus 5 $10/$50); US-only inference costs 1.1x on every
#: category; the Batch API halves input and output. Source: SOURCE, as
#: of 2026-12-21.
MODIFIER_FACTORS = {"fast": 2.0, "us": 1.1, "batch": 0.5}

#: The two prices of a model priced by prompt length, in the words of
#: Anthropic's page ("for prompts up to 100,000 tokens").
SHORT_PROMPT = f"up to {LONG_PROMPT_TOKENS:,} tokens"
LONG_PROMPT = f"over {LONG_PROMPT_TOKENS:,} tokens"


def with_modifiers(rates: ModelRates, modifiers: str) -> ModelRates:
    """``rates`` scaled for the request options in ``modifiers``, the
    price for long prompts included."""
    if not modifiers:
        return rates  # nearly every call
    factor = 1.0
    for name in modifiers.split("+"):
        factor *= MODIFIER_FACTORS.get(name, 1.0)
    return rates if factor == 1.0 else _scaled(rates, factor)


def _scaled(rates: ModelRates, factor: float) -> ModelRates:
    long_prompt = rates.long_prompt
    return ModelRates(
        input=rates.input * factor,
        output=rates.output * factor,
        cache_read=rates.cache_read * factor,
        cache_write_5m=rates.cache_write_5m * factor,
        cache_write_1h=rates.cache_write_1h * factor,
        long_prompt=None if long_prompt is None else _scaled(long_prompt, factor),
    )


def rates_for_call(
    model: str,
    on: date | None = None,
    price_modifiers: str = "",
    long_prompt: bool = False,
) -> ModelRates | None:
    """The published rates a call pays, from the four things they depend
    on: its model, its day, its request options and whether its prompt is
    over ``LONG_PROMPT_TOKENS``. Calls alike in all four share a price, so
    their sum can be valued without the calls in hand. None if unpriced."""
    listed = rates_for(model, on)
    if listed is None:
        return None
    return with_modifiers(listed.at_length(long_prompt), price_modifiers)


def prompt_tier(model: str, on: date | None, long_prompt: bool) -> str:
    """Which of the model's two prices that day a prompt's length picks,
    ``SHORT_PROMPT`` or ``LONG_PROMPT``; "" when it had one price at any
    length, or none."""
    listed = rates_for(model, on)
    if listed is None or listed.long_prompt is None:
        return ""
    return LONG_PROMPT if long_prompt else SHORT_PROMPT


def rates_for_record(record: UsageRecord) -> ModelRates | None:
    """The rates one call is valued at: its model's list rate in force on
    its day, for its prompt length and request options. None if unpriced."""
    return rates_for_call(*_price_key(record))


def _price_key(record: UsageRecord) -> tuple[str, date | None, str, bool]:
    """What a call's price depends on, as ``rates_for_call`` takes it."""
    return (
        record.model,
        record_day(record),
        record.price_modifiers,
        record.prompt_tokens > LONG_PROMPT_TOKENS,
    )


def record_day(record: UsageRecord) -> date | None:
    """The UTC day a record's call happened, or None when undated."""
    moment = parse_timestamp(record.timestamp)
    return moment.date() if moment else None


def cost_at(rates: ModelRates, record: UsageRecord) -> float:
    """What the record's tokens cost at ``rates``, in USD."""
    return (
        record.input_tokens * rates.input
        + record.output_tokens * rates.output
        + record.cache_read_tokens * rates.cache_read
        + record.cache_write_5m_tokens * rates.written_5m
        + record.cache_write_1h_tokens * rates.written_1h
    ) / 1_000_000


def record_cost_usd(record: UsageRecord) -> float | None:
    """API-equivalent list cost of one usage record, at the rate in force
    on its day, for its prompt length and request options; None if
    unpriced."""
    rates = rates_for_record(record)
    return None if rates is None else cost_at(rates, record)


# A model id whose version says which models came before it: Claude's by
# family, and GPT's by the words after the number, because gpt-5.3-codex
# is no relative of gpt-5.3. Any other shape has no clear relative.
_CLAUDE_ID = re.compile(
    r"(?P<family>claude-(?:opus|sonnet|haiku|fable|mythos))"
    r"-(?P<version>\d{1,2}(?:-\d{1,2})*)"
)
_GPT_ID = re.compile(r"gpt-(?P<version>\d{1,2}(?:\.\d{1,2})*)(?P<words>(?:-[a-z]+)*)")
#: The date an id can end in: -20251001, or OpenAI's -2026-04-23.
_DATED_ID = re.compile(r"-20\d{2}-?\d{2}-?\d{2}$")


def _family(model: str) -> tuple[str, tuple[int, ...]] | None:
    """A model id as its family and version; None when it names none that
    can be put in order."""
    name = _DATED_ID.sub("", model.split("/")[-1])
    if match := _CLAUDE_ID.fullmatch(name):
        version = match["version"].split("-")
        return match["family"], tuple(int(n) for n in version)
    if match := _GPT_ID.fullmatch(name):
        version = match["version"].split(".")
        return f"gpt{match['words']}", tuple(int(n) for n in version)
    return None


@lru_cache(maxsize=1024)
def older_relative(model: str) -> str | None:
    """The priced model nearest to an unpriced one: the latest of its
    family that is not newer than it. None when its id does not say its
    family and version, or nothing older in the family has a price."""
    named = _family(model)
    if named is None:
        return None
    family, version = named
    older = []
    for priced in {*RATE_CARD, *_snapshot_rates()}:
        other = _family(priced)
        if other is not None and other[0] == family and other[1] <= version:
            # One version can be priced under two ids: the undated one wins.
            older.append((other[1], -len(priced), priced))
    return max(older)[2] if older else None


class CallPrice(NamedTuple):
    """The rates a call is valued at, and whose they are."""

    rates: ModelRates
    #: "" when they are the model's own published price. Otherwise the
    #: older model they were taken from: the value is an estimate, and
    #: whoever shows it says so.
    relative: str = ""


class CallValue(NamedTuple):
    """What a call is worth, and whose rates say so (see ``CallPrice``)."""

    usd: float
    relative: str = ""


def price_or_estimate(
    model: str,
    on: date | None = None,
    price_modifiers: str = "",
    long_prompt: bool = False,
) -> CallPrice | None:
    """The rates to value a call at where leaving it out would mislead
    more than an estimate: its published ones (``rates_for_call``), else
    those of its older relative, named. None when there is neither."""
    rates = rates_for_call(model, on, price_modifiers, long_prompt)
    if rates is not None:
        return CallPrice(rates)
    relative = older_relative(model)
    if relative is None:
        return None
    rates = rates_for_call(relative, on, price_modifiers, long_prompt)
    return None if rates is None else CallPrice(rates, relative)


def value_or_estimate(record: UsageRecord) -> CallValue | None:
    """One call's value at ``price_or_estimate``. A total of usage value
    takes ``record_cost_usd`` instead: an estimate enters no figure that
    does not say so (ADR 0025)."""
    published = record_cost_usd(record)
    if published is not None:
        return CallValue(published)
    price = price_or_estimate(*_price_key(record))
    if price is None:
        return None
    return CallValue(cost_at(price.rates, record), price.relative)


class Estimate(NamedTuple):
    """Calls to a model without a published price, and what they are worth
    at the rates of its older relative."""

    model: str
    relative: str
    calls: int
    usd: float

    def __str__(self) -> str:
        return f"{self.model} x{self.calls} at {self.relative} rates, ${self.usd:,.2f}"


def add_up(estimates: Iterable[Estimate]) -> list[Estimate]:
    """One estimate per model and relative, the largest first."""
    sums: dict[tuple[str, str], tuple[int, float]] = {}
    for one in estimates:
        calls, usd = sums.get((one.model, one.relative), (0, 0.0))
        sums[one.model, one.relative] = calls + one.calls, usd + one.usd
    total = [Estimate(*names, *sum_) for names, sum_ in sums.items()]
    return sorted(total, key=lambda e: (-e.usd, e.model))


class ConfigError(ValueError):
    """A configuration file tokencur cannot use, with a readable reason."""


def load_discounts(path: Path) -> dict[str, float]:
    """Negotiated discounts off list price, by FOCUS provider name.

    The file is ``{"discounts": {"Anthropic": 0.15, "OpenAI": 0.1}}``:
    each value is the fraction taken off list, from 0 up to (not
    including) 1. Raises ConfigError with a readable message otherwise.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ConfigError(f"{path} is not valid JSON ({exc})") from None
    discounts = data.get("discounts") if isinstance(data, dict) else None
    if not isinstance(discounts, dict):
        raise ConfigError(f'{path} needs a "discounts" object of provider: fraction')
    for provider, fraction in discounts.items():
        if type(fraction) not in (int, float) or not 0 <= fraction < 1:
            raise ConfigError(
                f"{path}: the discount for {provider!r} must be a fraction "
                f"between 0 and 1 (0.15 = 15% off list), not {fraction!r}"
            )
    return {provider: float(fraction) for provider, fraction in discounts.items()}
