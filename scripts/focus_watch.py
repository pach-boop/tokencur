"""Weekly FOCUS watch: say when the Foundation's rules move under the gate.

The export is gated on a rule file pinned by hash, with nothing
tolerated: today the 1.4.0.1 file of the FOCUS 1.4 release (ADR 0021).
This watch runs the newest ``focus-validator`` on main's export,
tolerating nothing, with the rule file the validator downloads by default
for the pinned file's spec version. The expected answer: that file is the
pinned one, and the export passes it. A re-published file, a failing rule
or a validator that does not run is reported with what to do.

"The file the validator downloads by default" is picked the way
``focus-validator`` picks it: from the assets of releases that are
neither drafts nor prereleases, newest release first, the highest
``model-<version>.json`` under the requested version.

When the answer differs from the expected one, the watch opens an issue
labelled ``focus-watch``, or comments on the open one. Each distinct
answer is posted once, so a week like the last one only writes the run
summary.

Usage:
    python scripts/focus_watch.py [--dry-run]
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from datetime import date
from pathlib import Path
from typing import NamedTuple

REPO = Path(__file__).parent.parent
SPEC_RELEASES = (
    "https://api.github.com/repos/FinOps-Open-Cost-and-Usage-Spec/FOCUS_Spec/releases"
)
LABEL = "focus-watch"
ISSUE_TITLE = "FOCUS watch: the Foundation's rules moved"
PREFIX, SUFFIX = "model-", ".json"

_spec = importlib.util.spec_from_file_location(
    "validate_focus", REPO / "scripts" / "validate_focus.py"
)
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)


class Check(NamedTuple):
    name: str
    rules: str  # the rule file, or "—" when there was none to run
    outcome: str  # what happened
    alert: str | None = None  # what to do, when this is not the expected answer


def _version_key(version: str) -> tuple[int, ...]:
    try:
        return tuple(int(part) for part in version.split("."))
    except ValueError:
        return (0,)  # sorts last, as in focus-validator


def model_assets(releases: list[dict]) -> dict[str, dict]:
    """Released rule files by model version; the newest release holding one wins."""
    found: dict[str, dict] = {}
    for release in releases:
        if release.get("draft") or release.get("prerelease"):
            continue
        for asset in release.get("assets") or []:
            name = asset.get("name", "")
            if name.startswith(PREFIX) and name.endswith(SUFFIX):
                version = name[len(PREFIX) : -len(SUFFIX)]
                if version:
                    found.setdefault(version, asset)
    return found


def best_asset(assets: dict[str, dict], requested: str) -> dict | None:
    """The highest version under ``requested`` ("1.3" takes 1.3.0.4, not 1.30)."""
    matching = [v for v in assets if v == requested or v.startswith(requested + ".")]
    if not matching:
        return None
    return assets[max(matching, key=_version_key)]


def _short(text: str, limit: int = 160) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _ran(report: dict) -> str:
    if report["passed"]:
        return f"passes ({report['summary']})"
    failed = ", ".join(report["unexpected"]) or "with an error"
    return f"fails {failed} ({report['summary']})"


def _why(error: str) -> str:
    """``": <the gate's last words>"``, or nothing when it left none."""
    return f": {_short(error)}" if error.strip() else ""


def pinned() -> tuple[str, str]:
    """The gate's pinned rule file and the spec version it checks ("1.4")."""
    name = gate.RULES_URL.rsplit("/", 1)[1]
    version = name[len(PREFIX) : -len(SUFFIX)]
    return name, ".".join(version.split(".")[:2])


def check_released(asset: dict | None, report: dict | None, error: str = "") -> Check:
    """Main's export, strict, on the file the validator downloads for its rules."""
    pinned_name, version = pinned()
    name = f"{version} released, nothing tolerated"
    if asset is None:
        return Check(
            name,
            "—",
            f"no released {version} rule file",
            f"No released {version} rule file found.",
        )
    rules = asset["name"]
    if report is None or report.get("summary") is None:
        error = _short(
            report["last_line"] if report else error or "the gate did not run"
        )
        return Check(
            name,
            rules,
            f"the validator did not run: {error}",
            f"The validator does not run main's export on released {version} rules "
            f"`{rules}`: {error}",
        )
    if not report["passed"]:
        return Check(
            name,
            rules,
            _ran(report),
            f"Released {version} rules `{rules}` fail "
            f"{', '.join(report['unexpected']) or 'with an error'}: the export needs "
            "a look.",
        )
    if asset.get("digest") != f"sha256:{gate.RULES_SHA256}":
        return Check(
            name,
            rules,
            _ran(report),
            f"The validator now downloads `{rules}` for {version}, not the file the "
            f"gate pins (`{pinned_name}`, sha256 `{gate.RULES_SHA256[:8]}…`): pin the "
            "gate to the new file.",
        )
    return Check(name, rules, _ran(report))


