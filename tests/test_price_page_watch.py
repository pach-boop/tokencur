"""The daily look at Anthropic's pricing page (ADR 0025), offline: a small
excerpt of the page as it was on 2026-12-21, and gh and the network replaced."""

import importlib.util
import io
import json
import urllib.error
from datetime import date
from pathlib import Path

import pytest

from tokencur.pricing import SOURCE, ModelRates, rates_for

_SCRIPT = Path(__file__).parent.parent / "scripts/price_page_watch.py"
_spec = importlib.util.spec_from_file_location("price_page_watch", _SCRIPT)
watch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch)

SAVED = date(2026, 12, 21)
EXCERPT = (
    Path(__file__).parent / "fixtures" / "pricing-page" / f"anthropic-{SAVED}.md"
).read_text(encoding="utf-8")


def _page(*edits: tuple[str, str]):
    """The excerpt read after replacing some of its text."""
    text = EXCERPT
    for old, new in edits:
        assert old in text
        text = text.replace(old, new)
    return watch.parse_page(text)


def _card_that_day() -> dict[str, ModelRates]:
    """The curated rates in force on the excerpt's day. A later price move
    keeps them in the card's history (ADR 0011), so this never changes."""
    return {model: rates_for(model, on=SAVED) for model in _page().prices}


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("the suite never uses the network, nor gh")

    monkeypatch.setattr(watch.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(watch.subprocess, "run", refuse)
    monkeypatch.setattr(watch.time, "sleep", lambda seconds: None)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)


# Reading the page


def test_the_table_is_read_past_its_links_footnotes_and_notes():
    prices, problems = _page()

    assert problems == []
    assert list(prices) == [
        "claude-fable-5-2",
        "claude-mythos-5-2",  # "limited availability", a link
        "claude-opus-5-6",
        "claude-opus-4-1",  # "retired, except on … (Google managed) …"
        "claude-sonnet-5-5",
        "claude-sonnet-5",  # footnotes on two prices
        "claude-haiku-5-5",
        "claude-haiku-4-5",
    ]
    assert prices["claude-opus-4-1"] == ModelRates(15.0, 75.0, 1.5, 18.75, 30.0)
    assert prices["claude-haiku-5-5"] == ModelRates(
        *(0.10, 0.50, 0.01, 0.125, 0.20),
        long_prompt=ModelRates(0.50, 2.50, 0.05, 0.625, 1.0),
    )
    # The batch table lists Opus 5.6 at $2 and is not this one.
    assert prices["claude-opus-5-6"].input == 4.0


def test_the_card_says_what_the_page_said_on_its_day():
    assert watch.compare(_page().prices, _card_that_day()) == []


def test_columns_can_move_and_a_second_table_counts_too():
    table = "| Output tokens | Model | Base input tokens | 1h cache writes "
    table += "| 5m cache writes | Cache hits and refreshes |\n|--|--|--|--|--|--|\n"
    table += "| $9 / MTok | Claude Saga 1 | $1,000 / MTok | $4 / MTok | $3 / MTok "
    table += "| $2.50 / MTok |\n"

    text = f"{EXCERPT}\n### Older models\n\n{table}\n{EXCERPT}"  # and a repeat

    prices, problems = watch.parse_page(text)

    assert problems == []
    assert prices["claude-saga-1"] == ModelRates(1000.0, 9.0, 2.5, 3.0, 4.0)
    assert "claude-opus-5-6" in prices


@pytest.mark.parametrize(
    ("old", "new", "said"),
    [
        (
            "$20 / MTok |\n| Claude Opus 4.1",
            "$20 |\n| Claude Opus 4.1",
            "is not a price",
        ),
        ("Claude Opus 5.6 |", "Claude Opus Next |", "`Claude Opus Next` does not name"),
        (
            "Claude Opus 5.6 | $4",
            "Claude Opus 5.6 (through March 31, 2027) | $4",
            "the note may be about its price",
        ),
        ("Claude Opus 5.6 | $4", "Claude Opus 5.6 | | $4", "7 cells, not 6"),
        (
            "Claude Opus 5.6 | $4",
            "Claude Fable 5.2 | $4",
            "`Claude Fable 5.2` is listed at two prices",
        ),
        ("over 100,000", "over 200,000", "its price changes at 200,000 tokens"),
        (
            "(for prompts up to 100,000 tokens)",
            "",
            "prompts of any length and over 100,000 tokens only",
        ),
    ],
)
def test_a_row_that_cannot_be_read_is_reported_never_skipped(old, new, said):
    page = _page((old, new))

    assert said in page.problems[0].what
    card = _card_that_day()
    report = watch.render(page, watch.compare(page.prices, card), card)
    assert "**Not read**, so not compared:" in report
    assert "nothing to do" not in report
    assert "claude-haiku-4-5" in page.prices  # the rest is still compared


