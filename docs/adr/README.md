# Architecture decision records

Each record states one decision: the context that forced it, what was
decided, and what it costs. They are dated by when the decision was made
and kept when superseded, so the reasoning behind every number tokencur
prints can be traced. Format: [Michael Nygard's ADRs](https://cognitect.com/blog/2011/11/15/documenting-architecture-decisions).

| # | Decision | Status |
|---|---|---|
| [0001](0001-showback-and-three-money-concepts.md) | Value usage as list-price showback; keep outlay, value and counterfactuals apart | Accepted |
| [0002](0002-two-pricing-layers-never-zero.md) | Two pricing layers, curated card first; unpriced is never $0 | Accepted |
| [0003](0003-focus-1-2-gated-by-the-foundation-validator.md) | Target FOCUS 1.2, gated in CI by the Foundation's validator | Superseded by 0016 |
| [0004](0004-local-ledger-with-audited-corrections.md) | A local SQLite ledger keyed on stable ids, with audited corrections | Accepted |
| [0005](0005-reconcile-with-the-sources-own-counters.md) | Reconcile with a source's own counters wherever it keeps them | Accepted |
| [0006](0006-metadata-only-and-no-runtime-dependencies.md) | Read metadata only, depend on nothing at runtime | Accepted |
| [0007](0007-current-list-rates-not-point-in-time.md) | Value history at current list rates, not point-in-time rates | Superseded by 0008 |
| [0008](0008-point-in-time-list-rates.md) | Value each call at the list rate in force on its day | Accepted |
| [0009](0009-billed-charges-next-to-showback.md) | Billed charges sit next to showback, never mixed into it | Accepted |
| [0010](0010-usage-value-per-commit.md) | Usage value per commit: attribute each call by where it ran | Accepted |
| [0011](0011-curated-rates-change-only-on-the-record.md) | Curated rates change only through dated history or a declared correction | Accepted |
| [0012](0012-usage-value-per-successful-change.md) | Usage value per successful change, session by session | Accepted |
| [0013](0013-ci-results-per-change-matched-by-tree.md) | CI results per change, from a capture, matched by tree | Accepted |
| [0014](0014-plan-limits-from-the-agents-quota-metadata.md) | Plan limits from the agent's own quota metadata, in usage value | Accepted |
| [0015](0015-read-the-agents-own-usage-meter.md) | Read the agent's own usage meter, from one key of its state file | Accepted |
| [0016](0016-focus-1-3-gated-on-the-released-rules.md) | Target FOCUS 1.3, gated by the Foundation's validator on its released rules | Superseded by 0021 |
| [0017](0017-fill-in-subagent-output-from-the-agents-counters.md) | Fill in subagents' short output counts from Claude Code's counters | Accepted |
| [0018](0018-billed-ai-cost-from-saved-admin-reports.md) | Billed AI cost from saved admin cost reports, one grouping per day | Accepted |
| [0019](0019-cache-each-log-files-part-of-the-scan.md) | Cache what each log file gives the scan, keyed on the file and the code | Accepted |
| [0020](0020-runpod-billing-from-api-v2.md) | RunPod billing from API v2: no usage time, and storage of its own | Accepted |
| [0021](0021-focus-1-4-once-its-released-rules-run.md) | Target FOCUS 1.4 once the validator runs its released rules | Accepted |
| [0022](0022-five-hour-ceiling-at-the-windows-model-mix.md) | The five-hour ceiling at each window's model mix | Accepted |
| [0023](0023-focus-1-5-ai-model-billing.md) | FOCUS 1.5: model and token properties in SkuPriceDetails | Accepted |
| [0024](0024-take-in-only-the-logs-that-changed.md) | Take in only the logs that changed, and keep the calls added up by hour | Accepted |
| [0025](0025-a-new-model-never-goes-blind.md) | A new model never goes blind: prices by prompt length, labelled estimates, a daily look at the source | Accepted |
| [0026](0026-budgets-measured-while-they-are-spent.md) | Budgets measured while they are spent, and each alert told once | Accepted |
| [0027](0027-billed-cost-is-what-was-billed.md) | BilledCost is what was billed: usage at 0, the plan as a purchase | Accepted |
