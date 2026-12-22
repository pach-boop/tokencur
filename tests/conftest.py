import sqlite3
from contextlib import closing

import pytest

from tokencur import doctor, ledger, sources


@pytest.fixture(autouse=True)
def _isolated_ledger(tmp_path_factory, monkeypatch):
    """No test may read or write the real ledger in the user's home."""
    path = tmp_path_factory.mktemp("ledger") / "ledger.sqlite3"
    monkeypatch.setenv("TOKENCUR_LEDGER", str(path))


@pytest.fixture(autouse=True)
def _isolated_scan_cache(tmp_path_factory, monkeypatch):
    """No test may read or write the real scan cache in the user's home."""
    cache = tmp_path_factory.mktemp("cache") / "scan-cache.sqlite3"
    monkeypatch.setenv("TOKENCUR_CACHE", str(cache))


@pytest.fixture(autouse=True)
def _no_host_logs(monkeypatch):
    """No test may read the agent logs of the machine it runs on: a test
    that passes only where real logs exist fails in CI. Tests that need
    logs point the sources at fixtures."""
    monkeypatch.setattr(sources, "DEFAULT_SOURCES", ())
    monkeypatch.setattr(doctor, "DEFAULT_SOURCES", ())


@pytest.fixture(autouse=True)
def _no_host_claude_state(monkeypatch, tmp_path_factory):
    """No test may read the Claude Code state file (its usage meter) of the
    machine it runs on. Tests that need one write it here."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path_factory.mktemp("claude")))


@pytest.fixture(autouse=True)
def _no_host_plans(monkeypatch, tmp_path_factory):
    """No test may read the subscription plans of the user it runs as."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("config")))


@pytest.fixture(autouse=True)
def _no_host_git_config(monkeypatch, tmp_path_factory):
    """A test's git repositories carry their own identity, never the host's."""
    empty = tmp_path_factory.mktemp("gitconfig") / "config"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def ledger_of_schema(tmp_path):
    """A function that makes an empty ledger as the tokencur of an older
    schema left it, and returns its path."""

    def make(version: int):
        path = tmp_path / "ledger.sqlite3"
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(ledger._V2_USAGE)
            conn.execute(ledger._V2_SUPERSEDED)
            for step in range(2, version):
                ledger._MIGRATIONS[step](conn)
        return path

    return make
