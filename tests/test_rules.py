"""Offline hook checks with an invented knowledge home and review history."""

from __future__ import annotations

import difflib
import io
import itertools
import json
import sqlite3
import sys
import time

import pytest

from lessons_kb import cli, diffs, lessons, rules, show

REPO = "sample/widget"


def config(folder, **sections):
    (folder / "sample__widget.json").write_text(json.dumps({"repo": REPO, **sections}), encoding="utf-8")
    return rules.load(REPO, dirs=[folder])


def patch(path, added, removed="before"):
    return f"diff --git a/{path} b/{path}\n@@ -8 +12 @@ def run():\n-{removed}\n+{added}\n"


def check(**conditions):
    return dict(id="API", language="python", path=r"\.py$", severity="high",
                title="Changed API", check="Check callers", citation="Guide", **conditions)


def push(diff, data, records=(), counts=None):
    return rules.pre_push(REPO, diff, lessons=records, marks=counts or {}, rules=data)


def test_bad_rule_does_not_hide_valid_neighbors_or_scan_an_unbounded_line(tmp_path, capsys):
    data = config(tmp_path, checks=[check(added="["), check(added="(a+)+$"), check(detector="missing"),
                                   check(added="END$", removed="before", not_path="^tests/")])
    errors = capsys.readouterr().err
    assert all(f"checks[{i}]" in errors for i in range(3))
    diff = (patch("big.py", "a" * 102400 + "END") + patch("tests/foo.py", "END")
            + patch("gone.py", "END", "different") + patch("ok.py", "a" * 497 + "END"))
    hit, = push(diff, data)["findings"]
    assert (hit["location"], hit["symbol"]) == ("«ok.py»:12", "«run»")


def test_rules_load_by_repo_regardless_of_case(tmp_path):
    (tmp_path / "Sample__Widget.json").write_text(
        json.dumps({"repo": "Sample/Widget", "checks": [check(added="public")]}), encoding="utf-8"
    )
    data = rules.load(REPO, dirs=[tmp_path])
    assert [hit["id"] for hit in push(patch("src/widget.py", "public"), data)["findings"]] == ["API"]


def test_closed_prs_is_another_name_for_antipatterns(tmp_path):
    item = {"id": "old", "pr_number": 7, "path": r"\.py$", "symbols": "unsafe", "title": "Old fix", "reason": "Slow",
            "replacement": "Guide", "closed": "2026-12-01"}
    hit, = push(patch("src/a.py", "unsafe()"), config(tmp_path, closed_prs=[item]))["findings"]
    assert hit["id"] == "ANTIPATTERN-old"


def test_alternative_checks_with_the_same_id_report_one_finding_per_file(tmp_path):
    data = config(tmp_path, checks=[check(added="new"), check(removed="before")])
    diff = patch("src/a.py", "new") + patch("src/b.py", "other")
    assert [(hit["id"], hit["path"]) for hit in push(diff, data)["findings"]] == [
        ("API", "«src/a.py»"), ("API", "«src/b.py»"),
    ]


def test_no_repo_file_still_matches_lessons_in_one_file_and_keeps_new_headers(tmp_path):
    folder = tmp_path / "kb/lessons"
    folder.mkdir(parents=True)
    (folder / "001-broken.md").write_text("no header")
    (folder / "002-swap.md").write_text(
        "---\nid: 2\ntitle: Changed behavior\nfuture: yes\nask: Did callers change?\n"
        "path: \\.py$\nadded: new\nremoved: old\nnot_path: ^tests/\n---\nBody\n"
    )
    (folder.parent / "lesson-marks.jsonl").write_bytes(b'\xff\n{"id":2,"verdict":"caught"}\n')
    problems = []
    records = lessons.load(tmp_path, problems)
    counts = lessons.marks(tmp_path, problems)
    assert records[0]["future"] == "yes" and records[0]["text"] == "Body"
    assert "001-broken.md" in problems[0] and "lesson-marks.jsonl:1" in problems[1]
    data = rules.load(REPO, dirs=[tmp_path])
    diff = patch("a.py", "new") + patch("b.py", "other", "old") + patch("tests/c.py", "new", "old")
    assert not push(diff, data, records, counts)["findings"]
    hit, = push(diff + patch("real.py", "new", "old"), data, records, counts)["findings"]
    assert (hit["id"], hit["severity"], hit["path"]) == ("L002", "high", "«real.py»")


