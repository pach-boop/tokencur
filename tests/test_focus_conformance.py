"""The rules of FOCUS 1.5 that its validator does not run.

CI runs the Foundation's validator on a sample export with every kind of
row tokencur writes (``scripts/validate_focus.py``). It skips each rule it
cannot decide from the data alone, 379 of 730, and a green run hid a wrong
BilledCost (ADR 0027). These tests check, on that same sample, the skipped
rules that tokencur's rows could break. A quoted rule is the text of the
specification, tag v1.5; docs/focus-conformance.md lists them all, and the
ones the export does not meet.
"""

import csv
import importlib.util
import json
import re
from collections import defaultdict
from pathlib import Path

import pytest

from tokencur.focus import FOCUS_COLUMNS

_ROOT = Path(__file__).parent.parent
_SCRIPT = _ROOT / "scripts/validate_focus.py"
_spec = importlib.util.spec_from_file_location("validate_focus", _SCRIPT)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

USAGE, FEES = "Showback", "Subscription"
CREDITS, REPORTS = "Prepaid credits", "API organization"


@pytest.fixture(scope="module")
def rows(tmp_path_factory) -> list[dict[str, str]]:
    """The sample as a reader of the CSV gets it: "" is null."""
    path = tmp_path_factory.mktemp("sample") / "focus.csv"
    written = gate.write_sample(path)
    with path.open(encoding="utf-8", newline="") as fh:
        sample = list(csv.DictReader(fh))
    assert len(sample) == written
    return sample


def _of(rows, *kinds: str) -> list[dict[str, str]]:
    chosen = [row for row in rows if row["BillingAccountType"] in kinds]
    assert chosen, f"no {kinds} rows in the sample"
    return chosen


def test_the_sample_has_every_kind_of_row(rows):
    assert {row["BillingAccountType"] for row in rows} == {
        USAGE,
        FEES,
        CREDITS,
        REPORTS,
    }
    shares = {float(row["EffectiveCost"]) > 0 for row in _of(rows, USAGE)}
    assert shares == {True, False}  # usage a fee covers, and usage none does
    # Cycles whose fee went unused have a usage row of their own.
    assert {row["ChargeCategory"] for row in _of(rows, FEES)} == {"Purchase", "Usage"}


def test_the_conformance_page_covers_every_column_and_names_real_tests():
    """The page says who checks each rule: a column it leaves out, or a
    test that is gone, would make it untrue."""
    page = (_ROOT / "docs/focus-conformance.md").read_text(encoding="utf-8")
    named = set(re.findall(r"`([^`\n]+)`", page))
    assert set(FOCUS_COLUMNS) - named == set()
    assert {name for name in named if name.startswith("test_")} <= set(globals())
    files = [name for name in named if name.startswith("tests/")]
    assert files and all((_ROOT / name).is_file() for name in files)


# --- the four costs ----------------------------------------------------------


def test_billed_cost_is_only_what_was_invoiced(rows):
    """BilledCost "MUST reflect amounts as invoiced by the
    InvoiceIssuerName, not estimated or inferred values", and "MUST be 0
    for charges that are fully covered by one or more covering charges"."""
    for row in _of(rows, USAGE, CREDITS, FEES, REPORTS):
        invoiced = (
            row["ChargeCategory"] == "Purchase" or row["BillingAccountType"] == REPORTS
        )
        assert (float(row["BilledCost"]) > 0) == invoiced


def test_effective_cost_equals_billed_cost_where_nothing_covers_the_charge(rows):
    """EffectiveCost "MUST equal BilledCost when ChargeCategory is "Usage"
    and the charge is not covered by other eligible charges"."""
    fees = _purchases(rows)
    for row in _of(rows, USAGE):
        covered = any(_covers(fee, row) for fee in fees)
        assert covered or row["EffectiveCost"] == row["BilledCost"]
    for row in _of(rows, REPORTS):
        assert row["EffectiveCost"] == row["BilledCost"]


def test_a_purchase_that_covers_usage_has_no_effective_cost(rows):
    """EffectiveCost "MUST be 0 when ChargeCategory is "Purchase" and the
    purchase is intended to cover related eligible charges"."""
    purchases = _purchases(rows)
    assert {row["BillingAccountType"] for row in purchases} == {FEES}
    for row in purchases:
        assert float(row["EffectiveCost"]) == 0


def test_covered_usage_costs_what_was_billed_to_cover_it(rows):
    """ "The sum of EffectiveCost across all related covering and covered
    charges MUST equal the sum of BilledCost across the same set of
    charges, within the charge period of the covering charges"."""
    usage = [row for row in _of(rows, USAGE, FEES) if row["ChargeCategory"] == "Usage"]
    for fee in _purchases(rows):
        costs = sum(float(row["EffectiveCost"]) for row in usage if _covers(fee, row))
        if fee["ChargePeriodEnd"] > gate.TODAY.isoformat():
            assert costs == 0  # in progress, with no usage yet to carry its fee
        else:
            assert costs == pytest.approx(float(fee["BilledCost"]))


