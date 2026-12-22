"""Command-line interface: ``tokencur <command>``.

One argparse parser for every command, installed as the ``tokencur``
console script and reachable as ``python -m tokencur``. The older
per-module entry points (``python -m tokencur.report`` and friends)
keep working: each delegates here.

Periods follow billing convention: ``--since`` is the first UTC day
included, ``--until`` the first day excluded, so ``--since 2026-09-01
--until 2026-10-01`` is exactly September.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

from tokencur import (
    __version__,
    budget_watch,
    budgets,
    doctor,
    incremental,
    ledger,
    limits,
    observatory,
    outcomes,
    prices,
    sessions,
    sources,
)
from tokencur.export import export_csv
from tokencur.fees import declared_fees, fee_rates, mark_unused
from tokencur.focus import FOCUS_COLUMNS, undated_count, unpriced_models
from tokencur.ingest import ai_cost, claude_code, github_ci, runpod
from tokencur.pricing import ConfigError, load_discounts, provenance
from tokencur.recommend import recommendations, render
from tokencur.records import (
    BilledCharge,
    SubscriptionFee,
    UsageRecord,
    in_period,
)
from tokencur.report import summarize
from tokencur.sources import load_hourly, load_records, update_ledger
from tokencur.terminal import home_relative

_NOTHING = "no usage in known log locations or the ledger"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tokencur",
        description="The CUR for your tokens: AI coding-agent usage as FOCUS cost data.",
        epilog="Figures are API-equivalent list prices (showback), not a bill: "
        "see the README's 'Money concepts'. With no command, runs `report`.",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    commands = parser.add_subparsers(dest="command", metavar="<command>")

    period = argparse.ArgumentParser(add_help=False)
    period.add_argument(
        "--since", type=_day, metavar="YYYY-MM-DD", help="first UTC day included"
    )
    period.add_argument(
        "--until", type=_day, metavar="YYYY-MM-DD", help="first UTC day excluded"
    )
    root_help = "read these Claude Code logs instead; never stored in the ledger"
    contract = argparse.ArgumentParser(add_help=False)
    contract.add_argument(
        "--discounts",
        type=Path,
        metavar="FILE",
        help='negotiated discounts: {"discounts": {"Anthropic": 0.15}} (15%% off list)',
    )

    report = commands.add_parser(
        "report", parents=[period, contract], help="cost summary in the terminal"
    )
    report.add_argument("root", nargs="?", type=Path, help=root_help)
    report.add_argument(
        "--currency", type=_currency, metavar="CODE", help="also show totals in CODE"
    )
    report.add_argument(
        "--fx-rate",
        type=_positive,
        metavar="RATE",
        help="units of --currency per USD; you give the rate, nothing is fetched",
    )
    report.set_defaults(handler=_report)

    export = commands.add_parser(
        "export", parents=[period, contract], help="write a FOCUS 1.5 CSV"
    )
    export.add_argument("output", type=Path, help="CSV file to write")
    export.add_argument("root", nargs="?", type=Path, help=root_help)
    export.add_argument(
        "--plans",
        type=Path,
        metavar="FILE",
        help="subscriptions.json with your dated plans: each monthly fee becomes "
        "a purchase row, shared out over the usage it covers (default: "
        "~/.config/tokencur/subscriptions.json)",
    )
    export.add_argument(
        "--columns",
        type=_columns,
        default=FOCUS_COLUMNS,
        metavar="A,B,...",
        help=f"write only these FOCUS columns (default: all {len(FOCUS_COLUMNS)})",
    )
    export.set_defaults(handler=_export)

    recommend = commands.add_parser(
        "recommend", parents=[period], help="avoided cost and what-if headroom"
    )
    recommend.set_defaults(handler=_recommend)

    unit = commands.add_parser(
        "outcomes",
        parents=[period],
        help="usage value per commit, repository by repository",
    )
    unit.add_argument(
        "repos",
        nargs="*",
        type=Path,
        metavar="REPO",
        help="git repositories to measure (default: every one the agents worked in)",
    )
    unit.add_argument(
        "--all-authors",
        action="store_true",
        help="count every author's commits, not only your git user.email's",
    )
    unit.add_argument(
        "--sessions",
        action="store_true",
        help="one row per agent session: usage value per change that landed and stayed",
    )
    unit.add_argument(
        "--top",
        type=int,
        default=20,
        metavar="N",
        help="with --sessions, show the N sessions of most usage value (0: all)",
    )
    unit.set_defaults(handler=_outcomes)

    obs = commands.add_parser(
        "observatory", help="render the static spend dashboard (aggregates only)"
    )
    obs.add_argument(
        "outdir",
        nargs="?",
        type=Path,
        default=observatory.DEFAULT_OUTPUT,
        help=f"default: {observatory.DEFAULT_OUTPUT}",
    )
    obs.set_defaults(handler=_observatory)

    card = commands.add_parser("prices", help="render the static price card")
    card.add_argument(
        "outdir",
        nargs="?",
        type=Path,
        default=prices.DEFAULT_OUTPUT,
        help=f"default: {prices.DEFAULT_OUTPUT}",
    )
    card.set_defaults(handler=_prices)

    keep = commands.add_parser(
        "import",
        help="keep a billing export (billed cost) or a CI capture in the ledger",
    )
    keep.add_argument(
        "provider",
        choices=["runpod", "anthropic-cost", "openai-costs", "github-ci"],
        help=(
            "runpod: a billing export; anthropic-cost, openai-costs: a saved "
            "admin cost report (ADR 0018); github-ci: a CI capture (ADR 0013)"
        ),
    )
    keep.add_argument("files", nargs="+", type=Path, help="files to import")
    keep.set_defaults(handler=_import)

    plan = commands.add_parser(
        "limits",
        help="how close the subscription's 5-hour and weekly limits are (estimate)",
    )
    plan.add_argument(
        "--plans",
        type=Path,
        metavar="FILE",
        help="subscriptions.json with dated plans, to tell ceilings of "
        "different plans apart (default: ./subscriptions.json, else "
        "~/.config/tokencur/subscriptions.json)",
    )
    plan.add_argument(
        "--json",
        action="store_true",
        help="print the figures as JSON, for scripts such as a status line",
    )
    plan.set_defaults(handler=_limits)

    cap = commands.add_parser(
        "budget",
        help="what each budget has spent, its pace and the alerts it crossed",
        epilog="Exit code: 0 no alert crossed; 3 an alert crossed; 4 none "
        "crossed, but some calls have no price, not even an estimated one, and "
        "are not counted; 1 error; 2 bad arguments.",
    )
    cap.add_argument(
        "--budgets",
        type=Path,
        metavar="FILE",
        help="the budgets, as JSON (default: ./budgets.json, else "
        "~/.config/tokencur/budgets.json)",
    )
    cap.add_argument(
        "--session",
        metavar="ID",
        help="instead of a file, one session: its id or how it starts",
    )
    cap.add_argument(
        "--usd", type=_positive, metavar="AMOUNT", help="what --session may spend"
    )
    cap.add_argument(
        "--alerts",
        type=_shares,
        metavar="SHARES",
        help="with --session, the shares that alert before the amount is spent "
        "(default: 0.7,0.9)",
    )
    cap.add_argument(
        "--context",
        type=int,
        metavar="TOKENS",
        help="with --session, also alert when its calls read this much context",
    )
    cap.add_argument(
        "--json", action="store_true", help="print the figures as JSON, for scripts"
    )
    cap.add_argument(
        "--watch",
        action="store_true",
        help="wait, and print each alert once as it is crossed; ends when the "
        "logs go quiet and no session is open",
    )
    cap.add_argument(
        "--every",
        type=_positive,
        default=60,
        metavar="SECONDS",
        help="with --watch, how often to look at the logs (default: 60)",
    )
    cap.add_argument(
        "--idle",
        type=_positive,
        default=30,
        metavar="MINUTES",
        help="with --watch, how long the logs are quiet before it ends (default: 30)",
    )
    cap.set_defaults(handler=_budget)

    check = commands.add_parser(
        "doctor",
        help="check log formats, the ledger and pricing (read-only)",
    )
    check.set_defaults(handler=_doctor)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        args = parser.parse_args(["report"])
    since, until = getattr(args, "since", None), getattr(args, "until", None)
    if since and until and since >= until:
        parser.error("--since must be an earlier day than --until")
    if (getattr(args, "currency", None) is None) != (
        getattr(args, "fx_rate", None) is None
    ):
        parser.error("--currency and --fx-rate go together")
    if args.command == "budget":
        if (args.session is None) != (args.usd is None):
            parser.error("--session and --usd go together")
        if args.session is None and (args.alerts or args.context is not None):
            parser.error(
                "--alerts and --context go with --session: a file sets its own"
            )
        if args.session is not None and args.budgets is not None:
            parser.error("--session is a budget of its own: not with --budgets")
    try:
        return args.handler(args)
    except (ledger.LedgerError, ConfigError, outcomes.OutcomesError) as exc:
        _fail(str(exc))
    except sqlite3.DatabaseError as exc:
        if ledger.is_busy(exc):
            _fail("another tokencur is still writing the ledger; try again in a moment")
        else:
            _fail(f"the ledger looks damaged ({exc}); run `tokencur doctor`")
    return 1


def _currency(text: str) -> str:
    if len(text) != 3 or not text.isalpha() or not text.isupper():
        raise argparse.ArgumentTypeError(f"not a 3-letter currency code: {text!r}")
    return text


def _columns(text: str) -> list[str]:
    names = list(dict.fromkeys(name.strip() for name in text.split(",")))
    unknown = [name for name in names if name not in FOCUS_COLUMNS]
    if unknown:
        raise argparse.ArgumentTypeError(
            f"not a column of the export: {', '.join(map(repr, unknown))}"
        )
    return names


def _positive(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a number: {text!r}") from None
    if not value > 0:
        raise argparse.ArgumentTypeError(f"must be above 0: {text!r}")
    return value


def _shares(text: str) -> list[float]:
    return [_positive(share) for share in text.split(",")]


def _charges(args: argparse.Namespace) -> list:
    """Billed charges in the ledger for the command's period. An explicit
    log root is an ad hoc look at those logs alone, so it gets none."""
    if getattr(args, "root", None) is not None:
        return []
    return in_period(
        ledger.read_charges(), args.since, args.until, when=lambda c: c.period_start
    )


def _fees(args: argparse.Namespace) -> tuple[list[SubscriptionFee], list[str]]:
    """The subscription fees the user declared, and why any is left out.

    A subscriptions.json that happens to be in the current directory does
    not count, unlike for the limits: tokencur's own repository has its
    maintainer's, and those fees would pass for money billed to the user.
    An explicit log root gets no fee, like billed charges, unless the
    command names the plans file too.
    """
    path = args.plans or limits.user_plans_path()
    if args.plans is None and (args.root is not None or not path.is_file()):
        return [], []
    if not path.is_file():
        raise ConfigError(f"{path} does not exist")
    try:
        return declared_fees(observatory.load_subscriptions(path))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ConfigError(f"{path}: {exc}") from None


def _discounts(args: argparse.Namespace) -> dict[str, float] | None:
    return load_discounts(args.discounts) if args.discounts else None


def _day(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a YYYY-MM-DD date: {text!r}") from None


def _records(
    args: argparse.Namespace, hourly: bool = False
) -> list[UsageRecord] | None:
    """The command's records, or None after printing why there are none.
    ``hourly``, for figures that need no single call, takes the ledger's
    sums by hour instead of its whole history."""
    history = _history(args, hourly)
    return None if history is None else in_period(history, args.since, args.until)


def _history(
    args: argparse.Namespace, hourly: bool = False
) -> list[UsageRecord] | None:
    """Every record of the command's source, whatever its period."""
    root = getattr(args, "root", None)
    if root is not None:
        if not root.exists():
            _fail(f"{root} does not exist")
            return None
        records = list(claude_code.iter_usage_records(root))
    else:
        records = [*load_hourly()] if hourly else load_records()
    if not records:
        _fail(_NOTHING)
        return None
    return records