def test_refused_names_exactly_the_lessons_that_load_would_skip(tmp_path):
    folder = tmp_path / "kb/lessons"
    folder.mkdir(parents=True)
    for name, content in (("001-good.md", "---\nid: 1\ntitle: Good\n---\nBody\n"), ("002-header.md", "no header"),
                          ("003-again.md", "---\nid: 1\ntitle: Again\n---\nBody\n"),
                          ("004-pattern.md", "---\nid: 4\ntitle: P\nask: Why?\nadded: (a+)+\n---\nBody\n")):
        (folder / name).write_text(content)
    skipped = []
    assert [record["id"] for record in lessons.load(tmp_path, skipped)] == [1]
    found = lessons.refused(sorted(folder.iterdir(), reverse=True))
    assert [f"{name}: {why}" for name, why in found] == skipped and len(skipped) == 3
    assert lessons.refused([folder / "gone.md"])[0][0] == "gone.md" and lessons.refused([]) == []


@pytest.mark.parametrize("path,language,removed,added,detector", [
    ("lib.py", "python", "except Exception:", "raise ValueError()", "python_except_to_raise"),
    ("lib.rs", "rust", "value.ok()", "return Err(e)", "rust_swallowed_to_err"),
])
def test_gates_apply_only_after_false_marks_until_a_catch(tmp_path, path, language, removed, added, detector):
    records = [{"id": 1, "title": "Errors", "ask": "New failure?", "path": lessons.pattern("lib")}]
    data = config(tmp_path, lesson_gates=[{"id": 1, "language": language, "detector": detector, "reason": "No change"}])
    diff = patch(path, added)
    assert push(diff, data, records, {1: (0, 1)})["suppressed"][0]["id"] == "L001"
    assert push(diff, data, records, {1: (1, 1)})["finding_count"] == 1
    assert push(patch(path, added, removed), data, records, {1: (0, 1)})["finding_count"] == 1
    assert push(diff, config(tmp_path, exclude_lessons=[1]), records)["suppressed_count"] == 1


def test_suppressed_file_does_not_hide_a_later_lesson_hit(tmp_path):
    records = [{"id": 1, "title": "Errors", "ask": "New failure?", "path": lessons.pattern(r"\.py$")}]
    data = config(tmp_path, lesson_gates=[{"id": 1, "added": "new", "reason": "No change"}])
    result = push(patch("a.py", "other") + patch("b.py", "new"), data, records, {1: (0, 1)})
    assert [(item["id"], item["file"]) for item in result["suppressed"]] == [("L001", "«a.py»")]
    assert [(hit["id"], hit["path"]) for hit in result["findings"]] == [("L001", "«b.py»")]


def test_pre_push_honors_lesson_repo_scope(tmp_path):
    lesson = {"title": "Errors", "ask": "New failure?", "path": lessons.pattern(r"\.py$")}
    records = [dict(lesson, id=1, repo="Other/Widget"), dict(lesson, id=2, repo="Sample/Widget"),
               dict(lesson, id=3, repo="Global"), dict(lesson, id=4)]
    result = push(patch("src/widget.py", "new"), rules.load(REPO, dirs=[tmp_path]), records)
    assert [hit["id"] for hit in result["findings"]] == ["L002", "L003", "L004"]


def test_public_struct_and_jsdoc_checks_locate_changes_and_honor_other_files(tmp_path):
    rust = dict(check(), language="rust", path="lib", detector="rust_public_field")
    docs = dict(check(), id="DOC", language="typescript", path="src/", detector="ts_jsdoc",
                unless_changed=r"(^docs/|^src/api\.ts$)")
    data = config(tmp_path, checks=[rust, docs])
    diff = ("--- a/lib.rs\n+++ b/lib.rs\n@@ -7,2 +7,3 @@\n pub struct Options {\n+    pub count: u32,\n }\n"
            + patch("src/api.ts", "/** New API */"))
    assert [(f["id"], f["line"]) for f in push(diff, data)["findings"]] == [("API", 8), ("DOC", 12)]
    assert [f["id"] for f in push(diff + patch("docs/api.md", "API"), data)["findings"]] == ["API"]


def rust_patch(body, header=""):
    """One hunk of a Rust file. Lines without a mark are context."""
    lines = [line if line[:1] in ("+", "-") else " " + line for line in body.strip("\n").split("\n")]
    old, new = (sum(line[0] != mark for line in lines) for mark in "+-")
    return f"diff --git a/lib.rs b/lib.rs\n@@ -1,{old} +1,{new} @@ {header}\n" + "\n".join(lines) + "\n"


