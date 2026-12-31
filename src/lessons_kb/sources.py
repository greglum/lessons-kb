"""What the index reads. Each source has a key, a cheap fingerprint and a reader that yields records.

A record is a dict: doc_id, repo, kind, layer, title, body, citation, updated_at, and optionally is_bot, pr_number,
author, verdict, paths, symbols, extra. No source is ever changed. "Could not read" is never told as "is empty":
    Unreadable, raised while a source is read: nothing of this read is saved and the index keeps what it had.
    Source.note, set when only a part could not be read: that part is named, the rest is saved and nothing is removed.
    Incomplete, raised at the end of a read: the same as a note, for what shows only while reading.
A source that is gone is simply not listed, and one that is empty yields nothing: only then are its records removed.
Whether something is gone is decided once, when the sources are listed, and only "no such file" means gone. What was
listed and is missing a moment later could not be read.
"""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import fnmatch
import functools
import hashlib
import json
import os
import pathlib
import re
import stat

from . import home, text
from . import lessons as lesson_numbers
from .ext import DEFAULT_EXTENSION, Extension

BODY_LIMIT = 8000          # characters of one outside text kept; a longer one is cut
TREND_DAYS = 60
TREND_FILES = 200
NOTE_CHARS = 5             # a shorter note entry says nothing on its own
EXTERNAL = "external"      # the layer of every imported record: outside text, always shown as a quote


class Unreadable(Exception):
    """A source is there but could not be read this time. The message says which and why."""


class Incomplete(Exception):
    """Raised by a reader after its last record: some of the source was malformed. The message says what and where."""


class Source:
    def __init__(self, key: str, fingerprint, read, note: str = "", rows=None):
        self.key, self.fingerprint, self.read, self.note = key, fingerprint, read, note
        self.rows = rows          # git and rules: the rows of the plain table


def _unread(key: str, why: str) -> Source:
    """A source that could not even be opened. It has no fingerprint, so no build takes it for unchanged."""
    def read():
        raise Unreadable(why)
    return Source(key, None, read)


def project_of(key: str) -> str:
    """The project a source is about, from its key: owner/repo of `git:owner/repo`, '' for one all projects share."""
    kind, _, repo = key.partition(":")
    return repo if kind not in ("notes", "jsonl") and home.REPO_NAME.fullmatch(repo) else ""


def scoped(source: Source, repo: str) -> Source:
    """The same source, keeping only the records about one project and the ones that apply to every project."""
    keep = {repo.lower(), "global"}

    def read():
        return (rec for rec in source.read() if str(rec.get("repo") or "global").lower() in keep)
    return Source(source.key, source.fingerprint, read, source.note, source.rows)


def _bytes(path) -> bytes:
    """A file name as the system has it, which need not be UTF-8."""
    try:
        return os.fsencode(path)
    except UnicodeEncodeError:
        return text.printable(path).encode("utf-8")


def _is_there(path) -> bool:
    """Whether the path exists. Not being able to look is an error, never a no."""
    try:
        os.stat(path)
    except FileNotFoundError:
        return False
    return True


def _names(folder, pattern: str) -> list:
    """The matching files of a folder, in order. A folder that is not there has none; one that cannot be listed is an
    error, which `Path.glob` would hide."""
    try:
        return [pathlib.Path(folder) / n for n in sorted(os.listdir(folder)) if fnmatch.fnmatch(n, pattern)]
    except FileNotFoundError:
        return []


def _listing(*folders, pattern: str = "*.md") -> tuple:
    """(files, fingerprint, what could not be read) of the matching files of some folders. A missing folder is empty."""
    files, problems, digest = [], [], hashlib.sha1()
    for folder in folders:
        try:
            found = _names(folder, pattern)
        except OSError as exc:
            problems.append(f"cannot list {folder}: {exc.strerror}")
            continue
        for p in found:
            try:
                st = p.stat()
            except FileNotFoundError:       # removed just now, or a link to nothing
                continue
            except OSError as exc:
                problems.append(f"cannot read {p}: {exc.strerror}")
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            if not os.access(p, os.R_OK):
                problems.append(f"cannot read {p}: no permission")
                continue
            files.append(p)
            digest.update(_bytes(p) + f"\0{st.st_mtime_ns}\0{st.st_size}\n".encode())
    return files, digest.hexdigest()[:16], problems


