"""Write a new note, lesson or mark into the knowledge home. No text that is already there is ever changed."""

from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import sys
import unicodedata

from . import home, lessons, search, sources, text
from .ext import DEFAULT_EXTENSION, Extension
from .home import Problem

SLUG_CHARS = 60
SIMILAR = 0.5       # two titles that share this part of all their words are probably about the same thing
TRIGGERS = ("added", "removed", "path")      # what can make `kb match` ask; not_path only takes away


def slug(title: str, fallback: str) -> str:
    """A file name of only a-z, 0-9 and dashes, whatever the title holds."""
    plain = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", plain)[:SLUG_CHARS].strip("-") or fallback


def _header(name: str, value: str) -> str:
    """One `name: value` line. A character that could end the line early would let a value write other header lines."""
    option = "--" + name.replace("_", "-")
    if any(unicodedata.category(ch) in ("Cc", "Cs", "Zl", "Zp") for ch in value):
        raise Problem(f"{option} must be one line without control characters")
    if not value.strip():
        raise Problem(f"{option} is empty")
    if value != value.strip():
        raise Problem(f"{option} starts or ends with a space, which a header cannot keep; write \\s in a pattern")
    return f"{name}: {value}\n"


def _headers(title: str, repo) -> str:
    if repo is not None and repo != "global" and not home.REPO_NAME.fullmatch(repo):
        raise Problem("--repo must look like owner/name")
    return (_header("title", title.strip(" ")) + (_header("repo", repo) if repo else "")
            + f"date: {dt.date.today().isoformat()}\n")


def read_body(source: str) -> str:
    """The text of a file, or of standard input for `-`."""
    try:
        raw = sys.stdin.buffer.read() if source == "-" else pathlib.Path(source).expanduser().read_bytes()
        return raw.decode("utf-8").replace("\r\n", "\n")
    except (OSError, ValueError, RuntimeError) as exc:      # RuntimeError: ~name of a user that is not there
        raise Problem(f"cannot read the text from {source}: {exc}") from exc


@contextlib.contextmanager
def _locked(folder: pathlib.Path):
    """Hold the folder itself, so two commands at once never take the same number and no lock file is left behind."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        handle = os.open(folder, os.O_RDONLY)
    except OSError as exc:
        raise Problem(f"cannot use {folder}: {exc.strerror}") from exc
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield
    except OSError as exc:
        raise Problem(f"cannot write in {folder}: {exc.strerror}") from exc
    finally:
        os.close(handle)


def _create(path: pathlib.Path, content: str) -> pathlib.Path:
    with open(path, "x", encoding="utf-8", newline="\n") as handle:     # x: never over a file or a link that is there
        try:
            handle.write(content)
            handle.flush()
        except BaseException:
            path.unlink()
            raise
    return path


def _next_number(folder: pathlib.Path) -> int:
    """One more than every number in use, in a file name or in the header of a lesson that was named by hand."""
    used = [0]
    for path in folder.glob("[0-9]*.md"):
        used.append(int(re.match(r"[0-9]+", path.name).group()))
        with contextlib.suppress(OSError):
            number = text.front_matter(path.read_text(encoding="utf-8", errors="replace"))[0].get("id", "")
            if re.fullmatch(r"[0-9]{1,9}", number):
                used.append(int(number))
    return max(number for number in used if number < lessons.MAX_ID) + 1


def note(title: str, body: str, *, repo=None, ext: Extension = DEFAULT_EXTENSION) -> pathlib.Path:
    """Write kb/notes/<slug>.md, or <slug>-2.md and so on when that name is taken."""
    content = "---\n" + _headers(title, repo) + "---\n" + body.strip("\n") + "\n"
    if not any(sources.entries(content)):
        raise Problem("the text is empty or too short to be found again")
    folder, name = home.home(ext) / "kb" / "notes", slug(title, "note")
    with _locked(folder):
        number = 1
        while True:
            try:
                return _create(folder / (name + (f"-{number}" if number > 1 else "") + ".md"), content)
            except FileExistsError:
                number += 1


def lesson(title: str, body: str, *, repo=None, ext: Extension = DEFAULT_EXTENSION, **triggers) -> pathlib.Path:
    """Write kb/lessons/NNN-<slug>.md. `triggers` are ask, added, removed, path and not_path. The whole text is checked by the
    parser that `kb match` uses before a file exists, so a broken lesson is never saved."""
    if not body.strip():
        raise Problem("the text is empty")
    asks, fires = "ask" in triggers, any(key in triggers for key in TRIGGERS)
    if "not_path" in triggers and not (asks and fires):
        raise Problem("--not-path only leaves files out: it needs --ask and at least one of --added, --removed and --path")
    if asks != fires:
        raise Problem("--ask needs at least one of --added, --removed and --path, and each of those needs --ask")
    header = _headers(title, repo) + "".join(_header(key, value) for key, value in triggers.items())
    folder, name = home.home(ext) / "kb" / "lessons", slug(title, "lesson")
    with _locked(folder):
        number = _next_number(folder)
        path = folder / f"{number:03d}-{name}.md"
        content = f"---\nid: {number}\n{header}---\n" + body.strip("\n") + "\n"
        try:
            lessons.parse_text(content, path)
        except lessons.UNREADABLE as exc:
            raise Problem(f"not a valid lesson: {exc}") from exc
        return _create(path, content)


def _title_words(title: str) -> set:
    """The words of a title that say what it is about, without common word endings: `batches` is `batch`."""
    words = re.findall(r"[^\W_]+", title.lower())
    return {re.sub(r"(?:es|s|ed|ing)$", "", w) if len(w) > 3 else w for w in words if w not in search.STOP}


def similar(title: str, ext: Extension = DEFAULT_EXTENSION) -> list:
    """(file name, title) of the lessons whose title shares half or more of its words with this one. Only a hint: a file
    that cannot be read is passed over."""
    words, out = _title_words(title), []
    for path in sorted((home.home(ext) / "kb" / "lessons").glob("[0-9]*.md")):
        try:
            theirs = text.front_matter(path.read_text(encoding="utf-8", errors="replace"))[0].get("title", "")
        except OSError:
            continue
        both = _title_words(theirs)
        if words & both and len(words & both) >= SIMILAR * len(words | both):
            out.append((text.printable(path.name), text.one_line(theirs, 160)))
    return out


def mark(number: int, verdict: str, *, pr: str = "", ext: Extension = DEFAULT_EXTENSION) -> dict:
    """Add a line to kb/lesson-marks.jsonl: the lesson caught something, or it was a false alarm."""
    if verdict not in ("caught", "false"):
        raise Problem("the verdict must be caught or false")
    if type(number) is not int or not 0 < number <= lessons.MAX_ID:
        raise Problem(f"a lesson id is a number from 1 to {lessons.MAX_ID}")
    if pr:
        _header("pr", pr)
    skipped = []
    if number not in {record["id"] for record in lessons.load(skipped=skipped, ext=ext)}:
        folder = home.home(ext) / "kb" / "lessons"
        raise Problem(f"no lesson {number} in {folder}" + (f"; skipped {'; '.join(skipped)}" if skipped else ""))
    item = {"id": number, "verdict": verdict, "pr": pr, "at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
    path = lessons.marks_path(ext=ext)
    with _locked(path.parent), open(path, "a+b") as handle:
        size = handle.seek(0, os.SEEK_END)
        if size:        # a last line without its line end, as an editor may leave it, must not swallow this one
            handle.seek(size - 1)
        cut = size and handle.read(1) != b"\n"
        handle.write((b"\n" if cut else b"") + json.dumps(item).encode("ascii") + b"\n")
    return item
