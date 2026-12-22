"""Daily look at Anthropic's pricing page: does the curated card still say it?

The card (``RATE_CARD`` in ``src/tokencur/pricing.py``) is copied from
that page by hand. Claude Opus 5.6 was in use before anyone had copied
its price, and every total left its calls out until a person noticed
(ADR 0025). This script reads the page itself, in the markdown the site
serves next to it, takes the model table and compares it with the card: a
model the card does not have, or a rate that differs.

What it finds goes to one issue, labelled ``price-page-watch``: opened
the first day, rewritten when what differs changes, closed when the page
and the card agree. A day like the one before only writes the run
summary. A page that cannot be fetched or a row that cannot be read is
reported as that, never as "nothing changed"; a run that read no price at
all also fails.

It never edits the card. A person records a price, and says whether it
moved or was wrong (ADR 0011).

Usage:
    python scripts/price_page_watch.py [--dry-run]
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import math
import os
import re
import subprocess
import sys
import time
import urllib.request
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

REPO = Path(__file__).parent.parent
sys.path.insert(0, str(REPO / "src"))

from tokencur.pricing import (  # noqa: E402
    AS_OF,
    LONG_PROMPT,
    RATE_CARD,
    SHORT_PROMPT,
    SOURCE,
    ModelRates,
)
from tokencur.records import LONG_PROMPT_TOKENS  # noqa: E402

PAGE = f"{SOURCE}.md"
LABEL = "price-page-watch"
ISSUE_TITLE = "Price watch: check the curated card against Anthropic's pricing page"

#: The table's columns after the model, and the rate each one is.
COLUMNS = {
    "base input tokens": "input",
    "5m cache writes": "cache_write_5m",
    "1h cache writes": "cache_write_1h",
    "cache hits and refreshes": "cache_read",
    "output tokens": "output",
}
RATE_NAMES = {
    "input": "input",
    "output": "output",
    "cache_read": "cache read",
    "cache_write_5m": "5m cache write",
    "cache_write_1h": "1h cache write",
}

_FOOTNOTE = re.compile(r"<sup>.*?</sup>")
_LINK = re.compile(r"\[([^\]]*)\]\([^()\s]*\)")
_RULE = re.compile(r":?-+:?")
_MODEL = re.compile(
    r"Claude (?P<family>[A-Z][a-z]+) (?P<version>\d+(?:\.\d+)*)(?: \((?P<note>.+)\))?"
)
_TIER = re.compile(r"for prompts (?P<side>up to|over) (?P<tokens>[\d,]+) tokens")
#: Notes on who can use a model, which say nothing of what it costs. Any
#: other note may, so a row with one is not taken at face value.
_NOT_ABOUT_PRICE = ("limited availability", "retired", "deprecated")
_RATE = re.compile(r"\$(\d[\d,]*(?:\.\d+)?) / MTok")

_TRIES, _WAIT_SECONDS, _TIMEOUT_SECONDS = 3, 20, 30
_MAX_BYTES = 5_000_000


class Problem(NamedTuple):
    """Something the watch could not read. ``detail`` can change from one
    day to the next, so it does not make the problem a new one."""

    what: str
    detail: str = ""


class Page(NamedTuple):
    prices: dict[str, ModelRates]  # by model id, as the card has them
    problems: list[Problem]


class Difference(NamedTuple):
    model: str
    rate: str  # which one, in words
    page: str
    card: str


def tables(markdown: str) -> Iterator[list[list[str]]]:
    """Every table of a markdown page, as rows of cells, header first."""
    rows: list[list[str]] = []
    for line in [*markdown.splitlines(), ""]:
        line = line.strip()
        if line.startswith("|") and line.endswith("|") and len(line) > 1:
            cells = [_plain(cell) for cell in line[1:-1].split("|")]
            if not all(_RULE.fullmatch(cell) for cell in cells):
                rows.append(cells)
        elif rows:
            yield rows
            rows = []


def _plain(cell: str) -> str:
    """A cell's text, without footnote marks and with links as their text."""
    return " ".join(_LINK.sub(r"\1", _FOOTNOTE.sub("", cell)).split())


def parse_page(markdown: str) -> Page:
    """The prices of the page's model table, and what of it was not read.

    Every table with these columns counts, so a page that lists its older
    models apart is read whole. The tables of other prices (batch, fast
    mode, tools) have other columns.
    """
    problems: list[Problem] = []
    listed: dict[str, dict[str, ModelRates]] = {}  # model -> tier ("") -> rates
    for header, *rows in tables(markdown):
        names = [cell.lower() for cell in header]
        if sorted(names) != sorted(["model", *COLUMNS]):
            continue
        for row in rows:
            read = _read_row(names, row)
            if isinstance(read, Problem):
                problems.append(read)
                continue
            model, tier, rates = read
            if listed.setdefault(model, {}).setdefault(tier, rates) != rates:
                name = _quoted(row[names.index("model")])
                problems.append(Problem(f"{name} is listed at two prices"))
    if not listed and not problems:
        columns = ", ".join(["model", *COLUMNS])
        problems.append(Problem(f"no table on the page has the columns {columns}"))
    prices = {}
    for model, tiers in listed.items():
        if set(tiers) == {""}:
            prices[model] = tiers[""]
        elif set(tiers) == {SHORT_PROMPT, LONG_PROMPT}:
            prices[model] = replace(tiers[SHORT_PROMPT], long_prompt=tiers[LONG_PROMPT])
        else:
            found = " and ".join(tier or "any length" for tier in tiers)
            problems.append(
                Problem(f"`{model}` has a price for prompts of {found} only")
            )
    return Page(prices, problems)


