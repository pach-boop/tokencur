"""Ingest the admin cost reports of Anthropic and OpenAI: billed cost.

Three documented response shapes read here (ADR 0018):

- Anthropic ``GET /v1/organizations/cost_report`` (marked Legacy): pages
  of daily buckets, ``{starting_at, ending_at, results: [...]}``, each
  result an ``amount`` in cents as text ("123.45" is $1.23) with the
  dimensions it was grouped by (``description``, ``model``,
  ``token_type``, ``workspace_id``, ...), null when not grouped.
- Anthropic ``GET /v1/organizations/analytics/cost`` (beta): flat rows,
  ``{starting_at, ending_at, group: {...}, cost: {amount, list_amount,
  currency, requests}}``, amounts in cents as text, ``amount`` after
  discounts and before credits, ``list_amount`` at list price.
- OpenAI ``GET /v1/organization/costs``: pages of daily buckets,
  ``{start_time, end_time, results: [...]}`` in Unix seconds, each result
  ``{amount: {value, currency}, line_item, project_id, ...}``. The spec
  does not state the unit of ``value``; its example reads as dollars, and
  dollars is what this reads.

These shapes come from the providers' documentation, not from a real
export: the fixtures are built from it. A file holds one response page,
a list of pages, or either wrapped as ``{"captured_at", "request_url",
"response"}`` like ``scripts/fetch_runpod_billing.py`` saves. A line
that is not money in USD is skipped, never guessed at.

The same money can be reported under different groupings (by model, by
workspace, per hour or per day, legacy or beta). Each charge's record id
starts with its grouping, so an import can refuse a grouping that would
count days already in the ledger a second time (``conflicts``).
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar
from urllib.parse import parse_qs, urlparse

from tokencur.ingest.fields import obj, text, time_span
from tokencur.records import BilledCharge

# Dimensions of a legacy Anthropic result, in the order a detail names them.
_LEGACY_DIMENSIONS = (
    "description",
    "cost_type",
    "model",
    "token_type",
    "context_window",
    "service_tier",
    "speed",
    "inference_geo",
    "workspace_id",
)
_OPENAI_DIMENSIONS = (
    "line_item",
    "project_id",
    "user_id",
    "api_key_id",
    "model_family",
    "api_source",
    "completion_window",
)
# What identifies each kind of ``actor`` in the beta report: a user, a
# service account, an API key nobody is behind, or a cloud identity. The
# name and the e-mail address that come with a user are not kept.
_ACTOR_IDS = ("user_id", "service_account_id", "api_key_id", "subject")
_OPENAI_RESULT = "organization.costs.result"
# What OpenAI's report counts in, as FOCUS writes it, and how much of it one
# is: (unit, times, per). A line in another unit, or in none, has no quantity.
_OPENAI_UNITS = {
    "tokens": ("Tokens", 1, 1),
    "1000_tokens": ("Tokens", 1000, 1),
    "duration_seconds": ("Hours", 1, 3600),
    "duration_minutes": ("Hours", 1, 60),
    "duration_hours": ("Hours", 1, 1),
    "gibibyte_hours": ("GiB-Hours", 1, 1),
    "images": ("Images", 1, 1),
    "characters": ("Characters", 1, 1),
}
# The sources this module ingests: AI model usage whose charges carry
# their grouping (and so can clash).
SOURCES = frozenset({"anthropic", "openai"})
_WIDTHS = {"1d": "86400s", "1h": "3600s", "1m": "60s"}
_Number = TypeVar("_Number", int, float)


@dataclass(frozen=True, slots=True)
class _Line:
    """One priced line of a cost report, before it becomes a charge."""

    start: datetime
    end: datetime
    dimensions: dict[str, str]
    amount: float
    list_amount: float | None = None
    requests: int | None = None
    quantity: float | None = None  # what the report counted, in ``unit``
    unit: str = ""


@dataclass(frozen=True, slots=True)
class Conflict:
    """Two groupings of the same source's cost covering the same time."""

    source: str
    day: str  # first UTC day both cover
    kept: str  # grouping already in the ledger (or in another file)
    incoming: str  # grouping being imported


