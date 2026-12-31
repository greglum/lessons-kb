"""Snapshot export and load tests, including hostile archive refusals."""

from __future__ import annotations

import contextlib
import fcntl
import gzip
import hashlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tarfile
from pathlib import Path

import pytest
from conftest import clean_env, damage, db_files, foreign_db, git, kb, lookalike

from lessons_kb import cli, home, index, schema, search, snapshot, sources

REPO = "Sample/Widget"
GLOBAL_RECS = [{"doc_id": "g1", "repo": "global", "kind": "note", "layer": "kb", "title": "Quartz guide",
                "body": "Always flush the quartz cache before compaction.", "citation": "cite g1"}]
REPO_RECS = [{"doc_id": "r1", "repo": REPO, "kind": "note", "layer": "kb", "title": "Turbine note",
              "body": "Check turbine alignment before merging.", "citation": "cite r1"}]


def _build_state(root: Path, with_repo: bool = True) -> Path:
    index.build(root / "global.db", todo=[sources.Source("fixture", "1", lambda: iter(GLOBAL_RECS))], shard="global")
    if with_repo:
        proj = root / "projects" / (home.slug_file(REPO.lower()) + ".db")
        proj.parent.mkdir(parents=True, exist_ok=True)
        index.build(proj, todo=[sources.Source("fixture", "1", lambda: iter(REPO_RECS))], shard=REPO.lower())
    return root


def _state_files(root: Path) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and not p.name.endswith(".lock")}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_archive(dest: Path, manifest: dict, members: list) -> Path:
    raw_manifest = json.dumps(manifest).encode("utf-8")
    with open(dest, "wb") as out, gzip.GzipFile(filename="", mode="wb", compresslevel=6, fileobj=out) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tf:
            mi = tarfile.TarInfo("manifest.json")
            mi.size = len(raw_manifest)
            tf.addfile(mi, io.BytesIO(raw_manifest))
            for name, data, kind, linkname in members:
                info = tarfile.TarInfo(name)
                info.type = kind
                info.linkname = linkname if kind == tarfile.SYMTYPE else ""
                info.size = 0 if kind == tarfile.SYMTYPE else len(data)
                tf.addfile(info, None if kind == tarfile.SYMTYPE else io.BytesIO(data))
    return dest


def test_round_trip_search_and_only(tmp_path):
    src = _build_state(tmp_path / "src")
    full = snapshot.export(tmp_path / "full.tar.gz", state=src)
    assert full["format"] == 1 and full["schema"] == schema.VERSION and full["bytes"] > 0
    with tarfile.open(tmp_path / "full.tar.gz", "r|gz") as tf:
        names = [m.name for m in tf]
    assert names[0] == "manifest.json" and "global.db" in names and "projects/sample__widget.db" in names
    dst = tmp_path / "dst"
    loaded = snapshot.load(tmp_path / "full.tar.gz", state=dst)
    assert set(loaded["loaded"]) == {"global.db", "projects/sample__widget.db"} and loaded["docs"] == 2
    with search.open_index(src / "global.db") as a, search.open_index(dst / "global.db") as b:
        assert [h["doc_id"] for h in search.ask(a, "quartz cache")["hits"]] == [
            h["doc_id"] for h in search.ask(b, "quartz cache")["hits"]]
    only_arc = snapshot.export(tmp_path / "only.tar.gz", state=src, only=["global"])
    assert [f["name"] for f in only_arc["files"]] == ["global.db"]