def _read_row(
    names: list[str], row: list[str]
) -> Problem | tuple[str, str, ModelRates]:
    """One row as (model id, prompt tier, rates), or why it is not one."""
    named = _quoted(row[names.index("model")] if len(row) == len(names) else row[0])
    if len(row) != len(names):
        return Problem(f"the row of {named} has {len(row)} cells, not {len(names)}")
    cells = dict(zip(names, row, strict=True))
    match = _MODEL.fullmatch(cells["model"])
    if match is None:
        return Problem(f"{named} does not name a model in a way this reads")
    model = f"claude-{match['family'].lower()}-{match['version'].replace('.', '-')}"
    tier, note = "", match["note"] or ""
    if by_length := _TIER.fullmatch(note):
        tokens = int(by_length["tokens"].replace(",", ""))
        if tokens != LONG_PROMPT_TOKENS:
            return Problem(
                f"{named}: its price changes at {tokens:,} tokens, and tokencur's at "
                f"{LONG_PROMPT_TOKENS:,} (`LONG_PROMPT_TOKENS`)"
            )
        tier = SHORT_PROMPT if by_length["side"] == "up to" else LONG_PROMPT
    elif note and not note.startswith(_NOT_ABOUT_PRICE):
        return Problem(f"{named}: the note may be about its price")
    rates = {}
    for column, rate in COLUMNS.items():
        amount = _RATE.fullmatch(cells[column])
        if amount is None:
            return Problem(
                f"{named}: {_quoted(cells[column])}, under {column}, is not a price "
                "per MTok"
            )
        rates[rate] = float(amount[1].replace(",", ""))
    return model, tier, ModelRates(**rates)


def compare(
    page: dict[str, ModelRates], card: dict[str, ModelRates]
) -> list[Difference]:
    """What the page says and the card does not, in the page's order. A
    model only the card has is no difference: it keeps the retired ones."""
    found = []
    for model, listed in page.items():
        held = card.get(model)
        if held is None:
            found.append(Difference(model, "all", _in_words(listed), "not on the card"))
        elif listed.long_prompt is None and held.long_prompt is None:
            found += _compare_rates(model, "", listed, held)
        else:
            short = (
                listed.at_length(long_prompt=False),
                held.at_length(long_prompt=False),
            )
            long = listed.long_prompt, held.long_prompt
            found += _compare_rates(model, f" (prompts {SHORT_PROMPT})", *short)
            found += _compare_rates(model, f" (prompts {LONG_PROMPT})", *long)
    return found


def _compare_rates(
    model: str, where: str, page: ModelRates | None, card: ModelRates | None
) -> list[Difference]:
    if page is None or card is None:
        said = [_in_words(r) if r else "no price of their own" for r in (page, card)]
        return [Difference(model, f"all{where}", *said)]
    rates = [
        (name, getattr(page, r), getattr(card, r)) for r, name in RATE_NAMES.items()
    ]
    return [
        Difference(model, f"{name}{where}", _usd(now), _usd(held))
        for name, now, held in rates
        if not math.isclose(now, held, rel_tol=1e-9)
    ]


def _in_words(rates: ModelRates) -> str:
    text = ", ".join(
        f"{name} {_usd(getattr(rates, rate))}" for rate, name in RATE_NAMES.items()
    )
    if rates.long_prompt is not None:
        text += f"; for prompts {LONG_PROMPT}, {_in_words(rates.long_prompt)}"
    return text


def _usd(rate: float) -> str:
    return f"${rate:.6g}"


def _quoted(text: str) -> str:
    """Text from outside as a short code span, so nothing in it is read as
    markdown, or as a mention, where it is posted."""
    text = text.replace("`", "'").replace("|", "/")
    return f"`{text if len(text) <= 120 else text[:119] + '…'}`"


