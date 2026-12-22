"""Billed cost from Anthropic's and OpenAI's admin cost reports (ADR 0018).

The fixtures follow the response shapes the providers document; no real
export has been seen, so these tests pin the documented shape, not a
verified one.
"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from tokencur import cli, ledger
from tokencur.focus import charge_rows
from tokencur.ingest import ai_cost
from tokencur.records import BilledCharge

BILLING = Path(__file__).parent / "fixtures" / "billing"
LEGACY = BILLING / "anthropic-cost-report.json"
ANALYTICS = BILLING / "anthropic-analytics-cost.json"
BY_ACTOR = BILLING / "anthropic-analytics-cost-by-actor.json"
OPENAI = BILLING / "openai-organization-costs.json"


def test_the_legacy_report_reads_cents_across_pages():
    charges = list(ai_cost.iter_anthropic(LEGACY))

    # Two pages; an empty day has no line; text that is not money is skipped.
    assert [c.amount_usd for c in charges] == [1.2345, 2.5, 0.105]
    first, _, search = charges
    assert (first.period_start, first.period_end) == (
        "2026-11-01T00:00:00Z",
        "2026-11-02T00:00:00Z",
    )
    assert (first.provider, first.service, first.resource_id) == (
        "Anthropic",
        "Claude API",
        "claude-sonnet-4-5",
    )
    assert "token_type uncached_input_tokens" in first.detail
    assert "workspace_id wrkspc_fixture01" in first.detail
    # No quantity in the report: the charge is stated over its day.
    assert (first.quantity, first.unit, first.list_usd) == (24.0, "Hours", None)
    assert (search.resource_id, search.resource_type) == ("web_search", "API cost line")


def test_lines_that_differ_only_in_one_field_stay_apart():
    """The same description can repeat with another token type or tier:
    a line's identity is every field it was grouped by."""
    ids = [c.record_id for c in ai_cost.iter_anthropic(LEGACY)]

    assert len(set(ids)) == len(ids)


def test_the_beta_report_states_list_price_and_requests():
    big, small = ai_cost.iter_anthropic(ANALYTICS)

    # "41280.000000" cents is $412.80 billed; its list price, $516.00.
    assert (big.amount_usd, big.list_usd) == (412.8, 516.0)
    assert (big.quantity, big.unit) == (1200.0, "Requests")
    assert big.resource_id == "claude-sonnet-4-5"
    # requests is null (grouped by token type, say): stated over the day.
    assert (small.quantity, small.unit) == (24.0, "Hours")


def test_openai_reads_both_names_of_the_results_array():
    charges = list(ai_cost.iter_openai(OPENAI))

    # A usage result shares the page shape and a euro line is not USD:
    # both skipped.
    assert [(c.amount_usd, c.resource_id) for c in charges] == [
        (0.06, "gpt-fixture, input"),
        (1.5, "organization"),
    ]
    assert charges[0].provider == "OpenAI"
    assert "project_id proj_fixture01" in charges[0].detail
    assert charges[0].period_start == "2026-11-01T00:00:00Z"


def _openai(tmp_path, *results: dict) -> list[BilledCharge]:
    """The charges of a day of an OpenAI costs report with these results."""
    paid = {
        "object": "organization.costs.result",
        "amount": {"value": 3.0, "currency": "usd"},
    }
    bucket = {"start_time": 1793491200, "end_time": 1793577600}
    bucket["results"] = [paid | r for r in results]
    report = tmp_path / "costs.json"
    report.write_text(json.dumps({"data": [bucket]}), encoding="utf-8")
    return list(ai_cost.iter_openai(report))


@pytest.mark.parametrize(
    ("quantity", "unit", "expected"),
    [
        (250_000, "tokens", (250_000.0, "Tokens", False)),
        (250, "1000_tokens", (250_000.0, "Tokens", False)),
        (5400, "duration_seconds", (1.5, "Hours", False)),
        (90, "duration_minutes", (1.5, "Hours", False)),
        (1.5, "duration_hours", (1.5, "Hours", False)),
        (48, "gibibyte_hours", (48.0, "GiB-Hours", False)),
        (12, "images", (12.0, "Images", False)),
        (9000, "characters", (9000.0, "Characters", False)),
        # Nothing to go by: the charge is stated over its day, never guessed.
        (12, "sessions", (24.0, "Hours", True)),
        (12, None, (24.0, "Hours", True)),
        (0, "tokens", (24.0, "Hours", True)),
        (-5, "tokens", (24.0, "Hours", True)),
        (True, "tokens", (24.0, "Hours", True)),
        ("12", "tokens", (24.0, "Hours", True)),
        (None, "tokens", (24.0, "Hours", True)),
    ],
)
def test_openai_states_what_a_line_item_counted(quantity, unit, expected, tmp_path):
    line = {"line_item": "a line", "quantity": quantity, "quantity_unit": unit}
    (charge,) = _openai(tmp_path, line)

    assert (charge.quantity, charge.unit, charge.quantity_stated) == expected
    assert ("stated over the period" in charge.detail) == charge.quantity_stated


