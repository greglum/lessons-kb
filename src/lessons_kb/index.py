"""Build the index, and keep it current by reading again only what changed.

The index is a few SQLite files: one per project (its git history and the notes and records that apply to it) and a
global one (the notes and records about every project). A question opens one small file, so adding projects does not slow
it down. Each file is in WAL mode: readers keep answering while a build runs. A source whose fingerprint did not change is
skipped. Inside a changed source, a record with the same content hash is skipped too, so adding one lesson costs
milliseconds. When many rows change at once the full-text tables are rebuilt in one pass at the end instead of row by row.
"""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import hashlib
import json
import os
import pathlib
import sqlite3
import time

from . import home, lessons, schema, search, sources, text
from .ext import DEFAULT_EXTENSION, Extension, given
from .store import (  # noqa: F401
    DAMAGED,
    _corrupt,
    _from_snapshot,
    _lock,
    classify,
    connect,
    foreign,
    refuse_foreign,
    whole,
)

BULK_AFTER = 3000      # changed rows of one source after which the search tables are rebuilt whole


def _hash(rec: dict) -> str:
    """Everything of a record that is stored, so a change to any of it (also only its layer, bot flag or PR number)
    writes the record again. JSON keeps the fields apart: a path can never run into the next one."""
    fields = [str(rec.get(k) or "") for k in ("kind", "layer", "title", "body", "citation", "verdict", "author",
                                              "updated_at", "pr_number")]
    fields += [str(rec.get("repo") or "").lower(), bool(rec.get("is_bot")), [str(p) for p in rec.get("paths") or []],
               [str(s) for s in rec.get("symbols") or []], rec.get("extra") or {}]
    packed = json.dumps(fields, sort_keys=True, default=str, ensure_ascii=False)
    return hashlib.blake2b(packed.encode("utf-8", "replace"), digest_size=10).hexdigest()


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


