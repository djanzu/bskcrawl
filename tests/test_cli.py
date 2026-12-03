from __future__ import annotations

import pytest

from bskcrawl import cli
from bskcrawl.cli import RunLock, main

from .test_crawler import FakeClient, item


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """Point db/root at tmp dirs and fake out the HTTP client."""
    db_file = tmp_path / "data" / "bsk.db"
    root = tmp_path / "downloads"
    fake = FakeClient([[]])

    monkeypatch.setattr(
        cli, "_make_client", lambda cfg: fake, raising=True
    )
    argv = [
        "--db", str(db_file),
        "--root", str(root),
    ]

    def run(*args):
        return main(argv + list(args))

    run.__self__ = fake  # expose for assertions
    return run, fake, db_file, root


def test_add_list_remove_roundtrip(cli_env):
    run, fake, db_file, _root = cli_env
    fake.get_profile = lambda actor: {"did": f"did:plc:{actor[:6]}", "handle": actor}

    assert run("add", "Alice.test") == 0
    assert run("list") == 0
    assert run("remove", "alice.test") == 0
    assert run("remove", "alice.test") == 1  # not registered anymore


def test_add_failure_returns_1(cli_env):
    run, fake, _db, _root = cli_env

    def get_profile(actor):
        raise RuntimeError("no such actor")

    fake.get_profile = get_profile
    assert run("add", "ghost.test") == 1


def test_run_downloads_and_reports(cli_env, capsys):
    run, fake, _db, root = cli_env
    fake.get_profile = lambda actor: {"did": "did:plc:a1", "handle": actor}
    assert run("add", "alice.test") == 0

    fake.pages = [[item("at://did/p1", images=2)]]
    assert run("run") == 0
    files = list((root / "alice.test").iterdir())
    assert len(files) == 2

    # second run: nothing new
    fake.downloads.clear()
    assert run("run") == 0
    assert fake.downloads == []


def test_run_with_errors_exits_1(cli_env):
    run, fake, _db, _root = cli_env
    fake.get_profile = lambda actor: {"did": "did:plc:a1", "handle": actor}
    run("add", "alice.test")
    fake.pages = [[item("at://did/p1", images=1)]]
    fake.fail_urls = {"https://cdn.test/fat://did/p1-0"}
    assert run("run") == 1
    # fix the failure: next run completes
    fake.fail_urls = set()
    assert run("run") == 0


def test_run_unregistered_handle_exits_2(cli_env):
    run, _fake, _db, _root = cli_env
    assert run("run", "nobody.test") == 2


def test_reset_forgets_progress(cli_env):
    run, fake, db_file, root = cli_env
    fake.get_profile = lambda actor: {"did": "did:plc:a1", "handle": actor}
    run("add", "alice.test")
    fake.pages = [[item("at://did/p1", images=1)]]
    run("run")
    assert run("reset", "alice.test") == 0
    fake.downloads.clear()
    assert run("run") == 0
    assert len(fake.downloads) == 1  # re-downloaded after reset


def test_no_command_prints_help():
    # main() with no subcommand prints help and returns 2
    assert main(["--db", "/tmp/does-not-matter.db"]) == 2


def test_run_lock_prevents_overlap(tmp_path):
    lock1 = RunLock(tmp_path / "a.db")
    lock2 = RunLock(tmp_path / "a.db")
    lock1.acquire()
    with pytest.raises(cli.AlreadyLocked):
        lock2.acquire()
    lock1.release()
    lock2.acquire()
    lock2.release()