@pytest.mark.parametrize(
    ("list_amount", "expected"),
    [
        ({"value": 4.0, "currency": "usd"}, 4.0),
        (None, None),  # OpenAI gives none before 2026-12-17
        ({"value": 4.0, "currency": "eur"}, None),
        ({"value": -4.0, "currency": "usd"}, None),
    ],
)
def test_openai_states_the_list_price_of_a_line(list_amount, expected, tmp_path):
    (charge,) = _openai(tmp_path, {"line_item": "a line", "list_amount": list_amount})
    (row,) = charge_rows([charge])

    assert (charge.amount_usd, charge.list_usd) == (3.0, expected)
    assert row["BilledCost"] == pytest.approx(3.0)
    assert row["ListCost"] == pytest.approx(expected or 3.0)


def test_the_quantities_of_lines_no_field_tells_apart_add_up(tmp_path):
    tokens = {"line_item": "a line", "quantity": 2, "quantity_unit": "1000_tokens"}
    images = tokens | {"quantity_unit": "images"}

    (same,) = _openai(tmp_path, tokens, tokens)
    assert (same.amount_usd, same.quantity, same.unit) == (6.0, 4000.0, "Tokens")
    (mixed,) = _openai(tmp_path, tokens, images)
    assert (mixed.amount_usd, mixed.quantity_stated) == (6.0, True)


def test_a_line_says_which_tokens_it_meters_when_it_counts_them(tmp_path):
    """FOCUS: no TokenDirection on a price that does not meter tokens, as
    that of a line stated over its period."""
    counted = {"quantity": 5, "quantity_unit": "tokens"}
    charges = _openai(
        tmp_path,
        {"line_item": "a, input_tokens"} | counted,
        {"line_item": "a, output_tokens"} | counted,
        {"line_item": "a, other_tokens"} | counted,
        {"line_item": "b, input_tokens"},
    )
    details = [json.loads(r["SkuPriceDetails"] or "{}") for r in charge_rows(charges)]

    assert [d.get("TokenDirection") for d in details] == ["Input", "Output", None, None]
    assert not any("TokenCacheAction" in d for d in details)


def test_a_quantity_is_the_usage_of_its_focus_row(tmp_path):
    line = {"line_item": "vector store", "quantity": 48}
    charges = _openai(tmp_path, line | {"quantity_unit": "gibibyte_hours"})
    (row,) = charge_rows(charges)

    assert (row["ConsumedQuantity"], row["ConsumedUnit"]) == (48.0, "GiB-Hours")
    assert row["ListUnitPrice"] * row["PricingQuantity"] == pytest.approx(3.0)
    assert row["SkuMeter"] == "API cost line storage"


def test_a_report_split_by_who_made_the_requests_keeps_every_line():
    """Who made them is an object in the report. Read as nothing, it left all
    the day's lines with one id, and the ledger kept the last of them."""
    charges = list(ai_cost.iter_anthropic(BY_ACTOR))

    ledger.record_charges(charges)
    kept = ledger.read_charges()
    assert sum(c.amount_usd for c in kept) == pytest.approx(27.60)
    assert {ai_cost.fields_of(c).get("actor") for c in kept} == {
        "user_fixture01",
        "svac_fixture01",
        "apikey_fixture02",
        "arn:aws:iam::000000000000:role/fixture",
        None,
    }
    # The id tells people apart: their name and address are not kept.
    assert "Fixture Person" not in repr(kept)
    assert "person@example.com" not in repr(kept)


