"""Read lesson records and their caught and false marks independently of the index."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

from . import home as locations
from .ext import DEFAULT_EXTENSION, Extension
from .text import one_line

MAX_ID = 2**63 - 1      # the largest integer SQLite can store
UNREADABLE = (OSError, ValueError, re.error, OverflowError, RecursionError)


def report(skipped: list[str] | None, message: str) -> None:
    if skipped is None:
        print("kb skipped " + one_line(message), file=sys.stderr)
    else:
        skipped.append(one_line(message))


def pattern(value: str, flags: int = 0) -> re.Pattern:
    if not isinstance(value, str) or not value:
        raise ValueError("expected a nonempty regex")
    # Even 500 characters can stall re on a failing nested repeat such as (a+)+.
    if re.search(r"(?<!\\)\)(?:[+*]|\{(?:\d+|\d*,\d*)\})", value):
        raise ValueError("avoid repeating groups, repeat a character class instead")
    return re.compile(value, flags)


def lesson_id(value: str) -> int:
    """The number of a lesson as its header gives it. ValueError unless the index can hold it."""
    digits = value.lstrip("0") if value.isdecimal() else ""
    if not digits or len(digits) > 19 or int(digits) > MAX_ID:      # counted first: int() refuses a very long one
        raise ValueError(f"expected a numeric id from 1 to {MAX_ID}")
    return int(digits)


def parse(path: Path) -> dict:
    return parse_text(path.read_text(encoding="utf-8"), path)


def parse_text(text: str, path: Path) -> dict:
    header, sep, body = text.removeprefix("---\n").partition("\n---\n")
    if not text.startswith("---\n") or not sep:
        raise ValueError("expected a header between --- lines")
    record = {"file": path, "text": body.strip()}
    for line in header.splitlines():
        key, sep, value = line.partition(": ")
        if not sep or not key or key in record:
            raise ValueError(f"bad or repeated header key {key!r}")
        record[key] = value.strip()
    if not record.get("title"):
        raise ValueError("expected a numeric id and a title")
    record["id"] = lesson_id(record.get("id", ""))
    if len(record.get("ask", "")) > 300:
        raise ValueError("ask must be at most 300 characters")
    if bool(record.get("ask")) != any(k in record for k in ("path", "added", "removed")):
        raise ValueError("ask and at least one trigger must appear together")
    for key in ("path", "not_path", "added", "removed"):
        if key in record:
            try:
                record[key] = pattern(record[key])
            except (ValueError, re.error, OverflowError, RecursionError) as exc:
                raise ValueError(f"{key}: {exc}") from exc
    return record


def refused(paths) -> list[tuple[str, str]]:
    """(file name, reason) for each of these lesson files that `kb match` would skip: load() reads them the same way."""
    out, taken = [], set()
    for path in sorted(map(Path, paths)):
        try:
            number = parse(path)["id"]
            if number in taken:
                raise ValueError(f"duplicate lesson {number}")
            taken.add(number)
        except UNREADABLE as exc:
            out.append((path.name, one_line(exc)))
    return out


def load(home: Path | None = None, skipped: list[str] | None = None, ext: Extension = DEFAULT_EXTENSION) -> list[dict]:
    folder = (home or locations.home(ext)) / "kb" / "lessons"
    records = {}
    for path in sorted(folder.glob("[0-9]*.md")):
        try:
            record = parse(path)
            if record["id"] in records:
                raise ValueError(f"duplicate lesson {record['id']}")
            records[record["id"]] = record
        except UNREADABLE as exc:
            report(skipped, f"{path.name}: {exc}")
    return [records[key] for key in sorted(records)]


def marks_path(home: Path | None = None, ext: Extension = DEFAULT_EXTENSION) -> Path:
    return (home or locations.home(ext)) / "kb" / "lesson-marks.jsonl"


def parse_mark(line: bytes) -> tuple:
    """(lesson id, verdict, pull request, time) of one line of lesson-marks.jsonl. ValueError when it is not a mark."""
    mark = json.loads(line.decode("utf-8-sig"))
    if (not isinstance(mark, dict) or type(mark.get("id")) is not int or not 0 <= mark["id"] < 2**63
            or mark.get("verdict") not in ("caught", "false")):
        raise ValueError("expected a lesson id and a caught or false verdict")
    return mark["id"], mark["verdict"], one_line(mark.get("pr")), one_line(mark.get("at"))


def read_marks(path: Path) -> tuple[list, list]:
    """(marks, [(line number, why it is not a mark)]). The one reader of the file: `kb match`, `kb stats` and the index
    count the same lines. No file is no marks; one that cannot be read is an OSError."""
    found, malformed = [], []
    try:
        lines = path.read_bytes().split(b"\n")
    except FileNotFoundError:
        return found, malformed
    for number, line in enumerate(lines, 1):
        if line.strip():
            try:
                found.append(parse_mark(line))
            except (ValueError, RecursionError) as exc:
                malformed.append((number, str(exc)))
    return found, malformed


def _counts(found: list) -> dict[int, tuple[int, int]]:
    counts = {}
    for lid, verdict, *_ in found:
        caught, false = counts.get(lid, (0, 0))
        counts[lid] = (caught + 1, false) if verdict == "caught" else (caught, false + 1)
    return counts


def marks(home: Path | None = None, skipped: list[str] | None = None,
          ext: Extension = DEFAULT_EXTENSION) -> dict[int, tuple[int, int]]:
    """Counts by lesson number, in (caught, false) order."""
    path = marks_path(home, ext)
    try:
        found, malformed = read_marks(path)
    except OSError as exc:
        report(skipped, f"{path.name}: {exc}")
        return {}
    for number, why in malformed:
        report(skipped, f"{path.name}:{number}: {why}")
    return _counts(found)


def noisy(caught: int, false: int) -> bool:
    """Whether a lesson is wrong so often that its trigger costs more attention than it saves."""
    return false >= 3 and false > 2 * caught


def stats(home: Path | None = None, ext: Extension = DEFAULT_EXTENSION) -> dict:
    """What every lesson was worth, straight from the files: no index is needed. Marks of a lesson that is gone, or
    that does not parse, are counted under its number with no title."""
    path = marks_path(home, ext)
    try:
        found, malformed = read_marks(path)
    except OSError as exc:
        raise locations.Problem(f"cannot read {path}: {exc.strerror or exc}") from exc
    problems = [f"{path}:{number}: {one_line(why)}" for number, why in malformed]
    titles = {record["id"]: one_line(record["title"]) for record in load(home, problems, ext)}
    counts = _counts(found)
    rows = []
    for lid in sorted(titles.keys() | counts.keys()):
        caught, false = counts.get(lid, (0, 0))
        rows.append({"id": lid, "title": titles.get(lid, ""), "caught": caught, "false": false, "noisy": noisy(caught, false)})
    return {"lessons": rows, "unread_marks": len(malformed), "problems": problems}
