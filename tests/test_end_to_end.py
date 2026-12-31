"""The whole tool as a user runs it: two projects, one home, child processes, and nothing read from or written to $HOME."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

import pytest
from conftest import SRC, clean_env, git, kb

import lessons_kb

ALPHA, BETA = "acme/alpha", "acme/beta"


def project(root, repo, name):
    clone = root / name
    (clone / "src").mkdir(parents=True)
    git(clone, "init", "-q", "-b", "main")
    git(clone, "remote", "add", "origin", f"https://example.test/{repo}.git")
    for n in range(2):      # two files that change together
        for file in ("reader.py", "writer.py"):
            (clone / "src" / file).write_text(f"{name}_{n} = {n}\n")
        git(clone, "add", ".")
        git(clone, "commit", "-q", "-m", f"change {n}")
    git(clone, "update-ref", "refs/remotes/origin/main", "HEAD")
    return clone


def test_two_projects_from_init_to_answers(tmp_path):
    env = clean_env(tmp_path)
    alpha, beta = project(tmp_path, ALPHA, "alpha"), project(tmp_path, BETA, "beta")
    project(tmp_path, "acme/never", "never")        # beside the others, but nobody registered it

    def run(*args, code=0, **more):
        done = kb(env, *args, **more)
        assert done.returncode == code and "Traceback" not in done.stderr, done.stderr
        return done.stdout

    assert "No index" in run("status", code=1)
    run("init", alpha)
    run("init", cwd=beta)
    run("add", "note", "--title", "Alpha releases", "--repo", ALPHA, "-", stdin="Tag alpha releases on Tuesday.\n")
    run("add", "note", "--title", "Beta releases", "--repo", BETA, "-", stdin="Tag beta releases on Friday.\n")
    run("add", "lesson", "--title", "Bounded reads", "--ask", "Is this read bounded?", "--added", r"fetchall\(", "-", stdin="Page by id.\n")
    rules = tmp_path / "home/kb/rules"
    rules.mkdir()
    (rules / "acme__alpha.json").write_text(json.dumps({"repo": ALPHA, "antipatterns": [{
        "id": "a1", "pr_number": 3, "path": r"reader\.py$", "symbols": "fetchall", "title": "Full scan", "reason": "Ran out of memory.",
        "replacement": "Page by id.", "closed": "2026-12-01"}]}))
    records = tmp_path / "home/kb/records"
    records.mkdir()
    (records / "reviews.jsonl").write_text(json.dumps({"doc_id": "r1", "repo": BETA, "kind": "human_review", "pr_number": 5,
                                                       "verdict": "CHANGES_REQUESTED", "author": "rev", "title": "Review of #5",
                                                       "body": "Close the turbine handle.", "paths": ["src/writer.py"]}) + "\n")
    run("build")
    assert {p.name for p in (tmp_path / "state/projects").glob("*.db")} == {"acme__alpha.db", "acme__beta.db"}

    asked = run("ask", "when do we tag releases", cwd=alpha)        # the project is known from the checkout
    assert "Tuesday" in asked and "Friday" not in asked
    asked = run("ask", "when do we tag releases", cwd=beta)
    assert "Friday" in asked and "Tuesday" not in asked
    assert "\u00abClose the turbine handle.\u00bb" in run("ask", "turbine handle", "--repo", BETA)
    run("ask", "turbine handle", "--repo", ALPHA, code=3)

    edit = run("pre-edit", "reader.py", cwd=alpha / "src")
    assert "Do not repeat #3: Full scan." in edit and "changes together with \u00absrc/writer.py (2)\u00bb" in edit
    assert "Recent review on #5 by \u00abrev\u00bb" in run("pre-edit", "src/writer.py", cwd=beta)
    (alpha / "src/reader.py").write_text("rows = cursor.fetchall()\n")
    matched = run("match", cwd=alpha)
    assert "Is this read bounded?" in matched and "Full scan" in matched
    assert "#3 (curated, 2026-12-01) Full scan" in run("closed", cwd=alpha)
    assert "\u00absrc/reader.py\u00bb" in run("trends", "--repo", ALPHA)
    assert "\u00abacme/alpha\u00bb" in run("sql", "SELECT DISTINCT repo FROM docs", "--repo", ALPHA)
    assert "v_closed_prs" in run("sql", "--views") and "2 " not in run("build", "--quiet")
    hooked = run("hook", "claude", stdin=json.dumps({"cwd": str(alpha), "tool_input": {"file_path": str(alpha / "src/reader.py")}}))
    assert "Full scan" in json.loads(hooked)["hookSpecificOutput"]["additionalContext"]
    run("snapshot", "export", tmp_path / "all.tar.gz")
    moved = clean_env(tmp_path / "moved")
    assert kb(moved, "snapshot", "load", tmp_path / "all.tar.gz").returncode == 0
    assert "Tuesday" in kb(moved, "ask", "when do we tag releases", "--repo", ALPHA).stdout
    assert kb(moved, "build", "--quiet").returncode == 0 and (tmp_path / "moved/state/projects/acme__alpha.db").exists()
    assert not (tmp_path / "no-home").exists() and not (tmp_path / "moved/no-home").exists()


@pytest.mark.skipif(sys.version_info < (3, 11), reason="reads pyproject.toml with tomllib")
def test_the_package_needs_nothing_and_says_one_version():
    import tomllib
    data = tomllib.loads((SRC.parent / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert data["dependencies"] == [] and data["version"] == lessons_kb.__version__
    known = set(sys.stdlib_module_names) | {"lessons_kb"}
    for path in Path(lessons_kb.__file__).parent.glob("*.py"):
        tree = ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        used = {name.split(".")[0] for node in tree for name in (
            [alias.name for alias in node.names] if isinstance(node, ast.Import)
            else [node.module] if isinstance(node, ast.ImportFrom) and not node.level else [])}
        assert used <= known, path.name