@pytest.mark.parametrize("header,body,found", [
    ("", "#[non_exhaustive]\npub struct Marker;\npub struct Real {\n+    pub count: u32,\n}", [4]),
    ("", "#[non_exhaustive] pub struct Marker(u8);\npub struct Real {\n+    pub count: u32,\n}", [3]),
    ("", "#[non_exhaustive]\npub struct Pair(\n    pub u8,\n);\npub struct Real {\n+    pub count: u32,\n}", [6]),
    ("", "pub struct Marker;\nstruct Private {\n+    pub count: u32,\n}", []),
    ("", "#[non_exhaustive]\n#[derive(Debug, Clone)]\n/// A struct { of options;\npub struct Open {\n+    pub count: u32,\n}", []),
    ("pub struct Real {", "    a: u8,\n+    pub count: u32,\n}\nstruct Private {\n+    pub other: u32,\n}", [2]),
    ("pub struct Ended {", "        x();\n    }\n+    pub count: u32,", []),
    # Braces of a constant in the generics are not the body, and a where clause can end with a comma before it.
    ("", "pub struct Options<const N: usize = { 2 }> {\n+    pub count: [u8; N],\n}\nstruct Private {\n+    pub count: u32,\n}", [2]),
    ("", ("pub struct Options<\n    T,\n    const N: usize = { 2 },\n>\nwhere\n    Check<{ N > 1 }>: Yes,\n    F: Fn(T) -> Vec<Vec<T>>,\n{\n"
          "+    pub count: [T; N],\n}\nstruct Private {\n+    pub count: u32,\n}"), [9]),
    ("pub struct Marker;", "struct Private {\n+    pub count: u32,\n}", []),
])
def test_an_open_struct_attribute_ends_with_its_own_struct(tmp_path, header, body, found):
    data = config(tmp_path, checks=[dict(check(), language="rust", path="lib", detector="rust_public_field")])
    assert [hit["line"] for hit in push(rust_patch(body, header), data)["findings"]] == found


@pytest.mark.parametrize("header,body,found", [
    ("", "#[cfg(test)]\nfn helper() {}\npub fn real() {\n+    risky();\n}", [4]),
    ("", "#[test]\n#[should_panic(expected = \"}\")]\nfn a(\n    b: [u8; 2],\n) {\n    if b {\n    }\n+    risky();\n}\n+risky();", [10]),
    ("", "#[cfg(test)]\nuse crate::fake;\n+risky();", [3]),
    ("", "#[cfg(test)]\nmod tests {\n    fn a() {\n    }\n    #[test]\n    fn b() {\n    }\n    fn c() {\n+        risky();\n    }\n}\n+risky();", [12]),
    ("mod tests {", "    fn a() {\n    }\n    #[test]\n    fn b() {\n    }\n+    risky();\n}\n+risky();", [8]),
    # The hunk begins deep inside a function of the module.
    ("mod tests {", "            x();\n        }\n    }\n    fn b() {\n+        risky();\n    }\n}\n+risky();", [8]),
    # The module began above the hunk and only its indented test shows it.
    ("", "    #[test]\n    fn a() {\n    }\n    fn helper() {\n+        risky();\n    }\n}\n+risky();", [8]),
    ("", "#[tokio::test(flavor = \"multi_thread\")]\nasync fn a() {\n+    risky();\n}\n+risky();", [5]),
    # Braces in text, characters and comments do not end or extend the test.
    ("", "#[test]\nfn a() {\n    let q = r#\"\n}\n\"#;\n    x('}', '\\'', \"\\\"}\"); // }\n    /* }\n    } */\n+    risky();\n}\n+risky();", [11]),
    ("", "// #[cfg(test)] is not used here\n+risky();", [2]),
    # A visible module that is not for tests: its test ends at its own brace.
    ("", "mod codec {\n+    #[test]\n+    fn smoke() {}\n    pub fn encode() {\n+        risky();\n    }\n}", [5]),
    ("mod codec {", "    mod inner {\n    }\n+    #[test]\n+    fn smoke() {}\n    pub fn encode() {\n+        risky();\n    }\n}", [6]),
    ("", "mod codec;\nmod lsm_tests {\n    #[test]\n    fn a() {\n    }\n    fn helper() {\n+        risky();\n    }\n}\n+risky();", [10]),
    # Block comments nest.
    ("", "mod tests {\n    /* outer /* inner */ } */\n    fn smoke() {\n+        risky();\n    }\n}", []),
    ("", "#[test]\nfn smoke() { /* outer /* inner */ { */ }\nfn encode() {\n+    risky();\n}", [4]),
    ("", "#[test]\nfn test_smoke() {}\n+risky();", [3]),
    ("fn test_smoke() {", "    x();\n+    risky();\n}\n+risky();", [4]),
    ("", "fn test_helper() {\n    if b {\n    }\n+    risky();\n}\n+risky();", [6]),
    ("", "fn latest_version() {\n+    risky();\n}", [2]),
    ("", "#[test]\nfn a() -> Size<{ 1 }>\nwhere\n    u8: Copy,\n{\n+    risky();\n}\n+risky();", [8]),
])
def test_a_test_item_does_not_hide_the_production_code_after_it(tmp_path, header, body, found):
    rule = dict(check(added="risky", skip_tests=True), language="rust", path="lib")
    file, = diffs.parse_unified_diff(rust_patch(body, header))
    assert [x.lineno for x in file.added if not x.in_test_block] == found
    assert [hit["line"] for hit in push(rust_patch(body, header), config(tmp_path, checks=[rule]))["findings"]] == found