@pytest.mark.parametrize(
    "text",
    [
        "<!doctype html><title>Pricing</title><table><tr><td>Claude</td></tr></table>",
        EXCERPT.replace("Base input tokens", "Input"),
        "",
    ],
)
def test_a_page_with_another_shape_is_not_a_page_without_changes(text):
    prices, problems = watch.parse_page(text)

    assert prices == {}
    assert problems[0].what.startswith("no table on the page has the columns model")


# Comparing it with the card


def test_a_model_the_card_lacks_is_named_with_its_prices():
    card = _card_that_day()
    del card["claude-opus-5-6"], card["claude-haiku-5-5"]

    opus, haiku = watch.compare(_page().prices, card)

    assert opus == (
        "claude-opus-5-6",
        "all",
        "input $4, output $20, cache read $0.2, 5m cache write $5, 1h cache write $8",
        "not on the card",
    )
    assert haiku.page.endswith(
        "; for prompts over 100,000 tokens, input $0.5, output $2.5, cache read "
        "$0.05, 5m cache write $0.625, 1h cache write $1"
    )


def test_only_the_rates_that_differ_are_listed():
    page = _page(
        ("| $0.20 / MTok<sup>2</sup> | $20 / MTok |", "| $0.10 / MTok | $18 / MTok |"),
        ("| $0.05 / MTok | $2.50 / MTok |", "| $0.04 / MTok | $2.50 / MTok |"),
    )

    assert watch.compare(page.prices, _card_that_day()) == [
        ("claude-opus-5-6", "output", "$18", "$20"),
        ("claude-opus-5-6", "cache read", "$0.1", "$0.2"),
        (
            "claude-haiku-5-5",
            "cache read (prompts over 100,000 tokens)",
            "$0.04",
            "$0.05",
        ),
    ]


def test_a_price_by_prompt_length_on_one_side_only_differs():
    page, card = _page().prices, _card_that_day()
    card["claude-haiku-5-5"] = card["claude-haiku-5-5"].at_length(long_prompt=False)

    (found,) = watch.compare(page, card)
    (reverse,) = watch.compare(card, page)

    assert found.rate == reverse.rate == "all (prompts over 100,000 tokens)"
    assert found.card == reverse.page == "no price of their own"
    assert found.page.startswith("input $0.5")


def test_a_model_only_the_card_has_is_named_and_is_no_difference():
    """The card keeps retired models, and one rate that is not Anthropic's."""
    card = {**_card_that_day(), "claude-3-5-haiku": rates_for("claude-3-5-haiku")}
    page = _page()

    assert watch.compare(page.prices, card) == []
    report = watch.render(page, [], card)
    assert "The 8 models on the page are on the card at the same prices" in report
    assert (
        "On the card, with no price read from the page: `claude-3-5-haiku`." in report
    )


# The one issue


def test_the_mark_names_what_was_found_whatever_the_day():
    page = _page()
    card = _card_that_day()
    del card["claude-opus-5-6"]
    missing = watch.compare(page.prices, card)
    down = watch.Page({}, [watch.Problem("the page could not be fetched", "HTTP 503")])
    refused = watch.Page(
        {}, [watch.Problem("the page could not be fetched", "HTTP 403")]
    )

    assert watch.marker(page, missing) == watch.marker(page, list(missing))
    assert watch.marker(page, missing) != watch.marker(page, [])
    assert watch.marker(page, []) == "<!-- price-page-watch:agree -->"
    assert watch.marker(down, []) == watch.marker(refused, []) != watch.marker(page, [])


def _issue(number: int, state: str, mark: str) -> dict:
    return {"number": number, "state": state, "body": f"text\n{mark}\n"}


@pytest.mark.parametrize(
    ("issues", "agree", "step"),
    [
        ([], False, ("open", None)),
        ([], True, ("leave", None)),
        ([_issue(7, "OPEN", "<today>")], False, ("leave", 7)),
        ([_issue(7, "OPEN", "<before>")], False, ("update", 7)),
        ([_issue(7, "OPEN", "<before>")], True, ("close", 7)),
        # A person closed it having seen exactly this: it stays closed.
        ([_issue(7, "CLOSED", "<today>")], False, ("leave", None)),
        # It was closed when page and card agreed, and they no longer do.
        ([_issue(7, "CLOSED", "<agree>")], False, ("open", None)),
        # Only the last one says how things were left.
        (
            [_issue(9, "CLOSED", "<agree>"), _issue(7, "CLOSED", "<today>")],
            False,
            ("open", None),
        ),
        ([{"number": 7, "state": "OPEN", "body": None}], False, ("update", 7)),
    ],
)
def test_there_is_one_issue_and_it_says_what_differs_now(issues, agree, step):
    assert watch.next_step(issues, "<today>", agree) == step


