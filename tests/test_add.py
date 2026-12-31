"""`kb add`: safe file names, nothing overwritten, and no header line that the caller did not mean."""

from __future__ import annotations

import concurrent.futures
import contextlib
import io
import json
import re
import sys

import pytest

from lessons_kb import add, cli, index, lessons, search

REPO, OTHER = "sample/widget", "other/gadget"


@pytest.fixture
def kb_home(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("KB_STATE", str(tmp_path / "state"))
    return tmp_path / "home"


@pytest.fixture
def body(tmp_path):
    path = tmp_path / "body.md"
    path.write_text("Always flush the quartz cache first.\n")
    return path


def files(folder):
    return sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())


@pytest.mark.parametrize("dash", [["-"], ["--text", "-"]])
def test_a_note_is_written_printed_and_found_only_for_its_project(kb_home, body, capsys, monkeypatch, dash):
    assert cli.main(["add", "note", "--title", "Quartz: cache policy", "--repo", REPO, "--text", str(body)]) == 0
    path = kb_home / "kb/notes/quartz-cache-policy.md"
    assert capsys.readouterr().out == f"{path}\n"
    assert path.read_text().startswith("---\ntitle: Quartz: cache policy\nrepo: sample/widget\ndate: ")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO("Use tabs.\r\n".encode())))
    assert cli.main(["add", "note", "--title", "Style", *dash, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == {"path": str(kb_home / "kb/notes/style.md")}
    index.build_all()
    with search.open_index() as conn:
        hit, = search.ask(conn, "quartz cache", repo=REPO)["hits"]
        assert hit["title"] == "Quartz: cache policy" and hit["repo"] == REPO
        assert search.ask(conn, "quartz cache", repo=OTHER)["hits"] == []
        for repo in (REPO, OTHER):      # a note without a project applies to every one, however short
            assert [h["title"] for h in search.ask(conn, "style tabs", repo=repo)["hits"]] == ["Style"]


def test_a_lesson_is_numbered_and_asked_by_match(kb_home, body, capsys, monkeypatch):
    folder = kb_home / "kb/lessons"
    folder.mkdir(parents=True)
    (folder / "007-by-hand.md").write_text("---\nid: 12\ntitle: Named by hand\n---\nBody\n")
    assert cli.main(["add", "lesson", "--title", "Bounded reads", "--repo", REPO, "--ask", "Is it bounded?", "--added", r"\.fetchall\(",
                     "--path", r"\.py$", "--text", str(body)]) == 0
    assert capsys.readouterr().out.strip().endswith("/kb/lessons/013-bounded-reads.md")
    assert add.lesson("Only a story", "No trigger, only for search.").name == "014-only-a-story.md"
    record = next(r for r in lessons.load() if r["id"] == 13)
    assert (record["added"].pattern, record["path"].pattern, record["repo"]) == (r"\.fetchall\(", r"\.py$", REPO)
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x\n+rows = cur.fetchall()\n"
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(diff.encode("utf-8")), encoding="utf-8"))
    assert cli.main(["match", "--stdin", "--repo", REPO]) == 0
    assert "Is it bounded?" in capsys.readouterr().out


@pytest.mark.parametrize("title", ["../../../etc/passwd", "\u6771\u4eac", "-rf", "Caf\u00e9 " + "x" * 300])
def test_a_title_never_leaves_the_folder(kb_home, title):
    for path, folder in ((add.note(title, "Some words."), "notes"), (add.lesson(title, "Some words."), "lessons")):
        assert path.parent == kb_home / "kb" / folder and re.fullmatch(r"[a-z0-9][a-z0-9-]*\.md", path.name) and len(path.name) < 80
    assert len(files(kb_home)) == 2


