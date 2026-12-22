"""Subscription fees: the billing cycles of a declared plan, and the share
of each fee that the usage it covers carries (ADR 0027)."""

import csv
import json
from datetime import date

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tokencur import cli, sources
from tokencur.fees import declared_fees, fee_rates
from tokencur.focus import FOCUS_COLUMNS, fee_rows, to_focus_rows
from tokencur.ingest import claude_code
from tokencur.pricing import ConfigError
from tokencur.records import SubscriptionFee, UsageRecord

TODAY = date(2026, 12, 21)


def _plans(**plans) -> dict:
    return {
        "plans": {name.replace("_", " "): entries for name, entries in plans.items()}
    }


def _call(day: str, tokens: int = 1_000_000, source: str = "claude-code", **more):
    """A call worth $5.00 per million input tokens."""
    return UsageRecord(
        timestamp=f"{day}T12:00:00Z",
        workspace="project",
        session_id="session",
        model="claude-opus-4-8",
        input_tokens=tokens,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_5m_tokens=0,
        cache_write_1h_tokens=0,
        source=source,
        record_id=f"{day}#{tokens}",
        **more,
    )


def _days(fees) -> list[tuple[str, str]]:
    return [(fee.start.isoformat(), fee.end.isoformat()) for fee in fees]


def test_a_plan_is_billed_each_month_from_its_own_day_up_to_today():
    fees, left_out = declared_fees(
        _plans(Claude_Code=[{"monthly_usd": 100, "from": "2026-10-02"}]), TODAY
    )

    assert _days(fees) == [
        ("2026-10-02", "2026-11-02"),
        ("2026-11-02", "2026-12-02"),
        ("2026-12-02", "2027-01-02"),  # in progress: billed when it began
    ]
    assert {(fee.source, fee.amount_usd) for fee in fees} == {("claude-code", 100.0)}
    assert left_out == []


def test_a_cycle_cut_short_is_still_billed_whole():
    """An upgrade ends the plan, not the money already paid for it."""
    fees, _ = declared_fees(
        _plans(
            Claude_Code=[
                {"monthly_usd": 20, "from": "2026-09-24", "until": "2026-10-02"},
                {"monthly_usd": 100, "from": "2026-12-02"},
            ]
        ),
        TODAY,
    )

    assert _days(fees) == [("2026-09-24", "2026-10-02"), ("2026-12-02", "2027-01-02")]
    assert [fee.amount_usd for fee in fees] == [20.0, 100.0]


def test_a_plan_from_the_31st_renews_on_shorter_months_last_day():
    fees, _ = declared_fees(
        _plans(Kimi_Code=[{"monthly_usd": 10, "from": "2025-12-31"}]), date(2026, 3, 31)
    )

    assert _days(fees) == [
        ("2025-12-31", "2026-01-31"),
        ("2026-01-31", "2026-02-28"),
        ("2026-02-28", "2026-03-31"),
        ("2026-03-31", "2026-04-30"),
    ]


def test_a_fee_with_no_known_billing_day_gets_no_invented_one():
    fees, left_out = declared_fees(
        {
            "monthly_usd": {"Kimi Code": 10},
            "plans": {
                "Codex CLI": [{"monthly_usd": 20, "until": "2026-05-01"}],
                "Another Agent": [{"monthly_usd": 5, "from": "2026-01-01"}],
                "Claude Code": [{"monthly_usd": 100, "from": "2027-01-01"}],
            },
        },
        TODAY,
    )

    assert fees == []  # and a plan that has not started is not billed yet
    assert left_out == [
        'Kimi Code $10.00 a month has no "from" day',
        'Codex CLI $20.00 a month has no "from" day',
        "Another Agent is not an agent tokencur reads",
    ]
    assert declared_fees(None, TODAY) == ([], [])


@pytest.mark.parametrize(
    "plan",
    [
        {"from": "2026-10-02"},
        {"monthly_usd": "100", "from": "2026-10-02"},
        {"monthly_usd": -5, "from": "2026-10-02"},
        {"monthly_usd": 100, "from": "October"},
        "100",
    ],
)
def test_a_plan_that_cannot_be_read_says_which(plan):
    with pytest.raises(ConfigError, match="the Claude Code plan cannot be read"):
        declared_fees(_plans(Claude_Code=[plan]), TODAY)


