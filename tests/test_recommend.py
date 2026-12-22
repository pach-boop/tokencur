import pytest

from tokencur.recommend import caching_roi, model_rightsizing, recommendations, render
from tokencur.records import UsageRecord


def _record(model: str, **overrides) -> UsageRecord:
    defaults = dict(
        timestamp="2026-07-01T10:00:00.000Z",
        workspace="w",
        session_id="s",
        model=model,
        input_tokens=0,
        output_tokens=0,
        cache_read_tokens=0,
        cache_write_5m_tokens=0,
        cache_write_1h_tokens=0,
        source="claude-code",
    )
    defaults.update(overrides)
    return UsageRecord(**defaults)


def test_caching_roi_measures_savings_vs_fresh_input():
    # Opus 4.8: input $5/MTok, cache read $0.5, write 5m $6.25, write 1h $10.
    records = [
        _record(
            "claude-opus-4-8",
            cache_read_tokens=10_000_000,  # paid $5, would have been $50
            cache_write_5m_tokens=1_000_000,  # paid $6.25, would have been $5
            cache_write_1h_tokens=1_000_000,  # paid $10, would have been $5
        )
    ]

    (rec,) = caching_roi(records)

    assert rec.kind == "achieved"
    assert rec.baseline_usd == pytest.approx(60.0)  # 12 MTok at $5
    assert rec.savings_usd == pytest.approx(60.0 - (5 + 6.25 + 10))
    assert "cache-stable" in rec.detail


def test_caching_roi_flags_unamortized_writes():
    records = [_record("claude-opus-4-8", cache_write_1h_tokens=1_000_000)]

    (rec,) = caching_roi(records)

    assert rec.savings_usd < 0
    assert "not being amortized" in rec.detail


def test_caching_roi_saves_nothing_on_a_write_with_no_price_of_its_own():
    # GPT-5.4: input $2.50/MTok, cache read $0.25, no price for a write.
    records = [
        _record(
            "gpt-5.4",
            cache_read_tokens=4_000_000,  # paid $1, would have been $10
            cache_write_5m_tokens=1_000_000,  # the $2.50 of any input
            cache_write_1h_tokens=1_000_000,
            source="codex",
        )
    ]

    (rec,) = caching_roi(records)

    assert rec.baseline_usd == pytest.approx(15.0)
    assert rec.savings_usd == pytest.approx(9.0)


def test_rightsizing_prices_same_mix_one_tier_down():
    # Fable ($10/$50) -> Opus ($5/$25): same mix costs exactly half.
    records = [
        _record("claude-fable-5", input_tokens=1_000_000, output_tokens=1_000_000)
    ]

    (rec,) = model_rightsizing(records)

    assert rec.kind == "potential"
    assert rec.baseline_usd == pytest.approx(60.0)
    assert rec.savings_usd == pytest.approx(30.0)
    assert rec.savings_pct == pytest.approx(50.0)


def test_rightsizing_skips_tiny_and_unpaired_models():
    records = [
        _record("claude-fable-5", input_tokens=1_000),  # < $1 saving
        _record("mystery-model", input_tokens=5_000_000),  # unpriced
        _record("claude-haiku-4-5", input_tokens=5_000_000),  # no sibling
    ]

    assert model_rightsizing(records) == []


def test_render_separates_achieved_from_potential():
    records = [
        _record(
            "claude-fable-5",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=10_000_000,
        )
    ]

    out = render(recommendations(records))

    assert "AVOIDED" in out and "HEADROOM" in out
    assert "Total what-if headroom:" in out
    assert "Money concepts" in out  # the flat-subscription caveat ships with the output


def test_recommendations_accepts_a_one_shot_iterable():
    """Both analyses walk the records. Handed a generator, the second walk
    used to see nothing, so right-sizing vanished without a word."""
    records = [
        _record(
            "claude-opus-4-8",
            input_tokens=1_000_000,
            output_tokens=1_000_000,
            cache_read_tokens=10_000_000,
        )
    ]

    from_list = recommendations(records)
    from_generator = recommendations(r for r in records)

    assert {r.kind for r in from_list} == {"achieved", "potential"}
    assert from_generator == from_list


def test_rightsizing_covers_the_current_claude_lineup():
    """Each current Claude model has a curated cheaper sibling, so the
    heaviest current usage is never left without a what-if."""
    from tokencur.pricing import rates_for
    from tokencur.recommend import DOWNSIZE

    for model in (
        "claude-fable-5-2",
        "claude-fable-5-1",
        "claude-opus-5-6",
        "claude-sonnet-5-6",
        "claude-opus-5-5",
        "claude-sonnet-5-5",
        "claude-opus-5",
    ):
        sibling = rates_for(DOWNSIZE[model])
        assert sibling.input < rates_for(model).input
        assert sibling.output < rates_for(model).output

    records = [
        _record("claude-opus-5-5", input_tokens=1_000_000, output_tokens=1_000_000)
    ]
    (rec,) = model_rightsizing(records)
    # $4 + $20 on Opus 5.5 vs $2 + $10 on Sonnet 5.5.
    assert rec.title == "Right-size claude-opus-5-5 → claude-sonnet-5-5"
    assert rec.savings_usd == pytest.approx(12.0)


def test_a_sibling_priced_by_prompt_length_is_valued_at_each_calls_length(
    monkeypatch,
):
    """The same prompt would go to the cheaper model, so a long one pays
    that model's price for long prompts: $0.50 per million, not $0.10."""
    from tokencur.recommend import DOWNSIZE

    monkeypatch.setitem(DOWNSIZE, "claude-sonnet-5-6", "claude-haiku-5-5")
    # Ten million tokens either way, in long prompts or in short ones.
    long = [_record("claude-sonnet-5-6", input_tokens=1_000_000)] * 10
    short = [_record("claude-sonnet-5-6", input_tokens=100_000)] * 100

    (over,), (under,) = model_rightsizing(long), model_rightsizing(short)

    assert [over.baseline_usd, under.baseline_usd] == pytest.approx([20.0, 20.0])
    assert over.savings_usd == pytest.approx(20.0 - 5.0)
    assert under.savings_usd == pytest.approx(20.0 - 1.0)
