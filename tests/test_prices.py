import json
import subprocess
from pathlib import Path

from tokencur.prices import (
    curated_card,
    diff_models,
    price_changes,
    render_html,
    snapshot_meta,
)


def _entry(inp: float, out: float) -> dict:
    return {"input_cost_per_token": inp, "output_cost_per_token": out}


class TestDiffModels:
    def test_detects_added_and_removed(self):
        before = {"a": _entry(1e-6, 2e-6)}
        after = {"a": _entry(1e-6, 2e-6), "b": _entry(3e-6, 4e-6)}

        added, removed, changed = diff_models(before, after)

        assert added == ["b"]
        assert removed == []
        assert changed == []

    def test_reports_rate_move_in_usd_per_mtok(self):
        before = {"m": _entry(1e-6, 2e-6)}  # $1 / $2 per MTok
        after = {"m": _entry(1.5e-6, 2e-6)}  # input up to $1.50

        _, _, changed = diff_models(before, after)

        assert len(changed) == 1
        delta = changed[0]
        assert delta.model == "m" and delta.field == "input"
        assert round(delta.old, 4) == 1.0 and round(delta.new, 4) == 1.5

    def test_unchanged_rates_produce_no_deltas(self):
        card = {"m": _entry(1e-6, 2e-6)}
        assert diff_models(card, dict(card)) == ([], [], [])

    def test_missing_field_on_one_side_is_not_a_change(self):
        # A model that gains a field it never priced before must not read
        # as a rate move (old is None) — guards against phantom deltas.
        before = {"m": {"input_cost_per_token": 1e-6}}
        after = {"m": _entry(1e-6, 2e-6)}

        _, _, changed = diff_models(before, after)

        assert changed == []


