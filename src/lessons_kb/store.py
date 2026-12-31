"""Whose an index file is, and opening one for writing: one builder at a time, with the current tables, a damaged file
of ours moved aside, and a file of another program or layout left alone."""

from __future__ import annotations

import contextlib
import fcntl
import os
import pathlib
import re
import shutil
import sqlite3
import tempfile
import time

from . import home, schema, search
from .ext import DEFAULT_EXTENSION, Extension


@contextlib.contextmanager
def _lock(db_path: pathlib.Path, wait, step=None):
    """One builder at a time. With wait=False a second builder gives up at once (yields False), with a number after
    that many seconds. `step` is told once when it has to wait."""
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db_path = db_path.resolve()             # a reader locks the real file, whatever link it was named by
        lock = open(str(db_path) + ".lock", "a")     # never emptied: another program may have one of that name
    except OSError as exc:
        raise home.Problem(f"cannot write the index in {db_path.parent}: {exc.strerror or exc}") from exc
    with lock as handle:
        until = time.monotonic() + (0 if isinstance(wait, bool) else wait)
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait is True and not step else fcntl.LOCK_NB))
                break
            except OSError as exc:
                if step and wait and isinstance(exc, BlockingIOError):
                    step("waiting for another kb command that is using the index")
                    step = None
                    continue
                if time.monotonic() >= until:
                    yield False
                    return
                time.sleep(0.05)
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _corrupt(exc: sqlite3.Error) -> bool:
    """Whether the file itself is damaged. A locked or busy file raises the same kind of error and is fine."""
    return any(said in str(exc) for said in ("not a database", "malformed"))


MISSING, OURS, DAMAGED, FOREIGN = "missing", "ours", "damaged", "foreign"
ELSE = "is a database of something else, so it is left alone. Name another file or folder"
_MAGIC = b"SQLite format 3\0"
_TRACES = (b"CREATE TABLE lesson_marks", b"docs_fts")       # what a damaged index of ours still holds of its own layout
# Made in every version of our layout, before the first row is written. The search tables and also_in may be missing: a
# build makes them again.
_CORE = ("meta", "source", "docs", "doc_paths", "antipatterns", "lesson_marks", "git_trends")
_SEARCH = re.compile(r"(docs_fts|docs_tri)(_data|_idx|_docsize|_config|_content)?")
# The least that an older layout named by an extension must have. What else it had, only that extension knew.
_OLDER = {"meta": {"key", "value"}, "source": {"key", "fingerprint"}, "docs": {"doc_id", "repo", "kind", "title", "body"}}