def test_nothing_is_ever_overwritten(kb_home, tmp_path):
    first = add.note("Same title", "First words.")
    (kb_home / "kb/notes/same-title-2.md").symlink_to(tmp_path / "outside.md")       # a link to nothing is not followed
    second = add.note("Same title", "Second words.")
    assert (first.name, second.name) == ("same-title.md", "same-title-3.md")
    assert "First words." in first.read_text() and not (tmp_path / "outside.md").exists()
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        made = list(pool.map(lambda n: add.lesson(f"Lesson {n}", "Some words."), range(16)))
    assert sorted(int(p.name[:3]) for p in made) == list(range(1, 17)) and len(lessons.load()) == 16


NEWLINES = ["\n", "\r", "\x85", "\u2028", "\u2029", "\0"]


@pytest.mark.parametrize("newline", NEWLINES, ids=ascii)
def test_a_header_value_cannot_write_another_header_line(kb_home, newline):
    evil = f"fine{newline}added: evil"
    good = {"title": "Fine", "ask": "Fine?", "added": "fine"}
    for key in ("title", "ask", "added", "removed", "path", "repo"):
        values = dict(good, **{key: evil})
        with pytest.raises(add.Problem):
            add.lesson(values.pop("title"), "Some words.", **values)
    with pytest.raises(add.Problem):
        add.note(evil, "Some words.")
    assert files(kb_home) == []


@pytest.mark.parametrize("options, says", [
    (["--added", "x"], "needs --ask"), (["--ask", "Why?"], "--ask needs"), (["--ask", "Why?", "--added", "["], "added"),
    (["--ask", "Why?", "--added", "(a+)+"], "repeating groups"), (["--ask", "Why?", "--added", " x"], "a space"),
    (["--ask", "W" * 301, "--added", "x"], "300 characters"), (["--ask", "Why?", "--added", ""], "empty"),
    (["--repo", "not a repo"], "owner/name"), (["--title", " "], "--title is empty")])
def test_a_lesson_the_parser_would_refuse_is_never_saved(kb_home, body, capsys, options, says):
    assert cli.main(["add", "lesson", "--title", "T", "--text", str(body), *options]) == 1
    out, err = capsys.readouterr()
    assert out == "" and says in err and files(kb_home) == []


def test_a_lesson_can_leave_paths_out_but_needs_something_to_ask_on(kb_home, body, capsys):
    assert cli.main(["add", "lesson", "--title", "Bounded reads", "--ask", "Bounded?", "--path", r"\.py$", "--not-path", "^tests/",
                     "--text", str(body)]) == 0
    record, = lessons.load()
    assert (record["path"].pattern, record["not_path"].pattern) == (r"\.py$", "^tests/")
    for options in (["--ask", "Why?", "--not-path", "x"], ["--not-path", "x"], ["--not-path", "x", "--path", "y"],
                    ["--ask", "Why?", "--path", "y", "--not-path", "["]):
        assert cli.main(["add", "lesson", "--title", "T", "--text", str(body), *options]) == 1
        assert "not-path" in capsys.readouterr().err.replace("not_path", "not-path")
    assert cli.main(["add", "note", "--title", "T", "--text", str(body), "--not-path", "x"]) == 1
    assert "a note takes no --not-path" in capsys.readouterr().err and len(files(kb_home)) == 1


def test_a_similar_title_is_named_and_never_stops_a_lesson(kb_home, body, capsys):
    add.lesson("Read rows in bounded batches", "Some words.")
    (kb_home / "kb/lessons/002-broken.md").write_bytes(b"\xff no header")
    for title, alike in (("Bounded batch reads", True), ("Read rows in bounded batches", True), ("Read the retry policy", False)):
        assert cli.main(["add", "lesson", "--title", title, "--text", str(body)]) == 0
        out, err = capsys.readouterr()
        assert ("001-read-rows-in-bounded-batches.md has a similar title" in err) == alike and out.count("\n") == 1