def test_snapshot_says_each_slow_step_and_ctrl_c_leaves_the_files_alone(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("KB_STATE", str(_build_state(tmp_path / "state", with_repo=False)))
    archive = tmp_path / "out" / "all.tar.gz"
    assert cli.main(["snapshot", "export", str(archive)]) == 0
    out, err = capsys.readouterr()
    assert err.splitlines() == ["global.db: copying", "global.db: checking", "global.db: compressing"]
    assert out == (f"Exported 1 file(s) ({archive.stat().st_size} bytes) to {archive}\n{snapshot.EVERY_PROJECT}\n"
                   f"{snapshot.SHARE_WARNING}\n")
    assert cli.main(["snapshot", "load", str(archive)]) == 0
    assert capsys.readouterr() == ("Loaded 1 file(s), skipped 0 (1 docs)\n", "global.db: reading\nglobal.db: checking\n")

    before = _state_files(tmp_path)

    def stop(*_):
        raise KeyboardInterrupt
    monkeypatch.setattr(snapshot, "_mark_loaded", stop)     # the loaded file is still beside the one it replaces
    monkeypatch.setattr(snapshot.os, "replace", stop)       # the archive is written, not yet in place
    for command, rest in (("load", ", but some index files may be replaced already."), ("export", ".")):
        try:
            assert cli.main(["snapshot", command, str(archive)]) == 130
        except KeyboardInterrupt:
            pytest.fail("a traceback for the user")
        assert capsys.readouterr().err.splitlines()[-1] == "kb: stopped. No file is left half written" + rest
    assert _state_files(tmp_path) == before


def test_export_of_a_project_without_an_index_fails_and_writes_nothing(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("KB_STATE", str(_build_state(tmp_path / "src")))
    dest = tmp_path / "only.tar.gz"
    assert cli.main(["snapshot", "export", str(dest), "--repo", REPO, "--repo", "other/missing"]) == 1
    said = capsys.readouterr().err
    assert "no index for other/missing" in said and "sample" not in said and not dest.exists()


def test_snapshot_help_lists_its_own_commands(capsys):
    with pytest.raises(SystemExit) as done:
        cli.main(["snapshot", "--help"])
    out = capsys.readouterr().out
    assert done.value.code == 0 and "export" in out and "load" in out


def test_export_with_open_wal_connections(tmp_path):
    src = _build_state(tmp_path / "src", with_repo=False)
    db = src / "global.db"
    reader, writer = sqlite3.connect(str(db), timeout=5), sqlite3.connect(str(db), timeout=5)
    reader.execute("BEGIN")
    reader.execute("SELECT count(*) FROM docs").fetchone()
    writer.execute("INSERT INTO meta VALUES('wal_committed', 'yes')")
    writer.commit()
    writer.execute("INSERT INTO meta VALUES('wal_uncommitted', 'no')")
    try:
        snapshot.export(tmp_path / "wal.tar.gz", state=src)
    finally:
        writer.rollback(); writer.close(); reader.close()
    dst = tmp_path / "dst"
    snapshot.load(tmp_path / "wal.tar.gz", state=dst)
    with contextlib.closing(sqlite3.connect(str(dst / "global.db"))) as conn:
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        assert meta.get("wal_committed") == "yes" and "wal_uncommitted" not in meta
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "delete"


def _base_manifest(db_bytes: bytes) -> dict:
    entry = {"name": "global.db", "bytes": len(db_bytes), "sha256": _sha(db_bytes), "docs": 1, "shard": "global"}
    return {"format": 1, "schema": schema.VERSION, "created_at": "2026-12-26T00:00:00+00:00", "files": [entry]}


@pytest.mark.parametrize("case", ["schema", "extra", "traversal", "symlink", "hash", "oversized", "limit"])
def test_hostile_archive_is_refused_and_leaves_target_unchanged(tmp_path, monkeypatch, case):
    src = _build_state(tmp_path / "src", with_repo=False)
    dst = _build_state(tmp_path / "dst", with_repo=False)
    raw = (src / "global.db").read_bytes()
    before = _state_files(dst)
    manifest = _base_manifest(raw)
    members = [("global.db", raw, tarfile.REGTYPE, "")]
    if case == "schema":
        manifest["schema"] = "999"
    elif case == "extra":
        members.append(("projects/extra__repo.db", raw, tarfile.REGTYPE, ""))
    elif case == "traversal":
        manifest["files"][0]["name"] = "../evil.db"
        members = [("../evil.db", raw, tarfile.REGTYPE, "")]
    elif case == "symlink":
        members = [("global.db", b"", tarfile.SYMTYPE, "/etc/passwd")]
    elif case == "hash":
        manifest["files"][0]["sha256"] = ("0" if manifest["files"][0]["sha256"][0] != "0" else "1") + manifest["files"][0]["sha256"][1:]
    elif case == "oversized":
        manifest["files"][0]["bytes"] = len(raw) - 1
    elif case == "limit":
        monkeypatch.setattr(snapshot, "MAX_FILE_BYTES", len(raw) - 1)
    arc = _write_archive(tmp_path / f"{case}.tar.gz", manifest, members)
    with pytest.raises(ValueError):
        snapshot.load(arc, state=dst)
    assert _state_files(dst) == before


@pytest.mark.parametrize("name", ["global.db", "projects/sample__widget.db"])
@pytest.mark.parametrize("pending", [False, True, "1"])
def test_a_snapshot_never_replaces_the_index_of_another_program(tmp_path, monkeypatch, capsys, name, pending):
    snapshot.export(tmp_path / "snap.tar.gz", state=_build_state(tmp_path / "src"))
    dst = tmp_path / "dst"
    if name != "global.db":
        _build_state(dst, with_repo=False)
    before, kept = foreign_db(dst / name, "other:2", pending), db_files(dst / "global.db")
    monkeypatch.setenv("KB_STATE", str(dst))
    for options in ([], ["--keep"] if name == "global.db" else []):
        assert cli.main(["snapshot", "load", str(tmp_path / "snap.tar.gz"), *options]) == 1
        assert "left alone" in capsys.readouterr().err
    assert db_files(dst / name) == before and db_files(dst / "global.db") == kept       # none of the files was replaced
    assert not list(dst.rglob("*.tmp"))


def test_a_snapshot_from_before_marks_were_numbered_still_loads(tmp_path):
    src = _build_state(tmp_path / "src", with_repo=False)
    with contextlib.closing(sqlite3.connect(src / "global.db")) as conn:
        conn.executescript("DROP TABLE lesson_marks; " + schema.OLD_MARKS)
    snapshot.export(tmp_path / "old.tar.gz", state=src)
    assert snapshot.load(tmp_path / "old.tar.gz", state=tmp_path / "dst")["loaded"] == ["global.db"]


def test_replace_false_skips_existing_files(tmp_path):
    src = _build_state(tmp_path / "src")
    snapshot.export(tmp_path / "snap.tar.gz", state=src)
    dst = tmp_path / "dst"
    other = [{"doc_id": "keep", "repo": "global", "kind": "note", "layer": "kb", "title": "Kept",
              "body": "Original global database stays untouched.", "citation": "cite keep"}]
    index.build(dst / "global.db", todo=[sources.Source("keep", "1", lambda: iter(other))], shard="global")
    orig = (dst / "global.db").read_bytes()
    res = snapshot.load(tmp_path / "snap.tar.gz", state=dst, replace=False)
    assert res["skipped"] == ["global.db"] and res["loaded"] == ["projects/sample__widget.db"]
    assert (dst / "global.db").read_bytes() == orig


@pytest.mark.parametrize("change", [
    "CREATE TRIGGER t AFTER INSERT ON meta BEGIN DELETE FROM docs; END",
    "DROP VIEW v_closed_prs; CREATE VIEW v_closed_prs AS SELECT * FROM docs",
    "DROP TABLE meta; CREATE VIEW meta AS SELECT 'schema' AS key, '%s' AS value" % schema.VERSION,
    "ALTER TABLE doc_paths ADD COLUMN made TEXT GENERATED ALWAYS AS (upper(path)) VIRTUAL",
    "DROP TABLE lesson_marks",
])
def test_a_database_that_is_not_exactly_our_index_is_refused(tmp_path, change):
    src = _build_state(tmp_path / "src", with_repo=False)
    dst = _build_state(tmp_path / "dst", with_repo=False)
    conn = sqlite3.connect(src / "global.db")
    conn.executescript(change)
    conn.execute("PRAGMA journal_mode=DELETE")      # as an exported file is: one file, readable without a side file
    conn.close()
    raw = (src / "global.db").read_bytes()
    before = _state_files(dst)
    arc = _write_archive(tmp_path / "odd.tar.gz", _base_manifest(raw), [("global.db", raw, tarfile.REGTYPE, "")])
    with pytest.raises(ValueError, match="not an index of this version"):
        snapshot.load(arc, state=dst)
    assert _state_files(dst) == before


def test_an_empty_database_is_refused(tmp_path):
    dst = _build_state(tmp_path / "dst", with_repo=False)
    sqlite3.connect(tmp_path / "empty.db").close()
    raw = (tmp_path / "empty.db").read_bytes()
    before = _state_files(dst)
    arc = _write_archive(tmp_path / "empty.tar.gz", _base_manifest(raw), [("global.db", raw, tarfile.REGTYPE, "")])
    with pytest.raises(ValueError):
        snapshot.load(arc, state=dst)
    assert _state_files(dst) == before


@pytest.mark.parametrize("project_built_here", [False, True])
def test_a_background_refresh_does_not_erase_a_loaded_snapshot(tmp_path, monkeypatch, project_built_here):
    src = _build_state(tmp_path / "src")
    for db in (src / "global.db", src / "projects/sample__widget.db"):
        with contextlib.closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE meta SET value='2020-01-01T00:00:00+00:00' WHERE key='built_at'")
    snapshot.export(tmp_path / "snap.tar.gz", state=src)
    monkeypatch.setenv("KB_STATE", str(tmp_path / "dst"))       # and a knowledge home that holds nothing
    monkeypatch.setenv("KB_REFRESH_MINUTES", "1")
    snapshot.load(tmp_path / "snap.tar.gz")
    if project_built_here:      # its refresh also covers the global file, which is still the loaded one
        with contextlib.closing(sqlite3.connect(home.index_path(REPO))) as conn, conn:
            conn.execute("DELETE FROM meta WHERE key='snapshot_loaded'")
    started, real = [], subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: started.append(real(*a, **kw)) or started[-1])
    assert cli.main(["ask", "turbine alignment", "--repo", REPO]) == 0
    assert [one.wait(timeout=60) for one in started] == [0] * project_built_here
    assert cli.main(["ask", "quartz cache", "--repo", "all"]) == 0
    assert [one.wait(timeout=60) for one in started] == [0] * project_built_here
    with search.open_index() as conn:
        assert search.ask(conn, "quartz cache")["hits"][0]["doc_id"] == "g1"
    assert cli.main(["build", "--quiet"]) == 0          # asked for by the user: the index follows the files here
    assert index._status_one(home.index_path())["docs"] == 0
    assert not index._from_snapshot(home.index_path())


@pytest.mark.parametrize("state", ["loaded", "locked", "unreadable"])
def test_a_background_refresh_leaves_a_file_alone_unless_it_was_built_here(tmp_path, monkeypatch, state):
    monkeypatch.setenv("KB_STATE", str(tmp_path / "state"))
    _build_state(tmp_path / "state")
    (tmp_path / "state/projects.json").write_text("{}", encoding="utf-8")       # so the project file is unlisted
    files = [home.index_path(), home.index_path(REPO)]
    for db in files:
        if state == "loaded":
            snapshot._mark_loaded(db)
        elif state == "unreadable":
            damage(db)
    before = [db.read_bytes() for db in files]
    with monkeypatch.context() as patch:
        if state == "locked":
            def locked(*_args, **_kw):
                raise sqlite3.OperationalError("database is locked")
            patch.setattr(search, "read_only", locked)
        assert index.build_all(background=True)["shards"] == {"global": {"snapshot": True}}
    assert [db.read_bytes() for db in files] == before
    assert index.build_all()["shards"]["global"]["docs"] == 0       # asked for by the user: rebuilt, and pruned
    assert files[1].exists() == (state == "unreadable")         # a damaged one is never removed


def test_a_background_refresh_removes_an_unlisted_file_that_was_built_here(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_STATE", str(tmp_path / "state"))
    _build_state(tmp_path / "state")
    (tmp_path / "state/projects.json").write_text("{}", encoding="utf-8")
    index.build_all(background=True)
    assert not home.index_path(REPO).exists()


def test_export_only_distinguishes_repo_ending_with_dot_db(tmp_path):
    src = tmp_path / "src"
    index.build(src / "global.db", todo=[], shard="global")
    foo_docs = [{"doc_id": "f1", "repo": "org/foo", "kind": "note", "layer": "kb",
                 "title": "Foo", "body": "Only foo.", "citation": "cite foo"}]
    foodb_docs = [{"doc_id": "fd1", "repo": "org/foo.db", "kind": "note", "layer": "kb",
                   "title": "FooDB", "body": "Only foo.db.", "citation": "cite foodb"}]
    index.build(src / "projects" / (home.slug_file("org/foo") + ".db"),
                todo=[sources.Source("f", "1", lambda: iter(foo_docs))], shard="org/foo")
    with pytest.raises(FileNotFoundError, match="org/foo\\.db"):
        snapshot.export(tmp_path / "missing.tar.gz", state=src, only=["org/foo.db"])
    index.build(src / "projects" / (home.slug_file("org/foo.db") + ".db"),
                todo=[sources.Source("fd", "1", lambda: iter(foodb_docs))], shard="org/foo.db")
    out = snapshot.export(tmp_path / "foodb.tar.gz", state=src, only=["org/foo.db"])
    assert sorted(entry["name"] for entry in out["files"]) == ["projects/org__foo.db.db"]
    out_foo = snapshot.export(tmp_path / "foo.tar.gz", state=src, only=["org/foo"])
    assert sorted(entry["name"] for entry in out_foo["files"]) == ["projects/org__foo.db"]


# ---------- one project alone ----------

SHARED, PRIVATE = "acme/shared", "acme/private"
SECRETS = ("zebranote", "zebralesson", "zebrarule", "zebrareason", "zebrarecord", "zebrafile", "zebraloose", "zebraauthor", "77001", "77002",
           "zebraref", PRIVATE, "acme__private")
WANTED = ("quokkanote", "quokkalesson", "quokkarule", "quokkarecord", "quokkafile", "commonlesson", "commonnote", "commonrule", "55001")


def _two_projects(tmp_path) -> dict:
    """Two projects in one home, each with every kind of record, and marks of both on one lesson that they share."""
    env = clean_env(tmp_path / "from")
    rules, records = tmp_path / "from/home/kb/rules", tmp_path / "from/home/kb/records"
    rules.mkdir(parents=True)
    records.mkdir()

    def run(*args, **more):
        done = kb(env, *args, **more)
        assert done.returncode == 0, done.stderr
        return done
    for n, (repo, word) in enumerate(((SHARED, "quokka"), (PRIVATE, "zebra"), ("global", "common"))):
        scope = ["--repo", repo]
        run("add", "note", "--title", f"About {word}", *scope, "-", stdin=f"The {word}note says something.\n")
        run("add", "lesson", "--title", f"Lesson {word}", *scope, "-", stdin=f"The {word}lesson says something.\n")
        rule = {"id": f"{word}rule", "title": f"Closed {word}", "pr_number": (55001, 77001, 5)[n], "reason": f"{word}reason", "path": f"{word}file"}
        (rules / f"{home.slug_file(repo)}.json").write_text(json.dumps({"repo": repo, "antipatterns": [rule]}))
        if repo != "global":
            clone = tmp_path / word
            clone.mkdir()
            git(clone, "init", "-q", "-b", "main")
            (clone / f"{word}file.py").write_text("x\n")
            git(clone, "add", ".")
            git(clone, "commit", "-q", "-m", "add")
            run("init", clone, *scope)
    lines = [{"doc_id": f"{word}{repo}", "repo": repo, "title": f"{word}record", "body": "Imported.", "author": f"{word}author", "paths": [f"{word}file.py"]}
             for repo, word in ((SHARED, "quokka"), (PRIVATE, "zebra"))]
    (records / "both.jsonl").write_text("".join(json.dumps(one) + "\n" for one in lines))
    (records / "zebrafile.jsonl").write_text(json.dumps({"doc_id": "loose", "title": "zebraloose", "body": "Names no project.", "pr_number": 77002}) + "\n")
    for lesson, ref in ((1, f"{SHARED}#55001"), (1, "#55001"), (1, ""), (1, f"{PRIVATE}#77001"), (2, f"{PRIVATE}#77001"), (2, "#77001"),
                        (3, f"https://github.com/{SHARED.upper()}/pull/55001"), (3, f"{PRIVATE}#77002"), (3, "#77002"), (3, ""),
                        (3, f"{SHARED}#55001 zebraref"), (3, f"https://github.com/{PRIVATE}/pull/77002")):
        run("mark", lesson, "caught", "--pr", ref)
    run("build")
    return env


def _everything_in(archive: Path) -> bytes:
    """The archive as it is, and all it holds: the names, the manifest and every database byte for byte."""
    raw = archive.read_bytes()
    return (raw + gzip.decompress(raw)).lower()


def test_an_archive_of_one_project_holds_nothing_of_another(tmp_path):
    env, archive, all_of_it = _two_projects(tmp_path), tmp_path / "one.tar.gz", tmp_path / "all.tar.gz"
    done = kb(env, "snapshot", "export", archive, "--repo", "ACME/Shared")
    assert done.returncode == 0, done.stderr
    assert f"Only {SHARED} and shared" in done.stdout and snapshot.SHARE_WARNING in done.stdout and "zebra" not in done.stdout
    assert kb(env, "snapshot", "export", all_of_it).returncode == 0
    full, held = _everything_in(all_of_it), _everything_in(archive)
    assert [word for word in (*SECRETS, *WANTED) if word.encode() not in full] == []         # this search does find them
    assert [word for word in SECRETS if word.encode() in held] == []
    assert [word for word in WANTED if word.encode() not in held] == []
    with tarfile.open(archive) as tf:
        assert tf.getnames() == ["manifest.json", "projects/acme__shared.db"]

    to = clean_env(tmp_path / "to")
    assert kb(to, "snapshot", "load", archive).returncode == 0
    db = tmp_path / "to/state/projects/acme__shared.db"
    loaded = b"".join(db_files(db).values()).lower()
    assert [word for word in SECRETS if word.encode() in loaded] == []
    with contextlib.closing(sqlite3.connect(db)) as conn:
        dumped = "\n".join(repr(row) for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')").fetchall()
                           for row in conn.execute(f'SELECT * FROM "{name}"')).lower()
        assert [word for word in SECRETS if word in dumped] == []
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert sorted(conn.execute("SELECT lesson_id, pr_ref FROM lesson_marks")) == [
            (1, ""), (1, "#55001"), (1, f"{SHARED}#55001"), (3, f"https://github.com/{SHARED.upper()}/pull/55001")]
        assert conn.execute("SELECT count(*) FROM source WHERE note <> '' OR fingerprint <> ''").fetchone() == (0,)
    for word in ("quokkanote", "commonlesson"):
        assert kb(to, "ask", word, "--repo", SHARED).returncode == 0
    assert kb(to, "ask", "zebranote", "--repo", SHARED).returncode == 3
    # where the sources are, the next build makes a full index of it again
    kb(env, "snapshot", "load", archive)
    assert kb(env, "build", "--quiet").returncode == 0
    with contextlib.closing(sqlite3.connect(tmp_path / "from/state/projects/acme__shared.db")) as conn:
        assert conn.execute("SELECT count(*) FROM lesson_marks").fetchone() == (12,)
        assert conn.execute("SELECT count(*) FROM docs WHERE title='zebraloose'").fetchone() == (1,)


def test_what_an_export_of_projects_refuses(tmp_path, monkeypatch, capsys):
    src = _build_state(tmp_path / "src")
    monkeypatch.setenv("KB_STATE", str(src))
    dest = tmp_path / "x.tar.gz"
    for repos, says in (([REPO, "global"], "holds the records of every project"), ([" "], "--repo is empty")):
        assert cli.main(["snapshot", "export", str(dest), *(part for repo in repos for part in ("--repo", repo))]) == 1
        assert says in capsys.readouterr().err
    index.build(src / "projects/a__b__c.db", todo=[], shard="a/b__c")       # a__b/c has the same file name
    assert cli.main(["snapshot", "export", str(dest), "--repo", "a__b/c"]) == 1
    assert "is the index of \u00aba/b__c\u00bb, not of a__b/c" in capsys.readouterr().err and not dest.exists()
    assert cli.main(["snapshot", "export", str(dest), "--repo", "Global"]) == 0
    assert snapshot.EVERY_PROJECT in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["snapshot", "export", "--help"])
    assert "Share it only with people" in " ".join(capsys.readouterr().out.split())


# ---------- what a snapshot replaces ----------

@pytest.mark.parametrize("name", ["global.db", "projects/sample__widget.db"])
@pytest.mark.parametrize("case", ["our tables and one more", "text"])       # test_core.py has the rest
def test_a_snapshot_never_replaces_a_file_that_only_looks_like_ours(tmp_path, name, case):
    snapshot.export(tmp_path / "snap.tar.gz", state=_build_state(tmp_path / "src"))
    dst = tmp_path / "dst"
    if name != "global.db":
        _build_state(dst, with_repo=False)
    lookalike(dst / name, case)
    before = _state_files(dst)
    with pytest.raises(home.Problem, match="left alone"):
        snapshot.load(tmp_path / "snap.tar.gz", state=dst)
    assert _state_files(dst) == before


def _with_pending_row(root: Path) -> Path:
    """An index whose last change waits in the log beside it, as after a build that was killed."""
    live = _build_state(root.with_name("live"))
    shutil.copytree(live, root)
    with contextlib.closing(sqlite3.connect(live / "global.db")) as conn:
        conn.execute("INSERT INTO meta VALUES('pending', 'yes')")
        conn.commit()
        for suffix in ("", "-wal", "-shm"):
            shutil.copyfile(f"{live / 'global.db'}{suffix}", f"{root / 'global.db'}{suffix}")
    assert (root / "global.db-wal").stat().st_size > 0
    return root


def _pending(db: Path) -> list:
    with contextlib.closing(sqlite3.connect(db)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return conn.execute("SELECT value FROM meta WHERE key='pending'").fetchall()


def test_a_log_beside_the_old_file_never_gets_into_the_new_one(tmp_path):
    snapshot.export(tmp_path / "snap.tar.gz", state=_build_state(tmp_path / "src"))
    dst = _with_pending_row(tmp_path / "dst")
    assert len(snapshot.load(tmp_path / "snap.tar.gz", state=dst)["loaded"]) == 2
    assert [p.name for p in dst.glob("global.db-*")] == []
    assert _pending(dst / "global.db") == [] and index._from_snapshot(dst / "global.db")


@pytest.mark.parametrize("trouble", ["reader", "writer", "build", "side file"])
def test_a_file_in_use_stops_the_load_before_anything_is_replaced(tmp_path, monkeypatch, trouble):
    monkeypatch.setattr(snapshot, "BUSY_SECONDS", 0.1)
    snapshot.export(tmp_path / "snap.tar.gz", state=_build_state(tmp_path / "src"))
    dst = _with_pending_row(tmp_path / "dst")
    project = dst / "projects/sample__widget.db"
    held = project if trouble in ("writer", "build") else dst / "global.db"         # the second file, or the first
    with contextlib.closing(sqlite3.connect(held, isolation_level=None)) as other, open(f"{held}.lock", "a") as lock:
        if trouble == "reader":
            other.execute("BEGIN")
            other.execute("SELECT count(*) FROM docs").fetchone()
        elif trouble == "writer":
            other.execute("BEGIN IMMEDIATE")
        elif trouble == "build":
            fcntl.flock(lock, fcntl.LOCK_EX)
        else:
            real = os.unlink

            def denied(path, *args, **kwargs):
                if str(path).endswith("global.db-wal"):
                    raise PermissionError(13, "no", str(path))
                return real(path, *args, **kwargs)
            monkeypatch.setattr(os, "unlink", denied)
        with pytest.raises((RuntimeError, PermissionError)):
            snapshot.load(tmp_path / "snap.tar.gz", state=dst)
    assert _pending(dst / "global.db") == [("yes",)] and not list(dst.rglob("*.tmp"))
    assert not index._from_snapshot(dst / "global.db") and not index._from_snapshot(project)


def test_a_damaged_index_is_set_aside_with_its_log_when_a_snapshot_takes_its_place(tmp_path):
    snapshot.export(tmp_path / "snap.tar.gz", state=_build_state(tmp_path / "src"))
    dst = _build_state(tmp_path / "dst")
    raw = damage(dst / "global.db")
    (dst / "global.db-wal").write_bytes(b"what the log still held")
    snapshot.load(tmp_path / "snap.tar.gz", state=dst)
    assert (dst / "global.db.corrupt").read_bytes() == raw and (dst / "global.db.corrupt-wal").read_bytes() == b"what the log still held"
    assert _pending(dst / "global.db") == []


@pytest.mark.parametrize("pragma", ["user_version=7", "application_id=42"])
def test_snapshot_export_and_load_reject_databases_claimed_by_header_pragmas(tmp_path, pragma):
    src = _build_state(tmp_path / "src")
    with contextlib.closing(sqlite3.connect(src / "global.db")) as conn:
        conn.execute(f"PRAGMA {pragma}")
        conn.commit()
    with pytest.raises(ValueError, match="application_id or user_version"):
        snapshot.export(tmp_path / "bad-export.tar.gz", state=src)

    # Also prove an incoming archive tampered to set the header pragma is refused by load.
    good = tmp_path / "good.tar.gz"
    snapshot.export(good, state=_build_state(tmp_path / "clean"))
    tampered = tmp_path / "tampered.tar.gz"
    extracted = tmp_path / "extracted"
    with tarfile.open(good, "r:gz") as tf:
        tf.extractall(extracted)
    gdb = extracted / "global.db"
    with contextlib.closing(sqlite3.connect(gdb)) as conn:
        conn.execute(f"PRAGMA {pragma}")
        conn.commit()
    manifest = json.loads((extracted / snapshot.MANIFEST_NAME).read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        if entry["name"] == "global.db":
            entry["bytes"] = gdb.stat().st_size
            entry["sha256"] = hashlib.sha256(gdb.read_bytes()).hexdigest()
    (extracted / snapshot.MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    with tarfile.open(tampered, "w:gz") as tf:
        for rel in [snapshot.MANIFEST_NAME] + [e["name"] for e in manifest["files"]]:
            tf.add(extracted / rel, arcname=rel)
    dst = tmp_path / "dst"
    with pytest.raises(ValueError, match="application_id or user_version"):
        snapshot.load(tampered, state=dst)
    assert not dst.exists() or list(dst.rglob("*.db")) == []