@pytest.mark.parametrize("path,language,detector,in_test,real,line", [
    ("lib.rs", "rust", "rust_public_field", " mod tests {\n     pub struct Fake {\n+        pub a: u32,\n     }\n }\n",
     " pub struct Real {\n+    pub a: u32,\n }\n", 7),
    ("lib.ts", "typescript", "ts_jsdoc", " function test_load() {\n+/** Fake */\n }\n", " function load() {\n+/** Real */\n }\n", 5),
])
def test_a_detector_hit_in_a_test_does_not_hide_a_later_one_in_production(tmp_path, path, language, detector, in_test, real, line):
    data = config(tmp_path, checks=[dict(check(detector=detector, skip_tests=True), language=language, path="lib")])
    for body, found in ((in_test, []), (in_test + real, [line])):
        old, new = (sum(row[0] != mark for row in body.splitlines()) for mark in "+-")
        diff = f"--- a/{path}\n+++ b/{path}\n@@ -1,{old} +1,{new} @@\n{body}"
        assert [hit["line"] for hit in push(diff, data)["findings"]] == found


def test_a_test_hit_put_before_a_production_hit_never_hides_it(tmp_path):
    """Rules on removed lines report the old line number, all others the new one."""
    # a test, the same change in production, the patterns and the detector that fit both
    python = (" def test_load():\n+    more()\n-    except OSError:\n+        raise ValueError\n",
              " def load():\n-    except OSError:\n+        raise ValueError\n", "except", "raise", "python_except_to_raise")
    rust = (" mod tests {\n+    more();\n-    x.ok();\n+    Err(x);\n }\n",
            " pub fn load() {\n-    x.ok();\n+    Err(x);\n }\n", r"\.ok", "Err", "rust_swallowed_to_err")

    def change(path, body):
        old, new = (sum(line[0] != mark for line in body.splitlines()) for mark in "+-")
        return f"--- a/{path}\n+++ b/{path}\n@@ -1,{old} +1,{new} @@\n{body}"

    for (language, suffix, fixture), kind, same_file in itertools.product(
            (("python", "py", python), ("rust", "rs", rust)), ("removed", "added", "both", "detector"), (True, False)):
        in_test, real, removed, added, detector = fixture
        where = {"removed": dict(removed=removed), "added": dict(added=added), "both": dict(removed=removed, added=added),
                 "detector": dict(detector=detector)}[kind]
        path, test_path = f"src/lib.{suffix}", f"tests/lib.{suffix}"
        if same_file:
            diff = change(path, in_test + real)
            before = sum(line[0] != ("+" if kind == "removed" else "-") for line in in_test.splitlines())
            first = (path, 2 if kind == "removed" else 3)
        else:       # nothing but its path says that it is a test
            diff, before, first = change(test_path, real) + change(path, real), 0, (test_path, 2)
        production = (path, before + 2)
        found = {}
        for skip_tests in (False, True):
            rule = dict(check(skip_tests=skip_tests, **where), language=language, path="lib")
            found[skip_tests] = [(hit["path"].strip("«»"), hit["line"])
                                 for hit in push(diff, config(tmp_path, checks=[rule]))["findings"]]
        case = (language, kind, same_file)
        assert found[True] == [production], case
        if (language, kind) != ("rust", "detector"):        # it ignores tests by itself
            assert found[False][0] == first, case           # so the test did match, and only skip_tests removed it


def test_a_long_line_of_brackets_is_read_in_linear_time():
    # The last character makes each copy of the line slow, so quadratic work takes over 0.5 s here and linear about 0.05 s.
    line = "{}" * 50_000 + "\U0001f600"
    took = []
    for _ in range(3):
        start = time.process_time()
        file, = diffs.parse_unified_diff(rust_patch(f"#[test]\nfn a() {{\n+{line}\n+risky();\n}}\n+risky();"))
        took.append(time.process_time() - start)
        assert [x.in_test_block for x in file.added] == [True, True, False]
    assert min(took) < 0.2


@pytest.mark.parametrize("path,is_test", [
    ("src/compare/tests.rs", True), ("src/test.rs", True), ("src/contests.rs", False)])
