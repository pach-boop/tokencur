# Changelog

All notable changes to tokencur are documented here.
Format: [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) · Versioning: [SemVer](https://semver.org).

## [Unreleased]

## [0.19.1] - 2026-12-22

### Fixed

- **A token written to the cache is never worth $0.** Where a model has no price
  for it (OpenAI's before GPT-5.6, Kimi's before K3) it is an input token like
  any other, and now costs the same in every view and in the export. Those that
  Kimi Code logs on such a model were at $0.
- **Codex's cache writes have their own price.** Codex counts them since July
  2026, and since GPT-5.6 OpenAI bills them at 1.25 times the input. tokencur
  took them for input. The first run reads Codex's logs once again.
- **A row says how long a cache write is kept only when the log does.** Codex's
  and Kimi Code's take the SKU `<model>/cache-write` and no `x_CacheTtl`. Kimi
  Code's said `5m`, which its logs do not.
- **`docs/RESEARCH.md`** no longer calls a green run of the validator a claim of
  conformance, nor says that FOCUS has an example of OpenAI usage.

### Added

- **The time RunPod bills**, which its API v2 gives again for pods and network
  volumes, is the quantity of their charges, with the size of the disk or volume
  in the detail (ADR 0020). Charges without it are stated over their period.
- **What each line of an OpenAI costs report counted** (tokens, images, hours of
  storage...), when the report is split by line item, and its cost at list
  prices, which OpenAI gives since 17 December 2026 (ADR 0018).

### Security

- **The package is built with tools locked by hash**, the ones they depend on
  included (`.github/requirements/build.txt`).

## [0.19.0] - 2026-12-22

### Changed

- **`tokencur limits` costs what is new, not the whole history** (ADR 0024).
  On the maintainer's 180,000 calls, a run with nothing new takes 0.13 s and
  36 MB instead of 2.4 s and 395 MB, and one after two hours of work 0.46 s
  instead of 2.9. Every command now takes in only the logs that changed and the
  ones they share a call or a session with, and the ledger keeps its calls
  added up by hour for `limits`, `report` and `budget`. Every figure is the
  same as before.
- **The ledger moves to schema 11**, after the usual backup copy, on the first
  run. tokencur 0.18.0 and older refuse a ledger of that schema: if you run
  tokencur from more than one place, upgrade them together.
- **An upgrade reads the logs again only when what it takes from them
  changed.** The scan cache was discarded with any edit to the code that reads
  them, and two versions on one machine discarded each other's on every run.
- **`scripts/benchmark.py` measures what a run costs** when nothing changed and
  when a session grew, each stage in a process of its own with its own peak
  memory. It no longer writes to your scan cache.

### Fixed

- **`limits` could imply a plan's limit from rounding.** When Claude Code's
  meter moved while nothing was logged here, the readings share one usage
  value, and a line through their last decimals gave a limit out of nothing.
  Those readings now give none.
- **A ledger that another tokencur is writing is no longer called damaged.** A
  command that could not wait any longer said the file was unreadable and to
  restore a backup or move it aside; it now says to try again in a moment, and
  waits up to a minute before that instead of five seconds.

## [0.18.0] - 2026-12-21

### Added

- **A new model no longer goes blind** (ADR 0025). Until a model has a
  published price, its calls stay out of every total, as before, and are now
  also estimated at the rates of its nearest older relative: the latest priced
  model of the same Claude family or GPT line. `limits` includes the estimate
  in its windows and ceilings and says how much of each figure it is, because
  a gauge that leaves a model out reads near zero: on the maintainer's ledger,
  without Claude Opus 5.6's price, a five-hour window at 10% of its limit reads
  2%. `report` shows it on a line of its own, outside the total, and `doctor`
  names each unpriced model with its relative. The FOCUS export still leaves
  those calls out and says how many. `limits --json` adds
  `usage_value_estimated` to each window, and `estimates` and `unpriced`.
- **The curated card is compared with Anthropic's pricing page every day.** A
  new job in the price-watch action (`scripts/price_page_watch.py`) reads the
  page's model table and keeps one issue open while the two differ: a model
  the card lacks, a rate that is not the page's, or a row it could not read.
  It never edits the card.
- **Prices by prompt length.** Claude Haiku 5.5 is on the curated card with both
  its prices: $0.10/$0.50 per million input/output tokens up to 100,000 tokens
  of prompt, $0.50/$2.50 over it, cache reads and writes counted in the length
  and priced to match. In the FOCUS export the higher one is a SKU price of its
  own (`.../prompt-over-100k`), and both name their tier in `SkuPriceDetails`
  as `x_PromptLength`.
- **`tokencur budget`: what each budget has spent, while it is being spent**
  (ADR 0026). `budgets.json` gives each budget an amount of usage value for
  each session, the plan's five-hour window, a day, a week or a month, and can
  narrow it to a session, a directory or a model family. The command shows the
  value spent, its share, its pace, when the amount runs out at that pace and
  the alerts crossed: 70% and 90% by default, the amount itself always, and a
  context size if you set one. `--session ID --usd 12` needs no file, `--json`
  is for scripts, and the exit code is 3 when an alert was crossed. A model
  without a published price counts as it does in `limits`, at an estimate that
  each figure tells apart; calls with no estimate either are named, never read
  as $0, and make the exit code 4 when no alert was crossed.
- **`tokencur budget --watch`** waits and prints each alert once. It looks at
  the logs' sizes and times, and measures only when one of them moved: about a
  minute of CPU a day on 3,000 transcripts.
- **A Claude Code hook that tells the session itself.** `budget-alert`, in
  `contrib/claude-code`, adds each alert to what the agent reads before its
  next call, once, and shows it to you.
- **The plan's fee in the FOCUS export** (ADR 0027). Each plan in
  `~/.config/tokencur/subscriptions.json`, or in the file that `tokencur export
  --plans` names, becomes a purchase row for each billing month, with the fee
  in `BilledCost`. The usage it covers shares the fee out in `EffectiveCost`,
  by its list value, and a month that ended with no usage has a row for the
  fee nobody used. A plan with no `from` day gets no row, and the command says
  which.
- **`tokencur export --columns A,B,...`** writes only the columns it names, a
  choice FOCUS says a dataset must allow.
- **[docs/focus-conformance.md](docs/focus-conformance.md)** says, rule by rule,
  what the export meets of FOCUS 1.5 and who checks it, with twelve
  limitations. The validator does not evaluate 379 of the 730 rules it is
  given, so it never saw the `BilledCost` below. The README and the package's
  description no longer call the export "FOCUS-conformant".

### Changed

- **Adding up `BilledCost` over agent usage now gives 0** (ADR 0027). It held
  the value of the usage at list prices, and FOCUS keeps that column for what
  was invoiced: on the maintainer's ledger it added up to $14,136.65, when
  $360.00 of fees had been billed. For what the usage is worth, add up
  `ListCost` where `BillingAccountType` is `Showback`. For what it cost, add up
  `EffectiveCost`: it is 0 on usage that no declared plan covers, which means
  that no charge is known, not that it was free. `report`, `limits`, the
  dashboard and the observatory show the figures they showed before.
- **RunPod's rows in the export have a `BilledCost` of 0** and the amount in
  `EffectiveCost`, because it comes out of credits you bought before.
- **Units and prices are those of the price lists**: `ConsumedUnit` is `Tokens`,
  `PricingUnit` is `1000000 Tokens`, and the unit prices are per million. A
  query that filters on `tokens` needs the new name.
- **Other columns of the export that broke a rule.** A `SkuPriceId` of a RunPod
  or cost-report row stands for one price. A RunPod charge with no GPU time
  has a unit price, over its hours. `ResourceName` no longer repeats an id, nor
  `ResourceId` a model. US-only calls have a `RegionId`, and Codex's input has
  no `TokenCacheAction`. The workspace, project, user and API key a cost report
  names are in `SubAccountId`, `PrincipalId` and `CredentialId`. `x_PricedAs`
  names the model whose price stands in for one that has none.
- **The report and the price card name the card's one proxy rate.** Kimi's
  coding alias has no published price and is valued at Kimi K2.6's; it counted
  like any other price.
- **The Claude Code status line and hooks start about a third faster**: they
  load what they need to run a program only when they run one. A percentage
  that an estimate moves reads `~68%`.

### Fixed

- **Haiku 5.5 calls with prompts over 100,000 tokens were valued at a fifth of
  their price**, because the community snapshot holds only the lower one. The
  observatory's edition of 2026-11-14 published $0.07 for the model; the same
  calls come to $0.15, and its next edition says so.
- **`doctor` no longer takes a model without a price for missing calls.** It
  blamed the log format when the calls were there and only their price was not.
- **`limits` names the calls it leaves out for want of a price over the last
  seven days too**, the span its pace is measured on.
- **An API cost report split by who made the requests keeps all its lines**
  (ADR 0018). Anthropic's `actor` and OpenAI's `user_id` and `api_key_id` were
  not read, so the lines they tell apart had one id and the ledger kept the
  last of them: $20 of a synthetic $30. Those ids are read now, not the names
  and e-mail addresses next to them, and lines that no field tells apart are
  added up. A report split by team is refused, because it counts a person in
  two teams twice. No line imported before changes; to read such a report
  again, first delete its old line from the ledger's `charges` table.

## [0.17.1] - 2026-12-21

### Fixed

- **Claude Opus 5.6 and Sonnet 5.6 have a price.** The curated card now
  mirrors Anthropic's pricing page of 2026-12-21: $4/$20 and $2/$10 per
  million input/output tokens, with cache reads at 0.05x input, the same
  rates as Opus 5.5 and Sonnet 5.5. Until now their calls surfaced as unpriced
  usage and were left out of every total, because the community snapshot does
  not list them yet either. No other rate on the page moved.
- **Right-sizing covers them**: `tokencur recommend` compares Opus 5.6 with
  Sonnet 5.6, Sonnet 5.6 with Haiku 4.5, and Fable 5.2 with Opus 5.6.
- **README**: the limitations said no curated rate had moved yet; Sonnet 5.5's
  cache reads did, on 2026-10-07. The model count is current.

## [0.17.0] - 2026-12-15

### Changed

- **tokencur targets FOCUS 1.4** (ADR 0021, superseding ADR 0016). CI fails
  unless the export passes the Foundation's `focus-validator` 2.3.0 on the
  1.4.0.1 rules of the FOCUS 1.4 release, pinned by SHA-256, with nothing
  tolerated: 351 rules pass, none fails. It is the file the validator
  downloads for 1.4.
- **The weekly FOCUS watch checks main only.** It reports when the released
  1.4 rule file the validator downloads is no longer the pinned one, or when
  the export stops passing it. Its 1.3 check and its checks on the
  `focus-1.4` branch retire.
- **The FOCUS export carries the two columns new in 1.4**:
  `CommitmentProgramEligibilityDetails` and `InvoiceDetailId`, explicit nulls
  (no commitment programs, no payable invoices). `ProviderName` and
  `PublisherName` stay: the text of 1.4 removes them, but its rule files
  still require them. 67 columns, up from 65; every value exported before is
  unchanged.
- **The FOCUS export follows 1.5's AI Model Billing** (ADR 0023). Each token
  SKU price names its model (`ModelId`, and `ModelDeveloper` for Anthropic,
  OpenAI and Moonshot AI models) and its tokens with the FOCUS-defined
  `TokenDirection` and `TokenCacheAction`: input is Input/Uncached, output is
  Output alone, cache reads Input/Read and cache writes Input/Write.
  `x_TokenType` and `x_CacheTtl` stay. 1.5's four new columns
  (`AllocatedServiceName`, `PrincipalId`, `CredentialId`, `RequesterDetails`)
  are explicit nulls: 71 columns. 1.5 was ratified on 2026-12-03, but no
  released validator reads its rule file yet: `focus-validator` 2.3.0 stops
  on the key renamed to `Conditions` (a fix is submitted upstream). So the
  gate keeps the 1.4.0.1 rules, which the export still passes, 351 rules
  and none failing; with that fix, it passes the released 1.5 rules too,
  360 and none failing.
- **The README's "Why" says what tokencur adds now that bills convert.** Open
  tools turn a provider's cost API or a proxy's spend into FOCUS; tokencur
  starts from the agents' own logs, so it also sees usage on a subscription
  with no per-token bill and which project, session or commit a call served.
  "Related work" names those converters.

## [0.16.1] - 2026-11-28

### Fixed

- **A week reset early starts again at the drop** (ADR 0015). When the
  meter falls 5 points or more with the same reset, as when a full reset on
  2026-11-28 took the week from 94% to 11% and kept `resets_at` on
  2026-12-02, the week, and any model's own weekly limit, now counts from
  the last reading before the drop, and the line uses only the readings from
  the drop on. Before, one line ran through both sides of the reset and put
  the week at 79% (108% in the hooks) and Fable at 51%, when the meter read
  11% and 0%. Until the readings since the reset make a line of their own,
  the line before it gives the value per point, anchored at the latest
  reading: the reset moves the meter, not its scale. The view says where
  the week starts and which line it follows, and `limits --json` adds
  `reset_early` to each window and `carried_line` to its meter.
- **The five-hour window no longer moves between runs** (ADR 0022). Past a
  limit hit, windows were rebuilt from call times starting two days back,
  and with calls around the clock where they fell depended on that point:
  on 2026-11-28 at 13:02 the open window read 10:10-15:10, 14%, when the
  meter's had closed at 13:00 and the next held $1.04. A past meter
  reading's reset now anchors the rebuilt windows, as a hit's does.
- **A low five-hour reading goes on with the usage after it** (ADR 0022).
  Under 10% a reading implies no limit, so the window showed it as read
  (6%) however much came after. It now adds the usage value logged since,
  against the lowest ceiling at the window's mix, and `limits --json` gives
  `percent_of` as `meter_reading_and_lowest_ceiling_by_mix` (or
  `meter_reading_and_lowest_ceiling` without a mix).

## [0.16.0] - 2026-11-26

### Changed

- **The five-hour gauge counts each window's model mix** (ADR 0022). A
  model the meter gives a weekly limit of its own, Fable today, draws about
  twice as much of the five-hour limit per dollar of usage value, so the
  lowest ceiling (a Fable window, $87.14) put an Opus window at about twice
  its real share: 184% when the meter read 92%. tokencur now fits that
  factor on every five-hour hit and meter reading, and sets a window with no
  fresh reading against the lowest ceiling at its own mix. On one week's
  eight readings the mean distance to the meter fell from 32 points to 5.5,
  always at or above it. `limits --json` keeps `lowest_ceiling` in dollars
  alone, adds the five-hour `mix`, and `percent_of` gains
  `lowest_ceiling_by_mix`. With no model limit in the meter, nothing changes.

### Fixed

- **No stale context right after a compaction.** `tokencur_hooks.py
  context`, and the status line when Claude Code sends it no usage, read
  the last call from before Claude Code compacted the session (223k instead
  of about 63k) until the next call came in. They now give no figure until
  that call.

## [0.15.0] - 2026-11-22

### Changed

- **Commands read only the Codex logs that changed, too** (ADR 0019).
  What each rollout gives the scan is kept in the same cache as Claude
  Code's transcripts, and a run reads again only the rollouts that changed.
  On 193 MB of Codex logs the scan takes 0.01 s instead of 0.4, and
  `tokencur limits` about 1.0 s instead of 1.4. Results are the same as a
  full read, record by record. Each source now keeps its own key in the
  cache, so a change to one source's reading code discards only what that
  source's files gave. The first run after the upgrade reads the Codex
  logs once.

## [0.14.0] - 2026-11-17

### Added

- **Network volume storage as billed cost.** RunPod bills a network volume
  while it exists, with or without a pod, and v1 never listed it. It is now
  its own service, `RunPod Network Volumes`, and FOCUS `Storage` rows
  (`File Storage`). A real capture also listed 14 pod charges from October
  that no v1 capture had.
- Ledger schema 10: billed charges record whether their quantity was
  stated over the period instead of measured (`quantity_stated`). The
  upgrade marks the Anthropic and OpenAI lines stated that way.

### Changed

- **Commands read only the Claude Code logs that changed** (ADR 0019).
  What each transcript gives the scan is kept in a cache with the file's
  size and modification time. A run reads again only the files that
  changed since the last run. On 3.2 GB of logs, `tokencur limits` reads
  usage in about 1 s instead of 13, and its limit hits in under 1 s
  instead of 4. Results are the same as a full read, record by record. The
  first run after an upgrade reads everything once. The cache is at
  `~/.cache/tokencur/scan-cache.sqlite3` (honours `$XDG_CACHE_HOME`, or
  `$TOKENCUR_CACHE`; `TOKENCUR_CACHE=off` turns it off). It holds the
  same metadata the ledger does, never message content.

### Fixed

- **RunPod billing from API v2** (#49, ADR 0020). REST API v1, which
  `scripts/fetch_runpod_billing.py` called, went away between 14 and 17
  November 2026, so no RunPod bill reached the ledger after 14 November.
  The script now calls API v2 and saves two files, pods and network
  volumes, which `tokencur import runpod` takes together. v2 gives no GPU
  time: its charges are stated over their bucket, in hours, and the
  detail gives the GPU, CPU and disk split. Saved v1 captures still
  import, and the GPU time they measured is kept when a v2 capture bills
  the same pod and day again. Report columns fit longer service names.

## [0.13.0] - 2026-11-17

### Added

- **A model's own weekly limit** (ADR 0015). Since 2026-11, Claude Code's
  meter lists a weekly limit for Fable alone, on top of the plan's.
  `tokencur limits` reads it from the same key and stores it in the ledger
  with the other readings, as the limit `seven_day:Fable`. It sets the
  limit against Fable's usage value only, and shows the share used, what
  the whole limit is worth and how much is left. `--json` lists it under
  the week's `models`. The status line and the session-start notice add
  `Fable 76%`, and the limits watch reports it at the week's steps.

## [0.12.0] - 2026-11-14

### Added

- **Billed API cost from Anthropic and OpenAI** (#7).
  `tokencur import anthropic-cost FILE` reads a saved Anthropic cost
  report, either the Legacy `cost_report` or the beta `analytics/cost`.
  `tokencur import openai-costs FILE` reads a saved OpenAI
  `organization/costs` report. Their lines are kept as billed charges next
  to RunPod's and exported as FOCUS "AI and Machine Learning" rows. The
  beta report's list amount becomes `ListCost`. A line with no request
  count is stated over its period in hours, because FOCUS wants a quantity
  on every usage row. tokencur reads the files you save and fetches
  nothing. The importers follow the documented shapes and have not yet
  met a real export (ADR 0018).
- **No double counting across groupings.** The same money can be
  reported by model or by workspace, per hour or per day. An import that
  would add a second grouping on days the ledger already holds for that
  provider is refused, and the error names the day and both groupings.

### Changed

- Ledger schema 9: billed charges gain `list_usd`, the list price a bill
  states. Existing charges keep none. The ledger is backed up before the
  upgrade, as usual.

## [0.11.3] - 2026-11-14

### Added

- **Right-sizing covers Claude Fable 5.2**: `tokencur recommend` compares
  its usage against Claude Opus 5.5, the tier below, as it already did for
  Fable 5.1.

### Fixed

- **Session logs follow `CLAUDE_CONFIG_DIR`.** With that variable set,
  Claude Code keeps its logs in `$CLAUDE_CONFIG_DIR/projects`, and tokencur
  kept looking in `~/.claude/projects`: it read the usage meter from one
  place and the usage from another, or found no logs at all. The scan and
  the Claude Code hooks' `context` command now look where Claude Code
  writes.

### Changed

- Examples in the README, an ADR and a docstring name a generic branch
  instead of one from a private repository.
- **The package's type annotations are checked.** CI runs mypy, pinned
  like ruff, on `src/tokencur`. The 38 errors of its first run are fixed
  with annotations and type guards. `tokencur recommend` now skips a
  model pair when one of the two has no rate today, where it would have
  stopped with an error. Nothing else behaves differently.

## [0.11.2] - 2026-11-13

### Added

- **Claude Fable 5.2 and Claude Mythos 5.2 are priced**: $8 input and $40
  output per MTok, with cache reads at $0.20 (0.025x input), on the
  curated card, now as of Anthropic's pricing page on 2026-11-13. Until
  now their calls surfaced as unpriced usage, so figures for periods that
  include them were low by that usage.

### Fixed

- **The test suite passes again, whatever the date.** A test of
  `tokencur limits` read the real clock against a usage meter whose week
  closed on 2026-10-21 at 11:00 UTC, and failed from that minute on. That
  stopped the daily price-watch refresh, which runs the suite before it
  commits and has not completed since 2026-10-20, and failed CI on every
  pull request opened after. The test now sets the clock it needs. The
  package itself did not change.

## [0.11.1] - 2026-10-20

### Fixed

- **Claude Code subagents' output is no longer valued at a few tokens a
  call.** A Task or workflow agent's transcript logs each call while it
  streams and never logs the final output count. Once a session closes,
  tokencur fills that count in from Claude Code's own counters, spread
  evenly over the calls that lack it (ADR 0017). On the maintainer's logs
  this added 23.9M output tokens over 15,688 calls and raised `doctor`'s
  reconciliation from 85% to 95%. `doctor` says how many calls were filled
  in and how many wait for their session to close. Earlier figures for
  sessions that ran subagents or workflows were low by their output.

## [0.11.0] - 2026-10-20

### Added

- **`tokencur doctor` checks the plan limits' inputs**: Claude Code's `/usage`
  meter (a key that is there but gives no reading is a problem; an old reading,
  or none with an API key, is not) and its `rate_limit` stubs (each must still
  give a limit hit). `tokencur limits` prints one warning line on stderr when
  either breaks, so it no longer falls back without saying why.
- `tokencur limits --json`: the figures behind the view, for scripts. Per
  window the usage value, the share of the limit and what it is measured
  against (Claude Code's meter, its own low reading, or the lowest ceiling
  seen), the reset, and the week's projection. The view and the JSON come
  from the same code, so they cannot drift apart.
- **A Claude Code status line and hooks** in `contrib/claude-code/`
  (standard library only, no tokens): the session's context against a cut and
  the plan limits in the status line; a session-start notice with the limits,
  the week's projection and the command that measures the session's real
  context; a session log; and a systemd timer that sends a desktop notice
  once per step a limit crosses. They read `tokencur limits --json` through a
  cache, so several sessions share one measurement.
- **A weekly FOCUS watch** (the `focus-watch` workflow, Mondays). It runs the
  newest `focus-validator` three ways: main's export on the 1.3 rules the
  validator downloads by default, tolerating nothing; the `focus-1.4`
  branch's export on the released 1.4 rules; and that branch's own gate. When
  an answer is not the expected one (the tolerated rule can go, the branch
  can be merged, the branch fails), it opens or comments on one issue,
  labelled `focus-watch`, and posts each answer once. It never changes code.
- `scripts/validate_focus.py` takes `--rules` (a local rule file in place of
  the pinned one), `--strict` (tolerate nothing) and `--report` (the verdict
  as JSON).

### Changed

- **`tokencur limits` reads the meter as a line.** With three readings or
  more in the window, spread over 20 points or more, it fits percent = base +
  usage value / value per point, and takes the whole limit and the current
  share from that line (ADR 0015, update 2026-10-20). A single reading's share
  put one week's limit anywhere from $1,063 to $1,412; the line held its nine
  readings within 0.4 points. Only readings on the plan in force count. The
  JSON's meter gains `base_percent` and `readings`.

## [0.10.0] - 2026-10-15

### Changed

- **tokencur targets FOCUS 1.3** (ADR 0016, superseding ADR 0003). CI fails
  unless the export passes the Foundation's `focus-validator` on its released
  1.3 rules. The gate fetches that rule file and checks it against a pinned
  SHA-256, then runs offline. It declares the nine applicability criteria
  tokencur's data meets, so 395 rules run and pass, against 136 for the 1.2
  gate. One rule is tolerated by name: its condition is malformed in the
  released file, so no dataset can pass it, and the Foundation's 1.3.0.4
  prerelease fixes it. The export passes that prerelease with no failure.
- **The FOCUS export carries every FOCUS 1.3 column**: 65, up from 35. The
  new columns with values:
  - `ServiceProviderName` and `HostProviderName`, 1.3's split of
    `ProviderName`;
  - `BillingAccountType` ("Showback", or "Prepaid credits" for RunPod) and
    `SubAccountType` ("Workspace");
  - `SkuMeter`, what each SKU meters, e.g. "cache read tokens";
  - `SkuPriceDetails`, the token type, cache TTL and request options of each
    token price as `x_` properties;
  - `ContractedUnitPrice`, and the `PricingCurrency` columns (USD, repeating
    the billing ones).

  Columns for features no source has are explicit nulls: cost allocation,
  zones and regions, capacity reservations, commitment discounts, contracts
  and tags. Without a discount, every value exported before is unchanged.
- **Costs are unit price times quantity, exactly**, the product FOCUS 1.3
  checks without tolerance. Under a negotiated discount, ContractedCost can
  move by a rounding unit. For a billed charge, ListCost and ContractedCost
  now come from the unit price, while BilledCost and EffectiveCost stay what
  the provider took.
- **A RunPod charge for disk only** (a stopped pod) is measured in GB of disk
  instead of 0 hours, so it has a unit price.

## [0.9.0] - 2026-10-14

### Added

- **`tokencur limits` reads Claude Code's own usage meter** (ADR 0015).
  Claude Code caches the percent its `/usage` meter last showed for the
  five-hour and weekly limits. tokencur reads that one key of Claude Code's
  state file, keeps each reading in the ledger (schema 8, backed up before the
  upgrade as always), and shows the reading taken in the current window with
  its time. From a reading of 10% or more it derives what the whole limit is
  worth in usage value, and measures the current share and the week's
  projection against it. A reading also fixes the five-hour window's bounds.
  On the first reading the weekly limit came to $1,062.95, against a weekly
  ceiling hit the day before at $1,063.07; the five-hour limit came to
  $166.32, so the estimate from ceilings hit (about $135) had read 56% where
  the meter said 46%.

## [0.8.0] - 2026-10-14

### Added

- **`tokencur limits` finds your plans from anywhere.** Without `--plans`, it
  reads `subscriptions.json` from the current directory, else
  `~/.config/tokencur/subscriptions.json` (`$XDG_CONFIG_HOME`), and says which
  file it read. Run outside a tokencur checkout, it used to find none and take
  an older plan's lower ceilings as the reference. A `--plans` file that does
  not exist is now an error.
- **A repository can name the branch its work lands on** (ADR 0012 update).
  With `git config tokencur.branch <name>` in a repository, `outcomes
  --sessions` counts a change as landed when it reaches that branch, local or
  remote-tracking, instead of the default one, and the view says so. A name
  that matches no branch is reported. The count of changes not yet landed now
  says how to name a work branch.

## [0.7.0] - 2026-10-14

### Added

- **`tokencur limits`: how close a subscription's limits are** (ADR 0014).
  Claude Code logs, as structured metadata, each time a plan limit turned a
  request away (five-hour or weekly) and when it resets. tokencur keeps those
  hits in the ledger's new `limit_hits` table (schema 7, backed up before the
  upgrade as always) and measures each window in usage value: the value at
  each hit is a ceiling seen on the plan in force that day, and the current
  windows show what they have used, as a share of the lowest ceiling, and when
  the week would reach it at the last seven days' pace. A ceiling counts as a
  reference only when its whole window ran on the current plan and the logs
  hold its usage. Five-hour windows open on ten-minute marks, which every
  logged reset matches. On the maintainer's Max plan the week hit its limit at
  $1,063 of usage value (an earlier hit, at $1,352, came in a week that began
  on Pro), and the five-hour window at $148 and $135. The notice's text is
  never read.

### Fixed

- **Sonnet 5.5 cache reads cost $0.10 per MTok from 2026-10-07**, down
  from $0.20 (0.05× input instead of 0.1×; Anthropic's release notes of
  that day). The old rate moves into `RATE_CARD_HISTORY`, the curated
  card's first recorded price move (ADR 0011): calls before 2026-10-07
  keep their value. The daily price refresh had stopped on 2026-10-08,
  as designed, because the card and the community snapshot disagreed;
  this release carries the week of upstream changes it held back.
- Claude Haiku 5.5 (2026-10-07) is priced by prompt length, which the
  curated card does not model yet. Until it does, the community snapshot
  values it at the short-prompt rate, an underestimate for prompts over
  100k tokens.

## [0.6.0] - 2026-10-06

### Added

- **CI on each change's own code** (ADR 0013). `outcomes --sessions` now
  says which successes passed CI: a change passed when a run tested
  exactly its code (the same git tree, which a rebase onto an unmoved
  base keeps), and failed when any run on it failed. A change CI tested
  only together with later commits gets no result of its own, so a
  failure a later commit fixed stays visible. Next to the headline, never
  instead of it, a new line gives usage value per change that also
  passed its own CI, always with how many changes CI tested that way. On
  tokencur's own repository on 2026-10-05: 30 of 61, 26 passed and 4
  failed. A column shows each session's passed and failed changes, and
  the capture is named with what reproduces the figures.
- `scripts/fetch_github_ci.py` captures one GitHub Actions workflow's
  runs, keeping nine fields per run and never a commit message, name,
  email, branch or job log. `tokencur import github-ci FILE` keeps them
  in the ledger's new `ci_runs` table (schema 6; the ledger is backed up
  before the upgrade, as always). tokencur itself still makes no network
  calls.

### Fixed

- `tokencur outcomes` and `outcomes --sessions` now name what reproduces
  their figures, as the report, the export and the observatory already
  did: the tokencur version, the curated card's date and the pricing
  snapshot's SHA-256.
- In a partial clone, `tokencur outcomes` could make git download the
  objects the clone left out: a network call SECURITY.md says never
  happens. Its git commands now run with `GIT_NO_LAZY_FETCH`, so with
  git 2.45 or newer such a repository is reported as unreadable instead.
  `tokencur prices` still lets git download the snapshot's past versions,
  which its page needs, and SECURITY.md says so.
- SECURITY.md describes the log reads, git commands and writes as the
  code makes them: request and message ids, Kimi Code's `state.json`,
  author names, `Co-authored-by` trailers and lines changed, diffs read
  only as `git patch-id` input, `git rev-parse` and `git symbolic-ref`,
  the git history `tokencur prices` reads, what a RunPod import keeps,
  and the ledger's backup before a schema upgrade. 0.5.0 said prompts
  are told apart by each message's origin; tokencur also reads each
  line's flags and, on lines from before Claude Code recorded an origin,
  whether the content is plain text and the types of its blocks, never
  the text. Lines are decoded as JSON; message content never reaches a
  record. CONTRIBUTING says the same.
- ADR 0012 said Codex and Kimi Code record no timings. Kimi Code times
  each model step and Codex 0.125 each turn, though neither keeps a
  session total with and without retries. A dated update says so, and
  names the two reads the decision left out.

## [0.5.0] - 2026-10-02

### Added

- **Usage value per successful change, session by session** (ADR 0012,
  closes #15). `tokencur outcomes --sessions` shows each agent session's
  usage value, the prompts a person typed, its API time and the share
  lost to retries (Claude Code), and its changes: landed on the default
  branch, reverted, or pending. A change goes to the last session that
  worked in its repository in the day before; a rebased copy is the same
  change, by patch id; a revert commit is a correction, not a change.
  The headline is usage value per change that landed and stayed: $1.89
  on tokencur's own repository.
- Claude Code's counters now include each session's API time, with and
  without retries, and the prompts a person typed, read from each
  message's origin, never its text.

### Changed

- The git plumbing behind `outcomes` moved to `tokencur.gitlog`, shared
  by the repository and session views. `outcomes.OutcomesError` is the
  same class as `gitlog.GitError`.
- Terminal tables can align several label columns to the left.

## [0.4.0] - 2026-10-02

### Added

- **Curated rates can only change on the record** (ADR 0011). Every rate
  the hand-maintained Anthropic card holds is recorded, and a test fails
  when one leaves the card any way but into its dated history, a price
  move, or through a declared correction of a rate that never applied.
  Tests also show that a September figure never moves when an October
  price does, for curated and snapshot rates alike. Replaying every
  version of the card in git found no curated price move so far; the one
  change, Sonnet 5 in 0.3.0, is now declared as a correction.
- **Reconciliation with Claude Code's own counters** (ADR 0005, updated).
  When a session ends, Claude Code writes the cost it counted for each
  model, including calls it never writes to the transcript. `tokencur
  doctor` compares those counters with tokencur's value of the same
  sessions, treating a chain of continued sessions as one, and flags
  coverage below 85% (calls going missing) or above 105% (calls counted
  twice). On the maintainer's sessions tokencur sees 93.6%: the rest is
  internal calls for web search, web fetch and session titles, plus
  main-model calls such as compaction. The README states the gap.
- **Reproducible figures.** The report's second line, the export's
  closing message and the observatory's footer and `data.json` name what
  produced the numbers: the tokencur version, the curated card's date
  and the pricing snapshot's SHA-256, the same file each release
  attests. `pricing.provenance()` is the one source; `doctor` uses it
  too.

### Fixed

- The README's two links to the price-watch workflow were relative, so
  they broke on PyPI, which shows the README as the project page. They
  are absolute now, like the rest.

## [0.3.1] - 2026-10-02

### Added

- **Subscription plans with dates.** `subscriptions.json` can list each
  service's plans with the days they were active (`from` included,
  `until` excluded): an upgrade, a cancellation, a late start. The
  observatory counts each fee only while its plan was active, shows the
  plans in words with any assumption behind their dates, and reports the
  fees paid on the window's last day as "subscriptions / month now". A
  flat `monthly_usd` fee still reads as one plan across the whole window.

### Changed

- **On PyPI:** `pip install tokencur`. Each version tag now publishes to
  PyPI through trusted publishing, with no stored token; 0.3.0 was the
  first. The package declares its license as an SPDX expression, with
  project links and classifiers, and the README's links are absolute so
  they also work on PyPI.

### Fixed

- The published observatory overstated what the maintainer pays. It
  counted all three subscription fees across the whole window, while
  Codex CLI's plan ended in April, Kimi Code's ran from June to
  September, and Claude Code's started on 2026-09-24 and moved from $20
  to $100 on 2026-10-02. For 2026-02-07 to 2026-10-02, estimated outlay
  goes from $240.49 to $96.59 and subscription leverage from 3.5x to
  8.7x. The page discloses the correction.

## [0.3.0] - 2026-10-02

### Added

- **Usage value per commit** (ADR 0010), the first unit-economics layer:
  `tokencur outcomes [REPO...]` sets each git repository's usage value
  against its commits, with agent-signed commits and lines changed beside
  them, and reports how much usage it could not attribute and why. Each
  call is attributed by the directory it ran in, which every ingester now
  reads: Claude Code per line, Codex per turn, Kimi Code per session
  (ledger schema 5, local only). On the maintainer's logs, 71% of Claude
  Code calls ran outside the directory their session started in. `doctor`
  shows how many records name their directory.
- **Billed cost, starting with RunPod** (ADR 0009, closes the RunPod
  half of the "API billing exports" gap). `scripts/fetch_runpod_billing.py`
  saves the billing history from RunPod's REST API (it replaces the
  GraphQL probe, whose `dailyCharges` query came back empty);
  `tokencur import runpod FILE` keeps it in a new ledger table
  (schema 4) as `BilledCharge` records. Reports show a separate
  "BILLED (real money, from provider bills)" total; the FOCUS export
  adds Compute rows whose `BilledCost` is the billed amount (validated
  in CI); the observatory shows provider bills as actual money, outside
  subscription leverage; `doctor` counts them. On the maintainer's
  account: 20 charges, $2.69.
