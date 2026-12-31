"""A made-up package built on this one: every seam of `ext.Extension`, used without replacing any function of ours."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import subprocess
import sys

import pytest
from conftest import META, PRECIOUS, SRC, db_files, foreign_db, git

from lessons_kb import (
    cli,
    ext,
    home,
    index,
    mcp,
    rules,
    schema,
    search,
    snapshot,
    sources,
    store,
)

REPO, OTHER = "Sample/Widget", "sample/gadget"


class Tickets:
    """A tracker that keeps one JSON file per project in <home>/tickets, and a list of closed ones beside them."""

    def __init__(self, tmp):
        self.home, self.state, self.store = tmp / "ext-home", tmp / "ext-state", tmp / "ext-home/tickets"
        self.closed, self.seed = self.home / "closed.json", tmp / "seed-rules"
        self.contexts, self.removed, self.checkouts = [], [], {}
        self.store.mkdir(parents=True)
        self.seed.mkdir()
        self.closed.write_text("[]")
        self.ext = ext.Extension(
            resolve_home=lambda: self.home, resolve_state=lambda: self.state, extra_rule_dirs=lambda: [self.seed],
            note_sources=self.notes, discover_projects=self.discover, find_checkout=self.checkouts.get,
            resolve_repo_fallback=lambda folder: REPO if folder.name == "nameless" else None,
            build_context=self.context, validate_build_inputs=lambda ctx: [] if self.store.is_dir() else ["no ticket store"],
            extra_shared_sources=lambda ctx: [sources.Source("motto", "1", lambda: iter([self.record("motto", "global", "Basalt motto")]))],
            extra_project_sources=self.tickets, derived_fingerprint=self.derived, on_source_written=self.written,
            on_source_removed=self.gone, should_retain_source=lambda repo, name, error, ctx: not self.store.is_dir(),
            should_retain_shard=lambda repo, path, ctx: not self.store.is_dir(),
            schema_version="myext:6", compatible_upgrade_versions=("myext:5",),
            extra_ddl=(("CREATE TABLE IF NOT EXISTS tickets (repo TEXT NOT NULL, number INTEGER NOT NULL, path TEXT NOT NULL, "
                       "closed INTEGER NOT NULL, PRIMARY KEY (repo, number))"), "CREATE TABLE IF NOT EXISTS hidden (x)"),
            closed_prs_view_sql=schema.CLOSED_PRS + "\nUNION ALL SELECT 'ticket:' || number, repo, number, '', '', 'Ticket', '', '', '', "
                                                    "'ticket' FROM tickets WHERE closed",
            closed_pr_touches=lambda conn, repo, number, path: bool(conn.execute(
                "SELECT 1 FROM tickets WHERE repo=? AND number=? AND path=?", (repo, number, path)).fetchone()),
            extra_views=("CREATE VIEW v_busy AS SELECT repo, count(*) AS n FROM tickets GROUP BY repo",),
            allowed_sql_tables=frozenset({"tickets"}), allowed_sql_views=frozenset({"v_busy"}),
            blocking_verdicts=frozenset({"NEEDS-WORK"}),
            extra_trends=lambda conn, repo, days: [{"line": f"{n} tickets", "n": n} for n, in conn.execute(
                "SELECT n FROM v_busy WHERE repo=?", (repo,))],
            unindexed_notice=lambda repo, folder: f"Ask the {repo} desk.",
            refresh_argv=lambda repo: cli.refresh_command(repo, "my_tickets", [self.home, SRC]))

    @staticmethod
    def record(name, repo, title, **more):
        return dict({"doc_id": name, "repo": repo, "kind": "note", "title": title, "body": f"{title} in plain words."}, **more)

    def context(self):
        self.contexts.append({"closed": None})
        return self.contexts[-1]

    def notes(self, folder, projects):
        self.listed = folder, sorted(projects)
        found = sources.note_source("home", folder / "kb", free=(("notes", "note"), ("people", "person")),
                                    skip=lambda path: path.name.startswith("_"))
        return [found] if found else []

    def discover(self, registered):
        found = {p.stem.replace("__", "/"): {"checkout": None, "branch": ""} for p in self.store.glob("*.json")}
        return {**found, **registered}

    def path(self, repo):
        return self.store / (home.slug_file(repo) + ".json")

    def write(self, repo, *tickets):
        self.path(repo).write_text(json.dumps([{"number": n, "path": path} for n, path in tickets]))

    def tickets(self, repo, ctx):
        path = self.path(repo)
        if not path.exists():
            return []

        def read():
            for one in json.loads(path.read_text()):
                yield self.record(f"ticket:{repo}:{one['number']}", repo, f"Ticket {one['number']} quartz", kind="bot_review",
                                  pr_number=one["number"], verdict="NEEDS-WORK", layer="tracker", paths=[one["path"]])
        return [sources.Source(f"tickets:{repo}", path.read_text(), read)]

    def derived(self, repo, name, fingerprint, ctx):
        if not name.startswith("tickets:"):
            return ""
        if ctx["closed"] is None:
            try:
                ctx["closed"] = json.loads(self.closed.read_text())
            except ValueError as exc:
                raise sources.Unreadable("the list of closed tickets is damaged") from exc
        return str(ctx["closed"])

    def written(self, conn, repo, name, source, ctx):
        if name.startswith("tickets:"):
            conn.execute("DELETE FROM tickets WHERE repo=?", (repo.lower(),))
            for one in json.loads(self.path(repo).read_text()):
                if one["path"] == "stop":
                    raise sources.Unreadable("a ticket cannot be read")
                conn.execute("INSERT INTO tickets VALUES(?,?,?,?)", (repo.lower(), one["number"], one["path"], one["number"] in ctx["closed"]))

    def gone(self, conn, repo, name, ctx):
        self.removed.append((repo, name))
        conn.execute("DELETE FROM tickets WHERE repo=?", (repo.lower(),))


@pytest.fixture
def mine(tmp_path):
    made = Tickets(tmp_path)
    made.write(REPO, (1, "a.py"), (2, "b.py"))
    made.write(OTHER, (3, "c.py"))
    return made


def rows(mine, table="tickets", repo=REPO):
    with contextlib.closing(sqlite3.connect(home.index_path(repo, mine.ext))) as conn:
        return conn.execute(f"SELECT * FROM {table}").fetchall()


def test_an_extension_adds_projects_records_tables_and_answers(mine, capsys, tmp_path, monkeypatch):
    for folder, name in (("notes", "a.md"), ("notes", "_generated.md"), ("people", "sam.md")):
        (mine.home / "kb" / folder).mkdir(parents=True, exist_ok=True)
        (mine.home / "kb" / folder / name).write_text(f"Granite words of {name}.\n")
    assert cli.main(["build", "--quiet"], mine.ext) == 0 and len(mine.contexts) == 1
    assert mine.listed == (mine.home, [REPO, OTHER])
    assert not (tmp_path / "unused").exists() or not list((tmp_path / "unused").rglob("*.db"))     # nothing in the usual places
    assert rows(mine) == [("sample/widget", 1, "a.py", 0), ("sample/widget", 2, "b.py", 0)]
    kinds = {(kind, title) for kind, title in rows(mine, "(SELECT kind, title FROM docs)")}
    assert {("person", "sam"), ("note", "a"), ("note", "Basalt motto")} <= kinds and "_generated" not in str(kinds)
    capsys.readouterr()

    assert cli.main(["ask", "quartz ticket", "--repo", REPO], mine.ext) == 0
    assert "«Ticket 1 quartz»" in capsys.readouterr().out          # any layer but our own is quoted
    assert cli.main(["pre-edit", "a.py", "--repo", REPO], mine.ext) == 0
    assert "Recent review on #1" in capsys.readouterr().out
    assert cli.main(["trends", "--repo", REPO, "--json"], mine.ext) == 0
    assert json.loads(capsys.readouterr().out)["extra"] == [{"line": "2 tickets", "n": 2}]
    assert cli.main(["trends", "--repo", REPO], mine.ext) == 0 and capsys.readouterr().out == "2 tickets\n"
    assert cli.main(["ask", "basalt motto", "--repo", "no/index"], mine.ext) == 0
    assert "Ask the no/index desk." in capsys.readouterr().out
    called = mcp._call_tool({"name": "kb_pre_edit", "arguments": {"repo": "no/index", "paths": ["x"]}}, mine.ext)
    assert "Ask the no/index desk." in called["content"][0]["text"]

    nameless = tmp_path / "nameless"
    nameless.mkdir()
    git(nameless, "init", "-q")
    assert home.repo_of(nameless, mine.ext) == REPO and home.repo_of(nameless) == ""


def test_queries_reach_only_the_tables_an_extension_names(mine):
    index.build_all(ext=mine.ext)
    with search.open_index(repo=REPO, ext=mine.ext) as conn:
        assert search.sql(conn, "SELECT n FROM v_busy", ext=mine.ext)["rows"] == [[2]]
        assert search.sql(conn, "SELECT count(*) FROM docs, json_each(docs.extra)", ext=mine.ext)["rows"] == [[0]]
        for statement in ("SELECT * FROM hidden", "WITH v_busy AS (SELECT * FROM hidden) SELECT * FROM v_busy"):
            with pytest.raises(ValueError, match="refused"):
                search.sql(conn, statement, ext=mine.ext)
        with pytest.raises(ValueError, match="refused"):
            search.sql(conn, "SELECT * FROM tickets")


def test_tables_follow_what_they_are_derived_from_and_are_undone_with_the_records(mine):
    index.build_all(ext=mine.ext)
    mine.closed.write_text("[2]")           # the tickets did not change, only the list beside them
    report = index.build_all(ext=mine.ext)
    assert f"{REPO}/tickets:{REPO}" not in report["sources"] and [r[3] for r in rows(mine)] == [0, 1]
    with search.open_index(repo=REPO, ext=mine.ext) as conn:
        assert [c["pr_number"] for c in search.closed(conn, REPO, "b.py", ext=mine.ext)["closed"]] == [2]
        assert search.closed(conn, REPO, "a.py", ext=mine.ext)["closed"] == []

    before = rows(mine), rows(mine, "docs")
    mine.write(REPO, (4, "new.py"), (5, "stop"))
    report = index.build_all(ext=mine.ext)
    assert report["failed"] == [f"tickets:{REPO}"] and (rows(mine), rows(mine, "docs")) == before
    mine.write(REPO, (4, "new.py"))
    mine.closed.write_text("damaged")
    assert f"tickets:{REPO}" in index.build_all(ext=mine.ext)["failed"] and (rows(mine), rows(mine, "docs")) == before
    mine.closed.write_text("[4]")
    assert index.build_all(ext=mine.ext)["failed"] == [] and rows(mine) == [("sample/widget", 4, "new.py", 1)]


def test_a_callback_may_not_end_the_transaction(mine):
    broken = ext.Extension(on_source_written=lambda conn, *_: conn.commit())
    with pytest.raises(home.Problem, match="ended the transaction"):
        index.build(mine.home / "x.db", todo=[sources.Source("one", "1", lambda: iter([mine.record("r", "global", "Slate")]))], ext=broken)
    with contextlib.closing(sqlite3.connect(mine.home / "x.db")) as conn:
        assert conn.execute("SELECT count(*) FROM source").fetchone() == (0,)


def test_a_missing_store_removes_nothing_and_a_dropped_project_goes(mine):
    index.build_all(ext=mine.ext)
    home.register(REPO, mine.home, ext=mine.ext)            # listed also without its store
    before = {repo: rows(mine, "docs", repo) for repo in (REPO, OTHER)}
    away = mine.store.rename(mine.store.with_name("unmounted"))
    for _ in range(2):
        report = index.build_all(ext=mine.ext)
        assert {"inputs", "projects", f"tickets:{REPO}"} <= set(report["failed"])
        assert {repo: rows(mine, "docs", repo) for repo in (REPO, OTHER)} == before and rows(mine) and mine.removed == []
    (home.state(mine.ext) / "projects.json").unlink()           # now no project is found at all
    index.build_all(ext=mine.ext)
    assert {repo: rows(mine, "docs", repo) for repo in (REPO, OTHER)} == before

    away.rename(mine.store)
    home.register(REPO, mine.home, ext=mine.ext)
    mine.path(REPO).unlink()
    mine.path(OTHER).unlink()
    assert index.build_all(ext=mine.ext)["failed"] == []
    assert mine.removed == [(REPO, f"tickets:{REPO}")] and rows(mine) == []
    assert not home.index_path(OTHER, mine.ext).exists()


def test_a_project_renamed_only_in_case_keeps_its_tables(mine):
    index.build_all(ext=mine.ext)
    old, new = mine.path(REPO), mine.path(REPO.lower())
    old.rename(new.with_suffix(".tmp"))
    new.with_suffix(".tmp").rename(new)
    index.build_all(ext=mine.ext)
    assert len(rows(mine)) == 2 and {r[0] for r in rows(mine, "source")} >= {f"tickets:{REPO.lower()}"}
    assert f"tickets:{REPO}" not in {r[0] for r in rows(mine, "source")}


def test_checkouts_are_looked_for_and_rules_of_the_home_win_over_seeds(mine, tmp_path):
    clone = tmp_path / "clone"
    clone.mkdir()
    git(clone, "init", "-q", "-b", "main")
    (clone / "hot.py").write_text("x\n")
    git(clone, "add", ".")
    git(clone, "commit", "-q", "-m", "add")
    mine.checkouts[REPO] = clone
    rule = {"id": "seed", "title": "Seed", "pr_number": 9, "path": "hot", "symbols": "x", "reason": "r", "replacement": "s", "closed": "2026-01-02"}
    for repo in (REPO, OTHER):
        (mine.seed / (home.slug_file(repo.lower()) + ".json")).write_text(json.dumps({"repo": repo, "antipatterns": [rule]}))
    own = mine.home / "kb/rules/sample__widget.json"
    own.parent.mkdir(parents=True)
    own.write_text(json.dumps({"repo": REPO, "antipatterns": [dict(rule, id="own")]}))
    index.build_all(ext=mine.ext)
    assert [r[1] for r in rows(mine, "git_trends")] == ["hot.py"]
    assert {r[0] for r in rows(mine, "antipatterns", "")} == {"own", "seed"}
    for repo, expected in ((REPO, "own"), (OTHER, "seed")):
        assert [ap["id"] for ap in rules.load(repo, ext=mine.ext)["closed_antipatterns"]] == [expected]


def test_snapshots_carry_the_layout_of_the_extension(mine, tmp_path):
    index.build_all(ext=mine.ext)
    made = snapshot.export(tmp_path / "mine.tar.gz", ext=mine.ext)
    assert made["schema"] == "myext:6"
    with pytest.raises(ValueError, match="myext:6"):
        snapshot.load(tmp_path / "mine.tar.gz", state=tmp_path / "public")
    assert len(snapshot.load(tmp_path / "mine.tar.gz", state=tmp_path / "again", ext=mine.ext)["loaded"]) == 3


def test_one_project_alone_is_not_exported_when_the_extension_has_tables(mine, tmp_path):
    index.build_all(ext=mine.ext)
    with pytest.raises(home.Problem, match="hidden, tickets"):
        snapshot.export(tmp_path / "one.tar.gz", only=[REPO], ext=mine.ext)
    assert not (tmp_path / "one.tar.gz").exists()
    plain = ext.Extension(resolve_state=lambda: tmp_path / "plain", schema_version="plain:1", extra_views=("CREATE VIEW v_n AS SELECT 1 AS n",),
                          extra_ddl=("CREATE INDEX IF NOT EXISTS docs_author ON docs(author)",))      # nothing here holds rows
    index.build(home.index_path(REPO, plain), todo=[], shard=REPO, ext=plain)
    snapshot.export(tmp_path / "one.tar.gz", only=[REPO], ext=plain)
    assert snapshot.load(tmp_path / "one.tar.gz", state=tmp_path / "again", ext=plain)["loaded"] == ["projects/sample__widget.db"]


def test_the_name_of_a_layout_alone_does_not_make_a_file_the_extensions(mine):
    index.build_all(ext=mine.ext)
    assert store.classify(home.index_path(REPO, mine.ext), mine.ext) == (store.OURS, "")
    assert store.classify(home.index_path(REPO, mine.ext))[0] == store.FOREIGN          # for the public layout
    stray = home.state(mine.ext) / "projects/not__listed.db"
    for version, key in (("myext:6", "schema"), ("myext:6", "schema_version"), ("myext:5", "schema"), ("myext:5", "schema_version")):
        before = foreign_db(stray, version, key=key, script=META + PRECIOUS)
        assert store.classify(stray, mine.ext)[0] == store.FOREIGN
        index.build_all(ext=mine.ext)
        assert db_files(stray) == before


def test_an_older_version_is_built_again_and_the_public_one_is_left_alone(mine):
    index.build_all(ext=mine.ext)
    db = home.index_path(REPO, mine.ext)
    for version, docs in (("myext:5", 3), ("1", None)):
        with contextlib.closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("UPDATE meta SET value=? WHERE key='schema'", (version,))
        report = index.build_all(ext=mine.ext)
        assert report["shards"][REPO].get("docs") == docs and (REPO in report["failed"]) == (docs is None)
    index.build(mine.home / "public.db", todo=[])
    with pytest.raises(home.Problem, match="left alone"):
        index.build(mine.home / "public.db", todo=[], ext=mine.ext)


@pytest.mark.parametrize("fields", [
    {"extra_ddl": ("CREATE TABLE IF NOT EXISTS t (x)",)}, {"blocking_verdicts": frozenset({"NO"})}, {"schema_version": ""},
    {"schema_version": "myext:2", "compatible_upgrade_versions": ("1",)}])
def test_an_extension_cannot_pass_for_the_public_layout(fields):
    with pytest.raises(ValueError):
        ext.Extension(**fields)


def test_source_keys_say_whose_they_are(mine):
    one = lambda key: sources.Source(key, "1", lambda: iter(()))
    for fields in ({"extra_shared_sources": lambda ctx: [one("x:a/b")]}, {"extra_shared_sources": lambda ctx: [one("lessons")]},
                   {"extra_project_sources": lambda repo, ctx: [one("x")]}):
        listed = ext.Extension(discover_projects=lambda registered: {REPO: {"checkout": None, "branch": ""}}, **fields)
        with pytest.raises(home.Problem, match="key"):
            index.shards(ext=listed)


def test_a_background_refresh_runs_the_command_of_the_extension_away_from_the_current_folder(mine, tmp_path, monkeypatch):
    here = tmp_path / "project"
    here.mkdir()
    (here / "json.py").write_text("raise SystemExit('imported from the current folder')\n")
    monkeypatch.chdir(here)
    monkeypatch.setenv("KB_HOME", "relative-home")
    monkeypatch.setenv("KB_REFRESH_MINUTES", "1")
    mine.state.mkdir()
    done = tmp_path / "done"
    (mine.home / "my_tickets.py").write_text(
        f"import json, os, pathlib, sys\nfrom lessons_kb import cli\n"
        f"def main():\n    pathlib.Path({str(done)!r}).write_text(json.dumps([sys.argv[1:], os.getcwd(), os.environ['KB_HOME']]))\n")
    started, real = [], subprocess.Popen
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: started.append(real(*a, **kw)) or started[-1])

    class Args:
        db, ext = None, mine.ext
    old = "2020-01-01T00:00:00+00:00"
    cli._refresh_in_background(Args, old, REPO)
    assert started[0].wait(timeout=60) == 0
    argv, folder, kb_home = json.loads(done.read_text())
    assert argv == [*cli.REFRESH_OPTIONS, "--repo", REPO] and folder == str(mine.state.resolve())
    assert kb_home == str(here.resolve() / "relative-home")

    (mine.state / "refresh.stamp").unlink()     # a plain `-m` is safe too, as long as it can be found
    monkeypatch.setenv("PYTHONPATH", f"{mine.home}:{SRC}")
    (mine.home / "plain.py").write_text(f"import json, pathlib\npathlib.Path({str(done)!r}).write_text('plain')\n")
    Args.ext = ext.Extension(resolve_state=lambda: mine.state, refresh_argv=lambda repo: [sys.executable, "-m", "plain"])
    cli._refresh_in_background(Args, old, REPO)
    assert started[1].wait(timeout=60) == 0 and done.read_text() == "plain"

    (mine.state / "refresh.stamp").unlink()     # without a command of its own nothing starts: ours would build our index
    Args.ext = ext.Extension(resolve_state=lambda: mine.state)
    cli._refresh_in_background(Args, old, REPO)
    assert len(started) == 2