def test_a_rust_file_that_holds_only_tests_is_known_by_its_name(path, is_test):
    file, = diffs.parse_unified_diff(f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n@@ -1 +1,2 @@\n fn a() {{}}\n+risky();\n")
    assert file.is_test is file.added[0].in_test_block is is_test


def test_a_removed_test_is_still_a_test_and_removed_production_code_is_not():
    file, = diffs.parse_unified_diff(rust_patch(
        "-#[test]\n-fn a() {\n-    x.ok();\n-}\n pub fn real() {\n-    x.ok();\n+    return Err(e);\n }"))
    assert [(x.lineno, x.in_test_block) for x in file.removed] == [(1, True), (2, True), (3, True), (4, True), (6, False)]
    assert diffs.rust_swallowed_to_err(file).lineno == 2


def test_diff_headers_do_not_steal_removed_lines_or_lose_symbols():
    file, = diffs.parse_unified_diff(
        "diff --git a/my file.py b/my file.py\n@@ -5,2 +9,2 @@ def load():\n context\n--- x\n"
        "\\ No newline at end of file\n+++ y\n@@ -27 +35 @@ def second():\n-old\n+call()\n"
    )
    assert (file.path, file.old_path) == ("my file.py", "my file.py")
    assert [(x.text, x.lineno) for x in file.removed] == [("-- x", 6), ("old", 27)]
    assert [(x.symbol, x.lineno) for x in file.added] == [("load", 10), ("second", 35)]


def test_line_numbers_are_right_for_every_short_hunk():
    """All hunks of up to four lines, each line with or without the marker for a missing line end after it."""
    marker = "\\ No newline at end of file\n"
    steps = list(itertools.product(" +-", ("", marker)))
    for length in range(5):
        for hunk in itertools.product(steps, repeat=length):
            marks = [mark for mark, _ in hunk]
            body = "".join(f"{mark}line {n}\n{end}" for n, (mark, end) in enumerate(hunk))
            # A line's number is the start of its side plus the lines of that side above it.
            removed = [(5 + n - marks[:n].count("+"), f"line {n}") for n, mark in enumerate(marks) if mark == "-"]
            added = [(9 + n - marks[:n].count("-"), f"line {n}") for n, mark in enumerate(marks) if mark == "+"]
            old, new = length - marks.count("+"), length - marks.count("-")
            # Git leaves a count of one out, other tools write it.
            for olds, news in itertools.product({f",{old}", "" if old == 1 else f",{old}"}, {f",{new}", "" if new == 1 else f",{new}"}):
                diff = f"--- a/a.py\n+++ b/a.py\n@@ -5{olds} +9{news} @@\n{body}@@ -50 +70 @@\n-old\n+new\n"
                file, = diffs.parse_unified_diff(diff)
                assert [(x.lineno, x.text) for x in file.removed] == [*removed, (50, "old")], diff
                assert [(x.lineno, x.text) for x in file.added] == [*added, (70, "new")], diff


def test_every_hunk_that_is_cut_short_is_refused():
    """All hunks of up to four lines, cut after any line: at the end of the text or where the next header comes."""
    after = {"end": "", "hunk": "@@ -50 +70 @@\n-old\n+new\n", "git file": patch("b.py", "new"),
             "plain file": "--- a/b.py\n+++ b/b.py\n@@ -50 +70 @@\n-old\n+new\n", "cut mark": "... (truncated)\n"}
    for length in range(1, 5):
        for marks in itertools.product(" +-", repeat=length):
            old, new = length - marks.count("+"), length - marks.count("-")
            head = f"--- a/a.py\n+++ b/a.py\n@@ -5,{old} +9,{new} @@\n"
            for kept in range(length):
                body = "".join(f"{mark}line {n}\n" for n, mark in enumerate(marks[:kept]))
                for name, rest in after.items():
                    for diff in {head + body + rest, (head + body + rest).rstrip("\n"), (head + body + rest).replace("\n", "\r\n")}:
                        with pytest.raises(diffs.UnreadableDiff, match="cut short"):
                            diffs.parse_unified_diff(diff)
                            pytest.fail(f"{name}: {diff!r}")


@pytest.mark.parametrize("hunk", ["@@ -1,2 +1,3", "@@ -1,2 +1,1 @@\n-a\n+b\n+c\n", "@@ -1,1 +1,2 @@\n-a\n-b\n+c\n+d\n",
                                  "@@", "@@ -3 +3 @@@\n-a\n+b\n", "@@ -1 +1 @@\n-a\n+b\n+unsafe()\n",
                                  "@@ -1 +1 @@\n-a\n+b\n\\ No newline at end of file\n+unsafe()\n",
                                  "@@ -1 +1 @@\n-a\n+b\n\n+unsafe()\n", "@@ -1 +1 @@\n-a\n+b\n--- c\n",
                                  "@@ -1 +1 @@\n-a\n+b\n c\n", "@@ -1 +0,0 @@\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-a\n+b\n"],
                         ids=["header cut", "too many added", "too many removed", "bare header",
                              "extra at-sign in header", "added after", "added after the end mark",
                              "added after a blank line", "removed after", "context after", "file name taken for the last line"])
def test_a_hunk_that_does_not_fit_its_counts_is_refused(hunk):
    with pytest.raises(diffs.UnreadableDiff, match="cut short"):
        diffs.parse_unified_diff("--- a/a.py\n+++ b/a.py\n" + hunk)


@pytest.mark.parametrize("context, git", [(0, ""), (3, "diff --git a/a.py b/a.py\n")], ids=["plain", "git"])
def test_changed_lines_that_look_like_file_names_stay_in_their_hunk(tmp_path, context, git):
    same = [f"line {n}" for n in range(20)]
    old, new = ["-- old", *same, "x"], ["++ new", *same, "unsafe()"]
    diff = git + "\n".join(difflib.unified_diff(old, new, "a/a.py", "b/a.py", n=context, lineterm="")) + "\n"
    assert "\n--- old\n+++ new\n" in diff
    file, = diffs.parse_unified_diff(diff)
    assert file.path == "a.py"
    assert [(x.lineno, x.text) for x in file.removed] == [(1, "-- old"), (22, "x")]
    assert [(x.lineno, x.text) for x in file.added] == [(1, "++ new"), (22, "unsafe()")]
    hit, = push(diff, config(tmp_path, checks=[check(added=r"unsafe\(")]))["findings"]
    assert hit["location"] == "«a.py»:22"


def test_text_between_the_patches_of_several_commits_is_not_part_of_a_hunk():
    one = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n"
    for text in ("-- \n2.53.0\n\nFrom 1234 Mon Sep 17 00:00:00 2001\nSubject: next\n\n- a point\n---\n a.py | 2 +-\n\n",
                 "\ncommit 1234\nAuthor: A\n\n    next\n    - a point\n\n"):
        assert [x.added[0].text for x in diffs.parse_unified_diff(one + text + one)] == ["b", "b"]


def test_a_whole_hunk_is_read_with_bare_blank_context_and_empty_sides():
    file, = diffs.parse_unified_diff("--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,4 @@\n\n x\n+new\n\n")      # diff.suppressBlankEmpty
    assert [(x.lineno, x.text) for x in file.added] == [(3, "new")]
    file, = diffs.parse_unified_diff("--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-a\n+b\n\\ No newline at end of file")
    assert (file.added[0].text, file.removed[0].text) == ("b", "a")
    empty, gone = diffs.parse_unified_diff("--- /dev/null\n+++ b/a.py\n@@ -0,0 +1,0 @@\n--- a/b.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-x\n")
    assert not empty.added and [x.text for x in gone.removed] == ["x"]


@pytest.mark.parametrize("path,stored,other_stored,wrong_paths", [
    ("./src/my_file.py", "my_file.py", "a/src/my_file.py", ["b/lib/my_file.py", "a/src/myXfile.py"]),
    ("file.py", "a/src/file.py", "file.py", ["src/myXfile.py"]),
    (r"src/a%_\b.py", r"src/a%_\b.py", r"a/src/a%_\b.py", [r"src/abc_\b.py", r"src/a%X\b.py", "src/a%_b.py"]),
])
def test_pre_edit_works_offline_and_filters_recent_reviews_by_path_repo_and_reviewer(
    tmp_path, path, stored, other_stored, wrong_paths,
):
    data = config(tmp_path, always_show_reviewers=["Reader"], checks=[check(added="public")])
    paths = [path]
    offline = rules.pre_edit(REPO, paths, rules=data)
    assert offline["rules"][0]["doc_id"] == "API" and not offline["recent_findings"]
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE docs (id, repo, kind, pr_number, author, verdict, body, citation, updated_at);
        CREATE TABLE doc_paths (doc, path);
    """)
    for i, (repo, name, verdict, stored_path) in enumerate([
        (REPO, "reader", "approved", stored), ("Sample/Widget", "dev", "CHANGES_REQUESTED", other_stored),
        (REPO, "ignored", "approved", stored), ("other/repo", "reader", "approved", stored),
        *((REPO, "wrong", "CHANGES_REQUESTED", wrong_path) for wrong_path in wrong_paths),
    ]):
        conn.execute("INSERT INTO docs VALUES(?,?,'human_review',?,?,?,?,?,?)",
                     (i, repo, i + 1, name, verdict, "text»\nunsafe", "ref", i))
        conn.execute("INSERT INTO doc_paths VALUES(?,?)", (i, stored_path))
    reviews = rules.pre_edit(REPO, paths, rules=data, conn=conn)["recent_findings"]
    conn.close()
    assert [r["author"] for r in reviews] == ["«dev»", "«reader»"]
    assert (reviews[0]["verdict"], reviews[0]["excerpt"], reviews[0]["citation"]) == ("«CHANGES_REQUESTED»", "«text> unsafe»", "«ref»")


def test_pre_edit_tells_what_the_git_log_says_about_a_file(tmp_path):
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE docs (id, repo, kind, pr_number, author, verdict, body, citation, updated_at);
        CREATE TABLE doc_paths (doc, path);
        CREATE TABLE git_trends (repo, path, commits, churn_lines, revert_mentions, followup_refs, top_cochanges, days);
        INSERT INTO git_trends VALUES ('sample/widget', 'src/a.py', 9, 100, 2, 0, 'src/b.py (5)»
run', 90),
                                      ('sample/widget', 'src/quiet.py', 1, 3, 0, 0, '', 90),
                                      ('sample/widget', 'src/busy.py', 12, 30, 0, 0, '', 90),
                                      ('other/repo', 'src/c.py', 4, 10, 1, 1, 'x.py (2)', 90);
    """)
    out = rules.pre_edit(REPO, ["./src/a.py", "src/quiet.py", "src/c.py", "src/busy.py"], rules=config(tmp_path), conn=conn)
    conn.close()
    assert show.pre_edit_lines(out) == [
        "History of «src/a.py»: 9 commits in 90 days, 2 reverted. Usually changes together with «src/b.py (5)> run».",
        "History of «src/busy.py»: 12 commits in 90 days."]
    assert rules.pre_edit(REPO, ["src/a.py"], rules=config(tmp_path))["history"] == []


