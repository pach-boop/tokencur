"""Conformance gate: run the FinOps Foundation validator on our export.

Exports one FOCUS 1.5 CSV holding these datasets and runs
``focus-validator`` against the 1.4 rules (see below):

- hand-built records for edge dates (a December charge, whose billing
  period ends in the next year), for a model priced by prompt length, one
  call on each side of the threshold, and for a US-only call with no
  session, and
- the golden fixture logs parsed by the real Claude Code, Codex and Kimi
  ingesters: synthetic real-shaped logs (``tests/fixtures/logs``) and
  real logs redacted to usage metadata (``tests/fixtures/logs-real``),
  so the validator checks what tokencur produces from the formats agents
  actually write, not only what a test author typed;
- billed RunPod charges from the billing fixtures, saved from REST API
  v1 and API v2 (real money: Compute rows, including a disk-only charge
  priced per GB, and Storage rows for network volumes), and billed
  Anthropic and OpenAI charges from fixtures in their documented shapes
  (AI rows, some with a list price above the billed amount);
- subscription fees declared for part of that usage, so purchase rows,
  the usage they cover, cycles that went unused and usage nothing covers
  are all in the file; and
- the hand-built records again under negotiated discounts, so rows where
  ContractedCost sits below ListCost pass too.

The rules are the Foundation's 1.4.0.1 rule file from the 1.4 release,
the one focus-validator picks for 1.4 (ADR 0021). No released validator
reads 1.5 rules yet: their file names applicability ``Conditions``, and
focus-validator 2.3.0 stops on the missing ``ApplicabilityCriteria`` key
before checking anything (focus_validator#212; the fix is #215). So the
1.5 export runs on the 1.4 rules it still has to pass, and the 1.5
additions are checked by the unit tests (ADR 0023). The gate fetches the file, checks
its SHA-256 and runs the validator on it offline (``--block-download``),
so a re-published rule file cannot change the verdict unseen. The
validator is told which features tokencur's data has (applicability
criteria); rules for features it lacks are skipped, as the spec makes
them conditional.

Passes when every rule passes: nothing is tolerated. A rule the
validator cannot decide from the data alone is skipped, not failed:
``tests/test_focus_conformance.py`` checks the ones tokencur's rows could
break, on the same sample (ADR 0027).

The weekly FOCUS watch (``scripts/focus_watch.py``) runs this gate on
other rule files: ``--rules`` takes a local ``model-<version>.json`` in
place of the pinned one, ``--strict`` tolerates nothing, and ``--report``
writes the verdict as JSON.

Usage:
    python scripts/validate_focus.py [--rules FILE] [--strict] [--report FILE]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from tokencur.export import export_csv
from tokencur.fees import declared_fees, fee_rates, mark_unused
from tokencur.focus import FOCUS_VERSION
from tokencur.ingest import ai_cost, claude_code, codex, kimi_code, runpod
from tokencur.records import UsageRecord

RULES_URL = (
    "https://github.com/FinOps-Open-Cost-and-Usage-Spec/FOCUS_Spec"
    "/releases/download/v1.4/model-1.4.0.1.json"
)
RULES_SHA256 = "9913fc8a29e64134c5ffb07449c6195fa8cd8c5d6657765359c42811faa81800"
# The spec version the rules check: 1.4 until a validator reads 1.5 rules.
RULES_VERSION = "1.4"
# What tokencur's data has, in the validator's terms.
APPLICABILITY_CRITERIA = (
    "ACCOUNT_NAMING_SUPPORTED",  # billing accounts have names
    "BILLING_BASED_ON_PROVISIONED_RESOURCES_SUPPORTED",  # RunPod bills pods
    "MULTIPLE_BILLING_ACCOUNT_TYPES_SUPPORTED",  # showback, subscription, ...
    "NEGOTIATED_PRICING_SUPPORTED",  # contract discounts
    "PUBLIC_PRICE_LIST_SUPPORTED",  # list rates are published
    "RESOURCE_TYPE_ASSIGNMENT_SUPPORTED",  # agent sessions, GPU pods
    "SUB_ACCOUNT_SUPPORTED",  # workspaces
    "UNIT_PRICING_SUPPORTED",  # a price per token, hour or GB
    "USAGE_MEASUREMENT_SUPPORTED",  # tokens, hours and GB are measured
)
# Rules a defect in the rule file makes impossible to pass: none in 1.4.
TOLERATED: set[str] = set()
# A negotiated contract (see tokencur.pricing.load_discounts).
DISCOUNTS = {"Anthropic": 0.15, "OpenAI": 0.10, "Moonshot AI": 0.05}
# Plans as a user declares them (see tokencur.fees): an upgrade, a plan
# that ended, and none for Kimi Code.
PLANS = {
    "plans": {
        "Claude Code": [
            {"monthly_usd": 20, "from": "2026-07-01", "until": "2026-07-20"},
            {"monthly_usd": 100, "from": "2026-07-20"},
        ],
        "Codex CLI": [{"monthly_usd": 20, "from": "2026-01-31", "until": "2026-09-01"}],
    }
}
# The day the sample is exported: the last cycle above is in progress.
TODAY = date(2026, 12, 31)
FIXTURES = Path(__file__).parent.parent / "tests" / "fixtures"


def _synthetic_records() -> list[UsageRecord]:
    base = dict(
        input_tokens=1200,
        output_tokens=340,
        cache_read_tokens=9000,
        cache_write_5m_tokens=500,
        cache_write_1h_tokens=250,
    )
    return [
        UsageRecord(
            timestamp="2026-07-01T10:00:00.000Z",
            workspace="ws-a",
            session_id="s1",
            model="claude-opus-4-8",
            source="claude-code",
            **base,
        ),
        UsageRecord(
            timestamp="2026-07-02T23:59:59.000Z",
            workspace="ws-b",
            session_id="s2",
            model="gpt-5.2-codex",
            source="codex",
            **base,
        ),
        UsageRecord(
            timestamp="2026-12-15T00:00:00.000Z",
            workspace="ws-c",
            session_id="s3",
            model="kimi-k2-0711-preview",
            source="kimi-code",
            **base,
        ),
        *(
            UsageRecord(
                timestamp="2026-12-01T10:00:00.000Z",
                workspace="ws-a",
                session_id="s4",
                model="claude-haiku-5-5",
                source="claude-code",
                price_modifiers=modifiers,
                **{**base, "cache_read_tokens": cached},
            )
            for cached in (9_000, 150_000)
            for modifiers in ("", "batch")
        ),
        UsageRecord(
            timestamp="2026-08-31T23:30:00.000Z",
            workspace="",
            session_id="",
            model="claude-opus-5-5",
            source="claude-code",
            price_modifiers="fast+us",
            **base,
        ),
    ]


def _fixture_records() -> list[UsageRecord]:
    return [
        record
        for logs in (FIXTURES / "logs", FIXTURES / "logs-real")
        for record in (
            *claude_code.iter_usage_records(logs / "claude-code"),
            *codex.iter_usage_records(logs / "codex"),
            *kimi_code.iter_usage_records(logs / "kimi-code"),
        )
    ]


def write_sample(path: Path) -> int:
    """Write the CSV the rules run on, with every kind of row tokencur
    exports (see the module docstring), and return how many it has."""
    records = _synthetic_records() + _fixture_records()
    billing = FIXTURES / "billing"
    charges = [
        *runpod.iter_charges(billing / "runpod-billing-pods.json"),
        *runpod.iter_charges(billing / "runpod-billing-pods-v2.json"),
        *runpod.iter_charges(billing / "runpod-billing-network-volumes.json"),
        *runpod.iter_charges(billing / "runpod-billing-pods-v2-time.json"),
        *runpod.iter_charges(billing / "runpod-billing-network-volumes-time.json"),
        *ai_cost.iter_anthropic(billing / "anthropic-cost-report.json"),
        *ai_cost.iter_anthropic(billing / "anthropic-analytics-cost.json"),
        *ai_cost.iter_anthropic(billing / "anthropic-analytics-cost-by-actor.json"),
        *ai_cost.iter_openai(billing / "openai-organization-costs.json"),
        *ai_cost.iter_openai(billing / "openai-costs-by-line-item.json"),
    ]
    # One per id, as the ledger keeps them: API v1 and v2 share a pod's day.
    charges = list({(c.source, c.record_id): c for c in charges}.values())
    fees, _ = declared_fees(PLANS, TODAY)
    rates = fee_rates(fees, records)
    fees = mark_unused(fees, rates, TODAY)
    rows = export_csv(records, path, charges=charges, fees=fees, fee_rates=rates)
    discounted = path.with_name("discounted.csv")
    rows += export_csv(_synthetic_records(), discounted, DISCOUNTS)
    with path.open("a", encoding="utf-8", newline="") as out:
        out.writelines(discounted.read_text(encoding="utf-8").splitlines(True)[1:])
    return rows


def _fetch_rules(directory: Path) -> Path:
    """Save the pinned rule file into ``directory``, checked by hash."""
    with urllib.request.urlopen(RULES_URL, timeout=60) as response:
        data = response.read()
    digest = hashlib.sha256(data).hexdigest()
    if digest != RULES_SHA256:
        raise SystemExit(
            f"the pinned rule file changed: sha256 {digest}, pinned {RULES_SHA256}"
        )
    path = directory / RULES_URL.rsplit("/", 1)[1]
    path.write_bytes(data)
    return path


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--rules",
        type=Path,
        help="run on this local model-<version>.json instead of the pinned file",
    )
    parser.add_argument(
        "--strict", action="store_true", help="tolerate no rule failure"
    )
    parser.add_argument("--report", type=Path, help="write the verdict as JSON here")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    import focus_validator

    package_parent = Path(focus_validator.__file__).parent.parent
    with tempfile.TemporaryDirectory() as tmp:
        rules = Path(tmp) / "rules"
        rules.mkdir()
        if args.rules:
            rule_file = Path(shutil.copy(args.rules, rules / args.rules.name))
        else:
            rule_file = _fetch_rules(rules)
        data_file = Path(tmp) / "focus_sample.csv"
        rows = write_sample(data_file)
        print(
            f"exported {rows} FOCUS rows: hand-built, fixture logs (synthetic and "
            "real), billed charges (RunPod, Anthropic, OpenAI), subscription "
            "fees, and hand-built under negotiated discounts"
        )

        # The validator resolves its currency list relative to the CWD.
        result = subprocess.run(
            [
                "focus-validator",
                "--data-file",
                str(data_file),
                "--validate-version",
                RULES_VERSION,
                "--rule-set-path",
                str(rules),
                "--block-download",
                "--applicability-criteria",
                ",".join(APPLICABILITY_CRITERIA),
                "--output-type",
                "console",
            ],
            cwd=package_parent,
            capture_output=True,
            text=True,
        )
    output = result.stdout + result.stderr

    failures = set(re.findall(r"^- (\S+): violations=", output, re.MULTILINE))
    unexpected = failures - (set() if args.strict else TOLERATED)
    summary = re.search(r"Total: \d+ \| Pass: \d+ \| Fail: \d+ \| Skipped: \d+", output)
    print(summary.group(0) if summary else "no summary line found")
    passed = result.returncode == 0 and summary is not None and not unexpected
    if args.report:
        lines = [line for line in output.splitlines() if line.strip()]
        verdict = {
            "rules": rule_file.name,
            "summary": summary.group(0) if summary else None,
            "failures": sorted(failures),
            "unexpected": sorted(unexpected),
            "passed": passed,
            "last_line": lines[-1] if lines else "",
        }
        args.report.write_text(json.dumps(verdict, indent=2) + "\n", encoding="utf-8")

    if not passed:
        print(
            f"FOCUS conformance FAILED — unexpected rule failures: {sorted(unexpected)}"
        )
        print(output[-3000:])
        return 1
    print(f"FOCUS {FOCUS_VERSION} export, {RULES_VERSION} rules: conformance gate PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