def _read(path) -> str:
    try:
        return pathlib.Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise Unreadable(f"cannot read {text.printable(path)}: {exc.strerror}") from exc


def _note(problems: list) -> str:
    return text.one_line("; ".join(problems), 500)


# ---------- our own words: lessons, notes, rules ----------

def lessons(ext: Extension = DEFAULT_EXTENSION) -> Source:
    files, fp, problems = _listing(home.home(ext) / "kb" / "lessons", pattern="[0-9]*.md")

    def read():
        malformed = []
        for path in files:
            fields, body = text.front_matter(_read(path))
            try:
                number = lesson_numbers.lesson_id(fields.get("id", ""))
                if not fields.get("title"):
                    raise ValueError("expected a title")
            except ValueError as exc:
                malformed.append(f"{path}: a lesson needs an id and a title ({exc})")
                continue
            yield {
                "doc_id": f"lesson:{number}", "repo": fields.get("repo") or "global", "kind": "lesson",
                "layer": "kb", "title": fields["title"], "body": (fields.get("ask", "") + "\n" + body).strip(),
                "citation": f"lesson {number} ({text.printable(path.name)})", "updated_at": fields.get("date", ""),
                "paths": text.paths_in(body), "symbols": text.symbols_in(body),
                "extra": {"lesson_id": number, "ask": fields.get("ask", ""), "file": text.printable(path)},
            }
        if malformed:
            raise Incomplete(_note(malformed))
    return Source("lessons", fp, read, _note(problems))


PROJECTS = "projects"   # stands for the list of projects while it cannot be read; which ones there are is then unknown
CONFIG = "config"       # stands for config.json while it cannot be read; the note folders it names are then unknown


def read_config(ext: Extension = DEFAULT_EXTENSION) -> tuple:
    """(config.json with the note folders that can be used, what is wrong with it)."""
    path = home.home(ext) / "config.json"
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, ""
    except (OSError, ValueError, RecursionError) as exc:
        return {}, f"cannot read {path}: {exc}"
    listed = config.get("sources", []) if isinstance(config, dict) else None
    if not isinstance(listed, list):
        return {}, f"cannot read {path}: expected an object, with a list of sources if it has any"
    good, wrong = [], []
    for src in listed:
        try:
            if not (isinstance(src, dict) and isinstance(src.get("path"), str) and src["path"]):
                raise home.Problem("every source needs a path")
            home.usable_path(src["path"])
            good.append(src)
        except home.Problem as exc:
            wrong.append(str(exc))
    return {"sources": good}, f"cannot read {path}: {'; '.join(dict.fromkeys(wrong))}" if wrong else ""


def entries(raw: str):
    """The parts of a note worth finding: (line, heading, text). Short ones count, a bare table rule does not."""
    for line, head, body in text.split_entries(raw):
        if len(body) >= NOTE_CHARS and re.search(r"\w", body):
            yield line, head, body


def _note_repo(path: pathlib.Path, fields: dict) -> str:
    """The project a note names itself: `repo:` (or `upstream:`), else a file name like owner__repo.md."""
    named = fields.get("repo") or fields.get("upstream") or ""
    return named or (text.printable(path.stem).replace("__", "/", 1) if "__" in path.stem else "")


