import json

import pytest

from tokencur.focus import (
    FOCUS_COLUMNS,
    charge_rows,
    model_developer,
    to_focus_rows,
    undated_count,
    unpriced_models,
)
from tokencur.pricing import record_cost_usd
from tokencur.records import BilledCharge, UsageRecord


def _record(**overrides) -> UsageRecord:
    defaults = dict(
        timestamp="2026-07-01T10:23:45.500Z",
        workspace="my-workspace",
        session_id="sess-1",
        model="claude-opus-4-8",
        input_tokens=1000,
        output_tokens=500,
        cache_read_tokens=2000,
        cache_write_5m_tokens=300,
        cache_write_1h_tokens=0,
        source="claude-code",
    )
    defaults.update(overrides)
    return UsageRecord(**defaults)


def test_explodes_into_one_row_per_nonzero_bucket():
    rows = list(to_focus_rows([_record()]))

    assert len(rows) == 4  # 1h cache writes are zero → no row
    assert {r["SkuId"] for r in rows} == {
        "claude-opus-4-8/input",
        "claude-opus-4-8/output",
        "claude-opus-4-8/cache-read",
        "claude-opus-4-8/cache-write-5m",
    }


def test_row_costs_sum_to_record_cost():
    record = _record()
    rows = list(to_focus_rows([record]))

    assert sum(r["ListCost"] for r in rows) == pytest.approx(record_cost_usd(record))
    for r in rows:
        assert r["ContractedCost"] == r["ListCost"]  # no contract, no discount


@pytest.mark.parametrize("discounts", [None, {"Anthropic": 0.15}])
def test_usage_from_logs_is_never_billed(discounts):
    """No provider invoices an agent's call, so BilledCost is 0, with or
    without a negotiated price. With no fee declared tokencur knows of no
    charge that covers it either: EffectiveCost equals BilledCost, and the
    usage value is in ListCost."""
    for row in to_focus_rows([_record()], discounts):
        assert row["BilledCost"] == row["EffectiveCost"] == 0.0
        assert row["ListCost"] > 0


def test_tokens_are_priced_per_million_as_in_the_price_lists():
    row = next(to_focus_rows([_record()]))  # 1,000 input tokens at $5/MTok

    assert (row["ConsumedQuantity"], row["ConsumedUnit"]) == (1000.0, "Tokens")
    assert (row["PricingQuantity"], row["PricingUnit"]) == (0.001, "1000000 Tokens")
    assert row["ListUnitPrice"] == 5.0
    assert row["ListCost"] == pytest.approx(0.005)


def test_focus_semantics_and_formats():
    (row, *_) = to_focus_rows([_record()])

    assert set(row) == set(FOCUS_COLUMNS)
    assert row["ChargePeriodStart"] == "2026-07-01T10:00:00Z"
    assert row["ChargePeriodEnd"] == "2026-07-01T11:00:00Z"
    assert row["BillingPeriodStart"] == "2026-07-01T00:00:00Z"
    assert row["BillingPeriodEnd"] == "2026-08-01T00:00:00Z"
    assert row["ChargeCategory"] == "Usage"
    assert isinstance(row["PricingQuantity"], float)  # decimal, not int
    assert row["InvoiceId"] is None  # showback: no invoice, explicit null
    assert row["ServiceSubcategory"] == "Generative AI"
    assert row["ProviderName"] == "Anthropic"
    assert row["ServiceName"] == "Claude Code"
    assert row["SubAccountId"] == "my-workspace"


def test_focus_1_3_columns():
    rows = {r["SkuId"]: r for r in to_focus_rows([_record()])}
    row = rows["claude-opus-4-8/cache-write-5m"]

    # 1.3 splits ProviderName: who sells the service, who runs it.
    assert row["ServiceProviderName"] == row["HostProviderName"] == "Anthropic"
    assert (row["BillingAccountType"], row["SubAccountType"]) == (
        "Showback",
        "Workspace",
    )
    assert row["SkuMeter"] == "cache write (5m TTL) tokens"
    assert json.loads(row["SkuPriceDetails"])["x_CacheTtl"] == "5m"
    assert row["PricingCurrency"] == "USD"
    assert row["PricingCurrencyListUnitPrice"] == row["ListUnitPrice"]
    assert row["PricingCurrencyEffectiveCost"] == row["EffectiveCost"]
    # Features no source has are explicit nulls, never left out.
    assert row["CommitmentDiscountId"] is None
    assert row["RegionId"] is None
    assert row["Tags"] is None


