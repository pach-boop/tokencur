# 0021. Target FOCUS 1.4 once the validator runs its released rules

- Status: Accepted on 2026-12-09 (supersedes [ADR 0016](0016-focus-1-3-gated-on-the-released-rules.md))
- Date: 2026-10-15; accepted 2026-12-09

## Context

FOCUS 1.4 was published on 2026-06-04. Its rule file, `model-1.4.json`
in the v1.4 release, is the one `focus-validator` downloads for 1.4 by
default. Version 2.2.1, the newest, crashes on it before checking any
data ("Active-edge cycle detected"). The Foundation's 1.4.0.1 rules, a
prerelease of 2026-10-09, run.

What 1.4 changes for tokencur's Cost and Usage export:

- Two new columns: `CommitmentProgramEligibilityDetails`, for commitment
  programs, and `InvoiceDetailId`, for payable invoices.
- Two new datasets for payable invoices, BillingPeriod and InvoiceDetail.
- None of the seven new applicability criteria applies to tokencur's
  data: commitment programs, payable invoices, purchase orders, partial
  upfront payment, and differences of currency or aggregation between
  pricing, billing and payment.
- The text of 1.4 removes `ProviderName` and `PublisherName`
  (`ServiceProviderName` is "a replacement for the removed ProviderName
  column"), and a column FOCUS does not define must carry the `x_`
  prefix. Yet the rule files, released and prerelease, still require
  both columns, with two presence rules in status "Deprecated", the only
  rules in that status. The validator runs them, so an export without
  those columns fails both.

## Decision

On the `focus-1.4` branch, tokencur exports the FOCUS 1.4 Cost and Usage
dataset:

- The two new columns are explicit nulls: tokencur's sources have no
  commitment programs and no payable invoices.
- `ProviderName` and `PublisherName` stay, as in 1.3 (the maintainer's
  choice, 2026-10-15). The validator then passes with nothing tolerated,
  and no reader of the export loses a column. ADR 0016's rule holds:
  tolerate a rule by name only when no dataset can pass it.
- BillingPeriod and InvoiceDetail are not exported. tokencur is
  showback, and its one billed source, RunPod's prepaid credits, issues
  no payable invoice.
- The branch's gate runs the validator on the 1.4.0.1 rules, pinned by
  SHA-256, with the nine applicability criteria of ADR 0016: 351 rules
  pass and none fails.

The branch is merged when the validator runs released 1.4 rules and the
export passes them. The weekly `focus-watch` action reports that day. On
merging, the gate pins the released rule file, this ADR is accepted and
supersedes ADR 0016, and the watch's 1.3 check retires.

## Consequences

- Being ready for 1.4 costs a branch kept open and rebased on main when
  the export changes.
- The export grows from 65 columns to 67, two more than the text of 1.4
  lists. Those two can go once the rule files drop their presence rules.
- Until the merge, the branch is checked against prerelease rules, which
  the Foundation can replace. The hash pin makes a replacement visible,
  and the watch reports a newer prerelease file.

## Update, 2026-11-17

On 2026-11-02 the Foundation re-published `model-1.4.0.1.json` under the
same name. The pin stopped matching and the gate refused to run (issue
#41). The new file, sha256 `9913fc8a…`, differs from the 1.4 rule file
of the same prerelease only in its version and in one dependency of two
rules: `CAU-CommitmentDiscountUnit-C-005-C` and `-C-006-C` now depend on
`CAU-CommitmentDiscountQuantity-C-003-C`, not `-C-000-C`. That change is
what lets the validator run: `focus-validator` 2.2.1 still stops on the
1.4 files with the "Active-edge cycle" error, the released one included.
The export passes the new file as it passed the old one, 351 rules and
none failing, so the pin moves to it.

## Update, 2026-11-24

On 2026-11-19 the Foundation re-published `model-1.4.0.1.json` once more
(issue #54), now sha256 `ead03517…`. Read as JSON, it differs from the
released `model-1.4.json` only in its version and in that same
dependency of two rules. The export passes it, 351 rules and none
failing, so the pin moves to it. This ADR was 0019 until `main` took that
number for the scan cache.

## Update, 2026-12-09: accepted

On 2026-12-02 the Foundation attached `model-1.4.0.1.json` to the 1.4
release itself, sha256 `9913fc8a…`: the bytes of the prerelease file of
2026-11-02. Asked for 1.4 with no rule file at hand, `focus-validator`
downloads that file, both 2.2.1 and 2.3.0 (2026-12-09). Both run it,
and the export passes: 730 rules, 351 pass, none fails, 379 skipped.
The weekly watch reported it on 2026-12-07 (issue #66).

So the branch is merged, as decided above:

- The gate pins the released file, by URL and SHA-256. It no longer
  follows the prerelease file, which the Foundation re-publishes under
  the same name (77cfdb65… on 2026-12-07, c8993324… on 2026-12-08).
- CI moves to `focus-validator` 2.3.0, which takes NumPy 2, with
  pyarrow 26.0.1.
- This ADR supersedes ADR 0016, and the export stays at 67 columns,
  `ProviderName` and `PublisherName` included: the released rule file
  still requires both.
- The watch's 1.3 check and its two checks on the branch retire. It now
  asks one question: is the released file the validator downloads for
  1.4 still the pinned one, and does main's export still pass it.

## Update 2026-12-21

The reason above for leaving out BillingPeriod and InvoiceDetail no longer
holds: since [ADR 0027](0027-billed-cost-is-what-was-billed.md) the export
has the fees of declared plans, which are invoiced. tokencur does not have
those invoices to describe, so the two datasets are a declared limitation,
in [docs/focus-conformance.md](../focus-conformance.md).
