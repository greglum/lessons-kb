"""No test may see the knowledge home, index, git settings or environment of the machine it runs on."""

from __future__ import annotations

import contextlib
import functools
import os
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from lessons_kb import schema

SRC = Path(__file__).resolve().parents[1] / "src"


@functools.lru_cache(maxsize=None)
def real_git() -> str:
    """The git behind Apple's /usr/bin/git, which is ten times slower without a real HOME; "" when there is none to use."""
    if sys.platform != "darwin" or shutil.which("git") != "/usr/bin/git" or not shutil.which("xcrun"):
        return ""
    done = subprocess.run(["xcrun", "-f", "git"], capture_output=True, text=True, check=False)
    found = done.stdout.strip()
    return found if done.returncode == 0 and found and os.path.isfile(found) and os.access(found, os.X_OK) else ""


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    found = real_git()      # looked up while HOME is still the real one
    if found:
        monkeypatch.setenv("PATH", os.path.dirname(found) + os.pathsep + os.environ.get("PATH", os.defpath))
    for name in [n for n in os.environ if n.startswith(("KB_", "GIT_"))]:
        monkeypatch.delenv(name)
    unused = tmp_path / "unused"
    for name in ("HOME", "KB_HOME", "KB_STATE"):
        monkeypatch.setenv(name, str(unused / name))
    monkeypatch.setenv("KB_REFRESH_MINUTES", "0")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)


def clean_env(root: Path, **more) -> dict:
    """The whole environment of a child process: an empty HOME, and nothing taken from the one that runs the tests."""
    root.mkdir(parents=True, exist_ok=True)
    return {"TMPDIR": str(root), "PATH": os.environ["PATH"], "HOME": str(root / "no-home"), "PYTHONPATH": str(SRC),
            "KB_HOME": str(root / "home"), "KB_STATE": str(root / "state"), "KB_REFRESH_MINUTES": "0", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull, "PYTHONDONTWRITEBYTECODE": "1", **more}


def kb(env: dict, *args, cwd=None, stdin="") -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "lessons_kb.cli", *map(str, args)], env=env, cwd=cwd, input=stdin,
                          capture_output=True, encoding="utf-8", timeout=60, check=False)


PRECIOUS = "CREATE TABLE precious (words TEXT); INSERT INTO precious VALUES('not ours to delete');"
META = "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"


def foreign_db(path: Path, version="5", pending=False, *, key: str = "schema", script: str = META + PRECIOUS) -> dict:
    """A database that another program built, and every file of it by name. `pending` leaves its last changes in the
    log beside it, as a program that was killed does. As text it is the version that the file itself still names.
    `script` makes its tables, and `key` is where it keeps its version; without a version it names none."""
    path.parent.mkdir(parents=True, exist_ok=True)
    made = path.with_name("made-elsewhere")
    with contextlib.closing(sqlite3.connect(made)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(script)
        if isinstance(pending, str):
            conn.execute("INSERT INTO meta VALUES(?, ?)", (key, pending))
            conn.commit()
        if pending:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if version is not None:
            conn.execute("INSERT OR REPLACE INTO meta VALUES(?, ?)", (key, version))
        conn.commit()
        if pending:
            for suffix in ("", "-wal", "-shm"):
                shutil.copyfile(f"{made}{suffix}", f"{path}{suffix}")
    if not pending:
        shutil.copyfile(made, path)
    for left in path.parent.glob("made-elsewhere*"):
        left.unlink()
    return db_files(path)


# Files that say or look as if they were ours, and are not.
LOOKALIKES = {
    "our version": dict(version="1"),
    "our version, in the log": dict(version="1", pending=True),
    "our version under another key": dict(version="1", key="schema_version"),
    "our tables, version under another key": dict(version="1", key="schema_version", script=schema.TABLES),
    "our tables and one more": dict(version="1", script=schema.TABLES + PRECIOUS),
    "our tables and a trigger": dict(version="1", script=schema.TABLES + "CREATE TRIGGER t AFTER INSERT ON docs BEGIN SELECT 1; END;"),
    "only a meta table with rows": dict(version="1", script=META),
    "docs of another shape": dict(version="1", script=META + "CREATE TABLE docs (id INTEGER PRIMARY KEY, words TEXT);"),
    "docs of another shape, no version": dict(version=None, script="CREATE TABLE docs (words TEXT); INSERT INTO docs VALUES('mine');"),
    "only docs_fts with rows": dict(version=None, script="CREATE VIRTUAL TABLE docs_fts USING fts5(title, body); INSERT INTO docs_fts VALUES('keep', 'mine');"),
    "only docs_fts empty": dict(version=None, script="CREATE VIRTUAL TABLE docs_fts USING fts5(title, body);"),
    "a table of a module that is not here": dict(version="1", script=META + "CREATE VIRTUAL TABLE v USING fts5(x);"),
    "claimed by its number": dict(version="1", script=schema.TABLES + "PRAGMA user_version=7;"),
    "text": b"a list somebody keeps in a file that ends in .db\n" * 40,
    "short text": b"note",
    "damaged, of nobody we know": b"SQLite format 3\0" + b"\xff" * 5000,
}


def lookalike(path: Path, case: str) -> dict:
    made = LOOKALIKES[case]
    if isinstance(made, dict):
        foreign_db(path, **made)
        if "module" in case:
            path.write_bytes(path.read_bytes().replace(b"USING fts5(x)", b"USING absn(x)"))
        return db_files(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(made)
    return db_files(path)


def damage(path: Path) -> bytes:
    """Break the first page of an index of ours below its good header, and return what the file is now."""
    raw = bytearray(path.read_bytes())
    raw[100:4096] = b"\xff" * 3996
    path.write_bytes(raw)
    return bytes(raw)


def db_files(path: Path) -> dict:
    """The database, its side files and any copy moved aside. The lock file a builder takes is not one of them."""
    return {p.name: p.read_bytes() for p in path.parent.glob(path.name + "*") if p.suffix != ".lock"}


def git(cwd, *args, **env) -> None:
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false",
                    *args], check=True, capture_output=True,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, **env})
