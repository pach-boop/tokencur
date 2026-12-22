from tokencur.records import UsageRecord
from tokencur.report import summarize


def _record(
    model: str,
    input_tokens: int = 0,
    output_tokens: int = 0,
    timestamp: str = "2026-07-01T10:00:00.000Z",
) -> UsageRecord:
    return UsageRecord(
        timestamp=timestamp,
        workspace="w",
        session_id="s",
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=0,
        cache_write_5m_tokens=0,
        cache_write_1h_tokens=0,
    )


def test_summarize_totals_and_surfaces_unpriced():
    records = [
        _record("claude-opus-4-8", input_tokens=1_000_000),  # $5.00 at list
        _record("mystery-model", input_tokens=999),
    ]

    out = summarize(records)

    assert "2 model calls" in out
    assert "API-EQUIVALENT TOTAL (showback): $5.00" in out
    assert "2026-07-01  $5.00" in out
    # Unpriced usage is reported, never silently valued at $0.
    assert "unpriced usage" in out and "mystery-model x1" in out
    assert "estimate" not in out  # it has no relative to estimate it by


def test_an_estimate_has_its_own_line_and_stays_out_of_every_total():
    """A new model's calls are named with what they would cost at its older
    relative's rates (ADR 0025); no total, day or model row takes that."""
    records = [
        _record("claude-opus-4-8", input_tokens=1_000_000),  # $5.00 at list
        _record("claude-opus-4-9", input_tokens=1_000_000),  # never existed
        _record("claude-opus-4-9", input_tokens=2_000_000),
        _record("mystery-model", input_tokens=999),
    ]

    out = summarize(records)

    assert "API-EQUIVALENT TOTAL (showback): $5.00" in out
    assert "2026-07-01  $5.00" in out
    assert out.endswith(
        "unpriced usage (model not in rate card): claude-opus-4-9 x2, mystery-model x1\n"
        "  estimate, in no total above: claude-opus-4-9 x2 at claude-opus-4-8 rates, "
        "$15.00"
    )
    assert out.count("claude-opus-4-9") == 2  # those two lines and no table row


def test_a_proxy_rate_in_the_totals_is_named():
    """The card values one Kimi alias at another model's rates (ADR 0002):
    that counts, and the report says which part of the total it is."""
    kimi = "moonshot-ai/kimi-k2.7-code-highspeed"
    records = [
        _record("claude-opus-4-8", input_tokens=1_000_000),  # $5.00 at list
        _record(kimi, output_tokens=1_000_000),  # $4.00 at kimi-k2.6's
        _record(kimi, output_tokens=2_000_000),
    ]

    out = summarize(records)

    assert "API-EQUIVALENT TOTAL (showback): $17.00" in out
    assert out.endswith(
        f"estimate, in the totals above: {kimi} x2 at kimi-k2.6 rates, $12.00"
    )


def test_summarize_counts_undated_usage_under_its_own_label():
    """Undated usage is real usage: it stays in the total, listed as
    undated rather than under an empty or invented day."""
    records = [
        _record("claude-opus-4-8", input_tokens=1_000_000),
        _record("claude-opus-4-8", input_tokens=1_000_000, timestamp=""),
    ]

    out = summarize(records)

    assert "API-EQUIVALENT TOTAL (showback): $10.00" in out
    assert "undated     $5.00" in out


def test_table_columns_never_run_together():
    """Billion-token totals and long model ids used to overflow fixed
    widths, gluing adjacent numbers into one unreadable string."""
    records = [
        UsageRecord(
            timestamp="2026-10-01T10:00:00.000Z",
            workspace="w",
            session_id="s",
            model="moonshot-ai/kimi-k2.7-code-highspeed",
            input_tokens=649_198,
            output_tokens=4_443_636,
            cache_read_tokens=1_037_918_794,
            cache_write_5m_tokens=0,
            cache_write_1h_tokens=0,
            source="kimi-code",
        )
    ]

    lines = summarize(records).splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("model"))
    header, row = lines[start : start + 2]

    assert row.split() == [
        "moonshot-ai/kimi-k2.7-code-highspeed",
        "1",
        "649,198",
        "4,443,636",
        "1,037,918,794",
        "0",
        row.split()[-1],
    ]
    assert len(header) == len(row)


def test_the_report_names_what_reproduces_it():
    """Version, curated card date and the pricing snapshot's hash: the same
    file each release publishes and attests."""
    import hashlib
    from importlib import resources

    from tokencur import __version__
    from tokencur.pricing import AS_OF

    raw = resources.files("tokencur").joinpath("pricing_data/litellm_snapshot.json")
    sha = hashlib.sha256(raw.read_bytes()).hexdigest()
    record = UsageRecord(
        timestamp="2026-10-01T10:00:00.000Z",
        workspace="w",
        session_id="s",
        model="claude-opus-4-8",
        input_tokens=1,
        output_tokens=1,
        cache_read_tokens=0,
        cache_write_5m_tokens=0,
        cache_write_1h_tokens=0,
    )

    line = summarize([record]).splitlines()[1]

    assert line.startswith(f"reproducible with tokencur {__version__}, ")
    assert f"curated card {AS_OF}" in line and f"pricing snapshot {sha[:12]}" in line
