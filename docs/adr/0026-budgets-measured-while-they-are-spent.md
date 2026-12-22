# 0026. Budgets measured while they are spent, and each alert told once

- Status: Accepted
- Date: 2026-12-21

## Context

Every view tokencur had looks back. None says, while it happens, that a
session is about to pass what was meant for it. The FinOps Framework's
[Budgeting capability](https://www.finops.org/framework/capabilities/budgeting/)
describes what is missing: at its Run level, "spend approaching a budget line
triggers a defined response, such as an alert, approval gate, or throttle,
before the overage happens".

The maintainer covered it with scripts of their own, a process for each
session that ran `tokencur limits` every minute or two. Use showed what such a
watch needs:

- Each look read the whole history, so a session left open and idle once cost
  its watcher six hours of CPU.
- A watcher that gave up after thirty quiet minutes left a session that was
  only waiting for a long job. It went on from 65% to 85% of its amount with
  nobody looking.
- A first warning at 80% came too late for a session that was spending fast.

## Decision

- **Budgets are data.** `budgets.json` (in the current directory, else in
  `~/.config/tokencur/`) gives each one a period (each session, the plan's
  five hours, a day, a week, a month) and an amount, and can narrow it to a
  session, a directory or a model family. An unknown field, a name used twice
  or an amount that is not above zero is an error: a budget that is not what
  was meant would only be noticed by the alert that never came.
- **The amount is usage value** (ADR 0001), and one function, `value_of`,
  values a call. A budget is a gauge, as the plan's limits are: one that reads
  low invites the work that passes it. So a model without a published price
  counts at its older relative's, and the figure says how much of it is an
  estimate (ADR 0025). With no relative its calls are named in an alert of
  their own, never read as $0 (ADR 0002), and the budget says "at least".
- **The periods are the ones already measured.** The five hours fall where
  `tokencur limits` places them (ADR 0014, 0015), and days are the machine's.
  A week starts on Monday, not at the plan's reset, which `limits` follows.
- **The amount itself always alerts,** and by default 70% and 90% of it before
  that: early enough to finish what is open, and an open session's figure
  reads low as it is (see below).
- **The pace is taken one step under the period:** the last hour for a
  session, the five hours and a day; the last day for a week, to hold its
  nights; the last seven for a month, to hold its weekends. A younger session
  has it taken over its own age, five minutes at least.
- **A session's context is the longest prompt of the ten minutes up to its
  last call,** not the last call's. That one is often a subagent's, with a
  short context of its own: on 255 sessions with subagents, looked at once a
  minute, the main thread's crossing showed up to 13 minutes late that way
  and at most one minute late this way.
- **An alert is told once.** Its id is the budget, the session, what was
  crossed and the amount. It holds until the period ends or the budget is seen
  short of it again: a context that was compacted, or five hours that were
  reset early, as happened on 2026-11-28 (ADR 0022). Of several shares crossed
  since the last look only the highest is told.
- **Look before measuring.** `tokencur budget --watch` compares the logs'
  count, sizes and times every minute, and measures only when they moved: no
  log, no call, nothing crossed. After a measure it rests for ten times what
  it took. It ends when its session has spent the amount, or when nothing was
  logged for 30 minutes and no session it covers is open, since a quiet one
  may only be waiting. Claude Code keeps a file for each running session, and
  only its session and process ids are read.
- **In Claude Code, the session hears it.** A hook in `contrib/claude-code`
  adds the alert to what the model reads next, after a batch of tools
  (`PostToolBatch`) or with a prompt (`UserPromptSubmit`), and shows it to the
  person. It reads the last measure and leaves the next to a process in the
  background, one for all sessions. Subagents hear of the money too, since
  they spend it and do not see what their session was told. Any failure exits
  0 and says nothing, except that budgets nobody could measure for five
  minutes are said to be so.
- **It says what is, not what to do.** An alert stops nothing. A hook could
  end the turn, but an agent stopped halfway through a change can waste what
  it has already spent. What to do at 90% goes in the person's `CLAUDE.md`.
- **Reads go through one interface.** `Usage` asks four questions: what a
  scope's calls add up to between two moments, when they began and the context
  they last read, which sessions made them, and which five-hour window is open.
  `RecordsUsage` answers from the whole ledger in memory, and `load_usage` is
  the one place that chooses it, so a faster reader replaces it there.

## Consequences

- On the maintainer's history (178,982 calls, 2,995 transcripts, a laptop on
  its power-saving profile), `tokencur budget` with six budgets takes 4.2 s
  and 271 MB, the same as `tokencur report`. A look at the logs takes 33 to 43
  ms, about a minute of CPU a day. The hook takes 44 ms for each batch of
  tools, 20 of them Python starting.
- 105 sums by day, week, month and session, taken again without this module,
  agree, and the five hours equal those of `tokencur limits`.
- **An alert can come late.** The hook's arrives a minute or so after the
  crossing. And what subagents wrote is only counted once their session closes
  (ADR 0017): in 246 closed sessions that had them, that was 11% of their
  value together, over 20% in one of twenty, and 33% in the worst.
- A watch measures in its own process and keeps about 150 MB afterwards, until
  the reader behind `Usage` no longer loads the whole history.
- The rules for telling an alert once are written twice, in the package and in
  the hook, which does not load the package so as to start fast. A test makes
  both follow one made-up session for twelve days, and they have to agree at
  every step.
- Only Claude Code has a hook here, and only it says which sessions are open.
  For the other agents there is `--watch`, whose output any script can read; it
  ends after thirty quiet minutes, or what `--idle` sets.

## Update 2026-12-21: a reader that does not load the history

`load_usage` now gives `LedgerUsage`, which asks ADR 0024's ledger the same
four questions: a session's calls are found by an index, a directory's by
looking at each call of the period, and those of a model, or all of them, come
added up by hour. `RecordsUsage` still defines the figures. A property test
measures random budgets through both, and six on the maintainer's history came
out the same, byte for byte.

Those six take 0.19 s and 36 MB, where the reader in memory took 1.9 s and 279
MB the same day, and a watch keeps 35 MB instead of 230. It reads the ledger as
it was at one moment, so `load_usage` is used in a `with` that ends that read.