def test_lines_a_report_cannot_tell_apart_are_one_charge():
    """Anthropic gives each identity it cannot name a row of its own, all of
    them alike: their money adds up."""
    (unnamed,) = (
        c for c in ai_cost.iter_anthropic(BY_ACTOR) if not ai_cost.fields_of(c)
    )

    assert unnamed.amount_usd == pytest.approx(1.60)
    assert unnamed.list_usd == pytest.approx(1.70)
    assert (unnamed.quantity, unnamed.unit) == (40.0, "Requests")


def test_openai_reads_every_field_a_report_can_be_split_by(tmp_path):
    def line(dollars: float, **fields: str) -> dict:
        amount = {"value": dollars, "currency": "usd"}
        return {"object": "organization.costs.result", "amount": amount, **fields}

    day = {"start_time": 1793491200, "end_time": 1793577600}
    results = [
        line(1.0, user_id="user-1", api_key_id="key_1"),
        line(2.0, user_id="user-1", api_key_id="key_2"),
        line(4.0, user_id="user-2", api_key_id="key_3"),
        # A field no version of this reader knows: added up, never dropped.
        line(8.0, x_new="a"),
        line(16.0, x_new="b"),
    ]
    page = {"object": "page", "data": [{**day, "results": results}]}
    path = tmp_path / "costs.json"
    # The same page saved twice is one page.
    path.write_text(json.dumps([page, page]), encoding="utf-8")

    charges = list(ai_cost.iter_openai(path))

    assert [c.amount_usd for c in charges] == [1.0, 2.0, 4.0, 24.0]
    assert len({c.record_id for c in charges}) == 4


@pytest.mark.parametrize("report", [LEGACY, BY_ACTOR])
def test_a_file_reads_the_same_with_or_without_its_saved_request(report, tmp_path):
    wrapped = json.loads(report.read_text(encoding="utf-8"))
    bare = tmp_path / "bare.json"
    bare.write_text(json.dumps(wrapped["response"]), encoding="utf-8")

    assert list(ai_cost.iter_anthropic(bare)) == list(ai_cost.iter_anthropic(report))


def test_unreadable_files_yield_nothing(tmp_path):
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    odd = tmp_path / "odd.json"
    odd.write_text(json.dumps({"data": "nope"}), encoding="utf-8")

    assert list(ai_cost.iter_anthropic(broken)) == []
    assert list(ai_cost.iter_openai(odd)) == []


def test_ai_charges_are_focus_ai_rows_with_their_list_price():
    big, _ = charge_rows(ai_cost.iter_anthropic(ANALYTICS))

    assert (big["ServiceCategory"], big["ServiceSubcategory"]) == (
        "AI and Machine Learning",
        "Generative AI",
    )
    assert big["BilledCost"] == big["EffectiveCost"] == 412.8
    assert big["ListCost"] == pytest.approx(516.0)
    for cost, price in (
        ("ListCost", "ListUnitPrice"),
        ("ContractedCost", "ContractedUnitPrice"),
    ):
        assert big[cost] == big[price] * big["PricingQuantity"]
    assert (big["ConsumedQuantity"], big["ConsumedUnit"]) == (1200.0, "Requests")
    assert big["SkuId"] == "anthropic/claude-sonnet-4-5"
    # The price is this line's own, so its id says which line.
    assert big["SkuPriceId"] == (
        "anthropic/claude-sonnet-4-5/requests"
        "/model=claude-sonnet-4-5;workspace_id=wrkspc_fixture01"
    )
    assert json.loads(big["SkuPriceDetails"]) == {
        "ModelDeveloper": "Anthropic",
        "ModelId": "claude-sonnet-4-5",
    }
    # A model is what was used, not a resource of the account.
    assert big["ResourceId"] is big["ResourceName"] is big["ResourceType"] is None


def test_a_us_only_line_names_its_region(tmp_path):
    report = json.loads(LEGACY.read_text(encoding="utf-8"))
    first, second = report["response"][0]["data"][0]["results"][:2]
    first["inference_geo"], second["inference_geo"] = "us", "global"
    path = tmp_path / "report.json"
    path.write_text(json.dumps(report), encoding="utf-8")

    rows = list(charge_rows(ai_cost.iter_anthropic(path)))

    assert [(r["RegionId"], r["RegionName"]) for r in rows[:2]] == [
        ("us", "US"),
        (None, None),
    ]


