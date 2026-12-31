"""Data-driven checks before editing files and pushing a diff."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from dataclasses import replace
from datetime import date
from itertools import chain
from pathlib import Path

from . import home
from .diffs import (
    DETECTORS,
    EXTENSIONS,
    LINE,
    TEST_PATH_RE,
    DiffFile,
    DiffLine,
    detect_language,
    parse_unified_diff,
)
from .ext import BLOCKING_VERDICTS, DEFAULT_EXTENSION, Extension
from .lessons import pattern, report
from .text import one_line, quoted

_RANK = {"high": 0, "medium": 1, "info": 2}
_EDIT_RANK = {"high": 0, "medium": 1, "low": 2, "info": 3}     # any other comes last
EDIT_RULES = 4          # checks shown before an edit; how many more there are is said
EDIT_CLOSED = 4         # the same for closed pull requests, in the order of the rule file
_CONDITIONS = {"added", "removed", "detector"}
_FIELDS = {
    "antipatterns": {"id", "pr_number", "path", "symbols", "title", "reason", "replacement", "closed"},
    "checks": {"id", "language", "path", "not_path", "unless_changed", "skip_tests",
               "severity", "title", "check", "citation"} | _CONDITIONS,
    "lesson_gates": {"id", "language", "reason"} | _CONDITIONS,
}


def _string(value, key: str) -> str:
    if not isinstance(value, str) or not one_line(value):
        raise ValueError(f"expected nonempty text for {key}")
    return one_line(value)


def _number(value, key: str) -> int:
    if type(value) is not int or value < 1:
        raise ValueError(f"expected a positive integer for {key}")
    return value


def _compile(section: str, item) -> dict:
    if not isinstance(item, dict):
        raise TypeError("expected an object")
    unknown = item.keys() - _FIELDS[section]
    if unknown:
        raise ValueError(f"unknown fields {sorted(unknown)}")
    if section == "antipatterns":
        required = _FIELDS[section]
        _number(item.get("pr_number"), "pr_number")
        date.fromisoformat(one_line(_string(item.get("closed"), "closed"), 40))
    else:
        if not _CONDITIONS.intersection(item):
            raise ValueError("expected added, removed or detector")
        if "language" in item and _string(item["language"], "language") not in (*EXTENSIONS, "other"):
            raise ValueError("unknown language")
        if "detector" in item and _string(item["detector"], "detector") not in DETECTORS:
            raise ValueError("unknown detector")
        if section == "checks":
            required = {"id", "language", "path", "severity", "title", "check", "citation"}
            if _string(item.get("severity"), "severity") not in _RANK:
                raise ValueError("expected severity high, medium or info")
            if not isinstance(item.get("skip_tests", False), bool):
                raise ValueError("expected a boolean for skip_tests")
        else:
            required = {"id", "reason"}
            _number(item.get("id"), "id")
    if required - item.keys():
        raise ValueError(f"missing fields {sorted(required - item.keys())}")
    out = {}
    for key, value in item.items():
        if key in ("path", "not_path", "added", "removed", "unless_changed", "symbols"):
            out[key] = pattern(value, re.IGNORECASE if key == "symbols" else 0)
        elif key in ("pr_number", "skip_tests") or (section == "lesson_gates" and key == "id"):
            out[key] = value
        else:
            out[key] = _string(value, key)
    return out


def load(repo: str, dirs=None, skipped: list[str] | None = None, ext: Extension = DEFAULT_EXTENSION) -> dict:
    """The rules of one project. Later directories override earlier ones; without a file the lessons still apply."""
    rules = {"closed_antipatterns": [], "checks": [], "lesson_gates": [], "exclude_lessons": [],
             "always_show_reviewers": []}
    repo_key = repo.lower()
    name = home.slug_file(repo_key) + ".json"
    for folder in reversed(list(home.rule_dirs(ext) if dirs is None else dirs)):
        try:
            files = sorted(Path(folder).glob("*.json"))
            path = next((p for p in files if p.name.lower() == name), None)
            if path is None:
                continue
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("repo"), str) or data["repo"].lower() != repo_key:
                raise ValueError(f"expected repo {repo!r}")
        except FileNotFoundError:
            continue
        except (OSError, ValueError, RecursionError) as exc:
            report(skipped, f"{name}: {exc}")
            break
        for section, items in data.items():
            if section == "repo":
                continue
            key = section
            if section in ("antipatterns", "closed_prs"):       # two names for the same list
                section, key = "antipatterns", "closed_antipatterns"
            if section not in (*_FIELDS, "exclude_lessons", "always_show_reviewers") or not isinstance(items, list):
                report(skipped, f"{name}: unknown section or missing array for {section}")
                continue
            for index, item in enumerate(items):
                try:
                    if section == "exclude_lessons":
                        value = _number(item, section)
                    elif section == "always_show_reviewers":
                        value = _string(item, section).lower()
                    else:
                        value = _compile(section, item)
                    rules[key].append(value)
                except (TypeError, ValueError, re.error, OverflowError, RecursionError) as exc:
                    report(skipped, f"{name} {section}[{index}]: {exc}")
        break
    return rules


def _applies(rule: dict, path: str) -> bool:
    path = path[:LINE]
    return (("path" not in rule or bool(rule["path"].search(path)))
            and ("not_path" not in rule or not rule["not_path"].search(path)))


def _match(file: DiffFile, rule: dict, *, detector=None, skip_tests=False) -> DiffLine | None:
    if not _applies(rule, file.path):
        return None
    if skip_tests:      # before the search: a detector returns only its first hit, which may be in a test
        file = replace(file, added=[x for x in file.added if not x.in_test_block],
                       removed=[x for x in file.removed if not x.in_test_block])
    hit = None
    for key, pool in (("removed", file.removed), ("added", file.added)):
        if key in rule:
            hit = next((x for x in pool if rule[key].search(x.text)), None)
            if not hit:
                return None
    if detector:
        hit = DETECTORS[detector](file)
        if not hit:
            return None
    if hit:
        return hit
    # A path alone can trigger on a rename or deletion with no additions.
    return next(chain(file.added, file.removed), DiffLine("", 1, "", ""))


def _suppression(lid: int, file: DiffFile, counts: tuple, rules: dict) -> str:
    caught, false = counts
    if false and not caught:
        for gate in rules.get("lesson_gates", ()):
            if lid != gate["id"] or gate.get("language", file.language) != file.language:
                continue
            if not _match(file, gate, detector=gate.get("detector")):
                return f"{gate['reason']} (caught={caught}, false={false})"
    return ""


def pre_push(repo: str, diff_text: str, *, lessons, marks, rules) -> dict:
    start = time.perf_counter()
    files = parse_unified_diff(diff_text)
    findings, suppressed = [], []
    seen = set()

    def suppress(fid, file, reason):
        suppressed.append({"id": fid, "file": quoted(file.path, 240), "reason": one_line(reason)})

    def add(fid, source, severity, file, hit, title, check, citation):
        key = (fid, file.path)
        if key in seen:
            return
        seen.add(key)
        path = quoted(file.path, 240)
        findings.append({
            "id": fid, "source": source, "severity": severity, "location": f"{path}:{hit.lineno}",
            "path": path, "line": hit.lineno, "symbol": quoted(hit.symbol or "(module)", 120),
            "title": one_line(title, 160), "check": one_line(check, 260), "citation": one_line(citation, 240),
        })

    lesson_scopes = {repo.lower(), "global"}
    for lesson in lessons:
        if not lesson.get("ask") or (lesson.get("repo") or "global").lower() not in lesson_scopes:
            continue
        lid = lesson["id"]
        fid = f"L{lid:03d}"
        counts = marks.get(lid, (0, 0))
        for file in files:
            hit = _match(file, lesson)
            if not hit:
                continue
            if lid in rules.get("exclude_lessons", ()):
                suppress(fid, file, "Lesson excluded for this repository")
                break
            reason = _suppression(lid, file, counts, rules)
            if reason:
                suppress(fid, file, reason)
                continue
            add(fid, "lesson_located", "high" if counts[0] else "medium", file, hit,
                lesson["title"], lesson["ask"], f"lesson {lid}")
            break

    for file in files:
        for ap in rules.get("closed_antipatterns", ()):
            if not _applies(ap, file.path):
                continue
            fid = "ANTIPATTERN-" + ap["id"]
            hit = next((x for x in chain(file.added, file.removed) if ap["symbols"].search(x.text)), None)
            if hit:
                add(fid, "closed_antipattern", "high", file, hit, ap["title"],
                    f"Prior PR #{ap['pr_number']} closed: {ap['reason']}", ap["replacement"])
            else:
                suppress(fid, file, "Path matched but anti-pattern symbols absent")

        for check in rules.get("checks", ()):
            if check["language"] != file.language:
                continue
            hit = _match(file, check, detector=check.get("detector"), skip_tests=check.get("skip_tests"))
            if not hit:
                continue
            unless = check.get("unless_changed")
            if unless and any(f.path != file.path and unless.search(f.path[:LINE]) for f in files):
                continue
            add(check["id"], "domain_structural", check["severity"], file, hit,
                check["title"], check["check"], check["citation"])

    findings.sort(key=lambda f: (_RANK[f["severity"]], f["id"]))
    return {
        "repo": quoted(repo), "files_analyzed": len(files), "latency_ms": round((time.perf_counter() - start) * 1000, 2),
        "finding_count": len(findings), "suppressed_count": len(suppressed),
        "findings": findings, "suppressed": suppressed,
    }


def _recent(conn: sqlite3.Connection, repo: str, paths: list[str], reviewers: list[str], verdicts) -> list[dict]:
    extra = " OR lower(author) IN (" + ",".join("?" for _ in reviewers) + ")" if reviewers else ""
    # Reviews may store a basename. Compare literal suffixes in both directions at a slash boundary.
    sql = f"""
        SELECT pr_number, author, verdict, body, citation FROM docs
        WHERE repo=?1 COLLATE NOCASE AND kind IN ('bot_review','human_review')
          AND EXISTS (
              SELECT 1 FROM doc_paths dp WHERE dp.doc=docs.id
                AND (substr('/' || dp.path, -length(?2)-1) = '/' || ?2
                     OR substr('/' || ?2, -length(dp.path)-1) = '/' || dp.path)
          )
          AND (verdict IN ({",".join("?" for _ in verdicts)}){extra})
        ORDER BY updated_at DESC LIMIT 3
    """
    seen = set()
    recent = []
    for path in paths:
        for pr, author, verdict, body, citation in conn.execute(sql, (repo, path, *verdicts, *reviewers)):
            if (pr, author) in seen:
                continue
            seen.add((pr, author))
            recent.append({
                "pr_number": pr, "author": quoted(author, 80) if author else "",
                "verdict": quoted(verdict, 40) if verdict else "", "path": quoted(path, 240),
                "excerpt": quoted(body, 180), "citation": quoted(citation, 240) if citation else "",
            })
            if len(recent) == 4:
                return recent
    return recent


def pre_edit(repo: str, paths, *, rules, conn: sqlite3.Connection | None = None,
             ext: Extension = DEFAULT_EXTENSION) -> dict:
    start = time.perf_counter()
    paths = [p.strip().removeprefix("./") for p in paths if p.strip()]
    closed = []
    for ap in rules.get("closed_antipatterns", ()):
        path = next((p for p in paths if _applies(ap, p)), None)
        if path:
            closed.append({
                "id": "ANTIPATTERN-" + ap["id"], "pr_number": ap["pr_number"], "path": quoted(path, 240),
                "title": one_line(ap["title"], 140), "reason": one_line(ap["reason"], 220),
                "replacement_ref": one_line(ap["replacement"], 180),
            })
    scoped, ranks = {}, {}
    for check in rules.get("checks", ()):
        if any(detect_language(p) == check["language"] and _applies(check, p)
               and not (check.get("skip_tests") and TEST_PATH_RE.search(p[:LINE])) for p in paths):
            rank = _EDIT_RANK.get(check.get("severity"), len(_EDIT_RANK))
            if rank > ranks.get(check["id"], rank):     # two checks may share an id: the more severe one is shown
                continue
            ranks[check["id"]] = rank
            scoped[check["id"]] = {
                "doc_id": check["id"], "title": one_line(check["title"], 120),
                "check": one_line(check["check"], 260), "citation": one_line(check["citation"], 240),
            }
    ordered = sorted(scoped, key=ranks.get)     # a stable sort: the order of the file among equals
    verdicts = sorted(BLOCKING_VERDICTS | ext.blocking_verdicts)
    recent = _recent(conn, repo, paths, rules.get("always_show_reviewers", []), verdicts) if conn is not None else []
    return {
        "repo": quoted(repo), "paths": [quoted(p, 240) for p in paths],
        "rules": [scoped[key] for key in ordered[:EDIT_RULES]], "rules_omitted": len(ordered[EDIT_RULES:]),
        "rules_omitted_ids": ordered[EDIT_RULES:], "closed_antipatterns": closed[:EDIT_CLOSED],
        "closed_antipatterns_omitted": len(closed[EDIT_CLOSED:]),
        "closed_antipatterns_omitted_ids": [one["id"] for one in closed[EDIT_CLOSED:]], "recent_findings": recent,
        "history": _history(conn, repo, paths) if conn is not None else [],
        "latency_ms": round((time.perf_counter() - start) * 1000, 2),
    }


BUSY_COMMITS = 10       # a file with at least this many recent commits is worth a line even with nothing else to say


def _history(conn: sqlite3.Connection, repo: str, paths: list, limit: int = 3) -> list:
    """What the project's own git log says about these files: how often they changed lately, how often a change was
    reverted or needed a follow-up fix, and which files usually change in the same commit. Only the files that
    changed most in the last weeks are in the index (sources.TREND_FILES, sources.TREND_DAYS), and of those a file
    with few commits and nothing else to tell is left out."""
    out = []
    try:
        for path in paths[:20]:
            row = conn.execute(
                "SELECT commits, revert_mentions, followup_refs, top_cochanges, days FROM git_trends "
                "WHERE repo = ? COLLATE NOCASE AND path = ?", (repo, path)).fetchone()
            if row and (row[1] or row[2] or row[3] or row[0] >= BUSY_COMMITS):
                out.append({"path": quoted(path, 240), "commits": row[0], "reverts": row[1], "followups": row[2],
                            "changes_with": quoted(row[3], 400) if row[3] else "", "days": row[4]})
    except sqlite3.Error:       # an index built before this table existed still answers the rest
        return []
    return out[:limit]