def _period(args: argparse.Namespace) -> str | None:
    since, until = args.since, args.until
    if since and until:
        return f"{since} to {until} (UTC, end excluded)"
    if since:
        return f"since {since} (UTC)"
    if until:
        return f"before {until} (UTC)"
    return None


def _fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)


def _report(args: argparse.Namespace) -> int:
    discounts = _discounts(args)  # a bad file fails before any scan
    records = _records(args, hourly=True)
    if records is None:
        return 1
    if not records:
        _fail(f"no usage {_period(args)}")
        return 1
    fx = (args.currency, args.fx_rate) if args.currency else None
    print(
        summarize(
            records,
            period=_period(args),
            discounts=discounts,
            fx=fx,
            charges=_charges(args),
        )
    )
    return 0


def _export(args: argparse.Namespace) -> int:
    discounts = _discounts(args)  # a bad file fails before any scan
    fees, left_out = _fees(args)
    history = _history(args)
    if history is None:
        return 1
    records = in_period(history, args.since, args.until)
    # A fee is shared over its whole cycle, whatever days are exported.
    rates = fee_rates(fees, history)
    billed = in_period(
        mark_unused(fees, rates),
        args.since,
        args.until,
        when=lambda fee: fee.start.isoformat(),
    )
    rows = export_csv(
        records,
        args.output,
        discounts,
        _charges(args),
        billed,
        rates,
        args.columns,
    )
    print(
        f"wrote {rows} FOCUS charge rows to {args.output} ({provenance()})",
        file=sys.stderr,
    )
    if fees:
        total = sum(fee.amount_usd for fee in billed)
        print(
            f"subscription fees: ${total:,.2f} in {len(billed)} billing cycles, "
            f"declared in {home_relative((args.plans or limits.user_plans_path()).absolute())}",
            file=sys.stderr,
        )
        unused = [fee.amount_usd for fee in billed if fee.unused]
        if unused:
            print(
                f"unused: ${sum(unused):,.2f}, with no priced usage recorded in "
                f"{len(unused)} of those cycles",
                file=sys.stderr,
            )
    else:
        print(
            "no subscription fee declared (--plans FILE): usage rows have "
            "BilledCost and EffectiveCost 0, their value is in ListCost",
            file=sys.stderr,
        )
    for reason in left_out:
        print(f"no fee row: {reason}", file=sys.stderr)
    skipped = unpriced_models(records)
    if skipped:
        pairs = ", ".join(f"{m} x{n}" for m, n in sorted(skipped.items()))
        print(f"skipped unpriced usage: {pairs}", file=sys.stderr)
    undated = undated_count(records)
    if undated:
        print(
            f"skipped undated usage: {undated} records (no parseable timestamp)",
            file=sys.stderr,
        )
    return 0


