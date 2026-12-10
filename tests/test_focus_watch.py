import importlib.util
from pathlib import Path

_SCRIPT = Path(__file__).parent.parent / "scripts/focus_watch.py"
_spec = importlib.util.spec_from_file_location("focus_watch", _SCRIPT)
watch = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(watch)

# The gate's own pin, so these tests hold whichever file it pins.
PINNED_NAME, VERSION = watch.pinned()
PINNED_DIGEST = f"sha256:{watch.gate.RULES_SHA256}"


def _asset(name, digest="sha256:0"):
    return {"name": name, "digest": digest, "browser_download_url": f"https://x/{name}"}


def _release(*names, prerelease=False, draft=False):
    return {
        "prerelease": prerelease,
        "draft": draft,
        "assets": [_asset(n) for n in names],
    }


def _report(rules, failures=(), passed=None, summary="Total: 1"):
    failures = sorted(failures)
    return {
        "rules": rules,
        "summary": summary,
        "failures": failures,
        "unexpected": failures,
        "passed": not failures if passed is None else passed,
        "last_line": "KeyError: 'ApplicabilityCriteria'",
    }


# FOCUS_Spec releases on 2026-12-09, newest first, as the GitHub API lists them.
RELEASES = [
    _release("model-1.5.json"),
    _release("FOCUS_spec-v1_4.pdf", "model-1.4.0.1.json", "model-1.4.json"),
    _release(
        "model-1.3.0.4.json",
        "model-1.4.0.2.json",
        "model-1.4.json",
        "model-1.5.json",
        prerelease=True,
    ),
    _release("model-1.3.0.1.json"),
    _release("model-1.2.0.1.json", "model-1.2.json"),
]


def test_the_pin_names_the_spec_version_its_rules_check(monkeypatch):
    monkeypatch.setattr(watch.gate, "RULES_URL", "https://x/v1.4/model-1.4.0.1.json")
    assert watch.pinned() == ("model-1.4.0.1.json", "1.4")

    monkeypatch.setattr(watch.gate, "RULES_URL", "https://x/v1.5/model-1.5.json")
    assert watch.pinned() == ("model-1.5.json", "1.5")


def test_released_rules_are_picked_as_the_validator_picks_them():
    released = watch.model_assets(RELEASES)

    assert watch.best_asset(released, "1.3")["name"] == "model-1.3.0.1.json"
    assert watch.best_asset(released, "1.4")["name"] == "model-1.4.0.1.json"
    assert watch.best_asset(released, "1.5")["name"] == "model-1.5.json"
    assert watch.best_asset(released, "1.6") is None


def test_prerelease_rules_never_count():
    released = watch.model_assets(RELEASES)

    assert "1.4.0.2" not in released
    assert "1.3.0.4" not in released


def test_the_newest_release_holding_a_file_wins_and_drafts_never_count():
    releases = [
        _release("model-1.3.0.9.json", draft=True),
        {"assets": [_asset("model-1.3.0.1.json", "sha256:new")]},
        {"assets": [_asset("model-1.3.0.1.json", "sha256:old")]},
    ]

    asset = watch.best_asset(watch.model_assets(releases), "1.3")

    assert asset["digest"] == "sha256:new"


def test_a_version_prefix_matches_whole_components():
    assets = {
        v: _asset(f"model-{v}.json") for v in ("1.3", "1.3.0.2", "1.30", "1.3.0.10")
    }

    assert watch.best_asset(assets, "1.3")["name"] == "model-1.3.0.10.json"


def test_the_pinned_file_passing_is_the_expected_answer():
    check = watch.check_released(
        _asset(PINNED_NAME, PINNED_DIGEST), _report(PINNED_NAME)
    )

    assert check.alert is None
    assert check.outcome.startswith("passes")
    assert check.name == f"{VERSION} released, nothing tolerated"


def test_a_new_released_file_that_passes_asks_to_repin():
    check = watch.check_released(
        _asset(PINNED_NAME, "sha256:other"), _report(PINNED_NAME)
    )

    assert "not the file the gate pins" in check.alert
    assert "pin the gate to the new file" in check.alert


def test_a_failing_rule_needs_a_look():
    check = watch.check_released(
        _asset(PINNED_NAME, PINNED_DIGEST),
        _report(PINNED_NAME, ["CAU-BilledCost-C-001-M"]),
    )

    assert "CAU-BilledCost-C-001-M: the export needs a look" in check.alert


def test_a_validator_that_does_not_run_is_reported():
    crashed = watch.check_released(
        _asset(PINNED_NAME, PINNED_DIGEST), _report(PINNED_NAME, summary=None)
    )
    unrun = watch.check_released(_asset(PINNED_NAME, PINNED_DIGEST), None)

    assert "does not run" in crashed.alert
    assert "ApplicabilityCriteria" in crashed.alert
    assert "the gate did not run" in unrun.alert


def test_no_released_file_is_reported():
    check = watch.check_released(None, None)

    assert check.alert == f"No released {VERSION} rule file found."


def test_a_gate_that_wrote_no_verdict_says_why():
    # 2026-11-02: the Foundation re-published the pinned 1.4.0.1 file, and
    # the gate stopped before the validator, writing no verdict.
    why = "the pinned rule file changed: sha256 9913fc8a, pinned 6ebcae49"

    check = watch.check_released(_asset(PINNED_NAME, PINNED_DIGEST), None, error=why)

    assert why in check.alert


def test_the_marker_names_the_set_of_answers():
    a = watch.Check("x", "f", "o", "alert A")
    b = watch.Check("y", "f", "o", "alert B")
    quiet = watch.Check("z", "f", "o")

    assert watch.marker([a, b, quiet]) == watch.marker([b, a, a])
    assert watch.marker([a]) != watch.marker([a, b])


def test_an_answer_already_posted_is_not_posted_again():
    mark = "<!-- focus-watch:abc -->"
    closed = {"state": "CLOSED", "body": f"report\n{mark}", "comments": []}
    commented = {"state": "OPEN", "body": "", "comments": [{"body": mark}]}
    other = {"state": "OPEN", "body": "<!-- focus-watch:def -->", "comments": []}

    assert watch.already_posted([closed], mark)
    assert watch.already_posted([commented], mark)
    assert not watch.already_posted([other], mark)


def test_a_quiet_week_says_there_is_nothing_to_do():
    body = watch.render([watch.Check("x", "f", "o")], "2.2.1")

    assert "nothing to do" in body
    assert "Needs attention" not in body