def test_costs_are_exactly_unit_price_times_quantity_under_a_discount():
    """The Foundation's validator compares cost = unit price x quantity
    without tolerance, so the costs are built as that product."""
    for row in to_focus_rows([_record()], discounts={"Anthropic": 0.15}):
        quantity = row["PricingQuantity"]
        assert row["ListCost"] == row["ListUnitPrice"] * quantity
        assert row["ContractedCost"] == row["ContractedUnitPrice"] * quantity
        assert row["ContractedUnitPrice"] == pytest.approx(row["ListUnitPrice"] * 0.85)


def test_unpriced_records_are_skipped_and_counted():
    records = [_record(), _record(model="mystery-model")]

    rows = list(to_focus_rows(records))
    assert all(r["SkuId"].startswith("claude-opus-4-8/") for r in rows)
    assert unpriced_models(records) == {"mystery-model": 1}


def test_focus_1_4_columns():
    charge = BilledCharge(
        source="runpod",
        record_id="pod@2026-09-30T00:00:00Z",
        period_start="2026-09-30T00:00:00Z",
        period_end="2026-10-01T00:00:00Z",
        provider="RunPod",
        service="RunPod Pods",
        resource_id="pod",
        resource_type="GPU pod",
        quantity=2.5,
        unit="Hours",
        amount_usd=1.05,
    )
    rows = [*to_focus_rows([_record()]), *charge_rows([charge])]

    for row in rows:
        # No commitment programs, no payable invoices: explicit nulls.
        assert row["CommitmentProgramEligibilityDetails"] is None
        assert row["InvoiceDetailId"] is None
        # 1.4's text removes these; its rule files still require them.
        assert row["ProviderName"] == row["ServiceProviderName"]
        assert row["PublisherName"] == row["ServiceProviderName"]


def test_focus_1_5_columns():
    """1.5's requester and allocated-service columns: no source has a
    principal, a credential or a cost allocation, so explicit nulls."""
    for row in to_focus_rows([_record()]):
        for column in (
            "AllocatedServiceName",
            "CredentialId",
            "PrincipalId",
            "RequesterDetails",
        ):
            assert column in FOCUS_COLUMNS
            assert row[column] is None


def test_token_properties_follow_focus_1_5_ai_model_billing():
    """Each token SKU carries FOCUS 1.5's TokenDirection and
    TokenCacheAction; output, generated in a response, has no
    TokenCacheAction. The custom properties stay beside them."""
    record = _record(cache_write_1h_tokens=40)
    details = {
        r["SkuId"].rsplit("/", 1)[1]: json.loads(r["SkuPriceDetails"])
        for r in to_focus_rows([record])
    }

    expected = {
        "input": ("Input", "Uncached", "input"),
        "output": ("Output", None, "output"),
        "cache-read": ("Input", "Read", "cache read"),
        "cache-write-5m": ("Input", "Write", "cache write"),
        "cache-write-1h": ("Input", "Write", "cache write"),
    }
    assert set(details) == set(expected)
    for suffix, (direction, cache_action, token_type) in expected.items():
        properties = details[suffix]
        assert properties["ModelDeveloper"] == "Anthropic"
        assert properties["ModelId"] == "claude-opus-4-8"
        assert properties["TokenDirection"] == direction
        assert properties.get("TokenCacheAction") == cache_action
        assert properties["x_TokenType"] == token_type
    assert details["cache-write-1h"]["x_CacheTtl"] == "1h"
    # Only TokenDirection and TokenCacheAction come from FOCUS; every other
    # property is custom ("x_"), as the spec requires.
    focus_keys = {"ModelDeveloper", "ModelId", "TokenDirection", "TokenCacheAction"}
    for properties in details.values():
        assert all(k in focus_keys or k.startswith("x_") for k in properties)


