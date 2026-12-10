# 0023. FOCUS 1.5: model and token properties in SkuPriceDetails

- Status: Proposed (builds on ADR 0021, accepted 2026-12-09; waits for 1.5 rules a validator runs)
- Date: 2026-11-28

## Context

FOCUS 1.5 is a Candidate Recommendation (tag `v1.5-cr`, 2026-11-02). The
Steering Committee is due to ratify it on 2026-12-03. Its new supported
feature, AI Model Billing, names SKU price properties for the billing
tokencur exports:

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

No validator reads 1.5 rules yet. `model-1.5.json` (the `latest-draft`
release, 2026-11-19) and `model-1.5-cr.json` rename the top-level
`ApplicabilityCriteria` to `Conditions`, with new names
(`IncludesUnitPricing` and the like). `focus-validator` 2.2.1, the
newest release, stops on the missing key before checking any data, and
its `dev` branch (2026-11-25) still requires it. Nearly all the new token
rules are of type "Dynamic", which the validator does not check from the
data: only the allowed values are static.

## Decision

On the `focus-1.5` branch, built on `focus-1.4`, tokencur exports the
FOCUS 1.5 Cost and Usage dataset:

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

The branch is merged after `focus-1.4` (#32), once 1.5 is ratified and a
validator runs its published rules and the export passes them. That day
the gate pins those rules, this ADR is accepted, and the gate's
`RULES_VERSION` becomes 1.5.

## Consequences

- Queries across providers can filter tokencur's rows by
  `TokenDirection` and `TokenCacheAction`, as the spec's own example
  queries do, without knowing tokencur's `x_` names.
- The export grows to 71 columns, and SkuPriceDetails grows by four keys
  per row. Values exported before do not change.
- Until a validator reads 1.5 rules, nothing outside tokencur checks the
  1.5 properties. The weekly `focus-watch` asks only for the 1.4 rule
  file the gate pins, so the rename to `Conditions` does not break it,
  and it does not report when 1.5 rules become runnable either. That
  check comes with the gate change that runs 1.5 rules, on this branch.
- Two branches wait now instead of one. A change to the export lands on
  `main` and is rebased through both.
