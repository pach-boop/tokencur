"""Normalize usage, provider bills and subscription fees into FOCUS rows.

Each :class:`~tokencur.records.UsageRecord` explodes into up to five
charge rows — one per token bucket (input, output, cache read, cache
writes by TTL) — mirroring how provider billing exports emit one line
item per SKU.

Cost semantics (ADR 0027): nobody invoices an agent's call, so its
``BilledCost`` is 0. What was billed is the subscription, a Purchase row
of its own for each plan the user declares (``fee_rows``), and a call's
``EffectiveCost`` is its share of that fee. ``ListCost`` and
``ContractedCost`` carry what the call is worth at API prices (see
``pricing.py``): the usage value, never money that changed hands.
Unpriced records are skipped and counted by the caller, never exported
as worth $0; undated records likewise, never given an invented charge
period.

Column semantics follow the FOCUS specification
(https://focus.finops.org); each mapping states its intent inline.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator, Mapping
from datetime import date, datetime, timedelta
from functools import cache

from tokencur.ingest import ai_cost
from tokencur.pricing import (
    LONG_PROMPT,
    ModelRates,
    prompt_tier,
    proxy_for,
    rates_for,
    rates_for_record,
)
from tokencur.records import (
    LONG_PROMPT_TOKENS,
    BilledCharge,
    SubscriptionFee,
    UsageRecord,
    parse_timestamp,
)

FOCUS_VERSION = "1.5"

# Column order for CSV export: every column of the FOCUS 1.5 Cost and
# Usage dataset, plus ProviderName and PublisherName. 1.4's text removes
# them in favour of ServiceProviderName and HostProviderName, but its rule
# files still require them (two "Deprecated" presence rules the validator
# runs), so they stay until the rules drop them (ADR 0021).
FOCUS_COLUMNS = [
    "AllocatedMethodDetails",
    "AllocatedMethodId",
    "AllocatedResourceId",
    "AllocatedResourceName",
    "AllocatedServiceName",
    "AllocatedTags",
    "AvailabilityZone",
    "BilledCost",
    "BillingAccountId",
    "BillingAccountName",
    "BillingAccountType",
    "BillingCurrency",
    "BillingPeriodStart",
    "BillingPeriodEnd",
    "CapacityReservationId",
    "CapacityReservationStatus",
    "ChargeCategory",
    "ChargeClass",
    "ChargeDescription",
    "ChargeFrequency",
    "ChargePeriodStart",
    "ChargePeriodEnd",
    "CommitmentDiscountCategory",
    "CommitmentDiscountId",
    "CommitmentDiscountName",
    "CommitmentDiscountQuantity",
    "CommitmentDiscountStatus",
    "CommitmentDiscountType",
    "CommitmentDiscountUnit",
    "CommitmentProgramEligibilityDetails",
    "ConsumedQuantity",
    "ConsumedUnit",
    "ContractApplied",
    "ContractedCost",
    "ContractedUnitPrice",
    "CredentialId",
    "EffectiveCost",
    "HostProviderName",
    "InvoiceDetailId",
    "InvoiceId",
    "InvoiceIssuerName",
    "ListCost",
    "ListUnitPrice",
    "PricingCategory",
    "PricingCurrency",
    "PricingCurrencyContractedUnitPrice",
    "PricingCurrencyEffectiveCost",
    "PricingCurrencyListUnitPrice",
    "PricingQuantity",
    "PricingUnit",
    "PrincipalId",
    "ProviderName",
    "PublisherName",
    "RegionId",
    "RegionName",
    "RequesterDetails",
    "ResourceId",
    "ResourceName",
    "ResourceType",
    "ServiceCategory",
    "ServiceName",
    "ServiceProviderName",
    "ServiceSubcategory",
    "SkuId",
    "SkuMeter",
    "SkuPriceDetails",
    "SkuPriceId",
    "SubAccountId",
    "SubAccountName",
    "SubAccountType",
    "Tags",
]

# Columns for features no tokencur source has: cost allocation, zones,
# capacity reservations, commitment discounts and programs, contract
# commitments and tags. And for who made a request (1.5's principal and
# credential), which only a cost report split by it says (see _requester):
# the logs name no user or API key, and an identifier tokencur made up would
# reference nothing at the provider. They are exported as explicit nulls
# rather than left out: the Foundation's validator checks a column's type
# even where its feature does not apply, and a fixed set of columns loads
# more easily.
_NOT_APPLICABLE = dict.fromkeys(
    (
        "AllocatedMethodDetails",
        "AllocatedMethodId",
        "AllocatedResourceId",
        "AllocatedResourceName",
        "AllocatedServiceName",
        "AllocatedTags",
        "AvailabilityZone",
        "CapacityReservationId",
        "CapacityReservationStatus",
        "CommitmentDiscountCategory",
        "CommitmentDiscountId",
        "CommitmentDiscountName",
        "CommitmentDiscountQuantity",
        "CommitmentDiscountStatus",
        "CommitmentDiscountType",
        "CommitmentDiscountUnit",
        "CommitmentProgramEligibilityDetails",
        "ContractApplied",
        "CredentialId",
        "PrincipalId",
        "RequesterDetails",
        "Tags",
    )
)

# The one region a source names: Anthropic's US-only inference
# (``inference_geo: "us"``). Global inference has no distinct region, and
# RunPod's bills do not say which data center ran a pod.
_NO_REGION: dict[str, str | None] = {"RegionId": None, "RegionName": None}
_US_REGION: dict[str, str | None] = {"RegionId": "us", "RegionName": "US"}

# Sources whose charges draw down credits bought beforehand. What was
# billed is the purchase of those credits, which their bills leave out.
# RunPod invoices some enterprise accounts afterwards instead, and its bill
# does not say which kind an account is: a stated limit of the export.
_PREPAID_SOURCES = frozenset({"runpod"})

# Which field of a cost report line names a sub account, and its type: a
# Console workspace, an OpenAI project, a claude.ai project.
_SUB_ACCOUNT_FIELDS = (
    ("workspace_id", "Workspace"),
    ("project_id", "Project"),
    ("claude_project_id", "Project"),
)

# What kind of identity an id in a cost report names, by how it starts:
# "user_…", "svac_…" or "apikey_…" at Anthropic, "user-…" at OpenAI,
# "user:…" or "serviceAccount:…" from Google Cloud. Other cloud identities,
# an AWS role for one, start in ways of their own.
_IDENTITY_TYPES = (
    ("user", "User"),
    ("svac_", "Service Account"),
    ("serviceAccount:", "Service Account"),
    ("apikey_", "API Key"),
)

# What a billed charge's unit meters, for SkuMeter.
_METER_BY_UNIT = {
    "Hours": "time",
    "GB": "disk",
    "GiB-Hours": "storage",
    "Requests": "requests",
}

# What the tokens of a line of OpenAI's costs report are, by the end of its
# line item: "gpt-6.3-astra, input_tokens". Any other end does not say.
_TOKENS_OF_LINE_ITEM = {
    ", input_tokens": {"TokenDirection": "Input", "x_TokenType": "input"},
    ", output_tokens": {"TokenDirection": "Output", "x_TokenType": "output"},
}

_PROVIDER_BY_SOURCE = {
    "claude-code": "Anthropic",
    "codex": "OpenAI",
    "kimi-code": "Moonshot AI",
}
_SERVICE_BY_SOURCE = {
    "claude-code": "Claude Code",
    "codex": "Codex CLI",
    "kimi-code": "Kimi Code",
}

# (record attribute, SKU suffix, human label, USD/MTok attribute)
_BUCKETS = (
    ("input_tokens", "input", "input tokens", "input"),
    ("output_tokens", "output", "output tokens", "output"),
    ("cache_read_tokens", "cache-read", "cache read tokens", "cache_read"),
    (
        "cache_write_5m_tokens",
        "cache-write-5m",
        "cache write (5m TTL) tokens",
        "written_5m",
    ),
    (
        "cache_write_1h_tokens",
        "cache-write-1h",
        "cache write (1h TTL) tokens",
        "written_1h",
    ),
)

# SKU price properties by SKU suffix, for SkuPriceDetails (ADR 0023).
# FOCUS 1.5 defines TokenDirection and TokenCacheAction. Output tokens
# are generated in a response, so they carry no TokenCacheAction; input
# is the request tokens neither read from nor written to the cache, where
# writes are counted apart (see _uncached). The cache TTL has no FOCUS
# property, so it stays custom, and x_TokenType stays beside the FOCUS
# pair because the spec asks that existing properties not be removed.
_PRICE_PROPERTIES = {
    "input": {"TokenDirection": "Input", "TokenCacheAction": "Uncached"},
    "output": {"TokenDirection": "Output"},
    "cache-read": {"TokenDirection": "Input", "TokenCacheAction": "Read"},
    "cache-write": {"TokenDirection": "Input", "TokenCacheAction": "Write"},
    "cache-write-5m": {"TokenDirection": "Input", "TokenCacheAction": "Write"},
    "cache-write-1h": {"TokenDirection": "Input", "TokenCacheAction": "Write"},
}
_CUSTOM_PRICE_PROPERTIES = {
    "input": {"x_TokenType": "input"},
    "output": {"x_TokenType": "output"},
    "cache-read": {"x_TokenType": "cache read"},
    "cache-write": {"x_TokenType": "cache write"},
    "cache-write-5m": {"x_TokenType": "cache write", "x_CacheTtl": "5m"},
    "cache-write-1h": {"x_TokenType": "cache write", "x_CacheTtl": "1h"},
}

# What SkuPriceId adds for the higher price of a model priced by prompt
# length: "prompt-over-100k".
_LONG_PROMPT_ID = f"prompt-over-{LONG_PROMPT_TOKENS // 1000}k"

# Sources whose logs count the tokens written to the cache apart from the
# other input. Codex's do since July 2026, and a record does not say whether
# its log did.
_COUNTS_CACHE_WRITES = frozenset({"claude-code", "kimi-code"})
# Sources whose logs say how long what was written is kept.
_SAYS_CACHE_TTL = frozenset({"claude-code"})


# Model developers by model name, for SkuPriceDetails' ModelDeveloper:
# the three whose agents tokencur reads. A name after a namespace
# ("moonshot-ai/kimi-k2") or a cloud prefix ("us.anthropic.claude-…")
# counts; any other model gets no ModelDeveloper rather than a guess.
_DEVELOPER_BY_NAME = (
    (re.compile(r"(?:^|\.)claude-"), "Anthropic"),
    (re.compile(r"^(?:gpt-|codex-|o\d(?:-|$))"), "OpenAI"),
    (re.compile(r"^kimi-"), "Moonshot AI"),
)


def model_developer(model: str) -> str | None:
    """The developer of a model, from its name, or None when unknown."""
    name = model.rsplit("/", 1)[-1].lower()
    return next((d for pattern, d in _DEVELOPER_BY_NAME if pattern.search(name)), None)


def provider_for(source: str) -> str:
    """The FOCUS ProviderName of a usage source."""
    return _PROVIDER_BY_SOURCE.get(source, "Unknown")


def source_for(service: str) -> str | None:
    """The usage source behind a FOCUS ServiceName, or None when tokencur
    reads no agent by that name."""
    return next((s for s, name in _SERVICE_BY_SOURCE.items() if name == service), None)


def to_focus_rows(
    records: Iterable[UsageRecord],
    discounts: dict[str, float] | None = None,
    fee_rates: Mapping[tuple[str, date], float] | None = None,
) -> Iterator[dict]:
    """Yield FOCUS charge rows for every priced record.

    ``discounts`` (provider name -> fraction off list, see
    ``pricing.load_discounts``) are a negotiated contract: ListCost keeps
    the public price and ContractedCost carries the price after the
    discount.

    ``fee_rates`` (see ``fees.fee_rates``) say how much of a declared
    subscription fee each dollar of usage value carries, by source and
    UTC day: that share is the row's EffectiveCost. Usage no declared fee
    covers has an EffectiveCost of 0, like its BilledCost: tokencur knows
    of no charge for it.
    """
    for record in records:
        charge_start = parse_timestamp(record.timestamp)
        # List price in force on the charge's day, for its request options.
        rates = rates_for_record(record)
        if rates is None or charge_start is None:
            continue  # surfaced by callers: never $0, never a made-up date
        off = (discounts or {}).get(provider_for(record.source), 0.0)
        fee_rate = (fee_rates or {}).get((record.source, charge_start.date()), 0.0)
        yield from _record_rows(record, rates, charge_start, 1.0 - off, fee_rate)


def fee_rows(fees: Iterable[SubscriptionFee]) -> Iterator[dict]:
    """FOCUS rows for the subscription fees the user declared: what was
    billed for the usage in the agents' logs.

    Each cycle is one recurring Purchase with the whole fee in BilledCost.
    Its EffectiveCost is 0, as FOCUS asks of a purchase that covers other
    charges: the cost shows up in the usage rows it covers, so summing
    either column counts the money once. InvoiceId is null because the
    plans file has no invoice number.

    A cycle that ended with no usage to carry its fee has a second row for
    it, billed at 0 and with the fee as its EffectiveCost: FOCUS writes the
    unused part of a prepaid contract that way.
    """
    for fee in fees:
        provider = provider_for(fee.source)
        service = _SERVICE_BY_SOURCE.get(fee.source, fee.source)
        sku = f"{fee.source}/subscription"
        # Each price of the plan is a price point of the same SKU.
        sku_price = f"{sku}/{fee.amount_usd:.2f}-usd-a-month"
        start, end = (f"{day.isoformat()}T00:00:00Z" for day in (fee.start, fee.end))
        purchase = {
            **_NOT_APPLICABLE,
            "BilledCost": fee.amount_usd,
            "EffectiveCost": 0.0,
            "ContractedCost": fee.amount_usd,
            "ListCost": fee.amount_usd,
            "BillingAccountId": f"tokencur-{fee.source}",
            "BillingAccountName": f"{service} subscription",
            "BillingAccountType": "Subscription",
            "BillingCurrency": "USD",
            # A plan is billed from its own renewal day, not by calendar
            # month: the cycle is both what was invoiced and what it covers.
            "BillingPeriodStart": start,
            "BillingPeriodEnd": end,
            "ChargeCategory": "Purchase",
            "ChargeClass": None,
            "ChargeDescription": f"{service} subscription, as declared by the user: "
            f"${fee.amount_usd:,.2f} for {fee.start} to {fee.end}",
            "ChargeFrequency": "Recurring",
            "ChargePeriodStart": start,
            "ChargePeriodEnd": end,
            "ConsumedQuantity": None,
            "ConsumedUnit": None,
            "ContractedUnitPrice": fee.amount_usd,
            "HostProviderName": provider,
            "InvoiceDetailId": None,
            "InvoiceId": None,
            "InvoiceIssuerName": provider,
            "ListUnitPrice": fee.amount_usd,
            "PricingCategory": "Standard",
            "PricingCurrency": "USD",
            "PricingCurrencyContractedUnitPrice": fee.amount_usd,
            "PricingCurrencyEffectiveCost": 0.0,
            "PricingCurrencyListUnitPrice": fee.amount_usd,
            "PricingQuantity": 1.0,
            "PricingUnit": "Subscriptions",
            "ProviderName": provider,
            "PublisherName": provider,
            **_NO_REGION,
            "ResourceId": None,
            "ResourceName": None,
            "ResourceType": None,
            "ServiceCategory": "AI and Machine Learning",
            "ServiceName": service,
            "ServiceProviderName": provider,
            "ServiceSubcategory": "Generative AI",
            "SkuId": sku,
            "SkuMeter": "subscription",
            "SkuPriceDetails": None,
            "SkuPriceId": sku_price,
            "SubAccountId": None,
            "SubAccountName": None,
            "SubAccountType": None,
        }
        yield purchase
        if fee.unused:
            yield {
                **purchase,
                "BilledCost": 0.0,
                "EffectiveCost": fee.amount_usd,
                "PricingCurrencyEffectiveCost": fee.amount_usd,
                "ChargeCategory": "Usage",
                "ChargeDescription": f"{service} subscription, unused: no priced "
                f"usage recorded for {fee.start} to {fee.end}",
                "ChargeFrequency": "One-Time",
                "ConsumedQuantity": 0.0,  # FOCUS wants one on every usage row
                "ConsumedUnit": "Tokens",
                # FOCUS allows a SKU price one ChargeCategory.
                "SkuPriceId": f"{sku_price}/unused",
            }


def charge_rows(charges: Iterable[BilledCharge]) -> Iterator[dict]:
    """FOCUS rows for billed charges: real money, not showback.

    EffectiveCost is what the provider took. BilledCost repeats it for
    Anthropic's and OpenAI's cost reports. RunPod's charges draw down
    prepaid credits, so they are billed at 0, as FOCUS asks where a
    purchase already covers the charge (ADR 0027): the money was billed
    when the credits were bought.

    The unit price is the amount over the quantity, and ContractedCost is
    that price times the quantity: FOCUS checks that product exactly, and
    dividing then multiplying back can be off the amount by a rounding
    unit. ListCost is built the same way from the list amount when the
    bill states one (Anthropic's cost report), else from the amount. That
    price belongs to one pod, volume or report line, so its SkuPriceId
    names it: FOCUS allows a SKU price one unit price at a time.

    RunPod's pods are Compute rows and its network volumes Storage rows
    (ADR 0020), each a resource with its provider's id. Anthropic's and
    OpenAI's are AI and Machine Learning rows, one SKU per model or line
    item (ADR 0018), and no resource: a model is what was used, not
    something the account has. A report split by workspace, project, user or
    API key names them in their own columns.
    """
    for c in charges:
        start, end = parse_timestamp(c.period_start), parse_timestamp(c.period_end)
        if start is None or end is None:
            continue
        period_start = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        unit = c.unit.lower()
        detail = f", {c.detail}" if c.detail else ""
        quantity = c.quantity
        if not quantity:
            # Money for no measured usage: stated over the period, because
            # FOCUS wants a unit price on every usage row (ADR 0018).
            quantity = (end - start).total_seconds() / 3600
            detail += ", no usage in the bill: stated over the period"
        unit_price = c.amount_usd / quantity
        # A bill that states its list price (ADR 0018) sets ListCost apart.
        list_price = (c.amount_usd if c.list_usd is None else c.list_usd) / quantity
        prepaid = c.source in _PREPAID_SOURCES
        ai = c.source in ai_cost.SOURCES  # AI model usage, not compute
        details, region = None, _NO_REGION
        fields = ai_cost.fields_of(c) if ai else {}
        if ai:
            sku = f"{c.source}/{c.resource_id}"
            line = ai_cost.dimensions(c)
            sku_price = f"{sku}/{unit}/{line}" if line else f"{sku}/{unit}"
            category, subcategory = "AI and Machine Learning", "Generative AI"
            if c.resource_type == "AI model":
                details = _to_json(_model_properties(c.resource_id))
            elif c.unit == "Tokens":
                for end_of_item, tokens in _TOKENS_OF_LINE_ITEM.items():
                    if c.resource_id.endswith(end_of_item):
                        details = _to_json(tokens)
            if fields.get("inference_geo") == "us":
                region = _US_REGION
        elif c.resource_type == "network volume":
            sku = f"{c.source}/network-volume/{unit}"
            sku_price = f"{sku}/{c.resource_id}"
            category, subcategory = "Storage", "File Storage"
        else:
            sku = f"{c.source}/{unit}"
            sku_price = f"{sku}/{c.resource_id}"
            category, subcategory = "Compute", "Containers"
        yield {
            **_NOT_APPLICABLE,
            "BilledCost": 0.0 if prepaid else c.amount_usd,
            "EffectiveCost": c.amount_usd,
            "ContractedCost": unit_price * quantity,
            "ListCost": list_price * quantity,
            "BillingAccountId": f"tokencur-{c.source}",
            "BillingAccountName": f"{c.provider} account",
            "BillingAccountType": "Prepaid credits" if prepaid else "API organization",
            "BillingCurrency": "USD",
            "BillingPeriodStart": _fmt(period_start),
            "BillingPeriodEnd": _fmt(_next_month(period_start)),
            "ChargeCategory": "Usage",
            "ChargeClass": None,
            "ChargeDescription": f"{c.service} {c.resource_id}: {quantity:.2f} {unit}{detail}",
            "ChargeFrequency": "Usage-Based",
            "ChargePeriodStart": c.period_start,
            "ChargePeriodEnd": c.period_end,
            "ConsumedQuantity": float(quantity),
            "ConsumedUnit": c.unit,
            "ContractedUnitPrice": unit_price,
            "HostProviderName": c.provider,
            # Credits are drawn without an invoice, and the cost reports
            # name none.
            "InvoiceDetailId": None,
            "InvoiceId": None,
            "InvoiceIssuerName": c.provider,
            "ListUnitPrice": list_price,
            "PricingCategory": "Standard",
            # Priced in the billing currency: the PricingCurrency columns
            # repeat the billing ones.
            "PricingCurrency": "USD",
            "PricingCurrencyContractedUnitPrice": unit_price,
            "PricingCurrencyEffectiveCost": c.amount_usd,
            "PricingCurrencyListUnitPrice": list_price,
            "PricingQuantity": float(quantity),
            "PricingUnit": c.unit,
            "ProviderName": c.provider,
            "PublisherName": c.provider,
            **region,
            "ResourceId": None if ai else c.resource_id,
            "ResourceName": None,  # the bills give ids, not display names
            "ResourceType": None if ai else c.resource_type,
            "ServiceCategory": category,
            "ServiceName": c.service,
            "ServiceProviderName": c.provider,
            "ServiceSubcategory": subcategory,
            "SkuId": sku,
            "SkuMeter": f"{c.resource_type} {_METER_BY_UNIT.get(c.unit, unit)}",
            "SkuPriceDetails": details,
            "SkuPriceId": sku_price,
            **_sub_account(fields),
            **_requester(fields),
        }


def _sub_account(fields: Mapping[str, str]) -> dict[str, str | None]:
    """The workspace or project a cost report line names, if any. The
    reports give its id only, and FOCUS wants a name with every id."""
    account, kind = next(
        ((fields[key], kind) for key, kind in _SUB_ACCOUNT_FIELDS if key in fields),
        (None, None),
    )
    return {
        "SubAccountId": account,
        "SubAccountName": account,
        "SubAccountType": kind,
    }


def _requester(fields: Mapping[str, str]) -> dict[str, str | None]:
    """Who a cost report line says made the requests, if anyone.

    FOCUS tells the principal, the identity that has access, from the
    credential it came with. An API key is the credential of the user or
    service account behind it. With nobody behind it the key is the
    principal, and no credential: neither column repeats the other.
    """
    principal = fields.get("actor") or fields.get("user_id")
    credential = fields.get("api_key_id")
    if credential == principal:
        credential = None
    details = []
    if principal:
        kinds = (kind for start, kind in _IDENTITY_TYPES if principal.startswith(start))
        details.append(("Principal", next(kinds, "Federated Identity")))
    if credential:
        details.append(("Credential", "API Key"))
    return {
        "PrincipalId": principal,
        "CredentialId": credential,
        # The reports' names and e-mail addresses are never read.
        "RequesterDetails": _to_json(
            [{"key": key, "value": {"Type": kind}} for key, kind in details]
        )
        if details
        else None,
    }


def unpriced_models(records: Iterable[UsageRecord]) -> dict[str, int]:
    """Count records that to_focus_rows would skip, by model."""
    counts: dict[str, int] = {}
    for record in records:
        if rates_for(record.model) is None:
            counts[record.model] = counts.get(record.model, 0) + 1
    return counts


def undated_count(records: Iterable[UsageRecord]) -> int:
    """Count records that to_focus_rows would skip for want of a date."""
    return sum(1 for r in records if parse_timestamp(r.timestamp) is None)


def _record_rows(
    record: UsageRecord,
    rates: ModelRates,
    charge_start: datetime,
    contracted: float,
    fee_rate: float,
) -> Iterator[dict]:
    period_start = charge_start.replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )
    provider = provider_for(record.source)
    service = _SERVICE_BY_SOURCE.get(record.source, record.source)
    uncached = _uncached(record, rates)
    # Columns that are the same for every bucket of this record, built
    # once: an export writes up to five rows per record.
    shared = {
        **_NOT_APPLICABLE,
        # Nobody invoices a call by itself. FOCUS asks for 0 where the row
        # does not come from who invoices, and where another charge, the
        # subscription, covers it (ADR 0027).
        "BilledCost": 0.0,
        "BillingAccountId": "tokencur-local",
        "BillingAccountName": "Local AI usage (showback)",
        "BillingAccountType": "Showback",
        "BillingCurrency": "USD",
        "BillingPeriodStart": _fmt(period_start),
        "BillingPeriodEnd": _fmt(_next_month(period_start)),
        "ChargeCategory": "Usage",
        "ChargeClass": None,
        "ChargeFrequency": "Usage-Based",
        "ChargePeriodStart": _fmt(_floor_hour(charge_start)),
        "ChargePeriodEnd": _fmt(_floor_hour(charge_start + timedelta(hours=1))),
        "ConsumedUnit": "Tokens",
        "HostProviderName": provider,
        # Showback charges have no invoice; the spec requires an
        # explicit null in that case.
        "InvoiceDetailId": None,
        "InvoiceId": None,
        "InvoiceIssuerName": provider,
        "PricingCategory": "Standard",
        # Priced in the billing currency: the PricingCurrency columns
        # repeat the billing ones.
        "PricingCurrency": "USD",
        # The unit of the providers' price lists: USD per million tokens.
        "PricingUnit": "1000000 Tokens",
        "ProviderName": provider,
        "PublisherName": provider,
        **(_US_REGION if "us" in record.price_modifiers.split("+") else _NO_REGION),
        # A session has an id the agent generated and no display name.
        "ResourceId": record.session_id or None,
        "ResourceName": None,
        "ResourceType": "AI agent session" if record.session_id else None,
        "ServiceCategory": "AI and Machine Learning",
        "ServiceName": service,
        "ServiceProviderName": provider,
        "ServiceSubcategory": "Generative AI",
        "SubAccountId": record.workspace or None,
        "SubAccountName": record.workspace or None,
        "SubAccountType": "Workspace" if record.workspace else None,
    }
    # What sets a call's price beyond its model is a price point of the
    # same SKU: SkuPriceId names it, ListUnitPrice carries it. FOCUS asks
    # for "a distinct SKU Price ID for each individual pricing tier", so a
    # prompt that pays the higher price takes an id of its own, and the
    # lower price keeps the id the SKU always had: ids stay consistent.
    long_prompt = record.prompt_tokens > LONG_PROMPT_TOKENS
    tier = prompt_tier(record.model, charge_start.date(), long_prompt)
    price_point, notes = [], []
    if tier == LONG_PROMPT:
        price_point.append(_LONG_PROMPT_ID)
        notes.append(f"prompt {tier}")
    if record.price_modifiers:  # fast mode, US-only, batch
        price_point.append(record.price_modifiers)
        notes.append(record.price_modifiers)
    note = f" ({', '.join(notes)})" if notes else ""

    for attribute, sku_suffix, label, rate_attribute in _BUCKETS:
        quantity = getattr(record, attribute)
        if not quantity:
            continue
        if (
            attribute == "cache_write_5m_tokens"
            and record.source not in _SAYS_CACHE_TTL
        ):
            sku_suffix, label = "cache-write", "cache write tokens"
        priced = quantity / 1_000_000  # in PricingUnit
        unit_price = getattr(rates, rate_attribute)
        contracted_price = unit_price * contracted
        # ListCost and ContractedCost are their unit price times the
        # quantity, the product FOCUS checks exactly.
        list_cost = priced * unit_price
        effective_cost = list_cost * fee_rate
        sku = f"{record.model}/{sku_suffix}"
        yield {
            **shared,
            "EffectiveCost": effective_cost,
            "ContractedCost": priced * contracted_price,
            "ListCost": list_cost,
            "ChargeDescription": f"{record.model} {label} via {service}{note}",
            # Quantities as decimals: FOCUS metric columns must not
            # schema-infer as integers.
            "ConsumedQuantity": float(quantity),
            "ContractedUnitPrice": contracted_price,
            "ListUnitPrice": unit_price,
            "PricingCurrencyContractedUnitPrice": contracted_price,
            "PricingCurrencyEffectiveCost": effective_cost,
            "PricingCurrencyListUnitPrice": unit_price,
            "PricingQuantity": priced,
            "SkuId": sku,
            "SkuMeter": label,
            "SkuPriceDetails": _price_details(
                record.model, sku_suffix, record.price_modifiers, tier, uncached
            ),
            "SkuPriceId": "/".join([sku, *price_point]),
        }


def _uncached(record: UsageRecord, rates: ModelRates) -> bool:
    """Whether the record's input tokens are known to have missed the cache.

    That takes a provider that meters cache writes apart and a log that
    counts them apart. Otherwise one input meter holds the tokens that were
    written to the cache and those that were not, and FOCUS wants no
    TokenCacheAction there: "Uncached" would misdescribe some of them.
    """
    return rates.cache_write_5m > 0 and record.source in _COUNTS_CACHE_WRITES


@cache
def _price_details(
    model: str, sku_suffix: str, price_modifiers: str, tier: str, uncached: bool
) -> str:
    """SkuPriceDetails of a token SKU price, a JSON object: which model,
    what kind of tokens, and the request options and prompt length that
    set the price, if any.

    FOCUS 1.5 defines no property for a price by prompt length, so
    x_PromptLength is custom. It is text because a number there would have
    to be per priced token. x_PricedAs names the model whose list price
    stands in for one that has none of its own (ADR 0002).
    """
    properties = _model_properties(model) | _PRICE_PROPERTIES[sku_suffix]
    if sku_suffix == "input" and not uncached:
        del properties["TokenCacheAction"]
    properties.update(_CUSTOM_PRICE_PROPERTIES[sku_suffix])
    if price_modifiers:
        properties["x_RequestOptions"] = price_modifiers
    if tier:
        properties["x_PromptLength"] = tier
    if proxy := proxy_for(model):
        properties["x_PricedAs"] = proxy
    return _to_json(properties)


def _model_properties(model: str) -> dict[str, str]:
    """The FOCUS-defined SKU price properties that name a model.

    ModelId is the model as the source names it. ModelFamily and
    ModelVersion are left out: no source states them, and parsing them out
    of a model id would be a guess (ADR 0023).
    """
    developer = model_developer(model)
    return ({"ModelDeveloper": developer} if developer else {}) | {"ModelId": model}


def _to_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


def _floor_hour(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)


def _next_month(period_start: datetime) -> datetime:
    if period_start.month == 12:
        return period_start.replace(year=period_start.year + 1, month=1)
    return period_start.replace(month=period_start.month + 1)


def _fmt(moment: datetime) -> str:
    """FOCUS datetimes: ISO 8601 UTC with Z suffix."""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