def test_a_cache_write_says_how_long_it_is_kept_only_when_the_log_does():
    """Claude Code logs it. OpenAI keeps what is written 30 minutes or 12
    hours, and Codex's logs do not say which."""
    calls = [_record(), _record(source="codex", model="gpt-5.6-sol")]
    claude, codex = (
        row for row in to_focus_rows(calls) if "cache-write" in row["SkuId"]
    )

    assert claude["SkuId"] == "claude-opus-4-8/cache-write-5m"
    assert json.loads(claude["SkuPriceDetails"])["x_CacheTtl"] == "5m"
    assert codex["SkuId"] == "gpt-5.6-sol/cache-write"
    assert codex["SkuMeter"] == "cache write tokens"
    details = json.loads(codex["SkuPriceDetails"])
    assert (details["TokenDirection"], details["TokenCacheAction"]) == (
        "Input",
        "Write",
    )
    assert "x_CacheTtl" not in details


def test_cached_tokens_are_not_also_counted_as_uncached_input():
    """1.5: ConsumedQuantity on a row with neither "Read" nor "Write" does
    not count a token a Read or Write row counts. The input row holds only
    the uncached tokens, so the Input rows add up to the request once."""
    record = _record(cache_write_1h_tokens=40)
    rows = list(to_focus_rows([record]))

    def consumed(action: str) -> float:
        return sum(
            r["ConsumedQuantity"]
            for r in rows
            if json.loads(r["SkuPriceDetails"]).get("TokenCacheAction") == action
        )

    assert consumed("Uncached") == record.input_tokens
    assert consumed("Read") == record.cache_read_tokens
    assert consumed("Write") == (
        record.cache_write_5m_tokens + record.cache_write_1h_tokens
    )


@pytest.mark.parametrize(
    ("model", "developer"),
    [
        ("claude-opus-5-5", "Anthropic"),
        ("us.anthropic.claude-sonnet-4-5-20250929-v1:0", "Anthropic"),
        ("gpt-5.2-codex", "OpenAI"),
        ("o4-mini", "OpenAI"),
        ("moonshot-ai/kimi-k2-0711-preview", "Moonshot AI"),
        ("glm-4.6", None),
        ("opus", None),
    ],
)
def test_model_developer_from_the_model_name(model, developer):
    assert model_developer(model) == developer


def test_provider_mapping_per_source():
    rows = list(
        to_focus_rows(
            [
                _record(source="codex", model="gpt-5.2-codex"),
                _record(source="kimi-code", model="moonshot-ai/kimi-k2-0711-preview"),
            ]
        )
    )
    providers = {r["ProviderName"] for r in rows}
    assert providers == {"OpenAI", "Moonshot AI"}


@pytest.mark.parametrize("timestamp", ["", "not-a-timestamp", "2026-13-45T99:00:00Z"])
def test_undated_records_are_skipped_and_counted(timestamp):
    """No date is ever invented. A missing timestamp used to land on
    1970-01-01 and a malformed one crashed the export; both are now
    skipped and counted, like unpriced usage."""
    records = [_record(timestamp=timestamp), _record()]

    rows = list(to_focus_rows(records))

    assert rows
    assert all(r["ChargePeriodStart"].startswith("2026-07-01") for r in rows)
    assert undated_count(records) == 1


def test_a_priced_option_is_its_own_sku_price():
    rows = list(
        to_focus_rows([_record(model="claude-opus-5-5", price_modifiers="fast")])
    )

    out = next(r for r in rows if r["SkuId"].endswith("/output"))
    assert out["SkuId"] == "claude-opus-5-5/output"
    assert out["SkuPriceId"] == "claude-opus-5-5/output/fast"
    assert out["ListUnitPrice"] == pytest.approx(40)  # $40/MTok
    assert out["ChargeDescription"].endswith("(fast)")
    assert json.loads(out["SkuPriceDetails"]) == {
        "ModelDeveloper": "Anthropic",
        "ModelId": "claude-opus-5-5",
        "TokenDirection": "Output",
        "x_TokenType": "output",
        "x_RequestOptions": "fast",
    }