def test_a_fee_nobody_used_has_a_row_that_says_so(rows):
    """The dataset "MUST include charges representing unused portions of a
    commitment when the commitment is not fully utilized"."""
    unused = [row for row in _of(rows, FEES) if row["ChargeCategory"] == "Usage"]
    for row in unused:
        assert (float(row["BilledCost"]), float(row["ConsumedQuantity"])) == (0, 0)
        assert float(row["EffectiveCost"]) == float(row["ListCost"]) > 0
        assert not any(_covers(row, call) for call in _of(rows, USAGE))


def _purchases(rows) -> list[dict[str, str]]:
    return [row for row in rows if row["ChargeCategory"] == "Purchase"]


def _covers(fee: dict[str, str], row: dict[str, str]) -> bool:
    return (
        row["ServiceName"] == fee["ServiceName"]
        and fee["ChargePeriodStart"]
        <= row["ChargePeriodStart"]
        < fee["ChargePeriodEnd"]
    )


def test_the_pricing_currency_columns_repeat_the_billing_ones(rows):
    """Prices are in the billing currency, US dollars, on every row."""
    for row in rows:
        assert row["PricingCurrency"] == row["BillingCurrency"] == "USD"
        assert row["PricingCurrencyEffectiveCost"] == row["EffectiveCost"]
        assert row["PricingCurrencyListUnitPrice"] == row["ListUnitPrice"]
        assert row["PricingCurrencyContractedUnitPrice"] == row["ContractedUnitPrice"]


# --- SKUs and their prices ---------------------------------------------------


@pytest.mark.parametrize(
    ("column", "per"),
    [
        ("SkuId", ()),
        ("PricingUnit", ()),
        ("ChargeCategory", ()),
        ("SkuPriceDetails", ()),
        ("ListUnitPrice", ("ChargePeriodStart",)),
    ],
)
def test_a_sku_price_id_stands_for_one_price(rows, column, per):
    """SkuPriceId "MUST have one and only one" parent SkuId and
    PricingUnit, and one ListUnitPrice for a given ChargePeriodStart."""
    seen = defaultdict(set)
    for row in rows:
        key = (row["ServiceProviderName"], row["SkuPriceId"], *(row[c] for c in per))
        seen[key].add(row[column])
    assert {key: values for key, values in seen.items() if len(values) > 1} == {}


def test_every_row_has_a_quantity_and_its_prices(rows):
    """ListUnitPrice, ContractedUnitPrice and PricingQuantity "MUST NOT be
    null when ChargeCategory is "Usage" or "Purchase""."""
    for row in rows:
        quantity = float(row["PricingQuantity"])
        assert quantity > 0
        assert float(row["ListUnitPrice"]) * quantity == float(row["ListCost"])
        contracted = float(row["ContractedUnitPrice"]) * quantity
        assert contracted == float(row["ContractedCost"])


def test_only_usage_consumes(rows):
    """ConsumedQuantity "MUST be null when ChargeCategory is not "Usage""."""
    for row in rows:
        consumed = {row["ConsumedQuantity"] == "", row["ConsumedUnit"] == ""}
        assert consumed == {row["ChargeCategory"] != "Usage"}


def test_token_properties_say_what_each_row_meters(rows):
    """TokenDirection "MUST NOT" appear "when the SKU Price does not meter
    tokens"; TokenCacheAction "MUST NOT" appear on response tokens, nor
    where one meter holds the tokens written to the cache and the rest."""
    actions = defaultdict(set)
    for row in rows:
        details = json.loads(row["SkuPriceDetails"] or "{}")
        meters_tokens = row["PricingUnit"].endswith("Tokens")
        if row["SkuId"] == "openai/gpt-fixture, tokens":
            meters_tokens = False  # its bill does not say which tokens
        assert ("TokenDirection" in details) == meters_tokens
        if meters_tokens:
            kind = (row["ServiceName"], details["x_TokenType"])
            actions[kind].add(details.get("TokenCacheAction"))
    assert actions["Claude Code", "input"] == {"Uncached"}
    assert actions["Codex CLI", "input"] == {None}  # not all its logs split writes
    for service in ("Claude Code", "Codex CLI", "Kimi Code"):
        assert actions[service, "output"] == {None}
        assert actions[service, "cache read"] == {"Read"}
    assert actions["Claude Code", "cache write"] == {"Write"}
    # OpenAI's "input" leaves out only the cache tokens it bills apart.
    assert actions["OpenAI API", "input"] == {None}
    assert actions["OpenAI API", "output"] == {None}