def render(
    page: Page, differences: list[Difference], card: dict[str, ModelRates]
) -> str:
    today = datetime.now(UTC).date().isoformat()
    lines = [
        f"[Anthropic's pricing page]({SOURCE}), read on {today}, against the "
        f"curated card as of {AS_OF}. Prices in USD per million tokens.",
        "",
    ]
    if differences:
        lines += ["| Model | Rate | Page | Card |", "|---|---|---|---|"]
        lines += [
            f"| `{d.model}` | {d.rate} | {d.page} | {d.card} |" for d in differences
        ]
        lines += [
            "",
            "**To do, by a person** (CONTRIBUTING.md, Changing prices): check it on "
            "the page. A model the card lacks goes into `RATE_CARD`. A rate that "
            "moved goes there too, and the old one into `RATE_CARD_HISTORY` with the "
            "first day of the new one. A rate that was never right is declared in "
            "`RATE_CARD_CORRECTIONS` (ADR 0011).",
            "",
        ]
    if page.problems:
        lines += ["**Not read**, so not compared:", ""]
        lines += [
            f"- {p.what}" + (f": {_quoted(p.detail)}" if p.detail else "")
            for p in page.problems
        ]
        lines += [
            "",
            "If the page changed shape, `scripts/price_page_watch.py` has to follow.",
            "",
        ]
    if not differences and not page.problems:
        lines += [
            f"The {len(page.prices)} models on the page are on the card at the same "
            "prices: nothing to do.",
            "",
        ]
    unlisted = [f"`{model}`" for model in card if model not in page.prices]
    if page.prices and unlisted:
        lines += [
            f"On the card, with no price read from the page: {', '.join(unlisted)}.",
            "",
        ]
    return "\n".join(lines)


def marker(page: Page, differences: list[Difference]) -> str:
    """Names what a run found, whatever the day, so the issue is touched
    only when that changes."""
    found = [" · ".join(d) for d in differences] + [p.what for p in page.problems]
    digest = hashlib.sha256("\n".join(sorted(found)).encode()).hexdigest()[:12]
    return f"<!-- {LABEL}:{digest if found else 'agree'} -->"


def next_step(
    issues: list[dict], mark: str, agree: bool, read: bool = True
) -> tuple[str, int | None]:
    """What to do with the one issue: "open", "update", "comment" on,
    "close" or "leave" it, and its number.

    An issue's body carries the mark of what it says. One a person closed
    with today's findings in it stays closed: they saw exactly this. A run
    that ``read`` no price adds that to an open one, once, and leaves what
    it says of the prices.
    """
    open_issue = next((i for i in issues if i["state"] == "OPEN"), None)
    if open_issue:
        number, texts = open_issue["number"], [open_issue["body"]]
        if agree:
            return "close", number
        if not read:
            texts += [c["body"] for c in open_issue.get("comments") or []]
        if any(mark in (text or "") for text in texts):
            return "leave", number
        return ("update" if read else "comment"), number
    last = max(issues, key=lambda i: i["number"], default=None)
    if agree or (last and mark in (last["body"] or "")):
        return "leave", None
    return "open", None


def fetch(url: str = PAGE) -> str:
    """The page as markdown, tried again after an error that may pass."""
    request = urllib.request.Request(
        url, headers={"User-Agent": "price-page-watch", "Accept": "text/markdown"}
    )
    for tries_left in range(_TRIES - 1, -1, -1):
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
                return response.read(_MAX_BYTES).decode("utf-8", errors="replace")
        except (OSError, http.client.HTTPException):
            if not tries_left:
                raise
            time.sleep(_WAIT_SECONDS)
    raise AssertionError("unreachable")


def _gh(*args: str) -> str:
    """Run gh and return what it says. Its errors go to the run's log."""
    return subprocess.run(
        ["gh", *args], cwd=REPO, stdout=subprocess.PIPE, text=True, check=True
    ).stdout


def post(body: str, mark: str, agree: bool, read: bool) -> str:
    """Bring the issue up to date with what was found, and say what was done."""
    listed = _gh(
        *("issue", "list", "--label", LABEL, "--state", "all", "--limit", "50"),
        *("--json", "number,state,body,comments"),
    )
    step, number = next_step(json.loads(listed), mark, agree, read)
    text = f"{body}\n{mark}\n"
    if step == "leave":
        return "nothing new to say"
    if step == "open":
        _gh(
            *("label", "create", LABEL, "--force", "--color", "d93f0b"),
            *("--description", "Anthropic's pricing page and the card need a look"),
        )
        url = _gh(
            *("issue", "create", "--title", ISSUE_TITLE, "--label", LABEL),
            *("--body", text),
        )
        return f"opened {url.strip()}"
    if step == "comment":
        _gh("issue", "comment", str(number), "--body", text)
        return f"commented on issue #{number}"
    _gh("issue", "edit", str(number), "--body", text)
    if step == "close":
        _gh("issue", "close", str(number), "--comment", body)
        return f"closed issue #{number}"
    _gh("issue", "comment", str(number), "--body", body)  # an edit notifies nobody
    return f"updated issue #{number}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--dry-run", action="store_true", help="print the report; touch no issue"
    )
    args = parser.parse_args(argv)

    try:
        page = parse_page(fetch())
    except (OSError, http.client.HTTPException) as exc:
        page = Page({}, [Problem("the page could not be fetched", str(exc))])
    differences = compare(page.prices, RATE_CARD)
    body = render(page, differences, RATE_CARD)
    _say(body)
    if not args.dry_run:
        agree = not differences and not page.problems
        done = post(body, marker(page, differences), agree, read=bool(page.prices))
        _say(f"Issue: {done}\n")
    return 0 if page.prices else 1


def _say(text: str) -> None:
    """Print, and add to the run's summary on GitHub."""
    print(text)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"{text}\n")


if __name__ == "__main__":
    raise SystemExit(main())