def test_a_line_split_by_claude_ai_project_names_it_as_its_sub_account(tmp_path):
    """What an Enterprise organization has instead of workspaces."""
    report = json.loads(ANALYTICS.read_text(encoding="utf-8"))
    page = report.get("response", report)
    group = page["data"][0]["group"]
    group["workspace_id"], group["claude_project_id"] = None, "claude_proj_fixture01"
    path = tmp_path / "report.json"
    path.write_text(json.dumps(page), encoding="utf-8")

    row = next(charge_rows(ai_cost.iter_anthropic(path)))

    assert (row["SubAccountId"], row["SubAccountName"], row["SubAccountType"]) == (
        "claude_proj_fixture01",
        "claude_proj_fixture01",
        "Project",
    )


def test_import_keeps_ai_cost_once(capsys):
    assert cli.main(["import", "anthropic-cost", str(LEGACY)]) == 0
    assert "3 billed charges (3 new), $3.84 from Anthropic" in capsys.readouterr().out
    assert cli.main(["import", "anthropic-cost", str(LEGACY)]) == 0
    assert "(0 new)" in capsys.readouterr().out
    assert cli.main(["import", "openai-costs", str(OPENAI)]) == 0
    assert "$1.56 from OpenAI" in capsys.readouterr().out

    assert len(ledger.read_charges()) == 5


def test_import_refuses_a_second_grouping_of_the_same_days(capsys):
    """Legacy and beta reports cover 2026-11-01 under different groupings:
    keeping both would count that day's money twice."""
    assert cli.main(["import", "anthropic-cost", str(LEGACY)]) == 0
    capsys.readouterr()

    assert cli.main(["import", "anthropic-cost", str(ANALYTICS)]) == 1

    err = capsys.readouterr().err
    assert "anthropic cost from 2026-11-01 is already grouped as cost_report:" in err
    assert "count the same money twice" in err
    assert len(ledger.read_charges()) == 3  # nothing of the refused import kept


def test_one_import_of_two_groupings_is_refused_too(capsys):
    assert cli.main(["import", "anthropic-cost", str(LEGACY), str(ANALYTICS)]) == 1
    assert ledger.read_charges() == []


def test_a_report_split_by_team_is_refused(tmp_path, capsys):
    """ "A user in several groups contributes their full usage to each of
    those groups' rows, so the named-group rows overlap and their sum can
    exceed the org total" (Anthropic's API reference)."""
    report = json.loads(ANALYTICS.read_text(encoding="utf-8"))
    for row, team in zip(report["response"]["data"], "ab", strict=True):
        row["group"]["rbac_group_id"] = f"rbac_group_{team}"
    path = tmp_path / "by-team.json"
    path.write_text(json.dumps(report["response"]), encoding="utf-8")

    assert cli.main(["import", "anthropic-cost", str(path)]) == 1

    assert "in two teams twice" in capsys.readouterr().err
    assert ledger.read_charges() == []


def test_another_grouping_of_other_days_is_fine(tmp_path):
    later = json.loads(ANALYTICS.read_text(encoding="utf-8"))
    for row in later["response"]["data"]:
        row["starting_at"] = row["starting_at"].replace("2026-11-0", "2026-12-0")
        row["ending_at"] = row["ending_at"].replace("2026-11-0", "2026-12-0")
    december = tmp_path / "december.json"
    december.write_text(json.dumps(later), encoding="utf-8")

    assert cli.main(["import", "anthropic-cost", str(LEGACY)]) == 0
    assert cli.main(["import", "anthropic-cost", str(december)]) == 0


def test_conflicts_ignore_other_sources():
    anthropic = list(ai_cost.iter_anthropic(LEGACY))
    openai = list(ai_cost.iter_openai(OPENAI))

    assert ai_cost.conflicts(openai, anthropic) == []


def test_schema_8_charges_gain_an_empty_list_price(ledger_of_schema, tmp_path, capsys):
    path = ledger_of_schema(8)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(
            f"INSERT INTO charges VALUES ({', '.join('?' * 13)})",
            (
                "runpod",
                "pod-a@2026-09-27T00:00:00Z",
                "2026-09-27T00:00:00Z",
                "2026-09-28T00:00:00Z",
                "RunPod",
                "RunPod Pods",
                "pod-a",
                "GPU pod",
                1.0,
                "Hours",
                0.42,
                "",
                "2026-10-01T00:00:00Z",
            ),
        )

    (kept,) = ledger.read_charges(path)

    assert (kept.amount_usd, kept.list_usd) == (0.42, None)
    assert "schema 9" in capsys.readouterr().err
    assert (tmp_path / "ledger.sqlite3.schema-8.bak").exists()