def iter_anthropic(path: Path) -> Iterator[BilledCharge]:
    """Yield one BilledCharge per line of an Anthropic cost report, in
    either the legacy ``cost_report`` shape or the beta ``analytics/cost``
    one."""
    pages, url = _pages(path)
    rows = [row for page in pages for row in _list(page.get("data"))]
    if any("cost" in row or "group" in row for row in rows):
        shape, lines = "analytics", [_analytics_line(r) for r in rows]
        width = "time_bucket_width"
    else:
        shape, width = "cost_report", "bucket_width"
        lines = [
            _legacy_line(bucket, result)
            for bucket in rows
            for result in _list(bucket.get("results"))
        ]
    yield from _charges(
        "anthropic", shape, [x for x in lines if x], _grouping(url, width)
    )


def iter_openai(path: Path) -> Iterator[BilledCharge]:
    """Yield one BilledCharge per line of an OpenAI organization costs
    report."""
    pages, url = _pages(path)
    lines = [
        _openai_line(bucket, result)
        for page in pages
        for bucket in _list(page.get("data"))
        # The spec names the array ``result``; its examples, ``results``.
        for result in _list(bucket.get("results", bucket.get("result")))
    ]
    yield from _charges(
        "openai", "costs", [x for x in lines if x], _grouping(url, "bucket_width")
    )


def grouping(charge: BilledCharge) -> str:
    """The grouping a charge was reported under: the start of its id."""
    return charge.record_id.split("|", 1)[0]


def dimensions(charge: BilledCharge) -> str:
    """Every field a charge's line was split by, as ``k=v;k=v``: the end of
    its id, and what tells it apart from the other lines of its report."""
    return charge.record_id.split("|", 3)[-1]


def fields_of(charge: BilledCharge) -> dict[str, str]:
    """Those fields by name. Made for the ids among them: a description
    with a ``;`` of its own comes out cut there."""
    pairs = (part.partition("=") for part in dimensions(charge).split(";"))
    return {name: value for name, _, value in pairs if value}


def repeats_cost(charge: BilledCharge) -> bool:
    """Whether the charge comes from a report split by team. Such a report
    puts the whole cost of a person in the rows of every team they are in,
    so its rows add up to more than was billed."""
    return "rbac_group_id" in grouping(charge)


def conflicts(
    incoming: Iterable[BilledCharge], kept: Iterable[BilledCharge]
) -> list[Conflict]:
    """Where incoming charges cover time that charges of the same source
    under another grouping already cover, in the ledger or in the import
    itself: summing both would count that money twice."""
    new = [c for c in incoming if c.source in SOURCES]
    seen: dict[tuple[str, str], list[BilledCharge]] = {}
    for charge in [*(c for c in kept if c.source in SOURCES), *new]:
        seen.setdefault((charge.source, grouping(charge)), []).append(charge)
    found: dict[tuple[str, str, str], Conflict] = {}
    for charge in new:
        mine = grouping(charge)
        for (source, other), charges in seen.items():
            if source != charge.source or other == mine:
                continue
            for c in charges:
                if (
                    c.period_start < charge.period_end
                    and charge.period_start < c.period_end
                ):
                    day = max(c.period_start, charge.period_start)[:10]
                    first, second = sorted((mine, other))
                    key = (source, first, second)
                    if key not in found or day < found[key].day:
                        found[key] = Conflict(source, day, other, mine)
                    break
    return sorted(found.values(), key=lambda c: (c.source, c.day))