def test_each_price_by_prompt_length_is_its_own_sku_price():
    """FOCUS: tiered pricing uses "a distinct SKU Price ID for each
    individual pricing tier". The lower tier keeps the id the SKU had
    before the card knew of two, since ids must stay consistent."""

    def output_row(input_tokens: int, modifiers: str = "") -> dict:
        call = _record(
            model="claude-haiku-5-5",
            input_tokens=input_tokens,
            cache_read_tokens=0,
            cache_write_5m_tokens=0,
            price_modifiers=modifiers,
        )
        return next(
            r for r in to_focus_rows([call]) if r["SkuMeter"] == "output tokens"
        )

    short, long = output_row(100_000), output_row(100_001)

    assert short["SkuId"] == long["SkuId"] == "claude-haiku-5-5/output"
    assert short["SkuPriceId"] == "claude-haiku-5-5/output"
    assert long["SkuPriceId"] == "claude-haiku-5-5/output/prompt-over-100k"
    assert short["ListUnitPrice"] == pytest.approx(0.50)
    assert long["ListUnitPrice"] == pytest.approx(2.50)
    assert "prompt" not in short["ChargeDescription"]
    assert long["ChargeDescription"].endswith("(prompt over 100,000 tokens)")
    assert json.loads(long["SkuPriceDetails"]) == {
        "ModelDeveloper": "Anthropic",
        "ModelId": "claude-haiku-5-5",
        "TokenDirection": "Output",
        "x_TokenType": "output",
        "x_PromptLength": "over 100,000 tokens",
    }
    lengths = [
        json.loads(r["SkuPriceDetails"])["x_PromptLength"] for r in (short, long)
    ]
    assert lengths == ["up to 100,000 tokens", "over 100,000 tokens"]

    batch = output_row(100_001, "batch")
    assert batch["SkuPriceId"] == "claude-haiku-5-5/output/prompt-over-100k/batch"
    assert batch["ListUnitPrice"] == pytest.approx(1.25)
    assert batch["ChargeDescription"].endswith("(prompt over 100,000 tokens, batch)")


def test_a_model_with_one_price_says_nothing_of_prompt_length():
    rows = list(to_focus_rows([_record(input_tokens=900_000)]))

    assert rows
    for row in rows:
        assert row["SkuPriceId"] == row["SkuId"]
        assert "x_PromptLength" not in json.loads(row["SkuPriceDetails"])


def test_a_price_that_stands_in_for_another_says_so():
    """Kimi Code's model has no published price: its rows are valued at
    Kimi K2.6's, and each one names it."""
    alias = _record(source="kimi-code", model="kimi-k2.7-code-highspeed")

    for row in to_focus_rows([alias]):
        assert json.loads(row["SkuPriceDetails"])["x_PricedAs"] == "kimi-k2.6"
    for row in to_focus_rows([_record()]):
        assert "x_PricedAs" not in json.loads(row["SkuPriceDetails"])


def test_a_negotiated_discount_lowers_contracted_cost_not_list_cost():
    """FOCUS keeps the public price in ListCost; a contract's discount shows
    in ContractedCost."""
    list_rows = list(to_focus_rows([_record()]))
    rows = list(to_focus_rows([_record()], discounts={"Anthropic": 0.15}))

    for plain, discounted in zip(list_rows, rows, strict=True):
        assert discounted["ListCost"] == plain["ListCost"]
        assert discounted["ContractedCost"] == pytest.approx(plain["ListCost"] * 0.85)


def test_a_discount_applies_only_to_its_provider():
    rows = list(
        to_focus_rows(
            [_record(source="codex", model="gpt-5.4")], discounts={"Anthropic": 0.5}
        )
    )

    assert all(r["ContractedCost"] == r["ListCost"] for r in rows)