def test_git_paths_cannot_close_quotes_or_inject_lines_in_json_or_text(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("KB_HOME", str(tmp_path))
    folder = tmp_path / "kb/rules"
    folder.mkdir(parents=True)
    ap = {"id": "old", "pr_number": 7, "path": r"\.py$", "symbols": "unsafe", "title": "Old fix", "reason": "Slow",
              "replacement": "Guide", "closed": "2026-12-01"}
    data = config(folder, antipatterns=[ap, dict(ap, id="absent", symbols="missing")])
    path = "src/\x1b[31m\u202e\u061c\u200b»\ntail.py"
    git_path = path.replace("\n", r"\n").replace("\x1b", r"\033")
    diff = (f'diff --git "a/{git_path}" "b/{git_path}"\n--- "a/{git_path}"\n+++ "b/{git_path}"\n'
            "@@ -0,0 +4 @@ def run():\n+unsafe\n")
    expected = "«src/[31m> tail.py»"
    edit = rules.pre_edit(REPO, [path], rules=data)
    assert edit["paths"] == [expected] and edit["closed_antipatterns"][0]["path"] == expected
    outputs = []
    for flags in ([], ["--json"]):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(diff.encode("utf-8")), encoding="utf-8"))
        assert cli.main(["match", "--repo", REPO, "--stdin", *flags]) == 0
        outputs.append(capsys.readouterr().out)
    assert expected + ":4" in outputs[0]
    result = json.loads(outputs[1])
    hit, = result["findings"]
    assert (hit["path"], hit["symbol"], hit["location"]) == (expected, "«run»", expected + ":4")
    assert result["suppressed"][0]["file"] == expected
    for output in (outputs[0], json.dumps([result, edit], ensure_ascii=False)):
        assert not any(c in output for c in ("\x1b", "\u202e", "\u061c", "\u200b", "»\n", "\\ntail.py"))