def marker(checks: list[Check]) -> str:
    """Names this set of answers, so an issue never repeats one."""
    alerts = sorted({c.alert for c in checks if c.alert})
    digest = hashlib.sha256("\n".join(alerts).encode()).hexdigest()[:12]
    return f"<!-- focus-watch:{digest} -->"


def render(checks: list[Check], validator: str) -> str:
    alerts = sorted({c.alert for c in checks if c.alert})
    lines = [f"focus-validator {validator}, run on {date.today().isoformat()}.", ""]
    lines += ["| Check | Rule file | Outcome |", "|---|---|---|"]
    # A validator summary holds pipes, which would split the table cell.
    lines += [
        f"| {c.name} | `{c.rules}` | {c.outcome.replace('|', '/')} |" for c in checks
    ]
    lines.append("")
    if alerts:
        lines += ["**Needs attention:**", ""] + [f"- {a}" for a in alerts]
    else:
        lines.append("Every answer is the expected one: nothing to do.")
    return "\n".join(lines) + "\n"


def already_posted(issues: list[dict], mark: str) -> bool:
    """Whether any focus-watch issue, open or closed, carries this answer."""
    return any(
        mark in (issue.get("body") or "")
        or any(mark in (c.get("body") or "") for c in issue.get("comments") or [])
        for issue in issues
    )


def _get(url: str) -> bytes:
    request = urllib.request.Request(
        url, headers={"User-Agent": "tokencur-focus-watch"}
    )
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token and url.startswith("https://api.github.com/"):
        request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def _releases() -> list[dict]:
    releases, page = [], 1
    while batch := json.loads(_get(f"{SPEC_RELEASES}?per_page=100&page={page}")):
        releases += batch
        page += 1
    return releases


def _download(asset: dict, directory: Path) -> Path:
    """Save a rule file, checked against the digest GitHub publishes for it."""
    data = _get(asset["browser_download_url"])
    digest = f"sha256:{hashlib.sha256(data).hexdigest()}"
    if asset.get("digest") and asset["digest"] != digest:
        raise SystemExit(
            f"{asset['name']}: got {digest}, GitHub says {asset['digest']}"
        )
    path = directory / asset["name"]
    path.write_bytes(data)
    return path


def _gate(checkout: Path, *args: str) -> tuple[dict | None, str]:
    """Run a checkout's gate: its JSON verdict (None if it wrote none) and
    the last line it printed, which says why when there is no verdict."""
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "report.json"
        result = subprocess.run(
            [
                sys.executable,
                "scripts/validate_focus.py",
                *args,
                "--report",
                str(report),
            ],
            cwd=checkout,
            capture_output=True,
            text=True,
        )
        lines = [
            line
            for line in (result.stdout + result.stderr).splitlines()
            if line.strip()
        ]
        last = lines[-1] if lines else ""
        if not report.exists():
            print(result.stdout[-2000:] + result.stderr[-2000:], file=sys.stderr)
            return None, last
        return json.loads(report.read_text(encoding="utf-8")), last


def _gh(*args: str) -> str:
    return subprocess.run(
        ["gh", *args], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout


def _post(body: str, mark: str) -> str:
    issues = json.loads(
        _gh(
            "issue",
            "list",
            "--label",
            LABEL,
            "--state",
            "all",
            "--limit",
            "50",
            "--json",
            "number,state,body,comments",
        )
    )
    if already_posted(issues, mark):
        return "already posted; nothing new to say"
    text = body + "\n" + mark + "\n"
    open_issue = next((i for i in issues if i["state"] == "OPEN"), None)
    if open_issue:
        _gh("issue", "comment", str(open_issue["number"]), "--body", text)
        return f"commented on issue #{open_issue['number']}"
    _gh(
        "label",
        "create",
        LABEL,
        "--force",
        "--color",
        "0e8a16",
        "--description",
        "The weekly FOCUS watch has news",
    )
    url = _gh(
        "issue", "create", "--title", ISSUE_TITLE, "--label", LABEL, "--body", text
    )
    return f"opened {url.strip()}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--dry-run", action="store_true", help="print the report; open no issue"
    )
    args = parser.parse_args(argv)

    asset = best_asset(model_assets(_releases()), pinned()[1])
    run: tuple[dict | None, str] = (None, "")
    with tempfile.TemporaryDirectory() as tmp:
        if asset:
            run = _gate(REPO, "--rules", str(_download(asset, Path(tmp))), "--strict")

    checks = [check_released(asset, *run)]
    body = render(checks, importlib.metadata.version("focus-validator"))
    if any(c.alert for c in checks) and not args.dry_run:
        body += f"\nIssue: {_post(body, marker(checks))}\n"
    print(body)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