- Negotiated discounts: `--discounts FILE` on `report` and `export`
  (`{"discounts": {"Anthropic": 0.15}}`, a fraction off list per FOCUS
  provider). The FOCUS export keeps the public price in `ListCost` and
  puts the contracted one in `ContractedCost`, `EffectiveCost` and
  `BilledCost`; the report adds a contracted total. A malformed file is
  a one-line error. The CI conformance gate validates a discounted
  export too.
- `tokencur report --currency CODE --fx-rate RATE` shows the totals in
  another currency at a rate you give; nothing is fetched, and the
  FOCUS export stays in USD, the currency providers bill in.
- Each release publishes the pricing snapshot as its own asset,
  `tokencur-pricing-snapshot-X.Y.Z.json`, with a build provenance
  attestation, so the prices behind every figure are versioned and
  verifiable; `tokencur doctor` prints the installed snapshot's
  SHA-256 to compare. SECURITY.md shows how to verify both.
- Fixtures from real agent logs (`tests/fixtures/logs-real`): a Claude
  Code 2.1.282 session, Codex 0.98.0 and 0.104.0 rollouts and a Kimi
  Code wire log, redacted by `scripts/redact_log.py` to an allowlist
  of usage fields with pseudonymous ids, shifted times and no content.
  The script refuses to write unless the ingester reads the same usage
  from the redacted file as from the original; a privacy test fails on
  any string that is not an allowed shape (checked against an injected
  leak). Their golden records and FOCUS CSV join the golden tests, and
  the CI conformance gate now validates them too.