def note_source(name: str, base: pathlib.Path, *, about=("maintainers", "projects"), free=(("notes", "note"),),
                whole: bool = False, skip=None):
    """The notes in one folder as a source, one record per paragraph or list item. None when there are none.
    `about` are the subfolders with one note per project and history/ beside it. `free` are the other ones, each with
    the kind of its records. `whole` also reads the notes in the folder itself. `skip` says which files to leave out."""
    base, label = pathlib.Path(base), text.printable(name)
    about, kinds = [base / one for one in about], {base / folder: kind for folder, kind in free}
    files, fp, problems = _listing(*kinds, *about, *(folder / "history" for folder in about), *([base] if whole else []))
    if skip:        # the fingerprint still covers what is left out, which costs a read and never misses a change
        files = [path for path in files if not skip(path)]
    if whole and not problems and not _is_there(base):
        problems.append(f"cannot find {base}, which config.json names")
    if not files and not problems:
        return None

    def read():
        texts = {path: _read(path) for path in files}
        headers = {path: text.front_matter(raw)[0] for path, raw in texts.items()}
        owners = {path.stem.lower(): _note_repo(path, headers[path]) for path in files if path.parent in about}
        owners = {stem: repo for stem, repo in owners.items() if repo}
        stems = sorted(owners, key=len, reverse=True)
        for path in files:
            fields, stem = headers[path], path.stem.lower()
            of_project = path.parent in about or path.parent.name == "history"
            kind = (kinds.get(path.parent, "note") if not of_project
                    else "history_entry" if path.parent.name == "history" else "maintainer_rule")
            repo = _note_repo(path, fields)
            if not repo and of_project:     # widget-reviews.md belongs to the project of widget.md
                repo = owners.get(next((s for s in stems if stem == s or stem.startswith(s + "-")), ""), "")
            title = fields.get("title") or text.printable(path.stem)
            for line, head, body in entries(texts[path]):
                yield {
                    "doc_id": f"note:{label}/{text.printable(path.relative_to(base))}#L{line}", "repo": repo or "global", "kind": kind,
                    "layer": "kb", "title": f"{title}: {head}" if head else title, "body": body,
                    "citation": f"{text.printable(path)}:{line}", "updated_at": fields.get("checked") or fields.get("date", ""),
                    "paths": text.paths_in(body), "symbols": text.symbols_in(body),
                }
    return Source(f"notes:{label}", fp, read, _note(problems))


def unread_config(problem: str) -> list:
    """What stands for the note folders of a config.json that could not be read, so none of them is taken for gone."""
    return [_unread(CONFIG, problem)] if problem else []


def unread_projects(ext: Extension = DEFAULT_EXTENSION) -> list:
    """The same for a list of projects that is damaged."""
    problem = home.registry_problem(ext)
    return [_unread(PROJECTS, problem)] if problem else []


def notes(ext: Extension = DEFAULT_EXTENSION) -> list:
    """Free notes and project notes with their history parts: one source per folder that has any."""
    config, problem = read_config(ext)
    found = [note_source(name, base, whole=name != "home") for name, base in home.note_folders(config, ext)]
    return unread_config(problem) + [source for source in found if source]


def rule_files(ext: Extension = DEFAULT_EXTENSION) -> tuple:
    """(files, folders that could not be listed)."""
    files, problems = {}, []
    for folder in home.all_rule_dirs(ext):      # home.rule_dirs() drops one it cannot see
        try:
            files.update((path.name, path) for path in _names(folder, "*.json"))
        except OSError as exc:
            problems.append(f"cannot list {folder}: {exc.strerror}")
    return [files[name] for name in sorted(files)], problems


def _malformed_rule(item) -> str:
    if not isinstance(item, dict) or not item.get("id") or not item.get("title"):
        return "an anti-pattern needs an id and a title"
    odd = sorted(k for k, v in item.items() if type(v) is not (int if k == "pr_number" else str))
    if odd:
        return f"anti-pattern {item['id']}: wrong type for {', '.join(odd)}"
    if not -(1 << 63) <= item.get("pr_number", 0) < (1 << 63):
        return f"anti-pattern {item['id']}: pr_number is too large"
    broken = sorted(k for k, v in item.items() if isinstance(v, str) and not _storable(v))
    return f"anti-pattern {item['id']}: half a character in {', '.join(broken)}" if broken else ""