def _recommend(args: argparse.Namespace) -> int:
    records = _records(args)
    if not records:
        if records is not None:
            _fail(f"no usage {_period(args)}")
        return 1
    print(render(recommendations(records)))
    return 0


def _outcomes(args: argparse.Namespace) -> int:
    records = _records(args)
    if records is None:
        return 1
    if args.sessions:
        by_session = sessions.session_outcomes(
            records,
            _claude_code_counters(),
            repos=args.repos,
            since=args.since,
            until=args.until,
            all_authors=args.all_authors,
            period=_period(args),
            ci_runs=ledger.read_ci_runs(),
        )
        print(sessions.render(by_session, top=args.top))
        return 0
    result = outcomes.outcomes(
        records,
        repos=args.repos,
        since=args.since,
        until=args.until,
        all_authors=args.all_authors,
        period=_period(args),
    )
    print(outcomes.render(result))
    return 0


def _claude_code_counters() -> claude_code.SessionCounters:
    """Claude Code's own counters, from its logs where tokencur reads them."""
    for root, ingest in sources.DEFAULT_SOURCES:
        if ingest is claude_code.iter_usage_records and root.exists():
            return claude_code.session_counters(root)
    return claude_code.SessionCounters()


def _limits(args: argparse.Namespace) -> int:
    if not update_ledger():  # with the limit hits its logs hold
        _fail(_NOTHING)
        return 1
    history = ledger.default_path()
    broken: list[str] = []
    for root, ingest in sources.DEFAULT_SOURCES:
        if ingest is claude_code.iter_usage_records and root.exists():
            meter = claude_code.meter_status()
            ledger.record_meter_readings(meter.readings)
            stubs = incremental.limit_stubs(root, history)
            broken = doctor.plan_limit_problems(meter, stubs)
    plans = limits.plans_path(args.plans)
    if plans is not None and not plans.is_file():
        _fail(f"{plans} does not exist")
        return 1
    hits, readings = ledger.read_limit_hits(), ledger.read_meter_readings()
    with closing(ledger.connect(history)) as conn:
        result = limits.limits(
            limits.LedgerUsage(conn),
            hits,
            observatory.load_subscriptions(plans) if plans else None,
            plans_from=home_relative(plans.absolute()) if plans else "",
            readings=readings,
        )
    if args.json:
        print(json.dumps(limits.as_dict(result), indent=2))
    else:
        print(limits.render(result))
    if broken:
        print(f"warning: {'; '.join(broken)} (see `tokencur doctor`)", file=sys.stderr)
    return 0


