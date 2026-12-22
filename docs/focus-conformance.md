# FOCUS conformance, rule by rule

`tokencur export` writes a [FOCUS](https://focus.finops.org) 1.5 Cost and Usage
dataset. This page says which of the specification's MUSTs it meets, who checks
each one, and where it falls short. It falls short in the twelve places listed
under [Limitations](#limitations), most of them because a log or a bill says less
than FOCUS asks for.

Read in full on 2026-12-21 against tag
[`v1.5`](https://github.com/FinOps-Open-Cost-and-Usage-Spec/FOCUS_Spec/tree/v1.5)
of the specification. The decisions, with the text they rest on, are in
[ADR 0027](adr/0027-billed-cost-is-what-was-billed.md).

## Who checks

- **validator**: the FinOps Foundation's
  [focus-validator](https://github.com/finopsfoundation/focus_validator), in CI on
  every pull request, over a sample with every kind of row. On the released 1.4
  rules: 730 rules, 351 pass, none fails, 379 are not evaluated. On the released
  1.5 rules, run by hand on 2026-12-21 with a fix that is not released yet
  ([#215](https://github.com/finopsfoundation/focus_validator/pull/215)): 863
  rules, 360 pass, none fails, 503 are not evaluated.
- **a test** of tokencur's, in CI over the same sample. It is in
  `tests/test_focus_conformance.py` unless another file is named.
- **read**: by hand, on 2026-12-21.

A green validator is not enough. What it does not evaluate is mostly what a
column *means*. Of the 538 MUST rules that 1.5 has for Cost and Usage it
evaluates 276, and that `BilledCost` is "as invoiced" is not one of them:
tokencur broke that rule up to 0.17.1 with the check green.

## The rows

| Rows | `BillingAccountType` | Where they come from |
|---|---|---|
| Agent usage | Showback | The logs of Claude Code, Codex CLI and Kimi Code: a row per call and kind of token |
| Subscription fee | Subscription | The plans you declare in `subscriptions.json`: a purchase per plan and monthly cycle, and a usage row for the fee of a cycle that ended unused |
| RunPod | Prepaid credits | `tokencur import runpod`: a row per pod or network volume and period of the bill |
| Cost report | API organization | `tokencur import anthropic-cost` and `openai-costs`: a row per line of the report |

## Rules

L1 to L12 are the limitations below. "As read" marks a rule whose text leaves
room: the row says how tokencur reads it. The rules the validator does evaluate
(columns present, types, nulls, allowed values, cost = price × quantity) all
pass and are not repeated.

### What a charge costs

| Columns | Rule | Checked by | Status |
|---|---|---|---|
| `BilledCost` | What was invoiced, "not estimated or inferred values". 0 where another charge covers this one, or where its source is not who invoices | `test_billed_cost_is_only_what_was_invoiced` | Met, as read: agent usage is 0. L6 to L9 |
| `BilledCost` | Adds up to the invoice, for each `InvoiceId` | read | Does not apply: no row has an `InvoiceId` (L6, L9) |
| `EffectiveCost` | Equal to `BilledCost` on usage that nothing covers | `test_effective_cost_equals_billed_cost_where_nothing_covers_the_charge` | Met |
| `EffectiveCost` | On covered usage, its part of the purchase that covers it. The parts add up to the purchase | `test_covered_usage_costs_what_was_billed_to_cover_it` | Met in every cycle that has ended. Parts are in proportion to `ListCost`, a choice: FOCUS names no method |
| `EffectiveCost` | 0 on a purchase that covers other charges | `test_a_purchase_that_covers_usage_has_no_effective_cost` | Met |
| `EffectiveCost` | 0 from "entities that do not originate the cost and usage data", so that merged datasets count a charge once | read | Met, as read: no provider publishes agent usage under a plan. L12 |
| `ListCost`, `ListUnitPrice` | The provider's public price, with no discount in it | `tests/test_pricing.py`, `tests/test_focus.py` | Met for agent usage. L3, L4, L6 |
| `ContractedCost`, `ContractedUnitPrice` | The list price after negotiated discounts (`--discounts`). Without any, the list price | `tests/test_focus.py` | Met. L4 |
| `BillingCurrency`, `PricingCurrency`, `PricingCurrencyEffectiveCost`, `PricingCurrencyListUnitPrice`, `PricingCurrencyContractedUnitPrice` | The currency of the invoice, that of the price, and the same figures in it | `test_the_pricing_currency_columns_repeat_the_billing_ones` | Met: US dollars on every row. L6 |

### SKUs, prices and quantities

| Columns | Rule | Checked by | Status |
|---|---|---|---|
| `SkuPriceId` | Stands for one `SkuId`, `PricingUnit`, `ChargeCategory` and `SkuPriceDetails`, and for one `ListUnitPrice` at a time | `test_a_sku_price_id_stands_for_one_price` | Met |
| `SkuPriceId` | Refers to a price in the provider's price list | read | Not met: L2 |
| `SkuId`, `SkuPriceId` | Stay the same over time and across accounts | read | Met since ADR 0027, which gave RunPod and cost-report rows other `SkuPriceId`s. L2 |
| `PricingUnit` | The unit of the provider's price list | `tests/test_focus.py` | Met for agent usage (`1000000 Tokens`) and fees. L5 |
| `PricingCategory` | "Standard" at an agreed rate, "Committed" under a commitment discount, "Dynamic" if the provider can change it at any time | read | Met, as read: every row is "Standard". L8, L11 |
| `ListUnitPrice`, `ContractedUnitPrice`, `PricingQuantity` | Never null on usage or a purchase. Price × quantity is exactly the cost | `test_every_row_has_a_quantity_and_its_prices`, validator | Met |
| `ConsumedQuantity`, `ConsumedUnit` | Only on usage, and never null there. A cached token is counted on the cache's row and on no other | `test_only_usage_consumes`, `tests/test_focus.py` | Met: 0 on the row of an unused fee. L5 |
| `SkuPriceDetails` | `TokenDirection` and `TokenCacheAction` only where they are true of every token the price meters | `test_token_properties_say_what_each_row_meters` | Met. Codex input has no `TokenCacheAction`: its logs count what was written to the cache only since July 2026, and a call does not say whether its log did |
| `SkuPriceDetails` | FOCUS's own property where there is one, `x_` before any other, plain values | `test_price_properties_are_the_ones_focus_defines_or_custom` | Met: see [custom properties](#custom-price-properties) |

### Who, what and where

| Columns | Rule | Checked by | Status |
|---|---|---|---|
| `ServiceProviderName`, `HostProviderName`, `InvoiceIssuerName` | Who sells the service, who hosts it, who invoices it | read | Met, as read: the provider of the agent or of the bill. L6, L7 |
| `BillingAccountId`, `BillingAccountType` | An id unique within the invoice issuer, a consistent type | read | Not met for the id: L2 |
| `SubAccountId`, `SubAccountName`, `SubAccountType` | Filled when the charge belongs to a sub account | `test_a_sub_account_the_source_names_is_exported` | Met, as read: an agent's project directory is its sub account. L2, L9 |
| `PrincipalId`, `CredentialId`, `RequesterDetails` | Filled when the source publishes an id for who made the request. Never a secret | `test_who_made_the_requests_is_exported_when_a_report_says` | Met |
| `ResourceId`, `ResourceName`, `ResourceType` | Filled when the charge has a resource. A name only if somebody gave it one | `test_a_resource_has_a_type_and_no_made_up_name` | Met, as read: an agent's session is a resource. L2, L8 |
| `RegionId`, `RegionName` | Filled when the service runs in a distinct region | `test_the_region_a_source_states_is_exported` | Met for US-only inference, the one region a source states. L8 |
| `AvailabilityZone`, `Tags` | Filled when the charge has them | read | Null on every row. L8, L9 |
| `ServiceName`, `ServiceCategory` | Category "Other" when no other one fits | read | Met: each service has one that fits |

### When, and which kind of charge

| Columns | Rule | Checked by | Status |
|---|---|---|---|
| `BillingPeriodStart`, `BillingPeriodEnd`, `ChargePeriodStart`, `ChargePeriodEnd` | A start is inclusive, an end exclusive | `test_a_charge_starts_inside_its_billing_period`, `tests/test_fees.py` | Met. The billing period is the calendar month, or a plan's own cycle on its fee |
| `ChargeCategory` | What the charge is: "Usage", "Purchase", "Tax", "Credit" or "Adjustment" | `tests/test_focus.py`, `tests/test_fees.py` | Met. L11 |
| `ChargeClass` | "Correction" on a correction to a closed billing period | read | Met: always null, see [corrections](#delivery-and-corrections) |
| `InvoiceId`, `InvoiceDetailId` | Filled when the charge is on an invoice | read | Not met: L6, L9 |
| `CommitmentDiscountCategory`, `CommitmentDiscountId`, `CommitmentDiscountName`, `CommitmentDiscountQuantity`, `CommitmentDiscountStatus`, `CommitmentDiscountType`, `CommitmentDiscountUnit`, `ContractApplied`, `CapacityReservationId`, `CapacityReservationStatus`, `AllocatedMethodDetails`, `AllocatedMethodId`, `AllocatedResourceId`, `AllocatedResourceName`, `AllocatedServiceName`, `AllocatedTags` | Filled when the charge has a commitment, a reservation or a split cost allocation | read | Met: always null, no source has any. L11 |
| `CommitmentProgramEligibilityDetails` | Filled when the usage could have had a commitment | read | Null on every row. L9 |

The validator evaluates every MUST of the other columns, and they pass:
`BillingAccountName`, `ChargeDescription`, `ChargeFrequency`,
`ServiceSubcategory` and `SkuMeter`. `ProviderName` and `PublisherName` are L1.

### The dataset

| Rule | Checked by | Status |
|---|---|---|
| Its user can choose the columns. The default has them all | `tests/test_cli.py` | Met: `--columns` |
| An absent value is null, never a placeholder | read | Met: an empty field of the CSV |
| Numbers, units, dates, currencies, JSON and text are written FOCUS's way | validator, `test_units_and_numbers_are_written_as_focus_asks` | Met |
| A column that is not FOCUS's starts with `x_` | read | Not met: L1 |
| The unused part of a commitment has a row of its own | `test_a_fee_nobody_used_has_a_row_that_says_so` | Met for a plan's cycle with no usage at all. L11 |
| A discount on part of a charge splits the charge in two | read | Does not apply: a discount is on everything from a provider |
| Billing Period and Invoice Detail datasets come with it | read | Not met: L10 |
| Delivery, corrections, currency, requesters, custom properties and what is left out are documented | read | Met: [below](#what-focus-asks-to-be-documented) |

## Limitations

1. **Two columns FOCUS dropped.** 1.4 removed `ProviderName` and `PublisherName`
   from its text, but its released rules still require them. The export keeps
   both until CI checks on 1.5 rules. `--columns` can leave them out.
2. **Ids tokencur makes up.** The sources name no billing account and no price in
   a price list, so `BillingAccountId`, `SkuId` and `SkuPriceId` are tokencur's
   own and cannot be looked up at the provider. On agent usage `SubAccountId` is
   the project directory and `ResourceId` the id the agent gave its session. On
   RunPod and cost-report rows `SkuPriceId` names one pod, volume or report line,
   since each has a price of its own.
3. **Prices from tokencur's card.** Agent usage is valued with the
   [prices tokencur keeps](https://pach-boop.github.io/tokencur/prices/), not with
   the provider's bill. A model with no public price takes another model's, which
   `x_PricedAs` names. A call whose model has no price, or whose log has no date,
   has no row: the command says how many there were.
4. **Bills with no list price.** RunPod, OpenAI and Anthropic's legacy report give
   one amount. `ListCost` and `ContractedCost` repeat it, whatever discount is
   already in it. Only Anthropic's beta report and, for days since 17 December
   2026, OpenAI's give a list amount.
5. **Bills with no quantity.** The row then states the length of its period, in
   hours, and its unit price is the amount divided by it. `ChargeDescription` says
   so. That is not the unit of the price list, which has tokens for models and GB
   per month for storage. Since late 2026 RunPod gives the time billed, and OpenAI,
   on a report split by line item, what each one counted: those rows have it. A
   RunPod network volume is then in hours of storage, still not in its list's unit.
6. **Fees as you declare them.** A fee is the `monthly_usd` of the plan, charged by
   the agent's provider each month from its `from` day. Taxes, credits, a yearly
   price, another currency or a plan bought through an app store are not in the
   file, nor is the invoice's number. A plan that is not declared, or has no
   `from` day, has no row, and its usage has an `EffectiveCost` of 0: no charge is
   known, which is not the same as free.
7. **How a call was paid for.** tokencur does not know which calls ran on the plan,
   which as extra usage and which on an API key, nor whether a cloud (Amazon
   Bedrock, Google Cloud) hosted the model. It takes every call as covered by the
   plan and hosted by the agent's provider.
8. **What RunPod's bill leaves out.** The purchase of the credits: `BilledCost` is 0
   on these rows and what you paid is on none, so read `EffectiveCost`. Whether
   RunPod invoices the account afterwards instead, as it does for some
   enterprises: there `BilledCost` should have the amount. The data center, the
   pod's name, its cost center, and whether it ran at a spot or savings plan price.
9. **What a cost report leaves out.** Whether the organization is invoiced or
   spends credits it bought. tokencur takes it as invoiced; if it is prepaid,
   `BilledCost` should be 0, so read `EffectiveCost`. The number of the invoice,
   which the amounts may not match: Anthropic's beta states them before credits.
   The commitment programs the usage could have had. The id of the default
   workspace, in Anthropic's legacy report. Fields with no FOCUS column (product,
   agent, session) are only in `ChargeDescription`, and project tags are not read.
   All of this follows the providers' documentation: no real report has been
   imported yet.
10. **Only Cost and Usage.** FOCUS also wants Billing Period and Invoice Detail
    datasets where providers send invoices, and tokencur has no invoice to
    describe. SKU Price is missing too; it is a preview in 1.5, which FOCUS leaves
    out of conformance. FOCUS metadata, a SHOULD, is not written.
11. **Plans used in part, and what no source has.** tokencur does not know how much
    usage a plan includes. So a plan is exported as a prepayment and not as a
    commitment discount, and a cycle with any usage counts as used up: what was
    left of it is not shown. No row is a tax, a credit or an adjustment.
12. **Not for merging as it is.** Next to a provider's own FOCUS data, the same bill
    is there twice. Inside one export, an API call can be in the agent's log and
    in a cost report: `BilledCost` and `EffectiveCost` count it once, `ListCost`
    twice.

## What FOCUS asks to be documented

### Delivery and corrections

Delivery is **Overwrite** and corrections are by **Replacement**. An export is a
complete snapshot of the days it was asked for, taken when it runs. It replaces
any earlier export of those days: load it instead of that one, not next to it.
When a later scan or import changes a call or a charge, the next export has the
new figures and no correction row. So do the shares of a fee, which move until
its cycle ends.

### Currency

`PricingCurrency` is always `USD`. It is a code of ISO 4217, so it is a national
currency. No row is priced in a consumption currency, such as credits.

### Who made the request

`PrincipalId`, `CredentialId` and `RequesterDetails` are filled in one case: a line
of a cost report that is split by user, service account or API key. The agents'
logs name nobody. `RequesterDetails` says what kind of identity each one is, never
a name or an e-mail address.

### Custom price properties

FOCUS has no property for these, so `SkuPriceDetails` has its own. All are text.

| Property | What it says |
|---|---|
| `x_TokenType` | `input`, `output`, `cache read` or `cache write`: the two FOCUS token properties in one |
| `x_CacheTtl` | How long a cache write is kept, `5m` or `1h`. Only where the log says it: Claude Code's does |
| `x_RequestOptions` | The options that changed the price, joined with `+`: `batch`, `fast`, `us` |
| `x_PromptLength` | Which price the length of the prompt picked, on a model that has two |
| `x_PricedAs` | The model whose public price stands in for one that has none |

### What is left out of the export

| Field of a source | Why |
|---|---|
| Prompts, replies and tool calls | Never extracted from the logs ([ADR 0006](adr/0006-metadata-only-and-no-runtime-dependencies.md)) |
| The working directory of a call | Kept in the local ledger only. `SubAccountId` has the project as the agent names it, and Claude Code's name spells out the path of its folder |
| The minute and second of a call | Its row covers the hour it was made in |
| The name and e-mail address next to an id in a cost report | Personal data, never stored. Ids are exported as they are, and a Google Cloud one can be an address itself (`user:…`) |
| Ids of log entries and report lines | They only keep a call or a line from being counted twice |

## Run the checks

```bash
pytest tests/test_focus_conformance.py
pip install focus-validator==2.3.0 pyarrow==26.0.1   # Python 3.12 or later
python scripts/validate_focus.py
```