def _storable(value: str) -> bool:
    """Whether a text can be saved. JSON can hold half of a surrogate pair, which UTF-8 and SQLite cannot."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def antipatterns(listed=None, ext: Extension = DEFAULT_EXTENSION) -> tuple:
    """(rows, problems) from the rule files: the closed PRs a change must not repeat."""
    rows = []
    paths, problems = listed or rule_files(ext)
    for path in paths:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            problems.append(f"{path.name}: {exc}")
            continue
        repo = data.get("repo", "global") if isinstance(data, dict) else None
        listed = [data.get(name, []) for name in ("antipatterns", "closed_prs")] if repo else []     # two names for one list
        if not repo or not isinstance(repo, str) or not _storable(repo) or not all(isinstance(one, list) for one in listed):
            problems.append(f"{path.name}: expected an object with the repo as text, and a list of closed PRs if it has any")
            continue
        for item in (item for one in listed for item in one):
            malformed = _malformed_rule(item)
            if malformed:
                problems.append(f"{path.name}: {malformed}")
                continue
            rows.append({
                "id": str(item["id"]), "repo": str(item.get("repo") or repo),
                "pr_number": item.get("pr_number"),
                "path_pattern": str(item.get("path") or item.get("path_pattern") or ""),
                "symbol_pattern": str(item.get("symbols") or item.get("symbol_pattern") or ""),
                "title": str(item["title"]), "reason": str(item.get("reason") or ""),
                "replacement_ref": str(item.get("replacement") or item.get("replacement_ref") or ""),
                "closed_date": str(item.get("closed") or item.get("closed_date") or ""),
            })
    return rows, problems


def rules(ext: Extension = DEFAULT_EXTENSION) -> Source:
    digest, listed = hashlib.sha1(), rule_files(ext)
    for path in listed[0]:
        with contextlib.suppress(OSError):      # reported by antipatterns(), which reads the file
            digest.update(_bytes(path) + f"\0{path.stat().st_mtime_ns}\n".encode())
    rows, problems = antipatterns(listed)       # read once: the records and the plain table say the same

    def read():
        for row in rows:
            ref = f"{row['repo']}#{row['pr_number']}" if row["pr_number"] else row["id"]
            yield {
                "doc_id": f"antipattern:{row['repo'].lower()}:{row['id']}", "repo": row["repo"], "kind": "closed_antipattern", "layer": "kb",
                "pr_number": row["pr_number"], "title": f"Closed {ref}: {row['title']}",
                "body": row["reason"] + (f" Instead: {row['replacement_ref']}" if row["replacement_ref"] else ""),
                "citation": ref, "updated_at": row["closed_date"],
                "symbols": [s for s in re.split(r"[|()\\?:]+", row["symbol_pattern"]) if re.fullmatch(r"\w{3,}", s)],
            }
    return Source("rules", digest.hexdigest()[:16], read, _note(problems), rows=lambda: rows)


# ---------- git history ----------

def _git(checkout, *args, timeout: int) -> str:
    """Output of a git command that has to work. home.git is for the ones that may fail."""
    import subprocess
    try:
        out = subprocess.run(["git", "-C", str(checkout), "-c", "core.quotepath=off", *args], check=False, capture_output=True,
                             timeout=timeout, env=home.git_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unreadable(f"git {args[0]} did not finish in {checkout}: {type(exc).__name__}") from exc
    if out.returncode:
        said = out.stderr.decode("utf-8", "replace").strip().splitlines() or [f"exit {out.returncode}"]
        raise Unreadable(f"git {args[0]} failed in {checkout}: {text.one_line(said[-1], 200)}")
    return out.stdout.decode("utf-8", "replace")


def git_trends(repo: str, checkout, branch: str = "", days: int = TREND_DAYS):
    """Which files changed most in the last weeks, with what they change together with. None without a clone, or
    with one that has no commit yet."""
    try:
        if not checkout or not _is_there(os.path.join(checkout, ".git")):
            return None
    except (OSError, ValueError) as exc:
        return _unread(f"git:{repo}", f"cannot look into {text.printable(checkout)}: {getattr(exc, 'strerror', '') or exc}")
    ref = branch or home.git(checkout, "symbolic-ref", "--short", "refs/remotes/origin/HEAD", timeout=5).strip() or "HEAD"
    try:
        head = _git(checkout, "rev-parse", "--short", "--verify", ref, timeout=5).strip()
    except Unreadable as exc:
        with contextlib.suppress(Unreadable):
            if not _git(checkout, "rev-list", "-n", "1", "--all", timeout=5).strip():
                return None
        return _unread(f"git:{repo}", str(exc))

    @functools.cache        # one log, used for the records and for the trend table
    def rows():
        since = (dt.date.today() - dt.timedelta(days=days)).isoformat()
        log = _git(checkout, "log", ref, "--no-merges", "--no-renames", f"--since={since}", "--numstat", "--format=\x01%s", "--", timeout=60)
        commits, churn, reverts, followups = (collections.Counter() for _ in range(4))
        together = collections.defaultdict(collections.Counter)
        for block in log.split("\x01")[1:]:
            lines = block.splitlines()
            if not lines:
                continue
            revert = int(bool(re.search(r"\brevert\b", lines[0], re.IGNORECASE)))
            followup = int(bool(re.search(r"\bfollow[- ]?up\b|\bfix(?:es|up)?\b.*#\d+", lines[0], re.IGNORECASE)))
            touched = []
            for line in lines[1:]:
                parts = line.split("\t")
                if len(parts) != 3:
                    continue
                added, removed, path = parts
                commits[path] += 1
                churn[path] += (int(added) if added.isdigit() else 0) + (int(removed) if removed.isdigit() else 0)
                reverts[path] += revert
                followups[path] += followup
                touched.append(path)
            if 1 < len(touched) <= 15:
                unique = sorted(set(touched))
                for a in unique:
                    for b in unique:
                        if a != b:
                            together[a][b] += 1
        out = []
        for path, count in commits.most_common(TREND_FILES):
            pairs = "; ".join(f"{p} ({n})" for p, n in together[path].most_common(4))
            out.append((repo, path, count, churn[path], reverts[path], followups[path], pairs, days))
        return out

    def read():
        for _, path, count, lines, reverts, followups, pairs, _ in rows():
            body = f"{count} commits and {lines} changed lines in {days} days."
            if reverts:
                body += f" {reverts} revert commits."
            if followups:
                body += f" {followups} follow-up fixes."
            if pairs:
                body += f" Usually changes together with: {pairs}."
            yield {"doc_id": f"git:{repo}:{path}", "repo": repo, "kind": "git_trend", "layer": "git",
                   "title": f"Git activity: {path}", "body": body, "citation": f"git log {ref} -- {path}",
                   "updated_at": dt.date.today().isoformat(), "paths": [path]}
    return Source(f"git:{repo}", f"{head}|{days}|{dt.date.today().isoformat()}|3", read, rows=rows)


# ---------- records imported from other tools, as JSON lines ----------

RECORDS = "records"     # stands for the records folder while it cannot be listed
_KIND = re.compile(r"[a-z][a-z0-9_-]{0,39}")
_DATE = re.compile(r"\d{4}-\d\d-\d\d(?:[T ][\d:.]{4,20}(?:Z|[+-]\d\d:?\d\d)?)?", re.ASCII)


def _shaped(doc: dict, key: str, pattern: re.Pattern, default: str) -> str:
    """A field that is shown without quotes must look like what it is, so no sentence can hide in it."""
    value = doc.get(key) or default
    if value != default and not (isinstance(value, str) and pattern.fullmatch(value)):
        raise ValueError(f"bad {key}")
    return value


def _strings(doc: dict, key: str) -> list:
    value = doc.get(key) or []
    if not isinstance(value, list):
        raise ValueError(f"{key} is not a list")
    return [text.one_line(item) for item in value if item]


def _number(value):
    if value is None or value == "":
        return None
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}", value):
        value = int(value)
    if type(value) is not int or not 0 < value < 2**63:
        raise ValueError("bad pr_number")
    return value


def _record(doc: dict) -> dict:
    """One imported line as a record. Whatever it says about itself (`layer`, `trusted`), it is outside text: it goes
    to the layer that is always quoted, and its id gets a prefix so it can never take the place of our own record."""
    name = text.one_line(doc["doc_id"])
    title, body = text.one_line(doc.get("title")), text.safe_text(doc.get("body")).strip()[:BODY_LIMIT]
    if not name or len(name) > 300:
        raise ValueError("doc_id is empty or too long")
    if not title and not body:
        raise ValueError("no title and no body")
    cite, kind = doc.get("citation"), _shaped(doc, "kind", _KIND, "note")
    return {
        "doc_id": f"{EXTERNAL}:{name}", "repo": _shaped(doc, "repo", home.REPO_NAME, "global"), "kind": kind, "layer": EXTERNAL,
        "is_bot": bool(doc.get("is_bot")) or kind == "bot_review", "pr_number": _number(doc.get("pr_number")),
        "author": text.one_line(doc.get("author")), "verdict": text.one_line(doc.get("verdict")), "title": title, "body": body,
        "citation": cite if isinstance(cite, str) else json.dumps(cite) if cite else "",
        "updated_at": _shaped(doc, "updated_at", _DATE, ""), "paths": _strings(doc, "paths"), "symbols": _strings(doc, "symbols"),
    }


def jsonl(path: pathlib.Path) -> Source:
    """Records another tool wrote, one JSON object per line."""
    path, label = pathlib.Path(path), text.printable(path)
    try:
        st = path.stat()
        fp = f"{st.st_mtime_ns}|{st.st_size}"
    except (OSError, ValueError) as exc:    # also when it is missing: it was just listed, or KB_JSONL names it
        return _unread(f"jsonl:{label}", _note([f"cannot read {label}: {exc}"]))

    def read():
        malformed = []
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for number, line in enumerate(handle, 1):
                    if not line.strip():
                        continue
                    try:
                        rec = _record(json.loads(line))
                    except (ValueError, TypeError, AttributeError, KeyError, RecursionError) as exc:
                        malformed.append(f"{label}:{number}: not a record ({type(exc).__name__}: {exc})")
                        continue
                    yield rec
        except OSError as exc:
            raise Unreadable(_note([f"cannot read {label}: {exc}"])) from exc
        if malformed:
            raise Incomplete(_note(malformed))
    return Source(f"jsonl:{label}", fp, read)


def records(ext: Extension = DEFAULT_EXTENSION) -> list:
    """Every file in the home's records folder, then the ones KB_JSONL names. A file named twice is read once."""
    out, folder = [], home.home(ext) / "kb" / "records"
    try:
        paths = _names(folder, "*.jsonl")
    except OSError as exc:
        paths = []
        out.append(_unread(RECORDS, f"cannot list {folder}: {exc.strerror}"))
    for named in filter(None, os.environ.get("KB_JSONL", "").split(os.pathsep)):
        try:
            paths.append(home.usable_path(named).absolute())
        except home.Problem as exc:
            out.append(_unread(f"jsonl:{text.printable(named)}", str(exc)))
    seen = set()
    for path in paths:
        real = os.path.realpath(path)
        if real not in seen:
            seen.add(real)
            out.append(jsonl(path))
    return out