- Request options that change a call's price, as Claude Code logs them:
  fast mode (2x: Opus 5.5 $8/$40), US-only inference (1.1x on every
  category) and the Batch API (0.5x), cache multipliers stacked on top.
  Records carry `price_modifiers`; the FOCUS export gives each option
  its own `SkuPriceId` and `ListUnitPrice`; right-sizing prices the
  cheaper model with the same region and batch options at standard
  speed. Ledger schema 3 adds the column; stored rows read as
  standard. None of the maintainer's calls used an option.
- `tokencur doctor`: a read-only health check. Per log source it
  reports files, usage lines, records, unreadable lines and the agent
  versions the logs name, and flags a likely format change; it checks
  the ledger's schema and SQLite integrity and prints the pricing
  snapshot's SHA-256. Exits 1 on any problem. A damaged or
  newer-schema ledger now gives every command a clear error and a
  recovery hint instead of a traceback.
- The observatory discloses corrections to figures it published
  before: a dated note at the top (and a `corrections` list in
  `data.json`) saying what changed and by how much, starting with the
  Codex double count ($685.66 → $332.95).
- Release workflow: a `vX.Y.Z` tag that matches `__version__` builds
  the sdist and wheel, attests their build provenance (verifiable with
  `gh attestation verify`) and drafts a GitHub release with them.
  PyPI trusted publishing is wired but off until the maintainer
  registers the publisher and sets `PUBLISH_TO_PYPI`. The CI lint job
  now also runs actionlint, with shellcheck, over every workflow.
