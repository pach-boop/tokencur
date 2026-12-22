# tokencur

[![ci](https://github.com/pach-boop/tokencur/actions/workflows/ci.yml/badge.svg)](https://github.com/pach-boop/tokencur/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/tokencur)](https://pypi.org/project/tokencur/)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/pach-boop/tokencur/badge)](https://scorecard.dev/viewer/?uri=github.com/pach-boop/tokencur)
[![Python 3.11 | 3.12 | 3.13](https://img.shields.io/badge/python-3.11%20%7C%203.12%20%7C%203.13-blue)](https://github.com/pach-boop/tokencur/blob/main/pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](https://github.com/pach-boop/tokencur/blob/main/LICENSE)

**The CUR for your tokens** — an open-source pipeline that turns AI usage into a
[FOCUS](https://focus.finops.org) 1.5 Cost and Usage dataset, checked in CI by the
FinOps Foundation's own validator, with
[what it does not meet written down](https://github.com/pach-boop/tokencur/blob/main/docs/focus-conformance.md).
Today it reads the local logs of three coding agents — Claude Code, Codex CLI and Kimi
Code — prices them against 330+ models, and adds unit economics, savings recommendations
and a local ledger that keeps the history after the agents delete their logs.

> A FinOps tool that practices FinOps on itself: the first dataset is my own real AI spend.

## Why

- **AI cost management is the #1 skill gap in FinOps** (State of FinOps 2026: 98% of
  organizations now manage AI spend).
- **FOCUS already covers tokens.** FOCUS 1.5, ratified in December 2026, adds AI Model
  Billing: the model, the token direction and the cache interaction as FOCUS-defined SKU
  price properties, with worked examples of a per-token API, cached tokens and a prepaid
  commitment.
- **Bills convert to FOCUS now; what bills miss does not.** Open tools turn a provider's cost API
  or a proxy's spend into FOCUS 1.2:
  [focus-exporter](https://pkg.go.dev/github.com/baselinehq/focus-exporter) for Anthropic,
  OpenAI and other providers, and [LiteLLM's FOCUS export](https://docs.litellm.ai/docs/observability/focus)
  (experimental). Both see what goes through an API key. A coding agent on a
  subscription (Claude Max, ChatGPT Plus or Pro) sends no per-token bill, and no bill says
  which project, session or commit a call served.
- **tokencur starts from the agents' own logs.** It prices each call at API list rates
  (showback, not billed cost), attributes it to its project, session and commit, reads the
  plan's limits from the agent's own meter, and exports FOCUS: what the usage is worth, the
  plan's fee and the charges from saved reports in one table, each in
  [the cost column FOCUS has for it](https://github.com/pach-boop/tokencur#what-each-cost-column-of-the-export-says).
- The FinOps Foundation's [`focus_converters`](https://github.com/finopsfoundation/focus_converters)
  covers AWS, Azure, GCP, IBM and OCI, and no AI provider yet. tokencur aims to contribute
  an AI-provider converter upstream.

## Related work

| Category | Projects | How tokencur differs |
|---|---|---|
| Dev observability | Langfuse, Helicone, LiteLLM | Per-request tracing; no FOCUS output, no finance vocabulary |
| Coding-agent trackers | ccusage, tokscale, TokenTracker, [tokentop](https://github.com/tokentopapp/tokentop), [budi](https://github.com/siropkin/budi) | Dashboards and live monitors (budi also attributes each call to a repo, branch and ticket); none exports FOCUS or keeps a finance vocabulary |
| Cost per commit | [agent-cost](https://github.com/lucianareynaud/agent-cost) | Links a cost you log by hand after each session to the commits it produced; tokencur attributes every call from the agents' own logs, with no manual step |
| Enterprise platforms | Finout, Vantage, CloudZero | FOCUS-aligned but closed source and enterprise-priced |
| Plumbing | OpenCost OpenAI plugin, focus_converters, [focus-exporter](https://pkg.go.dev/github.com/baselinehq/focus-exporter), [LiteLLM's FOCUS export](https://docs.litellm.ai/docs/observability/focus) | OpenCost is Kubernetes-bound and focus_converters cloud-only. focus-exporter and LiteLLM start from a provider's cost API or a proxy's spend, so they see what goes through an API key; tokencur reads the agents' logs, so it also covers subscriptions with no per-token bill, and runs standalone |

## Design principles

1. **Privacy by construction** — ingestion keeps usage metadata only (tokens, models,
   timestamps). Conversation content is never extracted.
2. **Measure existing spend, don't generate spend to measure** — the first data source is
   local Claude Code session logs, which already exist on disk. Budget: ~$0.
3. **List-cost showback** — subscription usage isn't billed per token, so costs are
   computed as *API-equivalent list cost*. Pricing has two layers: a curated, dated
   Anthropic rate card ([`pricing.py`](https://github.com/pach-boop/tokencur/blob/main/src/tokencur/pricing.py)) that always wins, and a
   vendored snapshot of the community-maintained
   [LiteLLM price database](https://github.com/BerriAI/litellm) as fallback (330+ live
   models across Anthropic, OpenAI, Gemini, DeepSeek, Kimi/Moonshot, GLM/Z.ai and
   Ollama, refreshed daily by the [price-watch action](https://github.com/pach-boop/tokencur/blob/main/.github/workflows/price-watch.yml);
   models LiteLLM retires keep their last known rate, so historical usage stays priced).
   Unknown models surface as *unpriced usage* rather than silently costing $0, with
   an estimate next to it when an older model of the same family has a price
   ([ADR 0025](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0025-a-new-model-never-goes-blind.md)).
   Rates are point-in-time: each call is valued at the list rate in force on its
   day, from a rate history the snapshot keeps. Request options that change the
   price are applied as Claude Code logs them: fast mode (2x), US-only inference
   (1.1x) and the Batch API (0.5x). So is the length of the prompt, on the one model
   Anthropic prices by it: Claude Haiku 5.5 costs 5x over 100,000 input tokens.
4. **Explainable over clever** — every line that ships is one the maintainer fully
   understands and can defend.
5. **Reproducible figures** — the report, the export, the outcomes views and the
   observatory name what produced each number: the tokencur version, the curated
   card's date and the pricing snapshot's SHA-256. Each release publishes and
   attests that same snapshot file, so anyone can rerun a figure on the exact
   prices behind it.

## Architecture

```mermaid
flowchart LR
    A["Claude Code · Codex CLI · Kimi Code<br/>local logs"] -->|"ingesters<br/>(metadata only)"| L[("Ledger<br/>SQLite")]
    L --> P["Pricing<br/>curated card + LiteLLM snapshot"]
    W["price-watch action<br/>(daily)"] -.->|refreshes| P
    P --> R["report · recommend"]
    P --> F["FOCUS 1.5 normalizer"]
    F --> E["export: FOCUS CSV<br/>(validated in CI)"]
    F --> O["observatory · dashboard"]
```

Each design decision, with its context and its cost, is recorded as an
[architecture decision record](https://github.com/pach-boop/tokencur/blob/main/docs/adr/README.md).

One module per layer — [`ingest/`](https://github.com/pach-boop/tokencur/tree/main/src/tokencur/ingest) (one adapter per source),
[`ledger`](https://github.com/pach-boop/tokencur/blob/main/src/tokencur/ledger.py), [`pricing`](https://github.com/pach-boop/tokencur/blob/main/src/tokencur/pricing.py),
[`focus`](https://github.com/pach-boop/tokencur/blob/main/src/tokencur/focus.py) — with the commands on top. Every command takes
the logs in and reads the ledger through one module, [`sources`](https://github.com/pach-boop/tokencur/blob/main/src/tokencur/sources.py).

## Quickstart

Requires Python 3.11+. No runtime dependencies.

```bash
pip install tokencur
tokencur report                # cost summary in your terminal
tokencur export focus.csv      # FOCUS 1.5 dataset (checked on 1.4 rules)
tokencur export focus.csv --plans subscriptions.json   # with your plan's fee as what was billed
tokencur recommend             # avoided cost + what-if headroom
tokencur export sept.csv --since 2026-09-01 --until 2026-10-01   # one billing period
tokencur doctor                # read-only health check: log formats, ledger, pricing
tokencur import runpod FILE    # billed cost: a RunPod billing export
tokencur import anthropic-cost FILE   # billed cost: a saved Anthropic cost report
tokencur import openai-costs FILE     # billed cost: a saved OpenAI costs report
tokencur outcomes [REPO...]    # usage value per commit, repository by repository
tokencur outcomes --sessions   # usage value per change that landed and stayed
tokencur limits                # how close the 5-hour and weekly plan limits are
tokencur budget                # what each budget has spent, its pace and its alerts
```

`tokencur --help` lists every command, and `python -m tokencur` works the same.
Under a negotiated contract, `--discounts discounts.json` (for example
`{"discounts": {"Anthropic": 0.15}}`) keeps the public price in FOCUS `ListCost`
and puts the contracted price in `ContractedCost`; the report adds a contracted
total. The export stays in USD, the currency every provider bills in;
`tokencur report --currency MXN --fx-rate 18.37` also shows totals at a rate you
give (nothing is fetched). `tokencur export focus.csv --columns
ServiceName,BilledCost,EffectiveCost` writes only the columns it names.
Periods are UTC days with `--until` excluded, the way a billing period is cut.

With no arguments it scans every known local source on your machine — **Claude Code**
(`~/.claude/projects`), **Codex CLI** (`~/.codex/sessions`) and **Kimi Code**
(`~/.kimi-code/sessions`) — and prints per-model, per-source and per-day
API-equivalent cost, including provider-correct cache economics. Each scan
is also kept in a local [ledger](https://github.com/pach-boop/tokencur#ledger), so history survives when the
agents delete their old logs.

For the visual version — daily trend, cost by model, token-type mix and unit
economics, each view exposing the DuckDB SQL behind it:

From a clone of this repository:

```bash
pip install -e ".[dashboard]"
streamlit run src/tokencur/dashboard.py
```

Real output over the maintainer's own machine on 2026-10-02 (10.7k model calls
from ~400 MB of logs, 1.8 s), trimmed:

```text
model                                 calls       input     output     cache_read  cache_write  cost USD
claude-opus-5-5                       2,545       5,230  4,453,008  1,039,768,719   21,810,960    471.43
gpt-5.4                               2,790  34,683,046  1,807,104    304,527,488            0    189.95
gpt-5.3-codex                         5,010  26,148,134  1,997,552    377,040,128            0    139.71
claude-fable-5-1                         14         418     64,013      1,732,662      185,892      7.36
gpt-5.2-codex                           139     347,399     71,796      4,995,072            0      2.49
...

by source:
  claude-code   $482.51
  codex         $332.95
  kimi-code     $2.44

API-EQUIVALENT TOTAL (showback): $817.90
```

## Performance

A run reads the logs that changed since the last one, and nothing else. The
ledger remembers which files it took in and keeps its calls added up by hour,
so a run costs what is new and not the whole history (ADR 0024). On the
maintainer's machine, with 180,000 calls on record and 9.7 GB of logs in 2,995
files, `tokencur limits` takes:

| | Time | Peak memory |
|---|---:|---:|
| With nothing new since the last run | 0.13 s | 36 MB |
| After two hours of work: 14 files changed, 65 MB | 0.46 s | 39 MB |
| Reading every log, as the first run does | 37 s | 244 MB |

[`scripts/benchmark.py`](https://github.com/pach-boop/tokencur/blob/main/scripts/benchmark.py) times each stage in a process of its own, on
synthetic metadata-only logs (Python 3.13, Intel i7-1355U, Linux):

| Stage | 100k messages | 1M messages |
|---|---:|---:|
| First run, reads 38 MB / 376 MB | 1.7 s, 128 MB | 23.5 s, 976 MB |
| Run, nothing new | <0.01 s, 30 MB | 0.02 s, 34 MB |
| Run, a session grew | 0.02 s, 31 MB | 0.04 s, 35 MB |
| Plan limits | <0.01 s, 29 MB | 0.03 s, 30 MB |
| Report | 0.02 s, 30 MB | 0.02 s, 31 MB |
| Ledger read, every call | 0.3 s, 94 MB | 3.8 s, 664 MB |
| FOCUS export, 0.4M / 4M rows | 5.7 s, 94 MB | 63.9 s, 664 MB |

Reproduce with `python scripts/benchmark.py --messages 1000000 --files 2000`.

`limits`, `report` and `budget` read the sums by hour and the few calls they
need. The other commands look at every call and hold the full history in
memory, so they grow with it. The FOCUS export is the slowest, at about 15 µs
per row. That suits one developer's logs. A team-scale pipeline would stream
from the ledger in batches and write Parquet or DuckDB instead of one CSV; that
is not built yet.

## Ledger

Coding agents treat their logs as disposable: Claude Code deletes session
transcripts after `cleanupPeriodDays` (30 days by default). Computed from the
logs alone, totals would *shrink* as history disappears. So every command —
`report`, `export`, `recommend`, the observatory and the dashboard — first
keeps what it scans in a local SQLite ledger, then reports the ledger's full
history:

- **Deduplicated per usage event** — re-running adds nothing, and a resumed
  session's copied messages count once.
- **Nothing is forgotten** — events whose logs are gone keep their last known
  values; events still on disk are refreshed from the latest parse.
- **Metadata only** — token counts, models, timestamps, workspace and session
  ids, the directory each call ran in, in a file readable by its owner only.
- **Location** — `~/.local/share/tokencur/ledger.sqlite3` (honours
  `$XDG_DATA_HOME`), or wherever `$TOKENCUR_LEDGER` points.
- **Corrections are audited, not erased** — the schema is versioned and
  migrated in place. Before an upgrade the file is copied to
  `ledger.sqlite3.schema-N.bak`, and rows a later version finds were not
  usage move to a `superseded` table with when and why. Schema 2 retired the
  Codex re-sent reports earlier versions double counted (see the changelog);
  schema 3 records each call's price-changing request options, schema 4 billed
  charges, schema 5 the directory each call ran in, schema 6 CI runs, schema 7
  the plan limits that turned requests away, schema 8 the readings of Claude
  Code's own usage meter, schema 9 the list price a bill states, and schema 11
  the calls added up by hour and the log files already taken in. An older
  tokencur refuses a ledger with a newer schema, so upgrade every copy you run
  on it together.

The ledger keeps only what it has seen: usage deleted before the first run is
gone. An explicit path (`python -m tokencur report ROOT`) is reported as-is and
never stored.

A run reads again only the logs whose size or time changed, and joins them with
the ones they share a call or a session with (ADR 0024). What each Claude Code
and Codex file gave is also kept in `~/.cache/tokencur/scan-cache.sqlite3`
(honours `$XDG_CACHE_HOME`, or `$TOKENCUR_CACHE`; `off` turns it off), so a new
ledger, `doctor`, or an upgrade that changes what is done with it reads no file
twice. It holds the same metadata as the ledger (ADR 0019). Deleting it costs
one full read.

## Billed cost

Showback values usage at list price; a bill is what a provider actually took.
RunPod is the first billed source: `scripts/fetch_runpod_billing.py` saves the
billing history of pods and network volumes from RunPod's API v2 (the one step
that goes online, when you run it), and `tokencur import runpod FILE...` keeps
it in the ledger. Reports show it as a separate total, "BILLED (real money,
from provider bills)", the FOCUS export gains Compute rows for pods and Storage
rows for network volumes, and the observatory shows it as actual money outside
subscription leverage
([ADR 0009](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0009-billed-charges-next-to-showback.md)).
RunPod takes its money from credits you bought before, so those rows have the
amount in `EffectiveCost`, and 0 in `BilledCost`: the purchase of the credits is
what was billed, and RunPod's export does not list it.
v2 gives no GPU time, so its charges are stated over their day; captures saved
from the retired REST API v1 still import, and the GPU time they measured is
kept ([ADR 0020](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0020-runpod-billing-from-api-v2.md)).

API usage billed by Anthropic and OpenAI comes from their admin cost reports,
which you save yourself with an admin key (tokencur never fetches them):
`tokencur import anthropic-cost FILE` reads Anthropic's `cost_report` and its
beta `analytics/cost`, and `tokencur import openai-costs FILE` reads OpenAI's
`organization/costs`. A file can hold one response, a list of pages, or either
wrapped as `{"request_url", "response"}`. These become AI rows in the FOCUS
export with the amount in `BilledCost`. A list amount, where the report gives
one, becomes `ListCost`, and the workspace, project, user or API key a line names
goes to its own column. A line's quantity is its request count or, when OpenAI's
report is split by line item, what it counted; with neither, it is stated over
its period in hours. One report covers the same money in one grouping (by model,
by workspace, per day...), so an import that would add a second grouping on days
already kept is refused rather than counting them twice. So is a report split by
team, which repeats the cost of a person who is in two
([ADR 0018](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0018-billed-ai-cost-from-saved-admin-reports.md)).
**These importers are built and tested from the shapes the providers
document; no real export has been checked against them yet.** OpenAI's spec
does not say what unit its amounts are in; tokencur reads them as dollars, as
its example suggests.

## Unit economics: usage value per commit and per successful change

Cost alone does not say whether usage paid off. `tokencur outcomes` sets it
against the commits it went into, per git repository:

```
repository                              days  calls  usage value  commits  agent   lines  per commit
~/Proyectos/tokencur  2026-09-24..2026-10-02    424       $70.78       40     40  10,824       $1.77
```

- **Attribution by where each call ran.** Agents log the working directory of
  every call, and the call belongs to the git repository that holds it. Usage
  outside any repository, or in a directory since deleted, is reported as
  unattributed, never spread.
- **Your commits in the days with usage.** Non-merge commits by your
  `user.email` (or `--all-authors`), within `--since`/`--until` or else the
  repository's days with agent usage. Agent-signed commits and lines changed
  are shown as context.
- **Read-only and local.** git runs on your repositories; nothing is sent.

A commit is a coarse unit: it measures output, not quality. The useful
comparison is a repository with itself over time. Quality, latency and
reliability are the next layers
([ADR 0010](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0010-usage-value-per-commit.md)); the plan is in
[#15](https://github.com/pach-boop/tokencur/issues/15).

`tokencur outcomes --sessions` goes one step further, toward cost per successful
task: one row per agent session, with what a person put in and what stayed.

```
session   started (UTC)     repository            calls  usage value  prompts  API time  retries  landed  reverted  per success
58cb4580  2026-10-01 20:20  ~/Proyectos/tokencur    119       $16.99        9       36m     5.1%       6         0        $2.83
```

- **Success means it stayed.** A change succeeds when it reaches the default
  branch and is never reverted; a rebased copy is the same change. A
  repository whose work lands on another branch names it in its own git
  config, `git config tokencur.branch develop`, and the view says so.
- **A change goes to the session behind it:** the last one that worked in its
  repository in the day before the commit.
- **What a person put in:** prompts count the messages a person typed, and API
  time and retries come from Claude Code's own counters.

On tokencur's own repository that comes to $1.89 of usage value per successful
change
([ADR 0012](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0012-usage-value-per-successful-change.md)).

### CI on each change's own code

A change can land with its tests failing. To see which successes passed CI,
capture a GitHub Actions workflow's runs and import them:

```bash
python scripts/fetch_github_ci.py --workflow ci.yml   # in the repository; goes online
tokencur import github-ci ~/.local/share/tokencur/raw/github-ci/<capture>.json
```

`outcomes --sessions` then adds a column with each session's changes that
passed and failed, and two lines under the headline:

```
usage value per change that also passed its own CI: $7.40 ($192.30 over 26 changes)
CI tested the code of 30 of 61 changes: 26 passed, 4 failed; 31 tested only with later commits
```

- **Its own code, nothing else.** A run counts for a change when it tested
  exactly the change's code: the same git tree, which a rebase onto an
  unmoved base keeps. A result is never borrowed from a later commit, which
  would hide failures that a later commit fixed.
- **Always with its coverage.** A push tests only its newest commit, so CI
  covers part of the changes; the figure says how many.
- **The script keeps nine fields per run** (ids, event, status, conclusion,
  commit, tree, times): no commit message, name, email or branch, and no job
  log. A token is optional for public repositories and never written.
  tokencur itself stays offline
  ([ADR 0013](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0013-ci-results-per-change-matched-by-tree.md)).

## When an agent changes its logs

Agents change their log formats without notice. `tokencur doctor` scans every
source read-only and reports files, usage lines, records, unreadable lines and
the agent versions the logs name. It flags what looks like a format change:
log files with no usage lines, usage lines that yield no records, or more than
1% unreadable lines. It also checks the ledger's schema and SQLite integrity,
names each model without a published price and the older relative that
estimates it, and prints the pricing snapshot's SHA-256. It exits 1 when
anything needs attention. A malformed line is skipped, never guessed at, and
never stops a scan.

It also reconciles tokencur with Claude Code's own accounting. When a session
ends, Claude Code writes the cost it counted for each model, including calls it
never writes to the transcript. `doctor` compares that with tokencur's value of
the same sessions, and flags a gap either way: below 85% means calls are going
missing, above 105% means calls are being counted twice.

And it checks the two things `tokencur limits` reads from Claude Code, neither
of them documented: its `/usage` meter in `~/.claude.json`, and the stub it
logs when a limit turns a request away. A meter fetched long ago is normal; a
meter key that is there but gives no reading, or a `rate_limit` stub that gives
no limit hit, is a problem, because `limits` would quietly fall back to less.
`limits` itself prints one warning line when either breaks.

## Plan limits: how much of a subscription is left

A subscription such as Claude Max caps usage in a five-hour window and a
weekly one, and states neither cap in tokens or dollars. Claude Code does log,
as structured metadata, each time a limit turned a request away and when that
limit resets. `tokencur limits` measures every window in API-equivalent usage
value:

```text
week: $111.07 = 10% of the lowest ceiling since Wed 2026-10-14 05:00 CST; resets Wed 2026-10-21 05:00 CST (in 6d 14h)
  limit hit on this plan at $1,063.07 (Tue 2026-10-13 21:46 CST)
  at the last 7 days' pace ($146.71/day) the week reaches the lowest ceiling seen ($1,063.07) around Wed 2026-10-21 02:22 CST, 2h 37m before it resets
  also hit at $1,351.63 (Tue 2026-10-06 18:43 CST), in a window that began on another plan: not a reference

5 hours: $111.07 = 82% of the lowest ceiling since Wed 2026-10-14 11:00 CST (window inferred from call times); resets Wed 2026-10-14 16:00 CST (in 1h 21m)
  limit hit on this plan at $135.05 (Wed 2026-10-07 13:17 CST), $148.30 (Sat 2026-10-03 18:15 CST)
```

- **A ceiling** is the usage value a window had used when its limit turned a
  request away, filed under the plan in force that day. Plans come from
  `subscriptions.json` in the current directory, else
  `~/.config/tokencur/subscriptions.json`, or the file `--plans` names; their
  days are read in your time zone, in the formats the observatory reads. It is a reference for the current plan only when its whole window
  ran on that plan and these logs hold its usage.
- **The week** is placed by the latest weekly reset on record, since weekly
  limits reset on a fixed schedule. Five-hour windows open with the first call
  after the last one closed, rounded down to ten minutes (every reset logged so
  far matches that rule); past a logged reset they are rebuilt from call
  times.
- **Claude Code's own meter, when it is fresh.** Claude Code caches the
  percent its `/usage` meter last showed. When that reading was taken in the
  current window, the view shows it with its time, and divides the value used
  by then by it: what the whole limit is worth in usage value. With three
  readings or more in the window, spread over 20 points or more, it fits a
  line through them instead, because the meter does not start at zero: one
  week's nine readings sat within 0.4 points of percent = 5.7 + usage value /
  $15.03, while one reading at a time put the limit anywhere from $1,063 to
  $1,412. The current share and the week's projection then use that limit,
  and the estimate from ceilings hit stays next to it
  ([ADR 0015](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0015-read-the-agents-own-usage-meter.md)).
- **A model's own weekly limit.** Since November 2026 the meter also lists a
  weekly limit for Fable alone, on top of the plan's. tokencur reads it from
  the same key and sets it against Fable's usage value only:

  ```text
  Fable has a weekly limit of its own: $236.11 of Fable's usage value = 76% of it by Claude Code's meter (75% at Tue 2026-11-17 18:02 CST); the meter puts it at about $311.84, $75.73 left
  ```

  Fable also fills the plan's week faster per dollar of usage value. On the
  week to 2026-11-18, the meter counted $6.15 of Fable usage per point of the
  week. The plan's earlier weeks, almost all Opus 5.5, took $13.30 to $14.40
  per point.
- **The five-hour limit at each window's model mix.** Fable draws about twice
  as much of the five-hour limit per dollar as Opus: in November 2026 it was
  hit at $87 to $105 with most of the usage on Fable, and the meter put it at
  $163 to $194 with Opus alone. When the meter names a model with a limit of
  its own, tokencur fits that factor on every five-hour hit and meter reading,
  and sets a window with no fresh reading against the lowest ceiling at that
  window's own mix:

  ```text
  5 hours: $112.52 = 67% of the lowest ceiling at this window's model mix since Thu 2026-11-26 08:00 CST (window inferred from call times); resets Thu 2026-11-26 13:00 CST (in 3m)
    a dollar of Fable draws 2.03 times what one of other models does on this limit (fit on 58 hits and meter readings): at this window's mix (0% Fable) the lowest ceiling hit is worth $168.07, against $87.14 in dollars alone
  ```

  On one week's eight readings it came within 5.5 points of the meter on
  average, always at or above it, where the lowest ceiling in dollars alone
  was 32 points off
  ([ADR 0022](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0022-five-hour-ceiling-at-the-windows-model-mix.md)).
- **A new model still counts.** Until a model has a published price, its calls
  are in no total. Here they are included at the rates of its nearest older
  relative, because a gauge that leaves them out reads near zero, and the view
  says how much of each figure that is. On 2026-12-21, without the price of
  Claude Opus 5.6, it reads:

  ```text
  week: $181.25 ($12.79 of it estimated) = 14% of the limit by Claude Code's meter (13% at Mon 2026-12-21 18:53 CST) since Wed 2026-12-16 05:00 CST; resets Wed 2026-12-23 05:00 CST (in 1d 9h)

  estimated, no published price: claude-opus-5-6 x89 at claude-opus-5-5 rates, $12.79 (counted in these figures)
  ```

  `report` shows the same estimate outside its totals, and `export` leaves
  those calls out and says how many
  ([ADR 0025](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0025-a-new-model-never-goes-blind.md)).
- **A gauge, not a balance.** Limits are not priced like the API, and usage
  these logs do not hold (claude.ai chat, Claude Code's background calls)
  draws on the same limits. Several agents on one subscription share the same
  windows, so one command shows all of them how close the next hit is.

`tokencur limits --json` prints the same figures for scripts: per window the
usage value, the share of the limit and what it was measured against
(`meter`; for a five-hour reading too low to tell,
`meter_reading_and_lowest_ceiling_by_mix` or `meter_reading_and_lowest_ceiling`;
`meter_reading`, `lowest_ceiling_by_mix` or `lowest_ceiling`), the
reset, for five hours the model `mix` when one is fit, and for the week when
its pace reaches the limit and, under `models`, each model's own weekly limit
with the same figures. `usage_value_estimated` is the part of a window's usage
value that rests on an estimate; `estimates` lists it by model, with the relative
whose rates it uses, and `unpriced` counts the calls left out for want of one. The
status line and hooks in
[`contrib/claude-code/`](https://github.com/pach-boop/tokencur/tree/main/contrib/claude-code)
read it.

Only `tokencur limits` looks for limit hits (a fast filter over the logs, about
a second on a 1 GB history), so other commands stay as fast as before
([ADR 0014](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0014-plan-limits-from-the-agents-quota-metadata.md)).

## Budgets: an alert while there is still something to decide

A report says what a session cost once it is over. `tokencur budget` sets what
the agents are spending against what you meant to spend, while they spend it.
Budgets live in `budgets.json`, in the current directory or else in
`~/.config/tokencur/`:

```json
{"budgets": {
  "five hours":     {"period": "5h", "usd": 150},
  "each session":   {"period": "session", "usd": 12, "context": 300000},
  "client x":       {"period": "month", "usd": 400, "directory": "~/client-x"},
  "Fable per week": {"period": "week", "usd": 90, "model": "fable", "alerts": [0.5, 0.9]}
}}
```

```text
budget                   since              spent       of  used       pace              at that pace  alerts crossed
five hours               Wed 12-16 11:10   $15.57  $150.00   10%    $6.62/h          ends near $29.36               —
each session · 3f9c1d2e  Wed 12-16 11:15    $8.83   $12.00   73%    $2.94/h  runs out Wed 12-16 15:09             70%
each session · b81e07aa  Wed 12-16 12:25    $6.74   $12.00   56%    $3.67/h  runs out Wed 12-16 15:30         context
client x                 Tue 12-01 00:00  $170.16  $400.00   42%  $9.93/day         ends near $323.15               —
Fable per week           Mon 12-14 00:00   $38.94   $90.00   43%          —                         —               —

each session · b81e07aa reads 312k tokens of context a call, past the 300k set: the longer it gets, the more each call costs
```

- **The period** is `session` (the amount is for each session, and the view
  lists the ones at work), `5h` (the plan's five-hour window, where `tokencur
  limits` places it), `day`, `week` (from Monday) or `month`, in your time zone.
- **What counts** is every call, unless `session` (an id, or how it starts),
  `directory` (where the agent ran, or below it) or `model` (a family, such as
  `fable`, `opus 5.5` or `gpt-5`) narrows it.
- **Alerts** warn at 70% and 90%, or at the shares `alerts` names; the amount
  itself always does. `context` adds one for a session whose calls read that
  many tokens, since a long context makes every call dearer.
- **The pace** is the last hour's (the last day's for a week, the last 7 days'
  for a month), and says when the amount runs out or what the period ends near.
- **A new model counts before it has a price,** at the rates of its nearest
  older relative, and each figure says how much of it is an estimate
  ([ADR 0025](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0025-a-new-model-never-goes-blind.md)).
  With no such relative its calls are said out loud, never read as $0: the
  budget reads "at least", and an alert of its own names the model.

One session needs no file: `tokencur budget --session 3f9c1d2e --usd 12`.
`--json` prints the same figures for scripts, and the exit code says whether
there is something to look at:

| Exit code | |
|---|---|
| 0 | no alert crossed |
| 3 | an alert crossed |
| 4 | none crossed, but some calls have no price, not even an estimated one, and are not counted |
| 1, 2 | an error, bad arguments |

`tokencur budget --watch` waits, and prints each alert once, as it is crossed.
Every minute it looks at the logs' sizes and times, and it measures only when
one of them moved: about a minute of CPU a day on 3,000 transcripts. It ends
when the session it is about has spent its amount, or when nothing was logged
for 30 minutes and no Claude Code session that could still spend is open. It
keeps the budgets it started with, so start it again after a change to the
file. Each alert comes out as it happens, so a script can act on it:

```bash
tokencur budget --watch | while read -r alert; do notify-send "$alert"; done
```

To put each alert into the Claude Code session it concerns, where the agent
reads it before its next call and you see it too, wire the `budget-alert` hook
in [`contrib/claude-code/`](https://github.com/pach-boop/tokencur/tree/main/contrib/claude-code#budget-alerts).

A budget is usage value at list prices, not money paid, and an alert stops
nothing: what to do about it is yours to decide
([ADR 0026](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0026-budgets-measured-while-they-are-spent.md)).

## Money concepts (read before quoting numbers)

tokencur's headline figures are **not** a bill. Three money concepts, kept
deliberately apart:

- **Actual outlay** — the subscription fees really paid, declared plan by plan
  in [`subscriptions.json`](https://github.com/pach-boop/tokencur/blob/main/subscriptions.json) with the days each plan was
  active, and provider bills imported as billed charges (see
  [Billed cost](https://github.com/pach-boop/tokencur#billed-cost)). The only real money here.
- **Usage value (showback)** — what the same usage would cost at API list
  prices. Subscriptions don't bill per token, so tokencur *values* the usage
  instead of pretending to bill it.
- **Counterfactuals** — cost avoided by provider caching, and what-if
  right-sizing. Properties of the workload, not actions taken. Under a flat
  subscription, right-sizing buys rate-limit headroom, not dollars.

Divide value by outlay and you get the observatory's headline metric:
**subscription leverage** — how many times over the fees pay for themselves.

A plan counts only while it was active. `from` is its first day and `until` the
first day it no longer applied, like a billing period; an upgrade is two plans:

```json
{"plans": {"Claude Code": [
  {"monthly_usd": 20, "from": "2026-09-24", "until": "2026-10-02"},
  {"monthly_usd": 100, "from": "2026-10-02"}
]}}
```

A flat `monthly_usd` fee per service still works and counts across the whole
window. The FOCUS export needs the `from` day: it is when the plan is billed.

### What each cost column of the export says

FOCUS has four cost columns, and each answers a different question. `BilledCost`
is what was invoiced. `EffectiveCost` is that same money, placed on the usage it
paid for. `ListCost` is what something is worth at public prices, and
`ContractedCost` at the prices you negotiated.

| Kind of row | `BilledCost` | `EffectiveCost` | `ListCost` | `ContractedCost` |
|---|---|---|---|---|
| A call your declared plan covers | 0: nobody invoices a call | Its share of the plan's fee | Its tokens at API list prices | The same, less your `--discounts` |
| A call no declared plan covers | 0 | 0: no charge is known, which is not the same as free | Its tokens at API list prices | The same, less your `--discounts` |
| The plan's fee, a row for each billing month | The fee you declared | 0: the calls it paid for carry it | The fee | The fee |
| The fee of a month that ended with no use | 0: the row above has it | The fee | The fee | The fee |
| A RunPod pod or volume | 0: you were billed when you bought the credits | The credits it took | The same | The same |
| A line of an Anthropic or OpenAI cost report | Its amount | Its amount | Its amount, or the list amount if the report gives one | Its amount |

So each question has its sum:

- **What was I billed?** Add up `BilledCost`. It has the plans you declared and the cost
  reports you imported. The credits you bought from RunPod are not in it.
- **What did my usage cost me?** Add up `EffectiveCost`.
- **What is my agents' usage worth?** Add up `ListCost` where `BillingAccountType`
  is `Showback`. Without that filter, a fee is counted next to the usage it paid for.

The plans come from `~/.config/tokencur/subscriptions.json` or the file `--plans`
names. Unlike `limits`, the export never takes them from the current directory: a
file in someone else's repository must not put a fee in your bill. The reasons are in
[ADR 0027](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0027-billed-cost-is-what-was-billed.md),
and [docs/focus-conformance.md](https://github.com/pach-boop/tokencur/blob/main/docs/focus-conformance.md) says, rule by rule, what
the export meets, who checks it, and what it does not meet.

## Observatory

A public, static snapshot of this repository's own AI spend — the FOCUS dataset
rendered as a dashboard: **https://pach-boop.github.io/tokencur/observatory/**

```bash
tokencur observatory   # regenerates docs/observatory/
```

The snapshot publishes aggregates only (day × service, model and token-bucket
totals) — workspace names, session ids and message content never enter the
output, and the page is fully self-contained (no external requests). Like the
pricing snapshot, it is committed deliberately: the site updates when the
maintainer decides, not on a schedule.

## Price card

The public list rates tokencur values usage against, and a dated change log
built from the git history of the pricing snapshot:
**https://pach-boop.github.io/tokencur/prices/**

```bash
tokencur prices   # regenerates docs/prices/
```

A daily [price-watch action](https://github.com/pach-boop/tokencur/blob/main/.github/workflows/price-watch.yml) refreshes the
vendored snapshot and commits whenever it changes, with a message that names
what moved (rate moves, models added, models retired upstream and kept at their
last rate), then regenerates this page from that history. The same action compares
the curated card with Anthropic's own
[pricing page](https://platform.claude.com/docs/en/about-claude/pricing) and keeps one
issue open while they differ: a model the card lacks, a rate that is not the page's, or
a row it could not read. A person makes the change
([ADR 0025](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0025-a-new-model-never-goes-blind.md)).

## Roadmap

| Phase | Deliverable | Status |
|---|---|---|
| 1 | Repo, thesis, related work | ✅ |
| 2 | Ingest real usage: local agent logs, and billed cost from provider exports | 🔨 Claude Code, Codex CLI, Kimi Code, RunPod billing and Anthropic and OpenAI admin cost reports done ([#7](https://github.com/pach-boop/tokencur/issues/7), documented shapes); Gemini CLI ([#9](https://github.com/pach-boop/tokencur/issues/9)) |
| 3 | FOCUS normalizer + CSV export, gated in CI by the [Foundation's own validator](https://github.com/finopsfoundation/focus_validator), cross-checked against [official sample data](https://github.com/FinOps-Open-Cost-and-Usage-Spec/FOCUS-Sample-Data) | ✅ |
| 4 | DuckDB + Streamlit dashboard: trends, top spend, unit economics | ✅ v1 |
| 5 | Recommendation engine: caching ROI (measured) + model right-sizing (what-if) | ✅ v1 — batch and local-vs-API break-even need user-supplied inputs, next |
| 6 | Numbers nobody can question: point-in-time rates, reconciliation with each source's own counters, reproducible figures | ✅ v0.4 |
| 7 | Unit economics: usage value per commit, then per successful change | ✅ per commit (v0.3), per successful change, session by session (v0.5), and CI on each change's own code (v0.6); more quality signals next |
| 8 | Serverless AWS deployment, documented, with its own measured running cost | ⏳ |
| 9 | PR to `focus_converters` ([#10](https://github.com/pach-boop/tokencur/issues/10)) + bilingual (EN/ES) case study | ⏳ |

## Limitations (honest)

- Usage comes from three coding agents' local logs (Claude Code, Codex CLI, Kimi
  Code); billed cost from RunPod exports and from saved Anthropic and OpenAI
  admin cost reports. Those two importers follow the documented response
  shapes and have not met a real export yet; tokencur does not fetch the
  reports, since that takes an admin key.
- The ledger can only keep usage it has seen. Run tokencur more often than
  Claude Code's `cleanupPeriodDays`, or raise that setting in
  `~/.claude/settings.json`.
- Codex calls are counted when the session's running total moves; per session,
  the counted calls reconcile exactly with Codex's own running total (all 94 of
  the maintainer's rollouts). A forked session that re-copies earlier calls
  counts them once, in a scan and in the ledger, even after the original log is
  gone: a copy is recognized by its timestamp and raw usage, so two distinct
  calls identical to the millisecond would also count once (never observed).
- The value of an agent's usage is list-price showback, not an invoice. What was
  billed is known only from the plans you declare and the reports you import, and
  tokencur cannot tell a call paid by the plan from one paid by an API key.
- CI results come from GitHub Actions only, one named workflow per capture, and
  a run's conclusion covers all its jobs: a failed run may have failed lint,
  not tests.
- Claude Code makes calls it never writes to its transcripts: internal calls to
  smaller models for web search, web fetch and session titles, and some
  main-model calls such as compaction. Its own end-of-session counters show
  tokencur's Claude Code value is a slight underestimate: on the maintainer's
  sessions, tokencur sees 95% of the cost Claude Code counted.
  `tokencur doctor` measures this on your own logs.
- Claude Code's subagents (Task and workflow agents) never log their calls'
  final output count. Once a session closes, tokencur fills it in from Claude
  Code's counters, in even shares over those calls (ADR 0017); until then a
  session's subagent output reads low, and a budget's alert can come late. On
  the maintainer's 246 sessions with subagents, what was missing until they
  closed was 11% of their value together, and 33% in the worst one.
- Usage value per commit counts commits on the checked-out branch, and a commit
  says nothing about size or quality. Usage logged before tokencur 0.3 kept no
  working directory; it is attributed only if its log is still on disk.
- Rates are point-in-time: each call is valued at the list rate in force on its
  UTC day ([ADR 0008](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0008-point-in-time-list-rates.md)). Rate history
  starts with the snapshot on 2026-07-06, so earlier usage is valued at the first
  rate observed, and a move is dated by the day the price-watch bot saw it.
  Curated Anthropic rates keep their history too (one has moved: Sonnet 5.5's
  cache reads, on 2026-10-07); a test fails on any curated rate that changes
  without a dated history entry or a declared correction
  ([ADR 0011](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0011-curated-rates-change-only-on-the-record.md)).
- Prices by prompt length are applied to Claude Haiku 5.5 only. LiteLLM also lists
  higher ones for GPT-5.4 and later (over 272,000 tokens) and Gemini Pro (over
  200,000), which the snapshot does not keep: those calls are valued at the
  short-prompt price and read low.
- Older log formats don't break down cache writes by TTL; totals are attributed to the
  5-minute tier (slight underestimate), documented in the parser. Codex's never say
  how long: they are valued at OpenAI's default, 30 minutes. Before July 2026 they do
  not count them either, and those tokens are valued as input.
- Daily buckets use the UTC dates recorded in the logs; a late-night local session can
  land on the next UTC day.
- Targets FOCUS 1.5, with its AI Model Billing properties in `SkuPriceDetails`
  ([ADR 0023](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0023-focus-1-5-ai-model-billing.md)).
  No released validator reads 1.5 rules yet (a fix is submitted upstream, and with it the export
  passes the released 1.5 rules), so CI checks the export with the Foundation's
  `focus-validator` on the 1.4.0.1 rules of the 1.4 release, pinned by hash, with nothing
  tolerated
  ([ADR 0021](https://github.com/pach-boop/tokencur/blob/main/docs/adr/0021-focus-1-4-once-its-released-rules-run.md)).
  It does not evaluate 379 of those 730 rules, so the specification was read as well: unit
  tests check what a program can, and twelve limitations say where the export falls short
  ([docs/focus-conformance.md](https://github.com/pach-boop/tokencur/blob/main/docs/focus-conformance.md)).
  A weekly
  [focus-watch action](https://github.com/pach-boop/tokencur/blob/main/.github/workflows/focus-watch.yml)
  opens an issue if the Foundation re-publishes those rules or the export stops passing
  them. The text of 1.4 removes `ProviderName` and
  `PublisherName`, but its rule files still require them, so the export keeps both.
  The export is also
  cross-checked against the Foundation's official
  sample data (which targets FOCUS 1.0; the tests assert convention compatibility, not
  column equality).

## Contributing

Small, reviewed changes are welcome. [CONTRIBUTING.md](https://github.com/pach-boop/tokencur/blob/main/CONTRIBUTING.md) has the
ground rules (metadata only, unpriced is never $0, no runtime dependencies) and how
to add a usage source. Changes land through pull requests with green CI;
Dependabot, CodeQL and OpenSSF Scorecard run on the repository. Security reports
go through [SECURITY.md](https://github.com/pach-boop/tokencur/blob/main/SECURITY.md), never a public issue.

## Transparency

Built with AI assistance (Claude). Policy: nothing is merged that the maintainer does
not fully understand and stand behind.

## License

[MIT](https://github.com/pach-boop/tokencur/blob/main/LICENSE)
