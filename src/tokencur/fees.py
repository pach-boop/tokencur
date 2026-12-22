"""Subscription fees, billing cycle by billing cycle, and what each covers.

A flat plan is the only money behind the usage in the agents' logs
(ADR 0001). In FOCUS terms its fee is a *covering charge*, a purchase
billed up front, and every call the agent makes in that cycle is a
*covered charge*: billed at 0, costing a share of the fee (ADR 0027).
This module turns the plans declared in ``subscriptions.json`` into those
cycles and shares; ``tokencur.focus`` writes them as rows.
"""

from __future__ import annotations

from calendar import monthrange
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, date, datetime
from itertools import count

from tokencur.focus import source_for
from tokencur.observatory import plans_of
from tokencur.pricing import ConfigError, record_cost_usd, record_day
from tokencur.records import SubscriptionFee, UsageRecord


def declared_fees(
    subscriptions: dict | None, today: date | None = None
) -> tuple[list[SubscriptionFee], list[str]]:
    """The billing cycles of every declared plan that started by ``today``
    (default: the current UTC day), and why any plan has none.

    A plan is billed in advance, a month at a time from its ``from`` day,
    so each cycle carries the whole fee, also the one in progress and one
    that ``until`` cuts short. A plan without a ``from`` day has no known
    billing date: it gets no cycle rather than an invented one, as does a
    plan for an agent tokencur does not read.
    """
    today = today or _today()
    fees: list[SubscriptionFee] = []
    left_out: list[str] = []
    for service, plans in plans_of(subscriptions).items():
        source = source_for(service)
        if source is None:
            left_out.append(f"{service} is not an agent tokencur reads")
            continue
        for plan in plans:
            amount, start, until = _terms(service, plan)
            if start is None:
                left_out.append(f'{service} ${amount:,.2f} a month has no "from" day')
                continue
            fees += (
                SubscriptionFee(source, begin, end, amount)
                for begin, end in _cycles(start, until, today)
            )
    return fees, left_out


def fee_rates(
    fees: Iterable[SubscriptionFee], records: Iterable[UsageRecord]
) -> dict[tuple[str, date], float]:
    """Dollars of subscription fee that each dollar of usage value carries,
    by source and UTC day.

    A cycle's fee is spread over the calls made in it, in proportion to
    their value at list price, so the shares add up to the fee. That needs
    every record of the cycle: pass the full history, not the days being
    exported. A cycle with no priced usage has nothing to spread its fee
    over (see ``mark_unused``), and plans that overlap add up.
    """
    value: dict[tuple[str, date], float] = defaultdict(float)
    for record in records:
        cost, day = record_cost_usd(record), record_day(record)
        if cost and day:
            value[record.source, day] += cost
    rates: dict[tuple[str, date], float] = defaultdict(float)
    for fee in fees:
        covered = [
            key
            for key in value
            if key[0] == fee.source and fee.start <= key[1] < fee.end
        ]
        total = sum(value[key] for key in covered)
        for key in covered:
            rates[key] += fee.amount_usd / total
    return dict(rates)


def mark_unused(
    fees: Iterable[SubscriptionFee],
    rates: Mapping[tuple[str, date], float],
    today: date | None = None,
) -> list[SubscriptionFee]:
    """The fees, with ``unused`` set on those of a cycle that ended with no
    usage to carry them, given their ``fee_rates``.

    That money was spent all the same, and FOCUS wants the unused part of a
    prepayment on a row of its own. It is all or nothing: tokencur does not
    know how much usage a plan includes, so a cycle with any usage counts as
    used, and one in progress can still see some.
    """
    today = today or _today()
    return [
        replace(
            fee,
            unused=fee.end <= today
            and not any(
                source == fee.source and fee.start <= day < fee.end
                for source, day in rates
            ),
        )
        for fee in fees
    ]


def _today() -> date:
    return datetime.now(UTC).date()


def _terms(service: str, plan: dict) -> tuple[float, date | None, date | None]:
    """A plan's monthly fee and its ``from`` and ``until`` days, checked."""
    try:
        amount = plan["monthly_usd"]
        if type(amount) not in (int, float) or not amount > 0:
            raise ValueError(f"monthly_usd must be an amount above 0, not {amount!r}")
        start, until = (
            date.fromisoformat(plan[key]) if plan.get(key) else None
            for key in ("from", "until")
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigError(f"the {service} plan cannot be read: {exc}") from None
    return float(amount), start, until


def _cycles(
    start: date, until: date | None, today: date
) -> Iterator[tuple[date, date]]:
    """Monthly cycles from ``start`` as ``[begin, end)`` days, up to the
    one ``today`` is in; the last ends at ``until`` when the plan does."""
    for months in count():
        begin, end = _months_after(start, months), _months_after(start, months + 1)
        if begin > today or (until is not None and begin >= until):
            return
        yield begin, end if until is None else min(end, until)


def _months_after(day: date, months: int) -> date:
    """The same day ``months`` later, or that month's last day when it is
    shorter: a plan from January 31 renews on February 28."""
    year, month = divmod(day.year * 12 + day.month - 1 + months, 12)
    return date(year, month + 1, min(day.day, monthrange(year, month + 1)[1]))
