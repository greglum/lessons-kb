"""Tests for lessons_kb.home `kb init`: saving a project never loses the ones already saved."""

from __future__ import annotations

import concurrent.futures
import fcntl
import json
import os
import stat
import threading
import time
from pathlib import Path

import pytest
from conftest import git

from lessons_kb import cli, home


def test_the_default_folders_and_a_home_that_stands_alone(tmp_path, monkeypatch):
    for name in ("KB_STATE", "KB_HOME"):
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path))
    assert home.home() == tmp_path / ".local/share/lessons-kb" and home.state() == tmp_path / ".local/state/lessons-kb"
    monkeypatch.setenv("KB_HOME", str(tmp_path / "work"))
    assert home.home() == tmp_path / "work" and home.state() == tmp_path / "work/state/kb"
    monkeypatch.setenv("KB_STATE", str(tmp_path / "elsewhere"))
    assert home.state() == tmp_path / "elsewhere"


def _isolate_state(monkeypatch, tmp_path: Path) -> Path:
    state = tmp_path / "state"
    monkeypatch.setenv("KB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("KB_STATE", str(state))
    return state


@pytest.mark.parametrize("raw", [b"{broken", b"[]", b"", b"\xff\xfe"])
def test_register_refuses_malformed_or_non_object_registry(tmp_path, monkeypatch, capsys, raw):
    state = _isolate_state(monkeypatch, tmp_path)
    state.mkdir(parents=True)
    reg = state / "projects.json"
    reg.write_bytes(raw)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")

    with pytest.raises(cli.Problem):
        home.register("sample/widget", checkout, "main")
    assert reg.read_bytes() == raw

    rc = cli.main(["init", str(checkout), "--repo", "sample/widget"])
    err = capsys.readouterr().err
    assert rc == 1 and "kb:" in err
    assert reg.read_bytes() == raw


def test_register_refuses_unreadable_registry(tmp_path, monkeypatch, capsys):
    state = _isolate_state(monkeypatch, tmp_path)
    state.mkdir(parents=True)
    reg = state / "projects.json"
    original = json.dumps({"existing/repo": {"checkout": "/tmp/existing", "branch": "main"}}) + "\n"
    reg.write_text(original, encoding="utf-8")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")

    os.chmod(reg, 0o000)
    try:
        if os.access(reg, os.R_OK):
            pytest.skip("running with privileges that bypass chmod 000")
        with pytest.raises(cli.Problem):
            home.register("sample/widget", checkout, "main")
        rc = cli.main(["init", str(checkout), "--repo", "sample/widget"])
        assert rc == 1 and "kb:" in capsys.readouterr().err
    finally:
        os.chmod(reg, 0o644)
    assert reg.read_text(encoding="utf-8") == original


def test_register_refuses_dangling_symlink_and_leaves_link_intact(tmp_path, monkeypatch, capsys):
    state = _isolate_state(monkeypatch, tmp_path)
    state.mkdir(parents=True)
    target = tmp_path / "disconnected" / "projects.json"
    reg = state / "projects.json"
    reg.symlink_to(target)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git(checkout, "init", "-q")

    with pytest.raises(cli.Problem):
        home.register("demo/widget", checkout, "main")
    rc = cli.main(["init", str(checkout), "--repo", "demo/widget"])
    assert rc == 1 and "kb:" in capsys.readouterr().err
    assert reg.is_symlink() and os.readlink(reg) == str(target)


def test_register_initializes_missing_file_and_preserves_existing(tmp_path, monkeypatch):
    state = _isolate_state(monkeypatch, tmp_path)
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()

    saved = home.register("org/one", a, "main")
    assert saved == state / "projects.json"
    home.register("org/two", b, "develop")
    data = json.loads(saved.read_text(encoding="utf-8"))
    assert data == {
        "org/one": {"checkout": str(a), "branch": "main"},
        "org/two": {"checkout": str(b), "branch": "develop"},
    }


def test_register_waits_for_sidecar_lock_and_uses_private_temp(tmp_path, monkeypatch):
    state = _isolate_state(monkeypatch, tmp_path)
    state.mkdir(parents=True)
    untouched = state / "projects.tmp"
    untouched.write_text("do not clobber", encoding="utf-8")

    lock_path = (state / "projects.json").resolve().with_name("projects.json.lock")
    observed_modes = []
    real_replace = os.replace

    def spy_replace(src, dst):
        observed_modes.append((Path(src).parent.resolve(), stat.S_IMODE(os.stat(src).st_mode)))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        with open(lock_path, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            fut = pool.submit(home.register, "org/locked", tmp_path / "locked", "main")
            time.sleep(0.15)
            assert not fut.done(), "home.register() did not wait for projects.json.lock"
            fcntl.flock(held, fcntl.LOCK_UN)
        fut.result(timeout=5)
    assert untouched.read_text(encoding="utf-8") == "do not clobber"
    assert observed_modes == [(state.resolve(), 0o600)]


def test_register_concurrent_writers_keep_all_entries(tmp_path, monkeypatch):
    state = _isolate_state(monkeypatch, tmp_path)
    n = 8
    barrier = threading.Barrier(n)

    def worker(i: int):
        barrier.wait(timeout=5)
        home.register(f"org/repo-{i}", tmp_path / f"repo-{i}", f"branch-{i}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=n) as pool:
        futures = [pool.submit(worker, i) for i in range(n)]
        for fut in futures:
            fut.result(timeout=10)
    data = json.loads((state / "projects.json").read_text(encoding="utf-8"))
    assert set(data) == {f"org/repo-{i}" for i in range(n)}
    assert not [p for p in state.iterdir() if p.name.endswith(".tmp")]


def test_repo_of_falls_back_to_registered_checkout_without_remote(tmp_path, monkeypatch):
    _isolate_state(monkeypatch, tmp_path)
    checkout = tmp_path / "local-ledger"
    nested = checkout / "src" / "ledger"
    nested.mkdir(parents=True)
    home.register("acme/ledger", checkout, "main")
    assert home.repo_of(checkout) == "acme/ledger"
    assert home.repo_of(nested) == "acme/ledger"
    assert home.repo_of(tmp_path / "unrelated") == ""


def test_the_registered_name_wins_over_a_remote_but_not_for_a_repository_inside(tmp_path, monkeypatch):
    _isolate_state(monkeypatch, tmp_path)
    checkout, inner, linked = tmp_path / "work", tmp_path / "work/vendor/lib", tmp_path / "linked"
    for folder, name in ((checkout, "me/fork"), (inner, "other/lib")):
        folder.mkdir(parents=True)
        git(folder, "init", "-q")
        git(folder, "remote", "add", "origin", f"https://example.test/{name}.git")
        git(folder, "commit", "-q", "--allow-empty", "-m", "base")
    git(checkout, "worktree", "add", "-q", "--detach", str(linked))
    assert cli.main(["init", str(checkout)]) == 0 and home.repo_of(checkout) == "me/fork"
    assert cli.main(["init", str(checkout), "--repo", "custom/name"]) == 0
    assert set(home.projects()) == {"me/fork", "custom/name"}
    assert home.repo_of(checkout / "vendor") == home.repo_of(linked) == "custom/name"
    assert home.repo_of(inner) == "other/lib"


def test_a_repository_without_a_remote_inside_a_registered_one_is_not_that_project(tmp_path, monkeypatch, capsys):
    _isolate_state(monkeypatch, tmp_path)
    parent, inner = tmp_path / "work", tmp_path / "work/tools/inner"
    (inner / "src").mkdir(parents=True)
    git(parent, "init", "-q")
    git(inner, "init", "-q")
    assert cli.main(["init", str(parent), "--repo", "acme/parent"]) == 0
    before = home.projects()
    assert home.repo_of(inner.parent) == "acme/parent"
    assert home.repo_of(inner) == home.repo_of(inner / "src") == ""
    assert cli.main(["init", str(inner)]) == 1
    assert "pass --repo owner/name" in capsys.readouterr().err
    assert home.projects() == before


def test_init_registers_the_top_of_a_real_repository_only(tmp_path, monkeypatch, capsys):
    state = _isolate_state(monkeypatch, tmp_path)
    (tmp_path / "plain").mkdir()
    for folder, said in (("missing", "is not a folder"), ("plain", "not inside a git repository")):
        assert cli.main(["init", str(tmp_path / folder), "--repo", "a/b"]) == 1
        assert said in capsys.readouterr().err
    assert not (state / "projects.json").exists()
    below = tmp_path / "work/src"
    below.mkdir(parents=True)
    git(tmp_path / "work", "init", "-q")
    assert cli.main(["init", str(below), "--repo", "a/b"]) == 0
    assert home.projects()["a/b"]["checkout"] == (tmp_path / "work").resolve()