def _layout(db_path: pathlib.Path, ext: Extension, options: str) -> tuple:
    """(whose the readable database is, why it is left alone), from the tables themselves. What a file says about
    itself in `meta` is never enough: any program can have a table of that name."""
    with contextlib.closing(sqlite3.connect(db_path.as_uri() + options, uri=True, timeout=5)) as conn:
        objects = [tuple(row) for row in conn.execute("SELECT type, name, sql FROM sqlite_master")]
        marked = any(conn.execute(f"PRAGMA {name}").fetchone()[0] for name in ("application_id", "user_version"))
        if marked:      # numbers for a program to claim its files with, which we never set
            return FOREIGN, ELSE
        # Only of names that we use too: a virtual table of another program may need a module that is not here.
        known = schema.tables(ext)
        have = {name: schema.columns(conn, name) if name in known else () for kind, name, _ in objects
                if kind == "table" and not name.startswith("sqlite_") and not _SEARCH.fullmatch(name)}
        versions = {}
        if {"key", "value"} <= {column[0] for column in have.get("meta", ())}:
            versions = {key: str(value) for key, value in
                        conn.execute("SELECT key, value FROM meta WHERE key IN ('schema', 'schema_version')")}
        older = [v for v in versions.values() if v in ext.compatible_upgrade_versions]
        if older and all(v in older or (key, v) == ("schema", ext.schema_version) for key, v in versions.items()):
            shaped = all(names <= {column[0] for column in have.get(table, ())} for table, names in _OLDER.items())
            return (OURS, "") if shaped else (FOREIGN, ELSE)
        for value in versions.values():
            if value != ext.schema_version:
                return FOREIGN, search.other_layout(value, ext)
        if "schema_version" in versions:        # we write `schema`; this is how others name theirs
            return FOREIGN, ELSE

        own = {row[:2] for row in schema.reference(ext)}
        virtual = {name for kind, name, sql in objects if name in ("docs_fts", "docs_tri")
                   and kind == "table" and re.match(r"\s*CREATE\s+VIRTUAL\s+TABLE\b", sql or "", re.IGNORECASE)}

        def ours(kind, name):
            part = _SEARCH.fullmatch(name) if kind == "table" else None
            return part.group(1) in virtual if part else name.startswith("sqlite_") or (kind, name) in own
        if not all(ours(kind, name) for kind, name, _ in objects):
            return FOREIGN, ELSE
        unnumbered = tuple(column for column in known["lesson_marks"] if column[0] != "nth")     # see schema.OLD_MARKS
        odd = {name for name, found in have.items() if found != known[name]
               and not (name == "lesson_marks" and found == unnumbered)}
        if not odd and all(name in have for name in _CORE):
            return OURS, ""
        if odd <= {"meta"} and all(name in have for name in _CORE if name != "meta"):
            return DAMAGED, ""      # all of it is ours but the table that says so
        # A first build that was killed: it makes the core tables one by one before any search table, and writes no row
        # before the last one is there. Search tables or other objects without core tables cannot be an unfinished build.
        if odd or virtual or (objects and not have):
            return FOREIGN, ELSE
        rows = any(conn.execute(f'SELECT 1 FROM "{name}" LIMIT 1').fetchone() for name in have)
        return (FOREIGN, ELSE) if rows else (OURS, "")


def _layout_with_log(db_path: pathlib.Path, ext: Extension) -> tuple:
    """The same, with the changes that wait beside the file. SQLite would write to the side files to read them, so it
    gets a copy. Only a build that was killed, or one with a reader still open, leaves such changes."""
    with tempfile.TemporaryDirectory(prefix="lessons-kb-look-") as folder:
        copy = pathlib.Path(folder).resolve() / "copy.db"
        for suffix in ("", "-wal", "-journal"):
            with contextlib.suppress(FileNotFoundError):
                shutil.copyfile(f"{db_path}{suffix}", f"{copy}{suffix}")
        return _layout(copy, ext, "")


def _has_traces(db_path: pathlib.Path) -> bool:
    """Whether a database that SQLite cannot read still holds statements that only our layout has."""
    left, tail = set(_TRACES), b""
    with open(db_path, "rb") as handle:
        while left:
            chunk = handle.read(1 << 20)
            if not chunk:
                return False
            left = {trace for trace in left if trace not in tail + chunk}
            tail = chunk[-64:]
    return True


def classify(db_path, ext: Extension = DEFAULT_EXTENSION) -> tuple:
    """(kind, why it is left alone or ''). Asked before anything that writes, renames or deletes. Asking changes
    nothing, not even a side file. An error of SQLite means that it cannot be told.
        MISSING   there is no file.
        OURS      an index of this layout, also half made, empty or of an older version that we replace.
        DAMAGED   an index of ours that cannot be used. It is set aside, never deleted.
        FOREIGN   everything else, also what is only unclear, and a file that is no SQLite database at all."""
    db_path = pathlib.Path(db_path).resolve()
    if not db_path.exists():
        return MISSING, ""
    if not db_path.is_file():
        return FOREIGN, "is not a file, so it is left alone. Name another file or folder"
    try:
        with open(db_path, "rb") as handle:
            start = handle.read(len(_MAGIC))
        if start and start != _MAGIC:
            return FOREIGN, "is not an SQLite database, so it is left alone. Name another file or folder, or move it away yourself"
        try:
            if search._unsaved(db_path):        # the file alone may say something else than the file with its log
                return _layout_with_log(db_path, ext)
            return _layout(db_path, ext, "?mode=ro&immutable=1")
        except sqlite3.DatabaseError as exc:
            if not _corrupt(exc):
                raise
        if _has_traces(db_path):
            return DAMAGED, ""
    except OSError as exc:
        raise sqlite3.OperationalError(f"cannot check whose {db_path} is: {exc.strerror or exc}") from exc
    return FOREIGN, "is a damaged database that cannot be told to be ours, so it is left alone. Move it away yourself"