def test_usage_carries_the_fee_in_proportion_to_its_value():
    fee = SubscriptionFee("claude-code", date(2026, 10, 2), date(2026, 11, 2), 100.0)
    records = [
        _call("2026-10-01"),  # the day before the plan
        _call("2026-10-02", 3_000_000),
        _call("2026-11-01", 1_000_000),
        _call("2026-11-02"),  # the day after it
        _call("2026-10-15", source="kimi-code"),  # another agent's
    ]

    rows = list(to_focus_rows(records, fee_rates=fee_rates([fee], records)))

    assert [row["EffectiveCost"] for row in rows] == pytest.approx([0, 75, 25, 0, 0])
    assert [row["ListCost"] for row in rows] == pytest.approx([5, 15, 5, 5, 5])
    assert {row["BilledCost"] for row in rows} == {0.0}
    for row in rows:
        assert row["PricingCurrencyEffectiveCost"] == row["EffectiveCost"]


def test_a_fee_is_shared_by_list_value_whatever_the_discount():
    fee = SubscriptionFee("claude-code", date(2026, 10, 1), date(2026, 11, 1), 100.0)
    records = [_call("2026-10-02")]

    (row,) = to_focus_rows(records, {"Anthropic": 0.15}, fee_rates([fee], records))

    assert row["EffectiveCost"] == pytest.approx(100.0)
    assert row["ContractedCost"] == pytest.approx(5.0 * 0.85)


def test_plans_that_overlap_add_up_and_unused_cycles_cover_nothing():
    first = SubscriptionFee("claude-code", date(2026, 10, 1), date(2026, 11, 1), 20.0)
    second = SubscriptionFee("claude-code", date(2026, 10, 1), date(2026, 11, 1), 100.0)
    unused = SubscriptionFee("claude-code", date(2026, 11, 1), date(2026, 12, 1), 100.0)
    records = [_call("2026-10-02"), _call("2026-10-03")]

    rows = to_focus_rows(records, fee_rates=fee_rates([first, second, unused], records))

    assert [row["EffectiveCost"] for row in rows] == pytest.approx([60.0, 60.0])


def test_a_fee_is_a_purchase_that_covers_the_usage():
    fee = SubscriptionFee("claude-code", date(2026, 10, 2), date(2026, 11, 2), 100.0)

    (row,) = fee_rows([fee])

    assert set(row) == set(FOCUS_COLUMNS)
    assert (row["ChargeCategory"], row["ChargeFrequency"]) == ("Purchase", "Recurring")
    assert (row["BilledCost"], row["EffectiveCost"]) == (100.0, 0.0)
    assert row["PricingCurrencyEffectiveCost"] == 0.0
    # What was billed for is the cycle, not the calendar month.
    assert (
        row["ChargePeriodStart"] == row["BillingPeriodStart"] == "2026-10-02T00:00:00Z"
    )
    assert row["ChargePeriodEnd"] == row["BillingPeriodEnd"] == "2026-11-02T00:00:00Z"
    for cost, price in (
        ("ListCost", "ListUnitPrice"),
        ("ContractedCost", "ContractedUnitPrice"),
    ):
        assert row[cost] == row[price] * row["PricingQuantity"] == 100.0
    assert (row["ServiceName"], row["ServiceProviderName"]) == (
        "Claude Code",
        "Anthropic",
    )
    # A purchase consumes nothing, and the plans file has no invoice number.
    assert row["ConsumedQuantity"] is None and row["ConsumedUnit"] is None
    assert row["InvoiceId"] is None


@settings(deadline=None, max_examples=60)
@given(
    amounts=st.lists(st.floats(0.01, 500), min_size=1, max_size=3),
    tokens=st.lists(st.integers(1, 10**9), min_size=1, max_size=20),
    day=st.integers(1, 28),
)
def test_the_shares_of_a_covered_cycle_add_up_to_what_was_billed(amounts, tokens, day):
    """The rule FOCUS sets for a covering charge and what it covers."""
    fees = [
        SubscriptionFee("claude-code", date(2026, 10, day), date(2026, 11, day), amount)
        for amount in amounts
    ]
    records = [_call(f"2026-10-{min(day + i, 31):02}", n) for i, n in enumerate(tokens)]
    rows = [
        *to_focus_rows(records, fee_rates=fee_rates(fees, records)),
        *fee_rows(fees),
    ]

    billed = sum(row["BilledCost"] for row in rows)
    assert billed == pytest.approx(sum(amounts))
    assert sum(row["EffectiveCost"] for row in rows) == pytest.approx(billed)


# --- through the command -----------------------------------------------------