def test_marks_are_added_counted_and_equal_in_the_index(kb_home, capsys):
    for title in ("Often wrong", "Often right", "Never matched"):
        add.lesson(title, "Some words.")
    marks = kb_home / "kb/lesson-marks.jsonl"
    marks.write_text('{"id": 9, "verdict": "caught"}')      # written by hand, without a line end, for a lesson that is gone
    with concurrent.futures.ThreadPoolExecutor(8) as pool:      # all within a second or so, and none is lost
        list(pool.map(lambda n: add.mark(1, "false", pr="o/r#1"), range(16)))
    for argv in (["mark", "2", "caught", "--pr", "o/r#2"], ["mark", "L002", "false"], ["mark", "1", "caught", "--json"]):
        assert cli.main(argv) == 0
    said = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert said["id"] == 1 and said["verdict"] == "caught" and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", said["at"])
    assert marks.read_text().endswith("\n") and len(marks.read_text().splitlines()) == 20

    assert cli.main(["stats", "--json"]) == 0           # before any build
    rows = {row["id"]: row for row in json.loads(capsys.readouterr().out)["lessons"]}
    assert rows[1] == {"id": 1, "title": "Often wrong", "caught": 1, "false": 16, "noisy": True}
    assert {lid: (row["caught"], row["false"], row["noisy"]) for lid, row in rows.items() if lid != 1} == {
        2: (1, 1, False), 3: (0, 0, False), 9: (1, 0, False)}
    assert cli.main(["stats", "--noise"]) == 0
    out = capsys.readouterr().out
    assert "Often wrong" in out and "narrow its trigger" in out and "Often right" not in out
    assert cli.main(["stats"]) == 0 and "(no such lesson)" in capsys.readouterr().out

    index.build_all()
    with contextlib.closing(search.open_index()) as conn:
        assert {r[0]: (r[2], r[3]) for r in conn.execute("SELECT * FROM v_lesson_precision")} == {
            lid: (row["caught"], row["false"]) for lid, row in rows.items() if lid != 9}


def test_a_mark_that_cannot_be_right_is_refused_and_a_malformed_line_is_named(kb_home, capsys):
    add.lesson("Bounded reads", "Some words.")
    for argv, says in ((["7", "caught"], "no lesson 7"), (["1", "caught", "--pr", "a\nb"], "--pr must be one line")):
        assert cli.main(["mark", *argv]) == 1 and says in capsys.readouterr().err
    with pytest.raises(SystemExit):
        cli.main(["mark", "1", "maybe"])
    assert not (kb_home / "kb/lesson-marks.jsonl").exists()
    odd = ['{"id": "1", "verdict": "caught"}', '{"id": 1, "verdict": "maybe"}', json.dumps({"id": 2**70, "verdict": "caught"}), "[]", "{"]
    good = '{"id": 1, "verdict": "caught", "pr": null}'
    (kb_home / "kb/lesson-marks.jsonl").write_text("\n".join([good, *odd, good]))
    capsys.readouterr()
    assert cli.main(["stats", "--json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out)["unread_marks"] == 5 and json.loads(out)["lessons"][0]["caught"] == 2
    assert all(f"lesson-marks.jsonl:{n}: " in err for n in range(2, 7))
    report = index.build_all()          # the index reads the same lines
    assert report["failed"] == ["lesson-marks"] and "lesson-marks.jsonl:2: " in report["problems"][0]
    with contextlib.closing(search.open_index()) as conn:
        assert conn.execute("SELECT caught_count FROM v_lesson_precision").fetchone()[0] == 2


def test_bad_text_is_refused(kb_home, tmp_path, body, capsys):
    (tmp_path / "bytes").write_bytes(b"\xff\xfe")
    (tmp_path / "short").write_text("# Heading only\n- ok\n")
    for options in ([], ["--text", str(tmp_path / "missing")], ["--text", str(tmp_path / "bytes")], ["--text", str(tmp_path / "short")],
                    ["-", "--text", str(body)], ["--json", "-", "-"], ["--text", str(body), "--added", "x"]):
        assert cli.main(["add", "note", "--title", "T", *options]) == 1
        assert capsys.readouterr().err.startswith("kb: ")
    assert files(kb_home) == []
