"""Quick usage & cost summary over local AI coding-agent logs.

Usage:
    python -m tokencur.report          # all known sources, full history
    python -m tokencur.report ROOT     # ad hoc: ROOT as Claude Code logs

With no arguments, every known source that exists on this machine is
scanned — Claude Code (``~/.claude/projects``), Codex CLI
(``~/.codex/sessions``) and Kimi Code (``~/.kimi-code/sessions``) — and
kept in the ledger; the report covers the ledger's full history (see
``tokencur.sources``). An explicit ROOT is reported as-is and never
stored. This is the "does the pipeline see my real spend?" check; the
FOCUS normalizer and analysis layers build on the same records.
"""

from __future__ import annotations

import sys
from collections import defaultdict
from collections.abc import Sequence

from tokencur.focus import provider_for
from tokencur.pricing import (
    Estimate,
    add_up,
    provenance,
    proxy_for,
    record_cost_usd,
    record_day,
    value_or_estimate,
)
from tokencur.records import BilledCharge, UsageRecord
from tokencur.terminal import table


def summarize(
    records: Sequence[UsageRecord],
    period: str | None = None,
    discounts: dict[str, float] | None = None,
    fx: tuple[str, float] | None = None,
    charges: list[BilledCharge] | tuple = (),
) -> str:
    """The terminal report. ``discounts`` (provider -> fraction off list)
    add a contracted total; ``fx`` (currency, units per USD, given by the
    user) adds the totals converted at that rate. ``charges`` (billed by
    providers: real money) get their own total, never added to showback.
    A model without a published price is in no total: its calls are counted
    apart, with an estimate where an older relative allows one. The curated
    card's proxy rates are in the totals, and named (ADR 0002). ``records``
    may be single calls or their sums by hour (``UsageSum``)."""
    by_model: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    by_day: dict[str, float] = defaultdict(float)
    by_source: dict[str, float] = defaultdict(float)
    unpriced: dict[str, int] = defaultdict(int)
    estimates: list[Estimate] = []
    total_cost = 0.0
    contracted = 0.0

    for r in records:
        cost = record_cost_usd(r)
        if cost is None:
            unpriced[r.model] += r.calls
            if (worth := value_or_estimate(r)) is not None:
                estimates.append(Estimate(r.model, worth.relative, r.calls, worth.usd))
            continue
        by_source[r.source] += cost
        agg = by_model[r.model]
        agg["calls"] += r.calls
        agg["input"] += r.input_tokens
        agg["output"] += r.output_tokens
        agg["cache_read"] += r.cache_read_tokens
        agg["cache_write"] += r.cache_write_5m_tokens + r.cache_write_1h_tokens
        agg["cost"] += cost
        by_day[str(record_day(r) or "undated")] += cost
        total_cost += cost
        contracted += cost * (1.0 - (discounts or {}).get(provider_for(r.source), 0.0))

    header = (
        "model",
        "calls",
        "input",
        "output",
        "cache_read",
        "cache_write",
        "cost USD",
    )
    rows = [
        (
            model,
            f"{agg['calls']:,.0f}",
            f"{agg['input']:,.0f}",
            f"{agg['output']:,.0f}",
            f"{agg['cache_read']:,.0f}",
            f"{agg['cache_write']:,.0f}",
            f"{agg['cost']:,.2f}",
        )
        for model, agg in sorted(
            by_model.items(), key=lambda kv: (-kv[1]["cost"], kv[0])
        )
    ]
    calls = sum(r.calls for r in records)
    lines = [
        f"tokencur report — {calls} model call{'s' * (calls != 1)}"
        f"{f' {period}' if period else ''}, "
        "list rates in force on each call's day (API-equivalent list cost)",
        f"reproducible with {provenance()}",
        "",
        *table(header, rows),
    ]
    if len(by_source) > 1:
        lines += ["", "by source:"]
        for source, cost in sorted(by_source.items(), key=_most_first):
            lines.append(f"  {source:<14}${cost:,.2f}")
    lines += ["", "daily cost (top 10 days):"]
    for day, cost in sorted(by_day.items(), key=_most_first)[:10]:
        lines.append(f"  {day:<10}  ${cost:,.2f}")
    lines += ["", f"API-EQUIVALENT TOTAL (showback): ${total_cost:,.2f}"]
    if fx:
        lines.append(_converted(total_cost, fx))
    if discounts:
        lines.append(
            f"CONTRACTED TOTAL (after negotiated discounts): ${contracted:,.2f}"
        )
        if fx:
            lines.append(_converted(contracted, fx))
    if charges:
        billed = sum(c.amount_usd for c in charges)
        lines += ["", f"BILLED (real money, from provider bills): ${billed:,.2f}"]
        by_service: dict[str, list[float]] = {}
        for c in charges:
            acc = by_service.setdefault(c.service, [0.0, 0])
            acc[0] += c.amount_usd
            acc[1] += 1
        # The names in one column, with room after the longest.
        width = max(14, *(len(service) + 1 for service in by_service))
        for service, (amount, n) in sorted(by_service.items()):
            lines.append(
                f"  {service:<{width}}${amount:,.2f}  ({n} charge{'s' * (n != 1)})"
            )
        if fx:
            lines.append(_converted(billed, fx))
    for model, agg in sorted(by_model.items()):
        if stand_in := proxy_for(model):
            estimate = Estimate(model, stand_in, int(agg["calls"]), agg["cost"])
            lines.append(f"estimate, in the totals above: {estimate}")
    if unpriced:
        pairs = ", ".join(f"{m} x{n}" for m, n in sorted(unpriced.items()))
        lines.append(f"unpriced usage (model not in rate card): {pairs}")
    for estimate in add_up(estimates):
        lines.append(f"  estimate, in no total above: {estimate}")
    return "\n".join(lines)


def _most_first(named: tuple[str, float]) -> tuple[float, str]:
    name, cost = named
    return -cost, name


def _converted(usd: float, fx: tuple[str, float]) -> str:
    currency, rate = fx
    return (
        f"  = {currency} {usd * rate:,.2f} at {rate:g} {currency} per USD (rate given)"
    )


def main(argv: list[str]) -> int:
    """``python -m tokencur.report [ROOT]`` — kept; see ``tokencur.cli``."""
    from tokencur.cli import main as cli

    return cli(["report", *argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