- `scripts/benchmark.py`: a reproducible benchmark that times scan,
  ledger write, rescan, ledger read, report and FOCUS export on N
  synthetic messages. One million messages: linear time, 6.3 s to
  scan, 56 s to export 4M FOCUS rows; numbers in the README.
- Architecture decision records in `docs/adr`: showback and the three
  money concepts, the two pricing layers, FOCUS 1.2 behind the
  Foundation's validator, the ledger and its audited corrections,
  reconciling with a source's own counters, metadata only with no
  runtime dependencies, and current rather than point-in-time rates.
- Property-based tests (Hypothesis, dev extra): generated records,
  histories and log files check the promises the numbers rest on.
  FOCUS rows add up to the record's cost; every row is internally
  consistent (periods, unit price × quantity, the four cost columns
  equal under showback). Cost is linear in tokens. A split day
  divides a history without loss or overlap. The ledger keeps every
  record exactly once. Fingerprints ignore key order. Codex counts
  reconcile with the running total under random re-sends. A streamed
  Claude message keeps each field's largest count.
- Golden tests: synthetic logs shaped like each agent's real logs
  (`tests/fixtures/logs`), covering every case that broke or nearly
  broke an ingester, with the exact records and FOCUS CSV they must
  produce (`tests/fixtures/golden`). The CI conformance gate now runs
  the FinOps Foundation validator on that export too, so it checks
  what the real ingesters produce from real-shaped logs, not only
  hand-built records.