class _Writer:
    """Applies the records of one source. The caller wraps each source in one transaction, so a reader sees the
    records and the search tables of a source change together or not at all."""

    def __init__(self, conn: sqlite3.Connection, step=None):
        self.conn, self.step = conn, step
        self.trigram = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name='docs_tri'").fetchone())

    def _fts_delete(self, rowid: int) -> None:
        old = self.conn.execute("SELECT title, body, identifiers, parts FROM docs WHERE id=?", (rowid,)).fetchone()
        self.conn.execute("INSERT INTO docs_fts(docs_fts, rowid, title, body, identifiers, parts) VALUES('delete',?,?,?,?,?)",
                          (rowid, *old))
        if self.trigram:
            self.conn.execute("INSERT INTO docs_tri(docs_tri, rowid, identifiers) VALUES('delete',?,?)", (rowid, old[2]))

    def apply(self, source) -> tuple:
        """(counts, why a part of the source could not be read or '')."""
        conn, missed = self.conn, [source.note] if source.note else []

        def records():
            try:
                yield from source.read()
            except sources.Incomplete as exc:
                missed.append(str(exc))
        known = {doc_id: (rowid, digest) for rowid, doc_id, digest in
                 conn.execute("SELECT id, doc_id, content_hash FROM docs WHERE source_key=?", (source.key,))}
        seen, stats = set(), {"new": 0, "changed": 0, "same": 0, "gone": 0}
        touched = 0         # past BULK_AFTER the search tables are no longer kept row by row but rebuilt at the end
        for rec in records():
            doc_id = rec["doc_id"]
            if doc_id in seen:
                continue
            seen.add(doc_id)
            digest = _hash(rec)
            old = known.get(doc_id)
            if old and old[1] == digest:
                stats["same"] += 1
                continue
            title = text.one_line(rec.get("title"), 300)
            body = text.safe_text(rec.get("body"))
            paths = list(dict.fromkeys(str(p) for p in rec.get("paths") or [] if p))[:40]
            names = list(dict.fromkeys(str(s) for s in rec.get("symbols") or [] if s))[:30]
            identifiers = " ".join(paths + names)
            parts = text.camel_parts(" ".join((title, body, identifiers)))
            number = rec.get("pr_number")
            row = (source.key, str(rec["repo"]).lower(), rec["kind"], rec.get("layer") or "kb", int(bool(rec.get("is_bot"))),
                   int(number) if isinstance(number, int) or str(number or "").isdigit() else None,
                   text.one_line(rec.get("author"), 80), text.one_line(rec.get("verdict"), 40), title, body, identifiers, parts,
                   text.one_line(rec.get("citation"), 400), str(rec.get("updated_at") or ""), digest,
                   json.dumps(rec.get("extra") or {}, separators=(",", ":"), sort_keys=True))
            rowid = old[0] if old else None
            if rowid is None:
                try:
                    rowid = conn.execute("INSERT INTO docs(doc_id, source_key, repo, kind, layer, is_bot, pr_number, author, verdict, "
                                         "title, body, identifiers, parts, citation, updated_at, content_hash, extra) "
                                         "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (doc_id, *row)).lastrowid
                    stats["new"] += 1
                except sqlite3.IntegrityError:
                    # Another source holds this id: the record moved here, or two sources name the same thing. The
                    # one read last keeps it, so a record that moved is never lost when its old source goes away.
                    rowid, loser = conn.execute("SELECT id, source_key FROM docs WHERE doc_id=?", (doc_id,)).fetchone()
                    old = (rowid, "")
                    conn.execute("INSERT OR IGNORE INTO also_in VALUES(?,?)", (doc_id, loser))
                    conn.execute("DELETE FROM also_in WHERE doc_id=? AND source_key=?", (doc_id, source.key))
            if old:
                if touched <= BULK_AFTER:
                    self._fts_delete(rowid)
                conn.execute("DELETE FROM doc_paths WHERE doc=?", (rowid,))
                conn.execute("UPDATE docs SET source_key=?, repo=?, kind=?, layer=?, is_bot=?, pr_number=?, author=?, verdict=?, "
                             "title=?, body=?, identifiers=?, parts=?, citation=?, updated_at=?, content_hash=?, extra=? "
                             "WHERE id=?", (*row, rowid))
                stats["changed"] += 1
            touched += 1
            if paths:
                conn.executemany("INSERT INTO doc_paths(doc, path) VALUES(?,?)", ((rowid, p) for p in paths))
            if touched <= BULK_AFTER:
                conn.execute("INSERT INTO docs_fts(rowid, title, body, identifiers, parts) VALUES(?,?,?,?,?)",
                             (rowid, title, body, identifiers, parts))
                if self.trigram:
                    conn.execute("INSERT INTO docs_tri(rowid, identifiers) VALUES(?,?)", (rowid, identifiers))
        for doc_id, (rowid, _) in known.items():
            if doc_id not in seen and not missed:       # a part was not read: missing is not gone
                if touched <= BULK_AFTER:
                    self._fts_delete(rowid)
                conn.execute("DELETE FROM doc_paths WHERE doc=?", (rowid,))
                conn.execute("DELETE FROM docs WHERE id=?", (rowid,))
                stats["gone"] += 1
                # Another source also has this record and was skipped as unchanged. In this same transaction it is
                # marked to be read again, so the record comes back even when this build stops right here.
                conn.execute("UPDATE source SET fingerprint='' WHERE key IN (SELECT source_key FROM also_in WHERE doc_id=?)",
                             (doc_id,))
                conn.execute("DELETE FROM also_in WHERE doc_id=?", (doc_id,))
                touched += 1
        if touched > BULK_AFTER:        # in the same transaction as the rows: never a moment with one and not the other
            if self.step:
                self.step(f"{source.key}: rebuilding the search index")
            conn.execute("INSERT INTO docs_fts(docs_fts) VALUES('rebuild')")
            if self.trigram:
                conn.execute("INSERT INTO docs_tri(docs_tri) VALUES('rebuild')")
            stats["rebuilt"] = True
        return stats, "; ".join(missed)


def _ours(ext: Extension = DEFAULT_EXTENSION) -> list:
    """Lessons, notes, rules and imported records. Small, and the same for every index file."""
    notes = ext.note_sources(home.home(ext), home.projects(ext)) if ext.note_sources else sources.notes(ext)
    return [sources.lessons(ext), *notes, sources.rules(ext), *sources.records(ext)]


def _outside(repo: str, item: dict, ext: Extension = DEFAULT_EXTENSION) -> list:
    """What a project's own clone adds: its recent history."""
    checkout = item["checkout"] or (ext.find_checkout(repo) if ext.find_checkout else None)
    found = sources.git_trends(repo, checkout, item["branch"])
    return [found] if found else []


def _context(ext: Extension) -> dict:
    return ext.build_context() if ext.build_context else {}


def _shared(ext: Extension, ctx: dict) -> list:
    out = _ours(**given(ext)) + list(ext.extra_shared_sources(ctx) if ext.extra_shared_sources else ())
    for source in out:
        if sources.project_of(source.key):
            raise home.Problem(f"the source {source.key} is shared by all projects, but its key names one")
    return out


def _of_project(repo: str, item: dict, ext: Extension, ctx: dict) -> list:
    more = list(ext.extra_project_sources(repo, ctx) if ext.extra_project_sources else ())
    for source in more:
        if sources.project_of(source.key).lower() != repo.lower():
            raise home.Problem(f"the key of the source {source.key} must be <kind>:{repo}")
    return more + _outside(repo, item, **given(ext))


def _distinct(todo: list) -> list:
    twice = [key for key, n in collections.Counter(source.key for source in todo).items() if n > 1]
    if twice:
        raise home.Problem(f"two sources have the key {twice[0]}")
    return todo


def _wanted(only) -> set:
    return {r.lower() for r in only or ()}


def _check_only(only, ext: Extension) -> None:
    """Refuse a project nobody registered: building nothing for it would look like success."""
    listed = {"global", *(repo.lower() for repo in home.projects(**given(ext)))}
    unknown = [repo for repo in only or () if repo.lower() not in listed]
    if unknown:
        why = home.registry_problem(ext)
        raise home.Problem(why or f"{text.one_line(', '.join(unknown), 200)} is not a registered project. "
                                  "Register it with `kb init <checkout> --repo owner/name`")


def plan(only=None, *, ext: Extension = DEFAULT_EXTENSION, ctx=None) -> list:
    """Every source in one list, for a single index file that holds everything (`kb build --db FILE`)."""
    ctx = _context(ext) if ctx is None else ctx
    out = sources.unread_projects(ext) + _shared(ext, ctx)
    for repo, item in sorted(home.projects(**given(ext)).items()):
        if not only or repo.lower() in _wanted(only):
            out += _of_project(repo, item, ext, ctx)
    return _distinct(out)


def shards(only=None, *, ext: Extension = DEFAULT_EXTENSION, ctx=None) -> list:
    """(name, index file, sources) of every index file to keep: the global one, then one per project. `only` limits
    the projects. Our own words are planned once and shared, cut down to each project's part."""
    ctx = _context(ext) if ctx is None else ctx
    ours = _distinct(sources.unread_projects(ext) + _shared(ext, ctx))
    out = [("global", home.index_path(ext=ext), ours)]
    for repo, item in sorted(home.projects(**given(ext)).items()):
        if not only or repo.lower() in _wanted(only):
            todo = [sources.scoped(s, repo) for s in ours] + _of_project(repo, item, ext, ctx)
            out.append((repo, home.index_path(repo, ext), _distinct(todo)))
    return out


def build_all(*, only=None, full: bool = False, wait: bool = True, log=None, step=None, background: bool = False,
              ext: Extension = DEFAULT_EXTENSION) -> dict:
    """Bring every index file up to date, one after another so a build never takes more than one core. With `only`,
    just the global file and those projects. An index file whose project is gone is removed, unless it is not ours or an
    extension says to keep it. A state folder that belongs to another layout is refused as a whole. `background` is for a
    refresh nobody asked for: it neither updates nor removes a file loaded from a snapshot, whose sources may not be on
    this machine, or a file it cannot read. `log` and `step`: see build()."""
    started = time.perf_counter()
    report = {"db": str(home.state(ext)), "sources": {}, "problems": [], "failed": [], "skipped": 0, "docs": 0, "shards": {}}
    if not background:      # a refresh may be for a loaded snapshot, whose project is not registered here
        _check_only(only, ext)
    with _lock(home.state(ext) / "build", wait, step) as mine:
        if not mine:
            report["busy"] = True
            return report
        with contextlib.suppress(sqlite3.Error, OSError):       # what cannot be read is reported for that file below
            refuse_foreign(home.index_path(ext=ext), ext)
        ctx = _context(ext)
        _check_inputs(report, ext, ctx)
        listed = home.registry_readable(ext)        # asked before the list is made and again before anything is removed
        planned = shards(only, ext=ext, ctx=ctx)
        for name, path, todo in planned:
            if background and _from_snapshot(path, ext):
                report["shards"][name] = {"snapshot": True}
                continue
            try:
                one = build(path, todo=todo, full=full, wait=wait, prune=True, shard=name, ext=ext, ctx=ctx,
                            log=_named(log, name), step=_named(step, name))
            except Exception as exc:        # noqa: BLE001  whatever is wrong with one project, the others are still built
                report["shards"][name] = {"error": f"{type(exc).__name__}: {exc}"}
                report["problems"].append(f"{name}: not updated, {type(exc).__name__}: {exc}")
                report["failed"].append(name)
                continue
            if one.get("busy"):         # someone else is writing this file right now: leave it to them
                report["shards"][name] = {"busy": True}
                continue
            report["shards"][name] = {"docs": one.get("docs", 0), "ms": one.get("ms", 0)}
            report["docs"] += one.get("docs", 0)
            report["skipped"] += one["skipped"]
            report["sources"].update({f"{name}/{key}": stats for key, stats in one["sources"].items()})
            for part in ("problems", "failed"):     # our own words are in every file: said once
                report[part] += [p for p in one[part] if p not in report[part]]
        if not only and listed and home.registry_readable(ext):
            # An index file whose project is gone. Its lock is taken first, and the lock file stays, so a builder
            # that is writing the file is never pulled away from under it.
            keep = {str(path) for _, path, _ in planned}
            for stray in sorted((home.state(ext) / "projects").glob("*.db")):
                if str(stray) in keep or (background and _from_snapshot(stray, ext)):
                    continue
                with _lock(stray, False) as free:
                    if free and _may_remove(stray, report, ext, ctx):
                        for suffix in ("", "-wal", "-shm"):
                            with contextlib.suppress(OSError):
                                pathlib.Path(str(stray) + suffix).unlink()
    report["ms"] = round((time.perf_counter() - started) * 1000)
    return report


def _named(say, name: str):
    """The same callback, with the name of the index file before each line."""
    return (lambda line: say(f"{name}: {line}")) if say else None


def _check_inputs(report: dict, ext: Extension, ctx: dict) -> None:
    for why in ext.validate_build_inputs(ctx) if ext.validate_build_inputs else ():
        report["problems"].append(f"inputs: {why}")
        report["failed"] += [] if "inputs" in report["failed"] else ["inputs"]


def _may_remove(stray: pathlib.Path, report: dict, ext: Extension, ctx: dict) -> bool:
    """Whether an index file of no listed project can go. Only a sound one of ours: not one of another layout, one that is
    damaged, one we cannot tell about, or one an extension keeps because what it was made from may only be missing."""
    try:
        kind, why = classify(stray, ext)
        if not why and (kind == DAMAGED or not whole(stray)):
            why = "is a damaged index of no listed project, so it is left alone. Delete it yourself if you do not need it"
    except sqlite3.Error as exc:
        why = f"is kept, because it cannot be read right now: {exc}"
    if why:
        report["problems"].append(f"{stray} {why}")
        return False
    if ext.should_retain_shard and ext.should_retain_shard(stray.stem.replace("__", "/", 1), stray, ctx):
        report["problems"].append(f"{stray.stem}: its project is not listed, but what it was made from may only be missing; kept as it was")
        report["failed"] += [] if "projects" in report["failed"] else ["projects"]
        return False
    return True


def build(db_path, *, only=None, full: bool = False, wait: bool = True, log=None, step=None, todo=None, prune=None,
          shard: str = "", ext: Extension = DEFAULT_EXTENSION, ctx=None) -> dict:
    """Bring one index file up to date. Returns counts per source, and in `failed` the keys of the sources that could
    not be read, with a line for each in `problems`. Those keep the records, tables and fingerprint they had, their
    note says why, and every build reads them again until it works. `full` reads every source again. `todo` gives the
    sources to read; without it the file gets everything (`plan`). `prune` drops the records of a source that is no
    longer listed and loads the lesson marks; it is on unless a caller hands in its own `todo`. `shard` names the
    project the file is for, so a search knows it need not filter by project. `log` gets a line after each source that
    was read, `step` one before slow work starts: a source, the search index, or a wait for another build."""
    db_path = pathlib.Path(db_path)
    if todo is None:
        _check_only(only, ext)
    if not os.path.lexists(f"{db_path.resolve()}.lock"):    # never built here: say no before a lock file is put beside it
        refuse_foreign(db_path, ext)
    started = time.perf_counter()
    report = {"db": str(db_path), "sources": {}, "problems": [], "failed": [], "skipped": 0}
    with _lock(db_path, wait, step) as mine:
        if not mine:
            report["busy"] = True
            return report
        conn = connect(db_path, **given(ext), **({"step": step} if step else {}))
        try:
            if ctx is None:
                ctx = _context(ext)
                _check_inputs(report, ext, ctx)
            writer = _Writer(conn, step)
            shard = ctx["shard"] = shard.lower()
            derived = dict(conn.execute("SELECT key, value FROM meta WHERE key LIKE 'derived:%'"))
            known, notes = {}, {}
            for key, fingerprint, note in conn.execute("SELECT key, fingerprint, note FROM source"):
                known[key] = fingerprint
                if note:
                    notes[key] = note
            if prune is None:
                prune = todo is None and not only
            todo = plan(only, ext=ext, ctx=ctx) if todo is None else todo
            live = {s.key for s in todo}

            def failed(key, why):
                report["failed"].append(key)
                report["problems"].append(f"{key}: {why}")
                with conn:
                    conn.execute("INSERT OR IGNORE INTO source VALUES(?, '', 0, '', '')", (key,))
                    conn.execute("UPDATE source SET note=? WHERE key=?", (why, key))
                if log:
                    log(f"{key}: {why}")

            def derive(source) -> str:
                """What the tables of a source depend on, as an extension says; '' for a source that could not be opened."""
                if not ext.derived_fingerprint or source.fingerprint is None:
                    return ""
                return str(ext.derived_fingerprint(sources.project_of(source.key), source.key, source.fingerprint, ctx))

            def tables(source, state):
                """The plain tables of a source, ours and those of an extension, in the open transaction."""
                _side_tables(conn, source, shard, ext)
                if ext.on_source_written:
                    _inside(conn, ext.on_source_written, sources.project_of(source.key), source.key, source, ctx)
                if ext.derived_fingerprint:
                    conn.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", ("derived:" + source.key, state))

            def read(source, state):
                t0 = time.perf_counter()
                if step:
                    step(f"{source.key}: reading")
                with conn:
                    stats, why = writer.apply(source)
                    tables(source, state)
                    total = conn.execute("SELECT count(*) FROM docs WHERE source_key=?", (source.key,)).fetchone()[0]
                    conn.execute("INSERT OR REPLACE INTO source VALUES(?,?,?,?,?)",
                                 (source.key, known.get(source.key, "") if why else source.fingerprint, total, _now(), why))
                stats["ms"] = round((time.perf_counter() - t0) * 1000)
                report["sources"][source.key] = stats
                if why:
                    failed(source.key, why)
                if log:
                    log(f"{source.key}: {stats}")

            def update(source, again=False):
                healthy = source.fingerprint is not None and not source.note and source.key not in notes
                try:        # what could not be read is rolled back as a whole
                    state = derive(source)
                    if again or full or not healthy or known.get(source.key) != source.fingerprint:
                        read(source, state)
                        return
                    if ext.derived_fingerprint and derived.get("derived:" + source.key, "") != state:
                        with conn:
                            tables(source, state)
                    report["skipped"] += 1
                except sources.Unreadable as exc:
                    failed(source.key, str(exc))

            for source in todo:
                update(source)
            if prune:       # a source that no longer exists takes its records with it
                gone = set(known) - live
                if sources.CONFIG in live:      # the list of extra note folders is unknown right now, so none is gone
                    gone = {key for key in gone if not key.startswith("notes:")}
                if sources.PROJECTS in live:    # and for a damaged list of projects
                    gone = {key for key in gone if not sources.project_of(key)}
                if sources.RECORDS in live:     # the same for a records folder that cannot be listed
                    gone = {key for key in gone if not key.startswith("jsonl:")}
                here = {key.lower() for key in live}
                for key in sorted(gone):
                    renamed = key.lower() in here       # only the case of the name changed: the tables are the new one's
                    if not renamed and ext.should_retain_source and ext.should_retain_source(
                            sources.project_of(key), key, notes.get(key), ctx):
                        failed(key, "it was missing when this build looked; its old records stay")
                        continue
                    with conn:
                        stats, _ = writer.apply(sources.Source(key, "", lambda: iter(())))
                        if not renamed:
                            _forget(conn, key)
                            if ext.on_source_removed:
                                _inside(conn, ext.on_source_removed, sources.project_of(key), key, ctx)
                        conn.execute("DELETE FROM meta WHERE key=?", ("derived:" + key,))
                        conn.execute("DELETE FROM also_in WHERE source_key=?", (key,))
                        conn.execute("DELETE FROM source WHERE key=?", (key,))
                    report["sources"][key] = stats
                try:
                    with conn:
                        why = _marks(conn, ext)
                except OSError as exc:
                    why = f"cannot read {exc.filename}: {exc.strerror}"
                if why:
                    failed("lesson-marks", why)
            for _ in range(3):      # a record its keeper dropped is taken back from the other source that has it
                again = {r[0] for r in conn.execute("SELECT key FROM source WHERE fingerprint=''")} & live
                again -= set(report["failed"])
                if not again:
                    break
                for source in todo:
                    if source.key in again:
                        update(source, again=True)
            report["fts_rebuilt"] = any(stats.get("rebuilt") for stats in report["sources"].values())
            report["docs"] = conn.execute("SELECT count(*) FROM docs").fetchone()[0]
            with conn:
                conn.executescript(schema.views(ext))
                conn.execute("INSERT OR REPLACE INTO meta VALUES('shard', ?)", (shard,))
                conn.execute("INSERT OR REPLACE INTO meta VALUES('docs', ?)", (str(report["docs"]),))
                conn.execute("INSERT OR REPLACE INTO meta VALUES('built_at', ?)", (_now(),))
                conn.execute("INSERT OR REPLACE INTO meta VALUES('home', ?)", (text.printable(home.home(ext)),))
                conn.execute("DELETE FROM meta WHERE key='snapshot_loaded'")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            if report["sources"]:
                conn.execute("PRAGMA optimize")
        finally:
            conn.close()
    report["ms"] = round((time.perf_counter() - started) * 1000)
    return report


def _inside(conn: sqlite3.Connection, callback, *args) -> None:
    """Run a callback of an extension in the open transaction, which it must leave open: what it wrote is saved or
    undone together with the records."""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")
    callback(conn, *args)
    if not conn.in_transaction:
        raise home.Problem("a callback of the extension ended the transaction of the build")


def _side_tables(conn: sqlite3.Connection, source, shard: str = "", ext: Extension = DEFAULT_EXTENSION) -> None:
    """The plain tables that go with a source: git trends and anti-patterns. Projects are stored in lower
    case, as in the records."""
    kind, _, repo = source.key.partition(":")
    if kind == "git" and source.rows:
        _forget(conn, source.key)
        conn.executemany("INSERT OR REPLACE INTO git_trends VALUES(?,?,?,?,?,?,?,?)", ((r[0].lower(), *r[1:]) for r in source.rows()))
    elif kind == "rules":
        rows = source.rows() if source.rows else sources.antipatterns(ext=ext)[0]
        everything = shard in ("", "global")
        if not source.note:
            _forget(conn, source.key)
        conn.executemany("INSERT OR REPLACE INTO antipatterns VALUES(:id,:repo,:pr_number,:path_pattern,:symbol_pattern,"
                         ":title,:reason,:replacement_ref,:closed_date)",
                         (dict(r, repo=r["repo"].lower()) for r in rows if everything or r["repo"].lower() in (shard, "global")))


def _forget(conn: sqlite3.Connection, key: str) -> None:
    """Take away the plain tables of a source, when it is read again or is gone."""
    kind, _, repo = key.partition(":")
    if kind == "git":
        conn.execute("DELETE FROM git_trends WHERE repo=?", (repo.lower(),))
    elif kind == "rules":
        conn.execute("DELETE FROM antipatterns")


def _marks(conn: sqlite3.Connection, ext: Extension = DEFAULT_EXTENSION) -> str:
    """Load what the lessons were worth. Returns which lines are malformed, or ''; then no mark is removed."""
    path = lessons.marks_path(ext=ext)
    marks, malformed = lessons.read_marks(path)
    if not malformed:
        conn.execute("DELETE FROM lesson_marks")
    seen = collections.Counter()
    for mark in marks:      # numbered among the ones like it, so a second build adds none and a repeated mark counts
        conn.execute("INSERT OR IGNORE INTO lesson_marks VALUES(?,?,?,?,?)", (*mark, seen[mark]))
        seen[mark] += 1
    return text.one_line("; ".join(f"{path}:{number}: not a mark ({why})" for number, why in malformed), 500)


def _status_one(db_path: pathlib.Path) -> dict:
    out = {"db": str(db_path), "exists": db_path.is_file()}
    if not out["exists"]:
        return out
    try:
        conn = search.read_only(db_path)
    except sqlite3.Error as exc:
        return dict(out, error=str(exc))
    try:
        meta = dict(conn.execute("SELECT key, value FROM meta"))
        out.update(built_at=meta.get("built_at", ""), schema=meta.get("schema", ""), shard=meta.get("shard", ""),
                   docs=conn.execute("SELECT count(*) FROM docs").fetchone()[0],
                   by_kind=dict(conn.execute("SELECT kind, count(*) FROM docs GROUP BY kind ORDER BY 2 DESC")),
                   repos=[r[0] for r in conn.execute("SELECT DISTINCT repo FROM docs ORDER BY 1")],
                   sources=[{"key": k, "docs": d, "read_at": at, "note": note}
                            for k, d, at, note in conn.execute("SELECT key, docs, read_at, note FROM source ORDER BY key")])
        if not out["built_at"]:
            out["error"] = search.UNFINISHED
        out["bytes"] = sum(p.stat().st_size for p in db_path.parent.glob(db_path.name + "*")
                           if p.is_file() and not p.name.endswith(".lock") and not p.name.startswith(db_path.name + ".corrupt"))
    except sqlite3.Error as exc:
        out["error"] = str(exc)
    finally:
        conn.close()
    return out


def status(db_path=None, ext: Extension = DEFAULT_EXTENSION) -> dict:
    """What the index holds and how old it is. Cheap: no source is read. Without a file, every index file together."""
    if db_path:
        return dict(_status_one(pathlib.Path(db_path)), home=str(home.home(ext)))
    files = [home.index_path(ext=ext)] + sorted((home.state(ext) / "projects").glob("*.db"))
    parts = [one for one in map(_status_one, files) if one["exists"]]
    out = {"db": str(home.state(ext)), "exists": bool(parts), "home": str(home.home(ext))}
    if not parts:
        return out
    kinds, notes, seen = {}, [], set()
    for one in parts:
        for kind, n in one.get("by_kind", {}).items():
            kinds[kind] = kinds.get(kind, 0) + n
        for src in one.get("sources", []):
            if src["note"] and (src["key"], src["note"]) not in seen:
                seen.add((src["key"], src["note"]))
                notes.append(src)
    out.update(docs=sum(one.get("docs", 0) for one in parts), bytes=sum(one.get("bytes", 0) for one in parts),
               built_at=min((one.get("built_at") or "" for one in parts), default=""),
               by_kind=dict(sorted(kinds.items(), key=lambda kv: -kv[1])),
               repos=[one.get("shard") or pathlib.Path(one["db"]).stem for one in parts], sources=notes,
               shards=[{"name": one.get("shard", ""), "db": one["db"], "docs": one.get("docs", 0), "bytes": one.get("bytes", 0),
                        "built_at": one.get("built_at", ""), "error": one.get("error", "")} for one in parts])
    return out


def age_minutes(db_path=None, ext: Extension = DEFAULT_EXTENSION):
    """Minutes since the last build of an index file (the global one by default), or None when there is none."""
    db_path = pathlib.Path(db_path) if db_path else home.index_path(ext=ext)
    try:
        conn = search.read_only(db_path, 2)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key='built_at'").fetchone()
        finally:
            conn.close()
        return (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(row[0])).total_seconds() / 60 if row else None
    except (sqlite3.Error, OSError, ValueError):
        return None
