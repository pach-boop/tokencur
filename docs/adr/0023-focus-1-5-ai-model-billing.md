# 0023. FOCUS 1.5: model and token properties in SkuPriceDetails

- Status: Accepted 2026-12-15 (builds on ADR 0021, accepted 2026-12-09)
- Date: 2026-11-28

## Context

FOCUS 1.5 was ratified on 2026-12-03 (release `v1.5`). This ADR was
drafted on the Candidate Recommendation (tag `v1.5-cr`, 2026-11-02);
between the two, nothing tokencur fills changed: the AI Model Billing
properties are the same, and the edits to `RequesterDetails`, which
tokencur leaves null, are wording. Its new supported feature, AI Model
Billing, names SKU price properties for the billing tokencur exports:

- `ModelDeveloper`, `ModelFamily`, `ModelId` and `ModelVersion`, for the
  model a price belongs to.
- `TokenDirection` ("Input" or "Output") and `TokenCacheAction`
  ("Uncached", "Read", "Write" or "Other"), for which tokens it meters.

These keys have no `x_` prefix: they are FOCUS-defined from 1.5 on. The
text sets when each applies. `TokenCacheAction` is left out of a SKU
that meters tokens generated in a response. `ConsumedQuantity` on a row
with neither "Read" nor "Write" does not count a token that a "Read" or
"Write" row counts. Cache retention duration is "not a value of these
properties". And "existing SkuPriceDetails properties SHOULD NOT be
removed".

1.5 also adds four Cost and Usage columns, all conditional and nullable:
`AllocatedServiceName`, for split cost allocation, and `PrincipalId`,
`CredentialId` and `RequesterDetails`, for who made a request.

tokencur already exports one row per token bucket (input, output, cache
read, cache write by TTL) with custom properties: `x_TokenType` and, on
cache writes, `x_CacheTtl`. Its sources count cache reads and writes
apart from input: Codex's input is `input_tokens - cached_input_tokens`.

No released validator reads 1.5 rules. The `model-1.5.json` of the
`v1.5` release (SHA-256 `a0719758…`) names applicability `Conditions`, at
the top and on each rule, with new names (`IncludesUnitPricing` and the
like). `focus-validator` 2.3.0 lists 1.5 as supported, but stops on the
missing `ApplicabilityCriteria` key before checking any data
(focus_validator#212). A fix that reads either key is submitted upstream
(focus_validator#215). With it, the 1.5 export passes the released 1.5
rules, nothing tolerated: of 863 rules, 360 pass and none fails, with the
six conditions that match tokencur's 1.4 criteria
(`IncludesProvisionedResources`, `IncludesMultipleBillingAccountTypes`,
`IncludesResourceTypeAssignment`, `IncludesSubAccounts`,
`IncludesUnitPricing`, `IncludesUsageMeasurement`). Nearly all the new token
rules are of type "Dynamic", which the validator does not check from the
data: only the allowed values are static.

## Decision

tokencur exports the FOCUS 1.5 Cost and Usage dataset:

- Each token SKU price carries `TokenDirection` and `TokenCacheAction`:
  input is Input/Uncached, output is Output alone, a cache read is
  Input/Read and a cache write, of either TTL, Input/Write.
- `ModelId` is the model as the log names it. `ModelDeveloper` comes
  from the model's name, for the three developers whose agents tokencur
  reads (`claude-…`, `gpt-…`/`o<n>`/`codex-…`, `kimi-…`); any other model
  has none. `ModelFamily` and `ModelVersion` are left out: no log states
  them, and parsing them out of a model id would be a guess.
- `x_TokenType` and `x_CacheTtl` stay, so a query written for the 1.4
  export still works. `x_CacheTtl` has no FOCUS equivalent.
- The four new columns are explicit nulls. The logs name no user and no
  API key, and an identifier tokencur made up would reference nothing at
  the provider. No allocation is split.
- Billed charges (ADR 0018, ADR 0020) keep a null `SkuPriceDetails`.

The gate runs the validator on the 1.4.0.1 rules of ADR 0021, which the
1.5 export must still pass: 351 rules pass and none fails. The unit
tests check the 1.5 additions against the text: the property of each
bucket, no `TokenCacheAction` on output, uncached, read and written
counts that add up to the request once, and every other key prefixed
`x_`.

It merges now that 1.5 is ratified and the export passes the released
1.5 rules (measured with the upstream fix). The gate moves to those
rules, pinned by hash, when a released `focus-validator` reads them:
`RULES_VERSION` becomes 1.5 and the criteria become the six conditions
above.

## Consequences

- Queries across providers can filter tokencur's rows by
  `TokenDirection` and `TokenCacheAction`, as the spec's own example
  queries do, without knowing tokencur's `x_` names.
- The export grows to 71 columns, and SkuPriceDetails grows by four keys
  per row. Values exported before do not change.
- Until a released validator reads 1.5 rules, CI checks the 1.4 rules
  and the unit tests the 1.5 properties; the 1.5 run above was measured
  by hand. The weekly `focus-watch` asks only for the 1.4 rule file the
  gate pins, so it does not report when a release reads 1.5 rules:
  focus_validator#215 and the release after it are where that shows.

## Update 2026-12-21

[ADR 0027](0027-billed-cost-is-what-was-billed.md) read these rules again
against every kind of row and changed three things:

- Input is "Uncached" only where the log and the price list both count
  cache writes apart. Codex's input can hold tokens that were written to
  the cache, so it has no `TokenCacheAction`.
- `PrincipalId`, `CredentialId` and `RequesterDetails` are filled on the
  lines of a cost report that names who made the requests.
- Those lines carry `ModelId` and `ModelDeveloper` when they name a model.
