"""Export and load snapshots of the index as a single .tar.gz archive."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import pathlib
import re
import sqlite3
import sys
import tarfile
import tempfile

from . import home, index, schema, search, store, text
from .ext import DEFAULT_EXTENSION, Extension

FORMAT = 1
MANIFEST_NAME = "manifest.json"
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_FILE_BYTES = 8 * 1024 * 1024 * 1024
CHUNK_SIZE = 256 * 1024
BUSY_SECONDS = 5        # how long loading waits for a build or reader of a file it is about to replace
SHARE_WARNING = ("Warning: this archive may contain indexed project text, shared notes, lessons and rules, and local file "
                 "paths. Share it only with people who are allowed to read all of that.")
EVERY_PROJECT = "It holds the records of every project."
_VALID_NAME = re.compile(r"(global|projects/[A-Za-z0-9._-]+)\.db")
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def _validate_name(name: object) -> str:
    if not isinstance(name, str) or not name:
        raise ValueError("snapshot member name must be a non-empty string")
    if name.startswith("/") or ".." in name or "\\" in name or not _VALID_NAME.fullmatch(name):
        raise ValueError(f"unsafe snapshot member name: {name!r}")
    return name


def _validate_manifest(raw: bytes, ext: Extension) -> dict:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f"invalid {MANIFEST_NAME}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{MANIFEST_NAME} must be a JSON object")
    fmt = data.get("format")
    if type(fmt) is not int or fmt != FORMAT:
        raise ValueError(f"unsupported snapshot format: {fmt!r} (expected {FORMAT})")
    ver = data.get("schema")
    if ver != ext.schema_version:
        raise ValueError(f"unsupported snapshot schema: {ver!r} (expected {ext.schema_version!r})")
    files = data.get("files")
    if not isinstance(files, list):
        raise ValueError(f"{MANIFEST_NAME} files entry must be a list")
    seen = set()
    for entry in files:
        if not isinstance(entry, dict):
            raise ValueError(f"{MANIFEST_NAME} file entries must be objects")
        name = _validate_name(entry.get("name"))
        if name in seen:
            raise ValueError(f"duplicate file in {MANIFEST_NAME}: {name}")
        seen.add(name)
        size = entry.get("bytes")
        if type(size) is not int or size < 0 or size > MAX_FILE_BYTES:
            raise ValueError(f"invalid size for {name} in {MANIFEST_NAME}: {size!r}")
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
            raise ValueError(f"invalid sha256 for {name} in {MANIFEST_NAME}")
    return data


def _sha256_file(path: pathlib.Path) -> tuple:
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            h.update(chunk)
    return total, h.hexdigest()


def _backup_db(src_path: pathlib.Path, dst_path: pathlib.Path, ext: Extension) -> dict:
    src = search.read_only(src_path, 30)
    try:
        dst = sqlite3.connect(str(dst_path), timeout=30)
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE").fetchone()
            dst.commit()
            try:
                meta = dict(dst.execute("SELECT key, value FROM meta"))
            except sqlite3.Error:
                meta = {}
            found_schema = meta.get("schema")
            if found_schema and found_schema != ext.schema_version:
                raise ValueError(f"{src_path.name} has schema {found_schema!r}, expected {ext.schema_version!r}")
            try:
                docs = dst.execute("SELECT count(*) FROM docs").fetchone()[0]
            except sqlite3.Error:
                docs = 0
        finally:
            dst.close()
    finally:
        src.close()
    size, digest = _sha256_file(dst_path)
    return {"bytes": size, "sha256": digest, "docs": int(docs), "shard": str(meta.get("shard", ""))}


def _collect_files(state_dir: pathlib.Path, only) -> list:
    """(name in the archive, file, the project it is cut down to or '') of every index file to export."""
    wanted = {str(repo).strip().lower(): str(repo) for repo in only or ()}
    if "" in wanted:
        raise home.Problem("--repo is empty")
    if "global" in wanted and len(wanted) > 1:
        raise home.Problem("the global index holds the records of every project, so it does not go into the archive of "
                           "one. Export --repo global by itself, or leave out --repo for everything")
    projects_dir = state_dir / "projects"
    if wanted and "global" not in wanted:
        found = [(f"projects/{home.slug_file(repo)}.db", projects_dir / f"{home.slug_file(repo)}.db", repo) for repo in sorted(wanted)]
        missing = [wanted[repo] for _, path, repo in found if not path.is_file()]
        if missing:
            raise FileNotFoundError(f"no index for {', '.join(missing)} in {state_dir}. Run `kb build` first.")
        return [(_validate_name(name), path, repo) for name, path, repo in found]
    out = [("global.db", state_dir / "global.db", "")] if (state_dir / "global.db").is_file() else []
    if not wanted and projects_dir.is_dir():
        out += [(_validate_name(f"projects/{path.name}"), path, "") for path in sorted(projects_dir.glob("*.db")) if path.is_file()]
    return out


def _names_project(pr_ref: str, repo: str) -> bool:
    """Whether the reference of a mark is surely about this project: owner/name#12, or the web address of such a pull
    request. Nothing else may stand beside it."""
    return bool(re.fullmatch(r"(?:https?://[a-z0-9.:-]+/)?" + re.escape(repo) + r"(?:#|/pull/|/pulls/|/-/merge_requests/)[0-9]+/?",
                             pr_ref.strip().lower()))


def _kept_marks(marks, lessons_of: dict, repo: str):
    """The marks that belong to this project. A mark names a lesson, and maybe a pull request. On a lesson that every
    project shares, only a reference to this project says so. On a lesson of this project a bare number, or nothing, is
    about it too. Whatever cannot be told is left out."""
    for lesson_id, verdict, pr_ref, *rest in marks:
        owner = lessons_of.get(lesson_id)
        if owner and (_names_project(pr_ref, repo) or (owner == repo and re.fullmatch(r"\s*(?:#?[0-9]+)?\s*", pr_ref))):
            yield (lesson_id, verdict, pr_ref, *rest)


def _cut_down(whole: pathlib.Path, dst_path: pathlib.Path, name: str, repo: str, ext: Extension) -> dict:
    """Write a new database with only what is about one project, or is our own word about every project. Rows are picked
    out one table at a time into an empty file. Deleting the others from a copy would leave their text in its free
    pages. The records of a source are no longer all of it, so each source is read again by the next build."""
    with contextlib.closing(sqlite3.connect(str(whole))) as src, contextlib.closing(sqlite3.connect(str(dst_path))) as dst:
        meta = dict(src.execute("SELECT key, value FROM meta"))
        if meta.get("shard", "").lower() != repo:       # two names can share one file name: a__b/c and a/b__c
            raise home.Problem(f"{name} is the index of {text.quoted(meta.get('shard') or 'no project')}, not of {repo}. "
                               "Run `kb build` first")
        dst.executescript(schema.TABLES)
        for statement in ext.extra_ddl:      # only indexes: _refuse_extra_tables() saw to that
            dst.executescript(statement)
        trigram = bool(src.execute("SELECT 1 FROM sqlite_master WHERE name='docs_tri'").fetchone())
        if trigram:
            dst.executescript(schema.TRIGRAM)

        def copy(table, rows):
            width = len(schema.tables()[table])
            dst.executemany(f"INSERT INTO {table} VALUES({','.join('?' * width)})", rows)
        # An imported record that names no project is stored as global too, but nobody said that it is about all of them.
        kept = "FROM docs WHERE repo = ? OR (repo = 'global' AND layer = 'kb')"
        copy("docs", src.execute(f"SELECT {', '.join(c[0] for c in schema.tables()['docs'])} {kept}", (repo,)))
        copy("doc_paths", src.execute(f"SELECT doc, path FROM doc_paths WHERE doc IN (SELECT id {kept})", (repo,)))
        copy("antipatterns", src.execute("SELECT id, repo, pr_number, path_pattern, symbol_pattern, title, reason, replacement_ref, "
                                         "closed_date FROM antipatterns WHERE repo IN (?, 'global')", (repo,)))
        copy("git_trends", src.execute("SELECT repo, path, commits, churn_lines, revert_mentions, followup_refs, top_cochanges, days "
                                       "FROM git_trends WHERE repo = ?", (repo,)))
        owners = dict(dst.execute("SELECT CAST(json_extract(extra, '$.lesson_id') AS INTEGER), repo FROM docs "
                                  "WHERE kind = 'lesson' AND layer = 'kb'"))
        numbered = "nth" in {column[0] for column in schema.columns(src, "lesson_marks")}
        marks = src.execute(f"SELECT lesson_id, verdict, pr_ref, marked_at, {'nth' if numbered else '0'} FROM lesson_marks")
        copy("lesson_marks", _kept_marks(marks, owners, repo))
        # Only the sources of what is here, without the notes on what could not be read: those name other files.
        read_at = dict(src.execute("SELECT key, read_at FROM source"))
        counts = dst.execute("SELECT source_key, count(*) FROM docs GROUP BY source_key").fetchall()
        copy("source", [(key, "", count, read_at.get(key, ""), "") for key, count in counts])
        docs = sum(count for _, count in counts)
        dst.executemany("INSERT INTO meta VALUES(?, ?)", [
            *((key, meta[key]) for key in ("schema", "built_at", "shared_noted") if key in meta),
            ("trigram", str(int(trigram))), ("shard", repo), ("docs", str(docs))])
        dst.commit()
        for table in ("docs_fts", "docs_tri")[:1 + trigram]:
            dst.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")
        dst.commit()
        dst.executescript(schema.views(ext))
    size, digest = _sha256_file(dst_path)
    return {"bytes": size, "sha256": digest, "docs": docs, "shard": repo}


def _refuse_extra_tables(ext: Extension) -> None:
    """Only an extension knows which of its rows are about which project, so its files cannot be cut down safely."""
    extra = sorted(set(schema.tables(ext)) - set(schema.tables()))
    if extra:
        raise home.Problem(f"cannot export one project alone: the extension keeps tables of its own ({', '.join(extra)}), and what "
                           "they hold of other projects cannot be told. Leave out --repo to export everything")


def export(dest, *, state=None, only=None, step=None, ext: Extension = DEFAULT_EXTENSION) -> dict:
    """Write a consistent .tar.gz snapshot of index files from `state` to `dest`. Without `only` it is a full backup, and
    ["global"] is the global file as it is. Projects in `only` give one file each, cut down to that project and what our
    own notes, lessons and rules say about every project; the global file, which holds all projects, stays out.
    `step` gets a line before each slow step."""
    step = step or (lambda line: None)
    state_dir = pathlib.Path(state) if state is not None else home.state(ext)
    dest_path = pathlib.Path(dest)
    found = _collect_files(state_dir, only)
    if any(repo for _, _, repo in found):
        _refuse_extra_tables(ext)
    if not found:
        raise FileNotFoundError(f"no index files found in {state_dir}")
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_archive = None
    try:
        with tempfile.TemporaryDirectory(prefix="lessons-kb-snap-") as stage:
            stage_dir = pathlib.Path(stage)
            staged_files = []
            entries = []
            for name, src_path, repo in found:
                tmp_db = stage_dir / name.replace("/", "__")
                step(f"{name}: copying")
                info = _backup_db(src_path, tmp_db, ext)
                step(f"{name}: checking")
                try:        # what would be refused on loading is not exported in the first place
                    _verify_sqlite(tmp_db, name, ext)
                    if repo:
                        step(f"{name}: keeping only {repo}")
                        whole, tmp_db = tmp_db, stage_dir / f"only__{tmp_db.name}"
                        info = _cut_down(whole, tmp_db, name, repo, ext)
                        whole.unlink()
                        _verify_sqlite(tmp_db, name, ext)
                except ValueError as exc:
                    raise ValueError(f"{exc}. Run `kb build` here first, then export again.") from exc
                entries.append(dict(name=name, **info))
                staged_files.append((name, tmp_db, info["bytes"]))
            manifest = {"format": FORMAT, "schema": ext.schema_version, "created_at": _now(), "files": entries}
            manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

            fd, raw_tmp = tempfile.mkstemp(dir=str(dest_path.parent), prefix=dest_path.name + ".", suffix=".tmp")
            tmp_archive = pathlib.Path(raw_tmp)
            with os.fdopen(fd, "wb") as raw_out:
                with gzip.GzipFile(filename="", mode="wb", compresslevel=6, fileobj=raw_out) as gz:
                    with tarfile.open(fileobj=gz, mode="w") as tf:
                        m_info = tarfile.TarInfo(MANIFEST_NAME)
                        m_info.size = len(manifest_bytes)
                        m_info.mode = 0o644
                        m_info.type = tarfile.REGTYPE
                        tf.addfile(m_info, io.BytesIO(manifest_bytes))
                        for name, tmp_db, size in staged_files:
                            step(f"{name}: compressing")
                            f_info = tarfile.TarInfo(name)
                            f_info.size = size
                            f_info.mode = 0o644
                            f_info.type = tarfile.REGTYPE
                            with open(tmp_db, "rb") as handle:
                                tf.addfile(f_info, handle)
            archive_bytes = tmp_archive.stat().st_size
            os.replace(tmp_archive, dest_path)
            tmp_archive = None
    except BaseException:
        if tmp_archive is not None:
            with contextlib.suppress(OSError):
                tmp_archive.unlink()
        raise
    return dict(manifest, path=str(dest_path), bytes=archive_bytes)


def _read_bounded(stream, limit: int, label: str) -> bytes:
    chunks = []
    total = 0
    while True:
        chunk = stream.read(min(CHUNK_SIZE, limit - total + 1))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ValueError(f"{label} exceeds size limit of {limit} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _copy_member(stream, out_file, expected_bytes: int, label: str) -> str:
    h = hashlib.sha256()
    total = 0
    while True:
        chunk = stream.read(CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_FILE_BYTES:
            raise ValueError(f"{label} exceeds maximum file size of {MAX_FILE_BYTES} bytes")
        if total > expected_bytes:
            raise ValueError(f"{label} is larger than declared in {MANIFEST_NAME}")
        h.update(chunk)
        if out_file is not None:
            out_file.write(chunk)
    if total != expected_bytes:
        raise ValueError(f"{label} size mismatch: expected {expected_bytes} bytes, got {total}")
    return h.hexdigest()


_SCHEMA_ROWS = "SELECT type, name, tbl_name, sql FROM sqlite_master"


def _own_schemas(ext: Extension) -> list:
    """What the list of tables, indexes and views of a file of this layout may be."""
    own = schema.reference(ext)
    before = {row for row in own if row[:2] != ("table", "lesson_marks")} | {("table", "lesson_marks", "lesson_marks", schema.OLD_MARKS)}
    # Without docs_tri when it was built where SQLite has no trigram. A build brings an older lesson_marks up to date.
    return [own, before, *({row for row in one if not row[2].startswith("docs_tri")} for one in (own, before))]


def _verify_sqlite(path: pathlib.Path, label: str, ext: Extension) -> int:
    """Refuse a file that is not exactly an index of this version. Its list of tables, indexes and views is read
    first and compared with our own, before anything in the file is run: a view, trigger or computed column that we
    did not write could run its own SQL when the file is checked or searched."""
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    except sqlite3.Error as exc:
        raise ValueError(f"{label}: could not open SQLite database: {exc}") from exc
    try:
        try:
            conn.execute("PRAGMA trusted_schema=OFF")
            if any(conn.execute(f"PRAGMA {name}").fetchone()[0] for name in ("application_id", "user_version")):
                raise ValueError(f"{label}: carries application_id or user_version, so it is not an index of ours")
            found = {row for row in conn.execute(_SCHEMA_ROWS)      # SQLite's own table of planner statistics is fine
                     if not (row[0] == "table" and row[1] in ("sqlite_stat1", "sqlite_stat4"))}
        except sqlite3.Error as exc:
            raise ValueError(f"{label}: not a readable SQLite database: {exc}") from exc
        own = _own_schemas(ext)
        if found not in own:
            odd = sorted({f"{row[0]} {row[1]}" for row in found ^ own[0]})[:5]
            raise ValueError(f"{label}: not an index of this version (differs in: {', '.join(odd)}); "
                             "build it again with `kb build --full` where it was made")
        try:
            check = conn.execute("PRAGMA quick_check").fetchall()
            version = conn.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
            docs = int(conn.execute("SELECT count(*) FROM docs").fetchone()[0])
        except sqlite3.Error as exc:
            raise ValueError(f"{label}: SQLite check failed: {exc}") from exc
        if check != [("ok",)]:
            raise ValueError(f"{label}: SQLite quick_check did not return ok")
        if not version or version[0] != ext.schema_version:
            raise ValueError(f"{label}: database schema {version and version[0]!r} does not match {ext.schema_version!r}")
    finally:
        conn.close()
    kind, why = store.classify(path, ext)
    if kind != store.OURS:
        raise ValueError(f"{label}: {why or f'rejected as {kind}'}")
    return docs


def _mark_loaded(path: pathlib.Path) -> None:
    """Note in the file that it was loaded, so a background refresh does not replace it with what is (not) here."""
    with contextlib.closing(sqlite3.connect(str(path), timeout=10)) as conn, conn:
        conn.execute("INSERT OR REPLACE INTO meta VALUES('snapshot_loaded', '1')")


def _unlink_db(path: pathlib.Path) -> None:
    for suffix in ("", "-wal", "-shm"):
        with contextlib.suppress(OSError):
            pathlib.Path(str(path) + suffix).unlink()


def _settle(target: pathlib.Path, ext: Extension) -> None:
    """Make sure that a file about to be replaced is ours and that nobody is using it, and bring what waits in its log
    into the file itself. Until it is replaced it stays as usable as it was. Called with its lock held."""
    kind, why = store.classify(target, ext)
    if why:
        raise home.Problem(f"{target} {why}")
    if kind != store.OURS:
        return
    try:
        with contextlib.closing(sqlite3.connect(str(target), timeout=BUSY_SECONDS)) as conn:
            conn.execute("BEGIN IMMEDIATE")     # fails while another program writes
            conn.rollback()
            busy, left, moved = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.DatabaseError as exc:
        if store._corrupt(exc):     # ours, but damaged further in: _replace() sets it aside
            return
        raise RuntimeError(f"{target} is in use, so nothing was replaced: {exc}") from exc
    if busy or left != moved:
        raise RuntimeError(f"{target} is in use, so nothing was replaced. Try again when no other program reads it")


def _sound(target: pathlib.Path, ext: Extension) -> bool:
    kind = store.classify(target, ext)[0]
    return kind == store.MISSING or (kind == store.OURS and not search._unsaved(target))


def _replace(staged: pathlib.Path, target: pathlib.Path, ext: Extension) -> None:
    """Put a checked file in the place of one that _settle() accepted. Its side files go first: a log that stayed would
    be read as part of the new file."""
    _settle(target, ext)
    if not _sound(target, ext):
        store.set_aside(target)
    for suffix in ("-wal", "-shm", "-journal"):
        with contextlib.suppress(FileNotFoundError):        # any other error stops here, with the old file in place
            os.unlink(f"{target}{suffix}")
    os.replace(staged, target)


def _ensure_dir(folder: pathlib.Path, created: list) -> None:
    if not folder.exists():
        missing = []
        cur = folder
        while not cur.exists():
            missing.append(cur)
            if cur.parent == cur:
                break
            cur = cur.parent
        folder.mkdir(parents=True, exist_ok=True)
        created.extend(missing)


def load(src, *, state=None, replace: bool = True, step=None, ext: Extension = DEFAULT_EXTENSION) -> dict:
    """Verify and load a .tar.gz snapshot into `state` under the build lock. The whole archive is checked first. Then
    every file to replace is locked and checked, and only when all of them are free is the first one replaced. A file that
    is not ours is never replaced, and nothing is loaded beside one that holds the place of the global index.
    `step` gets a line before each slow step."""
    step = step or (lambda line: None)
    src_path = pathlib.Path(src)
    state_dir = pathlib.Path(state) if state is not None else home.state(ext)
    with index._lock(state_dir / "build", wait=True, step=step) as mine:
        if not mine:
            raise RuntimeError(f"could not acquire index lock for {state_dir}")
        index.refuse_foreign(state_dir / "global.db", ext)
        staged = []
        skipped = []
        created_dirs = []
        current_tmp = None
        try:
            try:
                with tarfile.open(str(src_path), mode="r|gz") as tf:
                    first = tf.next()
                    if first is None:
                        raise ValueError("snapshot archive is empty")
                    if first.name != MANIFEST_NAME:
                        raise ValueError(f"first archive member must be {MANIFEST_NAME}")
                    if not first.isreg():
                        raise ValueError(f"{MANIFEST_NAME} must be a regular file")
                    if first.size < 0 or first.size > MAX_MANIFEST_BYTES:
                        raise ValueError(f"{MANIFEST_NAME} exceeds size limit of {MAX_MANIFEST_BYTES} bytes")
                    m_stream = tf.extractfile(first)
                    if m_stream is None:
                        raise ValueError(f"could not read {MANIFEST_NAME}")
                    manifest = _validate_manifest(_read_bounded(m_stream, MAX_MANIFEST_BYTES, MANIFEST_NAME), ext)
                    expected = {entry["name"]: entry for entry in manifest["files"]}
                    seen = set()

                    while True:
                        member = tf.next()
                        if member is None:
                            break
                        name = _validate_name(member.name)
                        if name not in expected:
                            raise ValueError(f"unexpected archive member not in {MANIFEST_NAME}: {name}")
                        if name in seen:
                            raise ValueError(f"duplicate archive member: {name}")
                        if not member.isreg():
                            raise ValueError(f"archive member is not a regular file: {name}")
                        entry = expected[name]
                        if member.size < 0 or member.size > MAX_FILE_BYTES:
                            raise ValueError(f"{name} exceeds maximum file size of {MAX_FILE_BYTES} bytes")
                        if member.size > entry["bytes"]:
                            raise ValueError(f"{name} is larger than declared in {MANIFEST_NAME}")
                        stream = tf.extractfile(member)
                        if stream is None:
                            raise ValueError(f"could not read archive member: {name}")
                        step(f"{name}: reading")
                        target = (state_dir / name).resolve()       # the file itself, whatever link names it, as a build does
                        if not replace and target.exists():
                            digest = _copy_member(stream, None, entry["bytes"], name)
                            if digest != entry["sha256"]:
                                raise ValueError(f"sha256 mismatch for {name}")
                            seen.add(name)
                            skipped.append(name)
                            continue
                        index.refuse_foreign(target, ext)       # before any file is replaced: that starts after the last member
                        _ensure_dir(target.parent, created_dirs)
                        fd, raw_tmp = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".", suffix=".tmp")
                        current_tmp = pathlib.Path(raw_tmp)
                        with os.fdopen(fd, "wb") as out_file:
                            digest = _copy_member(stream, out_file, entry["bytes"], name)
                        if digest != entry["sha256"]:
                            raise ValueError(f"sha256 mismatch for {name}")
                        step(f"{name}: checking")
                        docs = _verify_sqlite(current_tmp, name, ext)
                        _mark_loaded(current_tmp)
                        staged.append((name, current_tmp, target, docs))
                        current_tmp = None
                        seen.add(name)
            except (tarfile.TarError, EOFError) as exc:
                raise ValueError(f"invalid snapshot archive: {exc}") from exc

            missing = sorted(set(expected) - seen)
            if missing:
                raise ValueError(f"snapshot archive is missing files listed in {MANIFEST_NAME}: {', '.join(missing)}")

            loaded = []
            total_docs = 0
            with contextlib.ExitStack() as locks:
                for _, _, target, _ in staged:
                    if not locks.enter_context(index._lock(target, BUSY_SECONDS, step)):
                        raise RuntimeError(f"{target} is in use by a build or a reader, so nothing was replaced. Try again later")
                    _settle(target, ext)
                while staged:
                    name, tmp_path, target, docs = staged[0]
                    _replace(tmp_path, target, ext)
                    staged.pop(0)
                    loaded.append(name)
                    total_docs += docs
            return {"loaded": loaded, "skipped": skipped, "docs": total_docs}
        except BaseException:
            if current_tmp is not None:
                _unlink_db(current_tmp)
            for _, tmp_path, _, _ in staged:
                _unlink_db(tmp_path)
            for folder in sorted(created_dirs, key=lambda p: len(p.parts), reverse=True):
                with contextlib.suppress(OSError):
                    folder.rmdir()
            raise


def main(argv=None, ext: Extension = DEFAULT_EXTENSION) -> int:
    parser = argparse.ArgumentParser(prog="kb snapshot", description="Export or load index snapshots.")
    sub = parser.add_subparsers(dest="command", required=True)
    p_exp = sub.add_parser("export", help="Write a snapshot archive.", description=(
        "Write a snapshot archive. Without --repo it is a full backup: the global index and every project. " + SHARE_WARNING))
    p_exp.add_argument("file", help="Destination .tar.gz path.")
    p_exp.add_argument("--repo", action="append", default=[], metavar="OWNER/NAME", help=(
        "Include only this project; repeat it for more. Shared notes, lessons and rules are included. Left out are "
        "global.db, records of other projects, imported records that name no project, and marks that cannot be tied to "
        "this project. `--repo global` exports only global.db, which holds the records of every project."))
    p_load = sub.add_parser("load", help="Verify and load a snapshot archive.")
    p_load.add_argument("file", help="Source .tar.gz path.")
    p_load.add_argument("--keep", action="store_true", help="Skip files that already exist.")
    args = parser.parse_args(argv)

    def step(line):
        print(line, file=sys.stderr)
    try:
        if args.command == "export":
            res = export(args.file, only=args.repo or None, step=step, ext=ext)
            print(f"Exported {len(res['files'])} file(s) ({res['bytes']} bytes) to {res['path']}")
            if any(entry["name"] == "global.db" for entry in res["files"]):
                print(EVERY_PROJECT)
            else:
                print(f"Only {', '.join(entry['shard'] for entry in res['files'])} and shared notes, lessons and rules are included.")
            print(SHARE_WARNING)
        else:
            res = load(args.file, replace=not args.keep, step=step, ext=ext)
            print(f"Loaded {len(res['loaded'])} file(s), skipped {len(res['skipped'])} ({res['docs']} docs)")
    except (ValueError, OSError, RuntimeError, sqlite3.Error, home.Problem) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