- Quality gates in CI: a ruff lint and format job (ruff pinned in the
  dev extra, with a matching pre-commit hook), the suite on macOS and
  Windows besides Linux 3.11 to 3.13, branch coverage measured with
  every extra installed and a 90% floor (94% today), and a package
  job that builds the sdist and wheel, runs `twine check`, and proves
  the installed wheel carries the console script and the pricing
  snapshot. Test connections to SQLite are now closed, and pytest
  turns any leaked handle into a failure.
- A real command line: `tokencur` is installed as a console script
  (`python -m tokencur` still works), with `--help` and `--version`
  on one argparse parser for `report`, `export`, `recommend`,
  `observatory` and `prices`. `report`, `export` and `recommend` take
  `--since` / `--until` (UTC days, end excluded, as billing periods
  are cut), so one month exports as its own FOCUS file. The old
  module entry points (`python -m tokencur.report`...) delegate to it.
- Project governance: `CONTRIBUTING.md` (ground rules, how to add a
  source), `SECURITY.md` (what tokencur reads and writes, private
  vulnerability reporting), a Contributor Covenant code of conduct,
  issue and pull request templates and `CODEOWNERS`. Dependabot
  (Actions and Python extras), Dependabot security updates, private
  vulnerability reporting, CodeQL code scanning and an OpenSSF
  Scorecard workflow are enabled. Workflows are pinned to commit SHAs
  and run with least-privilege permissions, timeouts and
  cancel-in-progress concurrency; `ci` runs on pull requests and on
  pushes to `main`.