def test_match_reads_a_diff_that_is_not_utf8_and_one_with_windows_line_ends(tmp_path, monkeypatch, capsys):
    from lessons_kb import cli
    folder = tmp_path / "kb_home/kb/lessons"
    folder.mkdir(parents=True)
    (folder / "001-x.md").write_text("---\nid: 1\ntitle: Bounded\nask: Is it bounded?\npath: ^src/a\\.py$\nadded: fetchall\n---\nBody\n")
    monkeypatch.setenv("KB_HOME", str(tmp_path / "kb_home"))
    diff = b"diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-old\n+fetchall() # caf\xe9\n"
    for raw in (diff, diff.replace(b"\n", b"\r\n")):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))
        assert cli.main(["match", "--stdin", "--repo", "acme/x"]) == 0
        assert "Is it bounded?" in capsys.readouterr().out


def test_the_most_severe_rules_are_shown_before_an_edit_and_the_rest_are_counted(tmp_path):
    severities = ("info", "medium", "info", "medium", "medium", "high")
    checks = [dict(check(added="x"), id=f"C{n}", severity=severity) for n, severity in enumerate(severities)]
    out = rules.pre_edit(REPO, ["src/a.py"], rules=config(tmp_path, checks=checks))
    assert [one["doc_id"] for one in out["rules"]] == ["C5", "C1", "C3", "C4"]
    assert (out["rules_omitted"], out["rules_omitted_ids"]) == (2, ["C0", "C2"])
    assert show.pre_edit_lines(out)[0] == "+2 more rules omitted, the most severe follow. Omitted: C0, C2"
    out = rules.pre_edit(REPO, ["src/a.py"], rules=config(tmp_path, checks=checks[2:]))
    assert out["rules_omitted"] == 0 and not any("omitted" in line for line in show.pre_edit_lines(out))
    data = {"checks": [dict(one, severity=severity) for one, severity in zip(rules.load(REPO, dirs=[tmp_path])["checks"], ("odd", "low", "high", "low"))]}
    assert [one["doc_id"] for one in rules.pre_edit(REPO, ["src/a.py"], rules=data)["rules"]] == ["C4", "C3", "C5", "C2"]
    twice = config(tmp_path, checks=[dict(check(added="x"), title="Severe"), dict(check(added="y"), severity="info", title="Mild")])
    assert [one["title"] for one in rules.pre_edit(REPO, ["src/a.py"], rules=twice)["rules"]] == ["Severe"]


