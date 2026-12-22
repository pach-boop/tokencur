"""A model without a published price: estimated, and never priced (ADR 0025).

Claude Opus 5.6 was in use before the card or the snapshot listed it, and
every figure read low until a person noticed. Its older relative's rates
now stand in where a low figure misleads, and nothing that calls itself a
price or a total takes them.

The unpriced ids here are of models that will never exist (an Opus 4.9
after Opus 5), so a price published tomorrow cannot change a test.
"""

from dataclasses import replace
from datetime import date

import pytest

from tokencur import pricing
from tokencur.focus import to_focus_rows, unpriced_models
from tokencur.pricing import (
    Estimate,
    add_up,
    older_relative,
    price_or_estimate,
    rates_for,
    rates_for_call,
    record_cost_usd,
    value_or_estimate,
)
from tokencur.records import LONG_PROMPT_TOKENS, UsageRecord


def _call(model: str, day: str = "2026-12-01", **tokens: int) -> UsageRecord:
    counts = dict(
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_5m_tokens=0,
        cache_write_1h_tokens=0,
    )
    return UsageRecord(
        timestamp=f"{day}T12:00:00.000Z",
        workspace="w",
        session_id="s",
        model=model,
        **{**counts, **tokens},
    )


@pytest.fixture
def a_card_of(monkeypatch):
    """Replace both pricing layers with the models a test names."""

    def forget():
        pricing.rates_for.cache_clear()
        pricing.older_relative.cache_clear()

    def use(card: dict[str, pricing.ModelRates], snapshot=None, history=None) -> None:
        monkeypatch.setattr(pricing, "RATE_CARD", card)
        monkeypatch.setattr(pricing, "RATE_CARD_HISTORY", history or {})
        monkeypatch.setattr(pricing, "_snapshot", lambda: (snapshot or {}, {}))
        forget()

    yield use
    monkeypatch.undo()
    forget()


ONE, TWO, THREE = (pricing._anthropic_rates(n, 5 * n) for n in (1.0, 2.0, 3.0))


@pytest.mark.parametrize(
    ("unpriced", "relative"),
    [
        ("claude-opus-4-9", "claude-opus-4-8"),
        ("claude-opus-4-9-20260901", "claude-opus-4-8"),  # a dated id
        ("anthropic/claude-opus-4-9", "claude-opus-4-8"),  # a vendor prefix
        ("claude-sonnet-4-7", "claude-sonnet-4-6"),  # not Sonnet 5: it is newer
        ("claude-haiku-4-6", "claude-haiku-4-5"),
        ("claude-fable-5-0", "claude-fable-5"),
        ("claude-mythos-5-0", "claude-mythos-5"),
        ("gpt-5.1-codex-mini-2099-01-01", "gpt-5.1-codex-mini"),
        ("gpt-5.4-codex", "gpt-5.3-codex"),  # the words after the version count
    ],
)
def test_the_nearest_older_model_of_the_family_stands_in(unpriced, relative):
    assert rates_for(unpriced) is None
    assert older_relative(unpriced) == relative
    assert price_or_estimate(unpriced) == (rates_for(relative), relative)


@pytest.mark.parametrize(
    "unpriced",
    [
        "some-future-model",
        "claude-saga-1",  # a family nobody has seen
        "claude-opus",  # no version
        "claude-opus-latest",
        "claude-opus-4-9-turbo",  # not a version: who knows what it costs
        "claude-haiku-3",  # nothing older in the family has a price
        "us.anthropic.claude-opus-4-9-v1:0",
        "gpt-5.4-new-kind",  # no older model with the same words
        "gpt-oss-7b",
        "gpt-9o",
        "o9",
        "",
    ],
)
def test_no_clear_relative_means_no_estimate(unpriced):
    assert older_relative(unpriced) is None
    assert price_or_estimate(unpriced) is None
    assert value_or_estimate(_call(unpriced, input_tokens=5)) is None