- Ledger: every command — `report`, `export`, `recommend`, the
  observatory and the dashboard — now keeps what it scans in a local
  SQLite ledger and reports the ledger's full history, so totals no
  longer shrink when coding agents delete old logs (Claude Code removes
  transcripts after `cleanupPeriodDays`, 30 by default). Usage events
  are deduplicated on a stable `record_id` built from raw source
  fields; events whose logs are gone keep their last known values.
  Metadata only, owner-readable file, schema-versioned, stdlib
  `sqlite3` (still no runtime dependencies). Location:
  `$TOKENCUR_LEDGER`, else `$XDG_DATA_HOME/tokencur/ledger.sqlite3`.
- Observatory history gaps: `subscriptions.json` can declare
  `history_gaps` (usage that happened but whose logs were lost before
  the ledger existed). The page discloses each gap in a note at the
  top, and the affected subscription fee is not counted across it, so
  lost records don't depress subscription leverage. Fees still count
  over the whole window everywhere else — a paid month with no usage is
  real money.

- Price card page: `python -m tokencur.prices` renders `docs/prices/`
  (published via GitHub Pages) — the curated Anthropic rates, the
  community-snapshot coverage count, and a dated change log built from
  the git history of the snapshot file. The daily price-watch action
  commits only on a real rate move, so the timeline is that action's
  public face. It distinguishes introduction / expansion (models added)
  / rate move; the pure `diff_models` carries the test weight.