def test_closed_pull_requests_before_an_edit_are_capped_and_the_rest_are_counted(tmp_path):
    item = {"pr_number": 7, "path": r"\.py$", "symbols": "unsafe", "title": "Old fix", "reason": "Slow",
            "replacement": "Guide", "closed": "2026-12-01"}
    data = config(tmp_path, antipatterns=[dict(item, id=f"a{n}") for n in range(60)])
    out = rules.pre_edit(REPO, ["src/a.py"], rules=data)
    assert [one["id"] for one in out["closed_antipatterns"]] == [f"ANTIPATTERN-a{n}" for n in range(rules.EDIT_CLOSED)]
    assert out["closed_antipatterns_omitted"] == len(out["closed_antipatterns_omitted_ids"]) == 60 - rules.EDIT_CLOSED
    lines = show.pre_edit_lines(out)
    assert len(lines) == rules.EDIT_CLOSED + 1 and max(map(len, lines)) < 300
    assert lines[0].startswith("+56 more closed pull requests omitted. Omitted: ANTIPATTERN-a4, ANTIPATTERN-a5")
    data["closed_antipatterns"] = data["closed_antipatterns"][:rules.EDIT_CLOSED]
    out = rules.pre_edit(REPO, ["src/a.py"], rules=data)
    assert out["closed_antipatterns_omitted"] == 0 and len(show.pre_edit_lines(out)) == rules.EDIT_CLOSED


def test_the_hint_after_a_shortened_answer_shows_every_finding():
    count = 9
    finding = {"location": "a.py:1", "id": "API", "severity": "high", "title": "T", "check": "C", "citation": "G"}
    out = {"findings": [finding] * count}
    assert show.match_lines(out, 8)[-1] == f"... and {count - 8} more; `kb match -n {count}` shows all."
    assert show.match_lines(out, count) == show.match_lines(out, 8)[:1] * count


def test_a_carriage_return_inside_a_line_does_not_shift_the_lines_after_it(tmp_path):
    data = config(tmp_path, checks=[check(added="risky$")])
    diff = "--- a/a.py\n+++ b/a.py\n@@ -1 +1,3 @@\n-old\n+one\rtwo\n+risky\n+risky x\n"
    for text in (diff, diff.replace("\n", "\r\n"), diff.replace("\n", "\r\r\n")):
        assert [hit["location"] for hit in push(text, data)["findings"]] == ["\u00aba.py\u00bb:2"]


@pytest.mark.parametrize("value", ["(ab){3}", "(a+){2,}", "(a+){,5}", "(a+)+", "(a+)*"])
def test_a_repeated_group_is_refused_also_with_a_fixed_count(value):
    with pytest.raises(ValueError, match="avoid repeating groups"):
        lessons.pattern(value)
    assert lessons.pattern(r"[ab]{6}\(\d{3}\)").search("ababab(123)")
    assert lessons.pattern(r"(Foo|Bar){}").search("Foo{}")


def test_an_escape_in_the_changed_code_is_kept_unless_the_diff_is_colored(tmp_path):
    diff = patch("a.py", "print('\x1b[31mred')")
    assert diffs.parse_unified_diff(diff)[0].added[0].text == "print('\x1b[31mred')"
    colored = diff.replace("+print", "\x1b[32m+\x1b[m\x1b[32mprint")
    assert diffs.parse_unified_diff(colored)[0].added[0].text == "print('red')"
    partial = patch("a.py", "\x1b[32munsafe()\x1b[m")
    data = config(tmp_path, checks=[check(added=r"^unsafe\(\)$")])
    for variant in (partial, partial.replace("\n", "\r\n"), partial.replace("\n", "\r")):
        assert diffs.parse_unified_diff(variant)[0].added[0].text == "unsafe()"
        assert [hit["id"] for hit in push(variant, data)["findings"]] == ["API"]


def test_a_blocking_review_on_the_sixth_path_is_shown():
    conn = sqlite3.connect(":memory:")
    conn.executescript("""
        CREATE TABLE docs (id, repo, kind, pr_number, author, verdict, body, citation, updated_at);
        CREATE TABLE doc_paths (doc, path);
        INSERT INTO docs VALUES (1, 'sample/widget', 'human_review', 9, 'dev', 'CHANGES_REQUESTED', 'Keep the limit', 'ref', 1);
        INSERT INTO doc_paths VALUES (1, 'src/f5.py');
    """)
    out = rules.pre_edit(REPO, [f"src/f{n}.py" for n in range(8)], rules={}, conn=conn)["recent_findings"]
    conn.close()
    assert [(one["pr_number"], one["path"]) for one in out] == [(9, "«src/f5.py»")]