def test_versions_are_compared_as_numbers(a_card_of):
    a_card_of({"claude-opus-9": ONE, "claude-opus-10": TWO, "claude-opus-10-2": THREE})

    assert older_relative("claude-opus-9-5") == "claude-opus-9"
    assert older_relative("claude-opus-10-1") == "claude-opus-10"
    assert older_relative("claude-opus-10-10") == "claude-opus-10-2"
    assert older_relative("claude-opus-11") == "claude-opus-10-2"
    assert older_relative("claude-opus-8") is None  # every price is newer


def test_either_layer_can_hold_the_relative_and_the_undated_id_names_it(a_card_of):
    a_card_of(
        {"claude-opus-9": ONE},
        snapshot={"claude-opus-9-1-20300101": TWO, "claude-opus-9-1": TWO},
    )

    assert older_relative("claude-opus-9-2") == "claude-opus-9-1"
    assert price_or_estimate("claude-opus-9-2").rates == TWO


def test_an_estimate_is_never_a_price():
    """The estimate has functions of its own. Everything that totals usage
    or exports it asks for a price and still gets None."""
    call = _call("claude-opus-4-9", input_tokens=1_000_000)

    assert value_or_estimate(call) == (5.0, "claude-opus-4-8")
    assert rates_for(call.model) is None
    assert rates_for_call(call.model, date(2026, 12, 1)) is None
    assert record_cost_usd(call) is None
    assert list(to_focus_rows([call])) == []
    assert unpriced_models([call]) == {"claude-opus-4-9": 1}


def test_a_published_price_is_used_as_it_is_and_names_no_relative():
    call = _call("claude-opus-4-8", input_tokens=1_000_000, output_tokens=7)

    assert value_or_estimate(call) == (record_cost_usd(call), "")
    assert price_or_estimate("claude-opus-4-8") == (rates_for("claude-opus-4-8"), "")


def test_the_estimate_ends_the_day_the_price_is_known(a_card_of):
    call = _call("claude-opus-9-1", input_tokens=1_000_000)

    a_card_of({"claude-opus-9": ONE})
    assert value_or_estimate(call) == (1.0, "claude-opus-9")
    a_card_of({"claude-opus-9": ONE, "claude-opus-9-1": THREE})
    assert value_or_estimate(call) == (3.0, "")


def test_the_relative_is_priced_as_the_call_would_have_been(a_card_of):
    """At its rate in force on the call's day, for the call's options and
    prompt length."""
    tiered = replace(ONE, long_prompt=THREE)
    a_card_of(
        {"claude-haiku-9": tiered},
        history={"claude-haiku-9": (("2026-12-01", TWO),)},
    )
    long, short = LONG_PROMPT_TOKENS + 1, LONG_PROMPT_TOKENS

    def dollars_per_mtok(tokens: int, day: str, modifiers: str = "") -> float:
        call = _call("claude-haiku-9-1", day, input_tokens=tokens)
        value = value_or_estimate(replace(call, price_modifiers=modifiers))
        assert value is not None and value.relative == "claude-haiku-9"
        return value.usd / tokens * 1_000_000

    assert dollars_per_mtok(short, "2026-11-30") == pytest.approx(2.0)
    assert dollars_per_mtok(short, "2026-12-01") == pytest.approx(1.0)
    assert dollars_per_mtok(long, "2026-12-01") == pytest.approx(3.0)
    assert dollars_per_mtok(long, "2026-12-01", "batch") == pytest.approx(1.5)


def test_estimates_add_up_by_model_the_largest_first():
    assert add_up(
        [
            Estimate("m-2", "m-1", 1, 0.5),
            Estimate("n-2", "n-1", 1, 4.0),
            Estimate("m-2", "m-1", 2, 1.0),
        ]
    ) == [Estimate("n-2", "n-1", 1, 4.0), Estimate("m-2", "m-1", 3, 1.5)]
    assert add_up([]) == []
    assert str(Estimate("m-2", "m-1", 3, 1234.5)) == "m-2 x3 at m-1 rates, $1,234.50"