- Observatory: `python -m tokencur.observatory` renders the FOCUS
  dataset as a self-contained static dashboard (`docs/observatory/`,
  published via GitHub Pages) — KPIs, daily cost by service, cost by
  model, token-type mix and measured savings. Aggregates only:
  workspace names, session ids and content never enter the snapshot,
  enforced by test.
- Subscription-aware money concepts: `subscriptions.json` declares the
  flat fees actually paid; the observatory separates real outlay,
  showback usage value and counterfactuals, and leads with
  **subscription leverage** (usage value ÷ outlay over the same window).

### Changed

- **Point-in-time list rates** (ADR 0008, supersedes 0007): each call
  is valued at the rate in force on its UTC day, in cost, the FOCUS
  export and the recommendations. The snapshot keeps a `history` per
  model, rebuilt from its own git history (40 moves across 38 models
  since 2026-07-06) and extended by the price-watch bot on the day it
  sees a move; the curated card has `RATE_CARD_HISTORY`. A price move
  no longer revalues the past. The maintainer's figures are unchanged:
  none of the models in use had moved.
- FOCUS export about 40% faster (100k messages: 9.3 s → 5.6 s): the
  columns shared by a record's rows are built once, and rows are
  written with `csv.writer` and `itemgetter` instead of
  `csv.DictWriter`. Output is byte-identical (golden test), and a
  property test checks every row has exactly the FOCUS columns.