def foreign(db_path, ext: Extension = DEFAULT_EXTENSION) -> str:
    """Why this file is not ours to use, or '' when a build may use it or set it aside. See classify()."""
    return classify(db_path, ext)[1]


def refuse_foreign(db_path, ext: Extension = DEFAULT_EXTENSION) -> None:
    why = foreign(db_path, ext)
    if why:
        raise home.Problem(f"{db_path} {why}")


def whole(db_path) -> bool:
    """Whether SQLite finds nothing wrong inside the file. Reads all of it. Called with its lock held, so a file with no
    log is read as one that does not change, which puts no side files beside it."""
    real = pathlib.Path(db_path).resolve()
    try:
        with contextlib.closing(search.read_only(real) if search._unsaved(real) else
                                sqlite3.connect(real.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            return conn.execute("PRAGMA quick_check(1)").fetchall() == [("ok",)]
    except sqlite3.DatabaseError as exc:
        if not _corrupt(exc):
            raise
        return False


def set_aside(db_path: pathlib.Path) -> pathlib.Path:
    """Rename a damaged file to `<name>.corrupt` (then `.corrupt.1` and so on) with its side files, which may hold what
    the file itself lost. The side files go first, so a stop in between never leaves them beside a new file."""
    sides = ("-wal", "-shm", "-journal", "")
    aside, n = f"{db_path}.corrupt", 0
    while any(os.path.lexists(aside + suffix) for suffix in sides):       # an earlier backup is never replaced
        n += 1
        aside = f"{db_path}.corrupt.{n}"
    for suffix in sides:
        with contextlib.suppress(FileNotFoundError):
            os.rename(f"{db_path}{suffix}", aside + suffix)
    return pathlib.Path(aside)


def connect(db_path: pathlib.Path, ext: Extension = DEFAULT_EXTENSION, step=None) -> sqlite3.Connection:
    """The index opened for writing, with the current tables. A file that is not ours is refused. A damaged one of ours
    is set aside, not deleted."""
    db_path = pathlib.Path(db_path).resolve()       # the file the lock is for, whatever link it was named by
    kind, why = classify(db_path, ext)
    if why:
        raise home.Problem(f"{db_path} {why}")
    if kind != DAMAGED:
        try:
            return _open(db_path, ext, step)
        except sqlite3.DatabaseError as exc:
            if not _corrupt(exc):
                raise
    set_aside(db_path)
    return _open(db_path, ext)


def _open(db_path: pathlib.Path, ext: Extension, step=None) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30)
    try:
        return _prepare(conn, db_path, ext, step)
    except BaseException:
        conn.close()
        raise


def _prepare(conn: sqlite3.Connection, db_path: pathlib.Path, ext: Extension, step=None) -> sqlite3.Connection:
    """Bring the tables up to date. A file from an older version of the same layout is thrown away."""
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        found = conn.execute("SELECT value FROM meta WHERE key IN ('schema', 'schema_version') ORDER BY key").fetchone()
    except sqlite3.Error as exc:
        if _corrupt(exc):
            raise
        if "no such column" in str(exc):
            raise sqlite3.DatabaseError("malformed meta table") from exc
        found = None
    if found and found[0] != ext.schema_version:
        if found[0] not in ext.compatible_upgrade_versions:     # connect() refused it already, unless it changed since
            raise home.Problem(f"{db_path} {search.other_layout(found[0], ext)}")
        conn.close()
        for suffix in ("", "-wal", "-shm"):
            with contextlib.suppress(OSError):
                pathlib.Path(str(db_path) + suffix).unlink()
        conn = sqlite3.connect(str(db_path), timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    search_tables = "SELECT name FROM sqlite_master WHERE name IN ('docs_fts', 'docs_tri')"
    had = {r[0] for r in conn.execute(search_tables)}
    _number_marks(conn)
    _fill_new(conn, had, step)
    conn.executescript(schema.TABLES)
    for statement in ext.extra_ddl:
        conn.executescript(statement)
    if not conn.execute("SELECT 1 FROM meta WHERE key='shared_noted'").fetchone():
        # Built before shared records were noted: every source is read once more, which notes them. The mark is
        # written together with the reset, so a build that stops in between does the reset again.
        with conn:
            conn.execute("UPDATE source SET fingerprint=''")
            conn.execute("INSERT OR REPLACE INTO meta VALUES('shared_noted', '1')")
    try:
        conn.executescript(schema.TRIGRAM)
    except sqlite3.Error:
        pass
    has = {r[0] for r in conn.execute(search_tables)}
    conn.execute("INSERT OR REPLACE INTO meta VALUES('schema', ?)", (ext.schema_version,))
    conn.execute("INSERT OR REPLACE INTO meta VALUES('trigram', ?)", (str(int("docs_tri" in has)),))
    conn.commit()
    return conn


def _fill_new(conn: sqlite3.Connection, had: set, step=None) -> None:
    """Make a search table that is new to a file with records, and fill it from them. Both in one transaction: a table
    left empty by a build that was stopped would pass for a full one, and its records would never be found."""
    if len(had) == 2 or not conn.execute("SELECT 1 FROM sqlite_master WHERE name='docs'").fetchone() or \
            not conn.execute("SELECT 1 FROM docs LIMIT 1").fetchone():
        return
    for name, statement in (("docs_fts", schema.WORDS), ("docs_tri", schema.TRIGRAM)):
        if name in had:
            continue
        with conn:
            conn.execute("BEGIN")
            try:
                conn.execute(statement)
            except sqlite3.Error as exc:
                if name == "docs_tri" and "no such tokenizer" in str(exc):      # search still works on words
                    continue
                raise
            if step:
                step(f"rebuilding the search index ({name})")
            conn.execute(f"INSERT INTO {name}({name}) VALUES('rebuild')")


def _number_marks(conn: sqlite3.Connection) -> None:
    """Give a lesson_marks table from before `nth` that column, which is part of the key, and keep its rows."""
    columns = {r[1] for r in conn.execute("PRAGMA table_info(lesson_marks)")}
    if columns and "nth" not in columns:
        rows = conn.execute("SELECT lesson_id, verdict, pr_ref, marked_at FROM lesson_marks").fetchall()
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DROP TABLE lesson_marks")
            conn.execute(schema.MARKS)
            conn.executemany("INSERT INTO lesson_marks VALUES(?,?,?,?,0)", rows)


def _from_snapshot(db_path: pathlib.Path, ext: Extension = DEFAULT_EXTENSION) -> bool:
    """Whether the file came from `kb snapshot load` and was not built here since. A file that is there but cannot be
    read counts as one, so a background refresh never replaces what it could not check. One of another layout does not:
    it is refused, and said so, by the build."""
    try:
        db_path.stat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        if foreign(db_path, ext):
            return False
        with contextlib.closing(search.read_only(db_path)) as conn:
            return bool(conn.execute("SELECT 1 FROM meta WHERE key='snapshot_loaded'").fetchone())
    except (sqlite3.Error, OSError):
        return True