def test_price_properties_are_the_ones_focus_defines_or_custom(rows):
    """ "Property key MUST begin with the string "x_" unless it is a
    FOCUS-defined property", and the values are plain, not nested."""
    defined = {
        "ModelDeveloper",
        "ModelId",
        "TokenCacheAction",
        "TokenDirection",
    }
    for row in rows:
        for key, value in json.loads(row["SkuPriceDetails"] or "{}").items():
            assert key in defined or key.startswith("x_")
            assert isinstance(value, str) and value


# --- resources and regions ---------------------------------------------------


def test_a_resource_has_a_type_and_no_made_up_name(rows):
    """ResourceType "MUST be null when ResourceId is null", and
    ResourceName "MUST NOT duplicate ResourceId when the resource is not
    provisioned interactively or only has a system-generated ResourceId"."""
    for row in rows:
        assert (row["ResourceType"] == "") == (row["ResourceId"] == "")
        assert row["ResourceName"] == ""  # no source gives a display name
    assert {row["ResourceId"] for row in _of(rows, FEES, REPORTS)} == {""}
    assert all(row["ResourceId"] for row in _of(rows, CREDITS))


def test_a_sub_account_the_source_names_is_exported(rows):
    """SubAccountId "MUST NOT be null when a charge is related to a sub
    account": a project directory, a workspace, an OpenAI project."""
    for row in rows:
        assert row["SubAccountName"] == row["SubAccountId"]
        assert (row["SubAccountType"] == "") == (row["SubAccountId"] == "")
    assert {
        (row["SubAccountId"], row["SubAccountType"]) for row in _of(rows, REPORTS)
    } == {
        ("wrkspc_fixture01", "Workspace"),
        ("proj_fixture01", "Project"),
        ("", ""),  # the report does not say
    }
    assert {row["SubAccountId"] for row in _of(rows, FEES, CREDITS)} == {""}


def test_who_made_the_requests_is_exported_when_a_report_says(rows):
    """PrincipalId and CredentialId "MUST NOT be null" when the source
    publishes an identifier, "neither column repeats the other's value", and
    RequesterDetails has an entry for each, with its type."""
    named = {
        (row["PrincipalId"], row["CredentialId"], row["RequesterDetails"])
        for row in _of(rows, REPORTS)
    }
    arn = "arn:aws:iam::000000000000:role/fixture"
    assert named == {
        ("user_fixture01", "apikey_fixture01", _who("User", "API Key")),
        ("svac_fixture01", "", _who("Service Account")),
        # A key nobody is behind is the principal itself.
        ("apikey_fixture02", "", _who("API Key")),
        (arn, "", _who("Federated Identity")),
        ("", "", ""),
    }
    for row in _of(rows, USAGE, FEES, CREDITS):  # the logs name nobody
        assert row["PrincipalId"] == row["CredentialId"] == ""
        assert row["RequesterDetails"] == ""


def _who(*kinds: str) -> str:
    entries = zip(("Principal", "Credential"), kinds, strict=False)
    return json.dumps(
        [{"key": key, "value": {"Type": kind}} for key, kind in entries],
        separators=(",", ":"),
    )


def test_the_region_a_source_states_is_exported(rows):
    """RegionId "MUST NOT be null when a resource or service is operated in
    or managed from a distinct region": US-only inference is."""
    for row in rows:
        us_only = '"x_RequestOptions":"fast+us"' in row["SkuPriceDetails"]
        assert (row["RegionId"], row["RegionName"]) == (
            ("us", "US") if us_only else ("", "")
        )
    assert any(row["RegionId"] for row in rows)


# --- formats -----------------------------------------------------------------

_UNIT = re.compile(
    r"(\d+ )?(Tokens|Hours|GB|GiB-Hours|Requests|Images|Characters|Subscriptions)"
)
_NUMBER = re.compile(r"-?\d+(\.\d+)?([eE]-?\d+)?")
_NUMERIC = (
    *("BilledCost", "EffectiveCost", "ListCost", "ContractedCost"),
    *("ListUnitPrice", "ContractedUnitPrice", "PricingQuantity"),
    *("ConsumedQuantity", "PricingCurrencyEffectiveCost"),
    *("PricingCurrencyListUnitPrice", "PricingCurrencyContractedUnitPrice"),
)


def test_units_and_numbers_are_written_as_focus_asks(rows):
    """Units are capitalized nouns with a whole number in front at most;
    numbers have no sign but a minus, also in an exponent."""
    for row in rows:
        assert _UNIT.fullmatch(row["PricingUnit"])
        assert row["ConsumedUnit"] == "" or _UNIT.fullmatch(row["ConsumedUnit"])
        for column in _NUMERIC:
            value = row[column]
            assert _NUMBER.fullmatch(value) or (value == "" and "Consumed" in column)


def test_a_charge_starts_inside_its_billing_period(rows):
    for row in rows:
        assert row["ChargePeriodStart"] < row["ChargePeriodEnd"]
        assert (
            row["BillingPeriodStart"]
            <= row["ChargePeriodStart"]
            < row["BillingPeriodEnd"]
        )