def _budget(args: argparse.Namespace) -> int:
    source = ""
    if args.session is not None:
        entry = {"period": "session", "session": args.session, "usd": args.usd}
        entry |= {"alerts": args.alerts} if args.alerts else {}
        entry |= {"context": args.context} if args.context is not None else {}
        chosen = [budgets.parse_budget("session", entry, "this budget", Path())]
    else:
        path = budgets.budgets_path(args.budgets)
        if path is None or not path.is_file():
            _fail(
                f"{path} does not exist"
                if path
                else "no budgets yet: put them in ~/.config/tokencur/budgets.json "
                "(the README shows how), or pass --session ID --usd AMOUNT"
            )
            return 1
        chosen = budgets.load_budgets(path)
        source = home_relative(path.absolute())
    if args.watch:
        return _budget_watch(chosen, args)
    with budgets.load_usage(chosen) as usage:
        if usage.extent(budgets.Scope()) is None:
            _fail(_NOTHING)
            return 1
        now = datetime.now(UTC)
        statuses = budgets.measure(chosen, usage, now)
    if args.session is not None and not statuses[0].matched:
        _fail(f"no call on record of a session that starts with {args.session!r}")
        return 1
    if args.json:
        print(json.dumps(budgets.as_dict(statuses, now, source), indent=2))
    else:
        print(budgets.render(statuses, now, source))
    return budgets.exit_code(alert for s in statuses for alert in s.alerts)


