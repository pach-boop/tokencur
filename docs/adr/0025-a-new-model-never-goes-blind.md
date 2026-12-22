# 0025. A new model never goes blind: prices by prompt length, labelled estimates, a daily look at the source

- Status: Accepted
- Date: 2026-12-21

## Context

ADR 0002 keeps a call without a published price out of every total, and
says so. On 2026-12-21 that rule met a case it handles badly. The
maintainer's agents moved to Claude Opus 5.6 before the curated card, kept
by hand, or LiteLLM's snapshot listed it, so all new usage was left out of
every figure until a person noticed. A total that reads low and says why
is honest. A gauge that reads low invites the work that hits the limit:
replayed on the maintainer's ledger without that price, `tokencur limits`
put the open five-hour window at 2% of its limit ($4.19) when it was at
10% ($16.98).

The card had a second blind spot, noted in a comment since October.
Anthropic prices Claude Haiku 5.5 by prompt length: "a request whose
prompt is over 100,000 tokens pays higher prices", five times higher in
every category, and the prompt counts all input tokens, cache reads and
writes included. The card could hold one set of rates per model, so the
snapshot valued every call at the lower price. On the maintainer's ledger
4 of 82 calls are over the line, and valuing them right takes the model
from $0.21 to $0.29.

Behind both, nothing in tokencur read the source of the curated prices.
A person did, by hand.

## Decision

**A model can have a second set of rates for long prompts.**
`ModelRates.long_prompt` holds it, for prompts over `LONG_PROMPT_TOKENS`
(100,000). A call pays one set or the other for all its tokens, picked by
its own prompt length, and request options (`batch`, `us`) scale both.
`rates_for_call(model, day, options, long_prompt)` gives the rates without
a record in hand, because calls alike in those four things share a price
and can be summed before they are valued.

In the FOCUS export the two prices are two SKU prices: FOCUS asks for "a
distinct SKU Price ID for each individual pricing tier" and allows one
`ListUnitPrice` per `SkuPriceId`. The higher one adds `prompt-over-100k`
to its id; the lower one keeps the id the SKU always had, since an id
"MUST remain consistent over time". Both rows name their tier in
`SkuPriceDetails` as `x_PromptLength`; FOCUS defines no property for it.

**A model without a published price can be estimated, and the estimate
always says so.** `price_or_estimate` offers the rates of its nearest
older relative: the latest model of the same family, not newer than it,
that has a price. Families are read from ids whose version puts them in
order, `claude-<family>-<version>` and `gpt-<version>` with the same
words after it. No clear relative, no estimate.

- `rates_for` still returns None, and so do the functions that value a
  call with it. ADR 0002 stands: totals, the FOCUS export,
  recommendations, outcomes and the observatory leave those calls out.
- `limits` includes the estimate, in the windows and in the ceilings they
  are set against. Each figure says how much of it is estimated, and a
  closing line names the model, the relative, the calls and the amount.
  `--json` carries the same.
- `report` shows the estimate on a line of its own, outside every total.
- `doctor` names each unpriced model with its relative, and no longer
  takes its calls for missing ones when it reconciles with Claude Code's
  counters.

**The source is read every day.** `scripts/price_page_watch.py` takes
Anthropic's pricing page in the markdown the site serves, parses the model
table and compares it with the curated card: models the card lacks, rates
that differ. The price-watch workflow keeps one issue saying what differs,
and closes it when page and card agree. A page or a row it cannot read is
reported as such, never as "no change". It does not edit the card: whether
a price moved or was wrong is for a person to say (ADR 0011).

## How good is an estimate

Every priced model with an older priced relative was hidden in turn and
estimated from it, at the rates of 2026-12-21:

| | Models | Same input and output price | All five rates the same | Input and output of the others |
|---|---:|---:|---:|---|
| Claude | 18 | 12 | 9 | 1.25x to 3x the real price; 10x on Haiku 5.5 |
| GPT | 34 | 13 | 9 | 0.25x to 3x, from GPT-5 on |

Claude's misses all read high: none of the 18 costs more than its
relative. Cache reads, most of an agent's tokens, miss more often: up to
4x high where only that rate was cut.

On the ledger replayed without Opus 5.6's price, the estimate gives the
figures the published price does, since it costs what Opus 5.5 does. The
hard case is Opus 5.5 without a price in the whole history, ceilings
included, where cache reads are estimated 2.5x high: the five-hour window
reads 6% and the week 13.6%, against 10% and 14.0% with its price, and 34%
and 38.9% with its calls left out.

That is good enough for a gauge that would otherwise mislead by far more,
and it is why an estimate never becomes a price.

## Consequences

- When the next model arrives before its price, `limits` stays useful, the
  totals stay exact about what they leave out, and an issue opens within a
  day of the page listing it.
- Haiku 5.5 calls with prompts over 100,000 tokens are now valued five
  times higher. The observatory's edition of 2026-11-14 published $0.07
  for the model; the same calls come to $0.15. The page's corrections and
  the changelog say so.
- One estimate was in the totals already: the curated card values Kimi's
  coding alias at Kimi K2.6's rates (ADR 0002). It stays there, and the
  price card and `report` now say so; the FOCUS export and the
  observatory do not yet.
- One threshold serves every model. If Anthropic draws another line
  elsewhere, the watch reports the row instead of misreading it, and the
  threshold has to become part of the rates.
- The snapshot still keeps one price per model. LiteLLM lists a second one
  for GPT-5.4 and later over 272,000 tokens and for Gemini Pro over
  200,000 (input 2x, output 1.5x), so those calls read low. None of the
  maintainer's calls is that long.
- The watch reads Anthropic's model table only: not the prices of request
  options, nor the pages of other providers, whose prices come from the
  snapshot.
- It depends on the page's wording. A redesign shows up as an issue about
  the parser, not as silence.

## Update 2026-12-21

The FOCUS export says it too now: `x_PricedAs` in `SkuPriceDetails` names
the model whose price stands in
([ADR 0027](0027-billed-cost-is-what-was-billed.md)). The observatory still
does not.