@pytest.fixture
def usage(tmp_path, monkeypatch):
    """One $5.00 Claude Code call in October and one in November."""
    root = tmp_path / "logs"
    for month in ("10", "11"):
        path = root / "workspace" / f"{month}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "type": "assistant",
            "timestamp": f"2026-{month}-15T12:00:00.000Z",
            "sessionId": "session",
            "requestId": f"req_{month}",
            "message": {
                "id": f"msg_{month}",
                "model": "claude-opus-4-8",
                "usage": {"input_tokens": 1_000_000, "output_tokens": 0},
            },
        }
        path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    monkeypatch.setattr(
        sources, "DEFAULT_SOURCES", ((root, claude_code.iter_usage_records),)
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    return root


def _write_plans(path, *plans: dict) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_plans(Claude_Code=list(plans))), encoding="utf-8")
    return str(path)


def _export(tmp_path, *arguments: str) -> list[dict]:
    out = tmp_path / "focus.csv"
    assert cli.main(["export", str(out), *arguments]) == 0
    with out.open(encoding="utf-8") as fh:
        return list(csv.DictReader(fh))


@pytest.mark.usefixtures("usage")
def test_export_without_plans_bills_nothing_and_says_where_the_value_is(
    tmp_path, capsys
):
    rows = _export(tmp_path)

    assert {row["ChargeCategory"] for row in rows} == {"Usage"}
    assert sum(float(row["BilledCost"]) for row in rows) == 0
    assert sum(float(row["ListCost"]) for row in rows) == pytest.approx(10)
    assert "no subscription fee declared" in capsys.readouterr().err


@pytest.mark.usefixtures("usage")
def test_export_reads_the_users_own_plans(tmp_path, capsys):
    _write_plans(
        tmp_path / "config" / "tokencur" / "subscriptions.json",
        {"monthly_usd": 100, "from": "2026-10-02", "until": "2026-12-02"},
        {"monthly_usd": 20, "until": "2026-10-02"},
    )

    rows = _export(tmp_path)

    purchases = [row for row in rows if row["ChargeCategory"] == "Purchase"]
    assert [row["BilledCost"] for row in purchases] == ["100.0", "100.0"]
    for column in ("BilledCost", "EffectiveCost"):
        assert sum(float(row[column]) for row in rows) == pytest.approx(200)
    err = capsys.readouterr().err
    assert "subscription fees: $200.00 in 2 billing cycles" in err
    assert 'no fee row: Claude Code $20.00 a month has no "from" day' in err


@pytest.mark.usefixtures("usage")
def test_export_never_bills_the_plans_of_the_directory_it_runs_in(
    tmp_path, monkeypatch
):
    """tokencur's repository has its maintainer's subscriptions.json: run
    from a clone, the export would show that person's fees as the user's."""
    _write_plans(
        tmp_path / "subscriptions.json", {"monthly_usd": 100, "from": "2026-10-02"}
    )
    monkeypatch.chdir(tmp_path)

    assert {row["ChargeCategory"] for row in _export(tmp_path)} == {"Usage"}


@pytest.mark.usefixtures("usage")
def test_a_period_keeps_the_share_of_a_fee_billed_before_it(tmp_path):
    """The cycle of 10-20 covers no usage in November's calendar month but
    is what November's call costs; its fee was billed in October."""
    plans = _write_plans(
        tmp_path / "plans.json",
        {"monthly_usd": 100, "from": "2026-10-20", "until": "2026-11-20"},
    )

    rows = _export(tmp_path, "--plans", plans, "--since", "2026-11-01")

    assert [row["ChargeCategory"] for row in rows] == ["Usage"]
    assert float(rows[0]["BilledCost"]) == 0
    assert float(rows[0]["EffectiveCost"]) == pytest.approx(100)


def test_an_explicit_log_root_gets_no_fee_unless_asked(tmp_path, usage):
    plans = _write_plans(
        tmp_path / "subscriptions.json",
        {"monthly_usd": 100, "from": "2026-10-02", "until": "2026-11-02"},
    )

    assert len(_export(tmp_path, str(usage))) == 2
    assert len(_export(tmp_path, str(usage), "--plans", plans)) == 3


@pytest.mark.usefixtures("usage")
@pytest.mark.parametrize(
    ("content", "message"),
    [
        (None, "does not exist"),
        ("{not json", "Expecting property name"),
        ('{"plans": ["Claude Code"]}', "plans.json: "),
        ('{"plans": {"Claude Code": [{"from": "2026-10-02"}]}}', "cannot be read"),
    ],
)
def test_a_plans_file_that_cannot_be_read_stops_the_export(
    tmp_path, capsys, content, message
):
    plans = tmp_path / "plans.json"
    if content is not None:
        plans.write_text(content, encoding="utf-8")

    assert cli.main(["export", str(tmp_path / "o.csv"), "--plans", str(plans)]) == 1

    assert message in capsys.readouterr().err
    assert not (tmp_path / "o.csv").exists()