def _run(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _commit(repo: Path, rel: str, models: dict, when: str) -> None:
    (repo / rel).write_text(json.dumps({"models": models}), encoding="utf-8")
    _run(repo, "add", rel)
    _run(
        repo,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-m",
        "snap",
        "--date",
        when,
    )


class TestPriceChanges:
    def test_walks_history_newest_first_with_deltas(self, tmp_path):
        _run(tmp_path, "init", "-b", "main")
        rel = "snap.json"
        _commit(tmp_path, rel, {"m": _entry(1e-6, 2e-6)}, "2026-07-01T00:00:00Z")
        _commit(
            tmp_path,
            rel,
            {"m": _entry(2e-6, 2e-6), "new": _entry(9e-6, 9e-6)},
            "2026-07-05T00:00:00Z",
        )

        changes = price_changes(tmp_path, rel)

        # Newest first: the rate move, then the introduction.
        assert len(changes) == 2
        latest = changes[0]
        assert latest.date == "2026-07-05"
        assert latest.added == ["new"]
        assert [d.field for d in latest.changed] == ["input"]
        assert round(latest.changed[0].new, 2) == 2.0
        # Root commit is flagged as an introduction, not 1 spurious add.
        assert changes[1].is_introduction

    def test_expansion_commit_is_not_an_introduction(self, tmp_path):
        # A later commit that only adds models (no rate move) is an
        # expansion, not an introduction — the exact distinction real
        # history surfaced: the price-watch bot adding a new model must
        # not read as "snapshot introduced".
        _run(tmp_path, "init", "-b", "main")
        rel = "snap.json"
        _commit(tmp_path, rel, {"m": _entry(1e-6, 2e-6)}, "2026-07-01T00:00:00Z")
        _commit(
            tmp_path,
            rel,
            {"m": _entry(1e-6, 2e-6), "brand-new": _entry(9e-6, 9e-6)},
            "2026-07-05T00:00:00Z",
        )

        latest, root = price_changes(tmp_path, rel)

        assert latest.added == ["brand-new"] and latest.changed == []
        assert not latest.is_introduction  # expansion, not introduction
        assert root.is_introduction  # only the true root is

    def test_no_git_repo_returns_empty(self, tmp_path):
        # Not a git repo → graceful empty, page still renders from card.
        assert price_changes(tmp_path, "snap.json") == []


def test_render_is_self_contained_and_has_no_external_scripts():
    changes = price_changes(Path("."))  # real repo history (may be empty)
    page = render_html(curated_card(), snapshot_meta(), changes)

    assert "<style>" in page and "claude-opus-4-8" in page
    # No external scripts, stylesheets or font/image loads.
    for forbidden in ("<script", 'src="http', "@import", "url(http"):
        assert forbidden not in page


def test_curated_card_is_in_mtok_units():
    rows = {r["model"]: r for r in curated_card()}
    # Opus 4.8 lists at $5 input / $25 output per MTok.
    assert rows["claude-opus-4-8"]["input"] == 5.0
    assert rows["claude-opus-4-8"]["output"] == 25.0


def test_a_model_priced_by_prompt_length_shows_both_prices():
    rows = [r for r in curated_card() if r["model"] == "claude-haiku-5-5"]

    assert [(r["note"], r["input"], r["output"]) for r in rows] == [
        ("prompts up to 100,000 tokens", 0.10, 0.50),
        ("prompts over 100,000 tokens", 0.50, 2.50),
    ]
    page = render_html(curated_card(), snapshot_meta(), [])
    for row in rows:
        assert row["note"] in page


def test_a_proxy_rate_does_not_read_as_a_published_price():
    """The card values one Kimi alias at another model's rates (ADR 0002);
    the page used to list it like any published price."""
    from tokencur.pricing import RATE_CARD, RATE_CARD_PROXIES

    notes = {r["model"]: r["note"] for r in curated_card()}

    assert set(RATE_CARD_PROXIES) <= set(RATE_CARD)
    for model, stand_in in RATE_CARD_PROXIES.items():
        assert notes[model] == f"no published price: {stand_in} rates"
    assert not notes["claude-opus-5-6"]
    # Whatever is on the card and not Anthropic's has to be declared one.
    assert {m for m in RATE_CARD if not m.startswith("claude-")} == set(
        RATE_CARD_PROXIES
    )


class TestWhatTheBotSays:
    """The price-watch bot used to title every refresh "rates changed
    upstream"; in the real history 17 of 28 refreshes only added or
    removed models. These pin the words to what actually moved."""

    def test_cache_rate_moves_are_rate_moves(self):
        before = {"m": {**_entry(1e-6, 2e-6), "cache_read_input_token_cost": 1e-7}}
        after = {"m": {**_entry(1e-6, 2e-6), "cache_read_input_token_cost": 5e-8}}

        _, _, changed = diff_models(before, after)

        assert [(d.field, round(d.old, 3), round(d.new, 3)) for d in changed] == [
            ("cache read", 0.1, 0.05)
        ]

    def test_retirement_and_return_are_told_apart(self):
        from tokencur.prices import retirements

        before = {
            "old": _entry(1e-6, 2e-6),
            "back": {**_entry(1e-6, 2e-6), "retired_upstream": True},
        }
        after = {
            "old": {**_entry(1e-6, 2e-6), "retired_upstream": True},
            "back": _entry(1e-6, 2e-6),
        }

        assert retirements(before, after) == (["old"], ["back"])

    def test_commit_message_names_each_kind_of_change(self):
        from tokencur.prices import commit_message

        before = {"m": _entry(1e-6, 2e-6), "gone": _entry(1e-6, 1e-6)}
        after = {
            "m": _entry(1.25e-6, 2e-6),
            "gone": {**_entry(1e-6, 1e-6), "retired_upstream": True},
            "new-a": _entry(1e-6, 1e-6),
            "new-b": _entry(1e-6, 1e-6),
        }

        subject, _, body = commit_message(before, after).partition("\n\n")

        assert (
            subject == "chore(prices): 1 rate move, 2 models added, 1 retired upstream"
        )
        assert "- m input: 1 -> 1.25 USD/MTok" in body
        assert "Added: new-a, new-b" in body
        assert "Retired upstream, kept at their last rate: gone" in body

    def test_an_additions_only_refresh_does_not_claim_a_rate_move(self):
        from tokencur.prices import commit_message

        message = commit_message(
            {"m": _entry(1e-6, 2e-6)},
            {"m": _entry(1e-6, 2e-6), "n": _entry(1e-6, 2e-6)},
        )

        assert message.splitlines()[0] == "chore(prices): 1 model added"
        assert "rate" not in message.splitlines()[0]

    def test_a_retirement_only_commit_is_a_timeline_event(self, tmp_path):
        _run(tmp_path, "init", "-b", "main")
        rel = "snap.json"
        _commit(tmp_path, rel, {"m": _entry(1e-6, 2e-6)}, "2026-07-01T00:00:00Z")
        _commit(
            tmp_path,
            rel,
            {"m": {**_entry(1e-6, 2e-6), "retired_upstream": True}},
            "2026-07-05T00:00:00Z",
        )

        latest, _ = price_changes(tmp_path, rel)

        assert latest.retired == ["m"] and latest.changed == [] and latest.added == []