def _budget_watch(chosen: list[budgets.Budget], args: argparse.Namespace) -> int:
    told = []
    try:
        for alert in budget_watch.watch(chosen, args.every, args.idle * 60):
            told.append(alert)
            line = json.dumps(budgets.alert_dict(alert)) if args.json else alert.message
            print(line, flush=True)  # read as it comes, through a pipe too
    except KeyboardInterrupt:
        pass  # how a person ends a watch
    return budgets.exit_code(told)


def _observatory(args: argparse.Namespace) -> int:
    records = load_records()
    if not records:
        _fail(_NOTHING)
        return 1
    snap = observatory.snapshot(
        records, observatory.load_subscriptions(), ledger.read_charges()
    )
    observatory.write_site(snap, args.outdir)
    print(f"observatory written to {args.outdir} ({len(records)} records aggregated)")
    return 0


def _prices(args: argparse.Namespace) -> int:
    changes = prices.price_changes()
    prices.write_site(args.outdir, changes)
    moved = sum(len(c.changed) for c in changes)
    gained = sum(len(c.added) for c in changes if not c.introduced)
    print(
        f"prices page written to {args.outdir} "
        f"({len(changes)} events: {moved} rate moves, {gained} models added)"
    )
    return 0


def _doctor(args: argparse.Namespace) -> int:
    diagnosis = doctor.diagnose()
    print(doctor.render(diagnosis))
    return 1 if diagnosis.problems else 0


def _import(args: argparse.Namespace) -> int:
    for path in args.files:
        if not path.exists():
            _fail(f"{path} does not exist")
            return 1
    if args.provider == "github-ci":
        return _import_ci(args.files)
    read = _CHARGE_READERS[args.provider]
    charges = [charge for path in args.files for charge in read(path)]
    if not charges:
        _fail("no billed charges in those files")
        return 1
    if any(map(ai_cost.repeats_cost, charges)):
        _fail(
            "a cost report split by team (rbac_group_id) counts a person who is "
            "in two teams twice: save it without that split"
        )
        return 1
    clashes = ai_cost.conflicts(charges, ledger.read_charges())
    for clash in clashes:
        _fail(
            f"{clash.source} cost from {clash.day} is already grouped as "
            f"{clash.kept}; these files group it as {clash.incoming}. "
            "Keeping both would count the same money twice: import one "
            "grouping per day"
        )
    if clashes:
        return 1
    added = ledger.record_charges(charges)
    total = sum(c.amount_usd for c in charges)
    providers = ", ".join(sorted({c.provider for c in charges}))
    print(
        f"{len(charges)} billed charges ({added} new), ${total:,.2f} from "
        f"{providers} — {ledger.default_path()}"
    )
    return 0


_CHARGE_READERS: dict[str, Callable[[Path], Iterator[BilledCharge]]] = {
    "runpod": runpod.iter_charges,
    "anthropic-cost": ai_cost.iter_anthropic,
    "openai-costs": ai_cost.iter_openai,
}


def _import_ci(files: list[Path]) -> int:
    runs = [run for path in files for run in github_ci.iter_runs(path)]
    if not runs:
        _fail("no CI runs in those files")
        return 1
    added = ledger.record_ci_runs(runs)
    captures = sorted({(r.repo, r.workflow, r.captured_at) for r in runs})
    named = "; ".join(f"{repo} {wf}, captured {when}" for repo, wf, when in captures)
    print(f"{len(runs)} CI runs ({added} new) from {named} — {ledger.default_path()}")
    return 0