def test_a_day_without_the_page_adds_to_the_issue_once_and_erases_nothing():
    issue = _issue(7, "OPEN", "<before>")

    def step(issues):
        return watch.next_step(issues, "<today>", agree=False, read=False)

    assert step([issue]) == ("comment", 7)
    assert step([{**issue, "comments": [{"body": "text\n<today>\n"}]}]) == ("leave", 7)
    assert step([_issue(7, "OPEN", "<today>")]) == ("leave", 7)
    assert step([]) == ("open", None)


# The command


@pytest.fixture
def gh(monkeypatch):
    """gh replaced: what was run, and the issues it lists."""
    ran: list[tuple[str, ...]] = []
    ran_issues: list[dict] = []

    def fake(*args: str) -> str:
        ran.append(args)
        if args[:2] == ("issue", "list"):
            return json.dumps(ran_issues)
        return "https://example.test/issues/8\n"

    monkeypatch.setattr(watch, "_gh", fake)
    return ran, ran_issues


def _body_of(ran, *command: str) -> str:
    (call,) = [c for c in ran if c[: len(command)] == command]
    return call[call.index("--body") + 1]


@pytest.fixture
def card(monkeypatch):
    """The card as it was on the excerpt's day, for a test to change."""
    held = _card_that_day()
    monkeypatch.setattr(watch, "RATE_CARD", held)
    monkeypatch.setattr(watch, "fetch", lambda: EXCERPT)
    return held


def test_a_new_model_opens_the_issue_and_leaves_the_card_alone(gh, card, capsys):
    del card["claude-opus-5-6"]
    before = dict(card)

    assert watch.main([]) == 0

    body = _body_of(gh[0], "issue", "create")
    assert "| `claude-opus-5-6` | all | input $4, output $20" in body
    assert "CONTRIBUTING.md, Changing prices" in body
    assert "<!-- price-page-watch:" in body
    assert "Issue: opened https://example.test/issues/8" in capsys.readouterr().out
    assert card == before


def test_the_issue_is_closed_once_the_card_has_the_price(gh, card):
    ran, issues = gh
    issues.append(_issue(7, "OPEN", "<!-- price-page-watch:0123456789ab -->"))

    assert watch.main([]) == 0

    (closed,) = [call for call in ran if call[:3] == ("issue", "close", "7")]
    assert "nothing to do" in closed[closed.index("--comment") + 1]
    # Its body now says so, or the same finding next year would look seen.
    assert "price-page-watch:agree" in _body_of(ran, "issue", "edit", "7")


def test_an_open_issue_hears_that_the_page_changed_shape(gh, card, monkeypatch):
    ran, issues = gh
    issues.append(_issue(7, "OPEN", "<!-- price-page-watch:0123456789ab -->"))
    monkeypatch.setattr(watch, "fetch", lambda: "<!doctype html><title>Pricing</title>")

    assert watch.main([]) == 1

    assert "**Not read**" in _body_of(ran, "issue", "comment", "7")
    assert not [call for call in ran if call[:2] == ("issue", "edit")]


def test_a_quiet_day_touches_nothing(gh, card, monkeypatch, tmp_path):
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    assert watch.main([]) == 0

    assert [call[:2] for call in gh[0]] == [("issue", "list")]
    assert "are on the card at the same prices" in summary.read_text(encoding="utf-8")


def test_a_dry_run_never_calls_gh(card, capsys):
    del card["claude-opus-5-6"]

    assert watch.main(["--dry-run"]) == 0  # _offline fails any gh call

    assert "`claude-opus-5-6`" in capsys.readouterr().out


def test_the_page_is_asked_for_in_markdown_by_nobody_in_particular(monkeypatch):
    asked = []

    def serve(request, timeout):
        asked.append(request)
        return io.BytesIO(EXCERPT.encode())

    monkeypatch.setattr(watch.urllib.request, "urlopen", serve)

    assert watch.fetch() == EXCERPT

    (request,) = asked
    assert request.full_url == watch.PAGE == f"{SOURCE}.md"
    assert request.get_header("Accept") == "text/markdown"
    assert request.get_header("User-agent") == "price-page-watch"


def test_a_page_that_cannot_be_fetched_is_said_and_fails_the_run(gh, monkeypatch):
    tries = []

    def down(request, timeout):
        tries.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden `@x`", {}, None)

    monkeypatch.setattr(watch.urllib.request, "urlopen", down)

    assert watch.main([]) == 1

    assert tries == [watch.PAGE] * 3
    body = _body_of(gh[0], "issue", "create")
    assert "- the page could not be fetched: `HTTP Error 403: Forbidden '@x'`" in body
    assert "nothing to do" not in body