- The price-watch bot says what moved. Its commit subject counts
  rate moves, models added, retired upstream or back ("chore(prices):
  1 rate move, 2 models added") and the body lists them; it used to
  title every refresh "rates changed upstream", though 17 of 28 only
  added or removed models. Rate moves now include cache read and
  write rates, retirements show on the price card, and the bot
  regenerates the card after each refresh (it had been frozen since
  July), from a full-history checkout. README and page no longer
  claim the bot commits only on rate moves.
- Right-sizing knows the current Claude lineup: Fable 5.1 → Opus 5.5,
  Opus 5.5 → Sonnet 5.5, Sonnet 5.5 → Haiku 4.5 and Opus 5 → Sonnet 5
  join the curated pairs, so the heaviest current usage gets a what-if.
- The curated Anthropic card mirrors Anthropic's pricing page as of
  2026-10-02 (was 2026-07-06): adds Claude Opus 5.5, Fable 5.1,
  Mythos 5 and 5.1, Opus 5, Sonnet 5.5 and the retired Opus 4,
  Sonnet 4 and Haiku 3.5, keyed so their dated ids resolve. Cache
  reads follow each model's published multiplier: 0.05x on Opus 5.5,
  0.025x on Fable 5.1 and Mythos 5.1, 0.1x elsewhere. Opus 5.5 was
  the maintainer's largest Claude cost and was priced only by the
  community snapshot; the values are unchanged, now from the source.
- `UsageRecord` moved to its own module, `tokencur.records`: pricing,
  the FOCUS normalizer, the ledger and every ingester now depend on a
  shared type instead of on the Claude Code ingester. The old import
  path `tokencur.ingest.claude_code.UsageRecord` still works (same
  class, pinned by a test).
- Honest labeling throughout: the report prints `API-EQUIVALENT TOTAL
  (showback)`, and the observatory/dashboard say "usage value", "avoided
  by provider caching (counterfactual)" and "right-sizing headroom" —
  none of these are money spent or saved under flat subscriptions.
- The recommend CLI speaks the same language: `AVOIDED` / `HEADROOM`
  section headers, `Total what-if headroom`, and a closing
  flat-subscription caveat (was "measured savings" / "Total potential
  savings").
- `DEFAULT_SOURCES` moved from `tokencur.report` to `tokencur.sources`,
  whose `load_records()` is now the single loader behind every command
  (five copies of the scan loop removed).
- The version has one source, `tokencur.__version__`, which
  `pyproject.toml` reads dynamically (`__init__` had drifted to 0.1.0
  while the package shipped 0.2.0).
- CI conformance gate pinned to `focus-validator` 2.2.1 (same result:
  136 rules pass).
- README states what is ingested today (three coding agents) instead
  of implying Gemini or local-model ingestion, adds an architecture
  diagram, updates pricing coverage (290+ live models, daily refresh,
  retired models kept) and explains why the target is FOCUS 1.2.

### Fixed

- Claude Code subagent transcripts, nested under
  `<project>/<session>/subagents/`, were attributed to a workspace
  called `subagents`. They now belong to their project (the first
  directory under the logs root); the ledger corrects stored rows on
  the next scan.
- Codex calls copied into a forked session are counted once. The scan
  skips a call whose timestamp and raw usage it already saw in an
  earlier rollout, and the ledger does the same against what it
  stores, so a copy is still recognized after the original log is
  deleted. This was the review's "no cross-file dedup yet".
- A malformed or corrupted log could crash a whole scan. Fuzz tests
  found it in all three ingesters: a JSON line that is not an object,
  invalid UTF-8 bytes, text where a count belongs, an out-of-range
  Kimi timestamp. Others let wrong types into records (`True` or
  `1.0` as a token count). Fields are now read through defensive
  helpers (`tokencur.ingest.fields`): a malformed usage line is
  skipped, never guessed at, and a bad byte spoils one line, not the
  scan. Real logs parse byte-identically.
- `pip install -e .[dev]` in the docs and workflows is now quoted
  (`".[dev]"`): unquoted, it is a shell glob, and zsh, the macOS
  default shell, rejects it with "no matches found".
- A Claude Code message streamed over several log lines kept its
  first line's counts, which can hold a partial output count. Each
  token count is now the largest across the message's lines (streamed
  counts only grow); the first line still names session and
  workspace. On the maintainer's logs: 1 of 2,641 messages, +1,624
  output tokens. The ledger corrects itself on the next scan, since
  record ids do not change.
- The dashboard test read the real logs of whoever ran it and found
  the app by a relative path, which newer Streamlit resolves against
  the test file; it had never run in CI. It now renders synthetic
  logs with known prices, checks the headline value, and locates the
  script through the import system (passes on Streamlit 1.59 and
  1.64).
- Claude Sonnet 5 was valued at $3/$15 per MTok. Its $2/$10 launch
  price, announced as introductory through 2026-08-31, became the
  standard price and the rise to $3/$15 was cancelled. The community
  snapshot already said $2/$10; a new test now fails whenever the
  curated card and the snapshot disagree on a model both price.
- The report's table sized its columns by hand, so billion-token
  cache totals and long model ids ran into the next column. Columns
  now fit their widest cell. Rows are counted as "model calls"
  (was "assistant messages", which only fit Claude Code).
- **Codex usage was counted about twice.** Codex re-sends each
  `token_count` report under a new timestamp (alongside rate-limit
  updates), and tokencur counted every one. A call now counts only
  when the session's running total moves; reports with no billable
  tokens are skipped. On the maintainer's logs Codex drops from 16,130
  to 8,031 calls and from $685.66 to $332.95 of API-equivalent value,
  and all 94 rollouts now reconcile exactly with Codex's own running
  total (a new test pins that reconciliation). Ledger schema 2 retires
  the re-sends already stored: the upgrade backs the file up first,
  and retired rows move to a `superseded` table with the reason, never
  deleted. Every published figure that included Codex overstated it.
- Undated usage is never given a date. A record with no timestamp
  was exported to FOCUS on 1970-01-01, which would also stretch the
  observatory's daily chart back to 1970, and a malformed timestamp
  crashed the whole export. Both are now skipped by the FOCUS
  normalizer and counted on stderr, like unpriced usage; the report
  keeps their cost in the total under an `undated` day.
- `recommendations()` walked its input twice, so a generator (any
  one-shot iterable) silently lost every right-sizing result. It now
  materializes the records once; a regression test feeds it a
  generator.
- Pricing snapshot no longer loses models that LiteLLM prunes upstream.
  Retired models keep their last known rate, flagged
  `retired_upstream`, so historical usage stays priced; 56 models
  dropped by earlier daily refreshes were restored from git history.
  Before this, `main` had two failing tests while the badge stayed
  green: the price-watch bot pushes with `GITHUB_TOKEN`, which does not
  trigger CI. The price-watch job now runs the test suite before it
  commits.
- Claude Code's synthetic placeholder messages (model `<synthetic>`,
  all-zero usage — client-side stubs for API errors and interrupted
  turns) are skipped at parse time. They are not API traffic and were
  surfacing as noise in the unpriced-usage section of reports.

## [0.2.0] - 2026-07-13

### Added

- Codex CLI ingester: parses rollout `token_count` events, splitting
  OpenAI's cached input out of `input_tokens` (no write premium).
- Kimi Code ingester: parses per-turn `usage.record` wire-log lines.
- Multi-source report: with no arguments, every known local source is
  scanned (Claude Code, Codex, Kimi Code) with per-source totals.
- Vendor prefixes (`moonshot-ai/…`) are stripped when resolving rates.
- Vendored snapshot of the LiteLLM community price database as a
  fallback pricing layer (284 models: Anthropic, OpenAI, Gemini,
  DeepSeek, Kimi/Moonshot, GLM/Z.ai, Ollama), with a deliberate
  refresh script. The curated card still wins; cache rates come from
  explicit per-model fields since multipliers differ across providers.
- FOCUS 1.2 normalizer and `python -m tokencur.export`: one charge row
  per token bucket, showback cost semantics, explicit-null InvoiceId.
- CI conformance gate: the export must pass the FinOps Foundation's
  own `focus-validator` (spec 1.2) on every push.
- Documented proxy rate for Kimi Code's `kimi-k2.7-code-highspeed`
  alias (kimi-k2.6 list rates), so real usage no longer reads as
  unpriced.
- Cross-tests against the FinOps Foundation's official sample data
  (CC BY 4.0 fixture slice): shared core vocabulary, mutually
  parseable datetimes (ours strict ISO-8601 Z), spec-bounded
  ChargeCategory, and cost/currency conventions.
- Daily price-watch workflow: refreshes the LiteLLM snapshot and
  commits only on real rate changes.
- Streamlit + DuckDB dashboard (`pip install -e .[dashboard]`): KPI
  tiles, daily cost by service, cost by model, token-type mix and
  unit economics — every view exposing its SQL and table.
- RunPod billing-API probe script (auth recipe + dailyCharges shape),
  groundwork for the billed-cost ingester.
- Recommendation engine (`python -m tokencur recommend` and a
  dashboard section): measured caching ROI per model (savings vs
  re-sending cached tokens as fresh input) and what-if model
  right-sizing over curated one-tier-down pairs, emitted only when
  the sibling is actually cheaper at list rates.
- `python -m tokencur <report|export|recommend>` command router.

## [0.1.0] - 2026-07-06

### Added

- Claude Code JSONL ingestion: one usage record per assistant message,
  deduplicated across streamed lines and resumed sessions. Reads usage
  metadata only — never conversation content.
- Versioned Anthropic rate card at public list prices, with cache-tier
  economics (reads 0.1x input; writes 1.25x for 5m TTL, 2x for 1h TTL).
  Unknown models surface as unpriced usage instead of costing $0.
- `python -m tokencur.report`: per-model and per-day API-equivalent
  list cost over local Claude Code logs. Stdlib only.