def _pages(path: Path) -> tuple[list[dict], str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except ValueError:
        return [], ""
    url = ""
    if isinstance(data, dict) and "response" in data:
        data, url = data["response"], text(data.get("request_url"))
    if isinstance(data, dict):
        return [data], url
    pages = _list(data)
    # A page saved twice is one page: its lines would be added up.
    return [page for i, page in enumerate(pages) if page not in pages[:i]], url


def _list(value: object) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _grouping(url: str, width_parameter: str) -> tuple[list[str], str] | None:
    """The grouping a saved request asked for, when its URL was saved."""
    if not url:
        return None
    query = parse_qs(urlparse(url).query)
    groups = sorted(
        {g for key in ("group_by[]", "group_by") for g in query.get(key, [])}
    )
    width = query.get(width_parameter, [""])[0]
    # Named like the widths inferred from the lines, in seconds.
    return groups, _WIDTHS.get(width, width or "range")


def _legacy_line(bucket: dict, result: dict) -> _Line | None:
    span = time_span(bucket.get("starting_at"), bucket.get("ending_at"))
    amount = _cents(result.get("amount"))
    if span is None or amount is None or not _usd(result.get("currency")):
        return None
    dimensions = {k: v for k in _LEGACY_DIMENSIONS if (v := _value(result.get(k)))}
    return _Line(*span, dimensions, amount)


def _analytics_line(row: dict) -> _Line | None:
    span = time_span(row.get("starting_at"), row.get("ending_at"))
    cost = obj(row.get("cost"))
    amount = _cents(cost.get("amount"))
    if span is None or amount is None or not _usd(cost.get("currency")):
        return None
    group = obj(row.get("group"))
    dimensions = {k: v for k in sorted(group) if (v := _value(group[k]))}
    if actor := _actor(group.get("actor")):
        dimensions["actor"] = actor
    requests = cost.get("requests")
    return _Line(
        *span,
        dimensions,
        amount,
        list_amount=_cents(cost.get("list_amount")),
        requests=requests if type(requests) is int and requests >= 0 else None,
    )


def _openai_line(bucket: dict, result: dict) -> _Line | None:
    if result.get("object", _OPENAI_RESULT) != _OPENAI_RESULT:
        return None  # a usage result: the usage endpoints share this page shape
    start, end = (_unix(bucket.get(k)) for k in ("start_time", "end_time"))
    amount = _openai_money(result.get("amount"))
    if start is None or end is None or end <= start or amount is None:
        return None
    dimensions = {k: v for k in _OPENAI_DIMENSIONS if (v := _value(result.get(k)))}
    quantity, unit = _openai_quantity(result)
    return _Line(
        start,
        end,
        dimensions,
        amount,
        list_amount=_openai_money(result.get("list_amount")),
        quantity=quantity,
        unit=unit,
    )


def _openai_money(value: object) -> float | None:
    """The dollars of an amount of OpenAI's report, or None for no amount,
    another currency or less than nothing."""
    money = obj(value)
    dollars = money.get("value")
    if isinstance(dollars, bool) or not isinstance(dollars, int | float):
        return None
    if not _usd(money.get("currency")) or not math.isfinite(dollars) or dollars < 0:
        return None
    return float(dollars)


def _openai_quantity(result: dict) -> tuple[float | None, str]:
    """What a line counted and in which unit, which the report states when it
    is split by line item."""
    quantity, unit = result.get("quantity"), result.get("quantity_unit")
    known = _OPENAI_UNITS.get(unit) if isinstance(unit, str) else None
    if known is None or isinstance(quantity, bool):
        return None, ""
    if not isinstance(quantity, int | float) or not math.isfinite(quantity):
        return None, ""
    name, times, per = known
    return (quantity * times / per, name) if quantity > 0 else (None, "")


def _charges(
    source: str, shape: str, lines: list[_Line], asked: tuple[list[str], str] | None
) -> Iterator[BilledCharge]:
    if asked is not None:
        groups, width = asked
    else:
        # No saved request: infer it from what the lines are split by.
        seen = {k for line in lines for k in line.dimensions}
        if shape == "cost_report":
            # Grouping by description fills in every descriptive field.
            groups = sorted(
                {"description" for k in seen if k != "workspace_id"}
                | (seen & {"workspace_id"})
            )
        else:
            groups = sorted(seen)
        widths = {int((x.end - x.start).total_seconds()) for x in lines}
        width = f"{widths.pop()}s" if len(widths) == 1 else "mixed"
    prefix = f"{shape}:{'+'.join(groups) or 'total'}@{width}"
    provider = {"anthropic": "Anthropic", "openai": "OpenAI"}[source]
    service = {"anthropic": "Claude API", "openai": "OpenAI API"}[source]
    for line in _added_up(lines):
        yield _charge(source, prefix, provider, service, line)


def _added_up(lines: list[_Line]) -> Iterable[_Line]:
    """The lines, with those that are split by the same fields as one.

    A charge's id is its fields, so of two such lines the ledger would keep
    one and lose the other's money. They do come: the beta gives each
    identity it cannot name a row of its own, all of them alike, and a field
    a provider adds later is one this module does not read.
    """
    found: dict[tuple, _Line] = {}
    for line in lines:
        key = (line.start, line.end, *sorted(line.dimensions.items()))
        if key in found:
            first = found[key]
            line = replace(
                first,
                amount=first.amount + line.amount,
                list_amount=_sum(first.list_amount, line.list_amount),
                requests=_sum(first.requests, line.requests),
                quantity=_sum(first.quantity, line.quantity)
                if first.unit == line.unit
                else None,
            )
        found[key] = line
    return found.values()


def _sum(a: _Number | None, b: _Number | None) -> _Number | None:
    """Both together, or None when either is not known."""
    return None if a is None or b is None else a + b


def _charge(
    source: str, prefix: str, provider: str, service: str, line: _Line
) -> BilledCharge:
    begin, end = _fmt(line.start), _fmt(line.end)
    dims = line.dimensions
    named = next((k for k in ("model", "line_item", "cost_type") if k in dims), "")
    notes = [
        v if k == "description" else f"{k} {v}" for k, v in dims.items() if k != named
    ]
    if line.requests:
        quantity, unit = float(line.requests), "Requests"
    elif line.quantity:
        quantity, unit = line.quantity, line.unit
    else:
        # FOCUS wants a quantity on every usage row and the report has
        # none: the charge is stated over its period, in hours.
        quantity = (line.end - line.start).total_seconds() / 3600
        unit = "Hours"
        notes.append("no quantity in the report: stated over the period")
    key = ";".join(f"{k}={v}" for k, v in sorted(dims.items()))
    return BilledCharge(
        source=source,
        record_id=f"{prefix}|{begin}|{end}|{key}",
        period_start=begin,
        period_end=end,
        provider=provider,
        service=service,
        resource_id=dims.get(named, "organization"),
        resource_type="AI model" if dims.get("model") else "API cost line",
        quantity=quantity,
        unit=unit,
        amount_usd=line.amount,
        detail=", ".join(notes),
        list_usd=line.list_amount,
        quantity_stated=not (line.requests or line.quantity),
    )


def _cents(value: object) -> float | None:
    """Dollars from an amount in cents written as text ("123.45")."""
    if not isinstance(value, str):
        return None
    try:
        cents = float(value)
    except ValueError:
        return None
    return cents / 100 if math.isfinite(cents) and cents >= 0 else None


def _usd(value: object) -> bool:
    return isinstance(value, str) and value.upper() == "USD"


def _value(value: object) -> str:
    """A dimension's value as text; null, empty or odd values read as none."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, int | str):
        return str(value)
    return ""


def _actor(value: object) -> str:
    """The id of who a line's requests are attributed to, "" for nobody."""
    actor = obj(value)
    return next((i for key in _ACTOR_IDS if (i := _value(actor.get(key)))), "")


def _unix(value: object) -> datetime | None:
    if type(value) is not int or value < 0:
        return None
    return datetime.fromtimestamp(value, UTC)


def _fmt(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
