"""Exercise the MCP launcher over pipes with an offline knowledge index."""

from __future__ import annotations

import json
import os
import select
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest
from conftest import clean_env, git, kb

from lessons_kb import home, mcp, rules, show

REPO = "sample/widget"
PATH = "src/widget.py"
DIFF = (f"diff --git a/{PATH} b/{PATH}\n--- a/{PATH}\n+++ b/{PATH}\n"
        "@@ -1 +1 @@\n-old()\n+unsafe()\n")
QUESTION = "quartz cache policy"
MODERN = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                    "io.modelcontextprotocol/clientCapabilities": {}}}


class Client:
    def __init__(self, proc):
        self.proc = proc
        self.next_id = 0
        self.last_line = ""

    def send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def receive(self):
        assert select.select([self.proc.stdout], [], [], 5)[0], "timed out waiting for MCP response"
        self.last_line = self.proc.stdout.readline().rstrip("\n")
        assert self.last_line, "MCP server closed stdout"
        return json.loads(self.last_line)

    def request(self, method, params=None):
        self.next_id += 1
        message = {"jsonrpc": "2.0", "id": self.next_id, "method": method}
        if params is not None:
            message["params"] = params
        self.send(message)
        reply = self.receive()
        assert reply["jsonrpc"] == "2.0"
        assert reply["id"] == self.next_id
        return reply

    def initialize(self, version="2025-11-25"):
        result = self.request("initialize", {"protocolVersion": version, "capabilities": {},
                                             "clientInfo": {"name": "tests", "version": "1"}})["result"]
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return result

    def call(self, name, **arguments):
        result = self.request("tools/call", {"name": name, "arguments": arguments})["result"]
        content, = result["content"]
        assert content["type"] == "text"
        return content["text"], result["isError"]


@pytest.fixture
def env(tmp_path):
    return clean_env(tmp_path)


@pytest.fixture
def client(env):
    with subprocess.Popen([sys.executable, "-m", "lessons_kb.mcp"], env=env, encoding="utf-8",
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
        try:
            yield Client(proc)
            proc.stdin.close()
            assert proc.wait(timeout=5) == 0, proc.stderr.read()
            assert proc.stdout.read() == ""
        finally:
            if proc.poll() is None:
                proc.kill()


@pytest.fixture
def db(env):
    rules = Path(env["KB_HOME"]) / "kb/rules"
    rules.mkdir(parents=True)
    (rules / "sample__widget.json").write_text(json.dumps({"repo": REPO, "antipatterns": [{
        "id": "old-fix", "pr_number": 7, "path": r"\.py$", "symbols": "unsafe",
        "title": "Unsafe call", "reason": "Breaks retries", "replacement": "Use safe()", "closed": "2026-12-01",
    }]}), encoding="utf-8")
    for name, body in (("notes/cache.md", f"---\ntitle: Quartz cache policy\nrepo: {REPO}\n---\nQuartz cache policy keeps retry state in `{PATH}`.\n"),
                       ("maintainers/widget.md", f"---\nrepo: {REPO}\n---\nShow a failing run first.\n")):
        path = Path(env["KB_HOME"]) / "kb" / name
        path.parent.mkdir()
        path.write_text(body, encoding="utf-8")
    built = kb(env, "build", "--quiet")
    assert (built.returncode, built.stderr) == (0, "")
    path = Path(env["KB_STATE"]) / "global.db"
    with closing(sqlite3.connect(path)) as conn:        # one file, so a test can compare its bytes
        conn.execute("PRAGMA journal_mode=DELETE")
    return path


@pytest.mark.parametrize("requested,selected", [
    ("2025-11-25", "2025-11-25"), ("2025-06-18", "2025-06-18"),
    ("2024-11-05", "2024-11-05"), ("unknown", "2025-11-25"),
])
def test_handshake_ping_and_small_tool_list(client, requested, selected):
    assert client.request("ping")["result"] == {}
    handshake = client.initialize(requested)
    assert handshake["protocolVersion"] == selected
    assert handshake["capabilities"] == {"tools": {}}
    assert handshake["serverInfo"]["name"] == "lessons-kb"
    tools = client.request("tools/list")["result"]["tools"]
    assert len(client.last_line) < 1600
    assert [tool["name"] for tool in tools] == ["kb_ask", "kb_match", "kb_pre_edit", "kb_closed"]
    assert [tool["inputSchema"]["required"] for tool in tools] == [["question"], ["diff", "repo"],
                                                                 ["repo", "paths"], ["repo"]]


def test_march_2025_batch_replies_skip_notifications(client):
    assert client.initialize("2025-03-26")["protocolVersion"] == "2025-03-26"
    client.send([{"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "old"}},
                 {"jsonrpc": "2.0", "id": "ping", "method": "ping"}])
    assert client.receive() == [{"jsonrpc": "2.0", "id": "ping", "result": {}}]


def test_tools_call_requires_completion_of_legacy_initialization(client):
    client.request("initialize", {"protocolVersion": "2025-11-25"})
    reply = client.request("tools/call", {"name": "kb_ask", "arguments": {"question": QUESTION}})
    assert reply["error"]["code"] == -32602
    assert "Complete initialization" in reply["error"]["message"]


def test_march_2025_rejects_oversized_batches(client):
    client.initialize("2025-03-26")
    client.send([{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(51)])
    error = client.receive()["error"]
    assert error == {"code": -32600, "message": "Send between 1 and 50 messages per batch."}
    assert client.request("ping")["result"] == {}


def test_rejects_oversized_json_integers(client):
    digits = "9" * 1001
    client.proc.stdin.write('{"jsonrpc":"2.0","method":"ping","id":' + digits + '}\n')
    client.proc.stdin.flush()
    reply = client.receive()
    assert reply["id"] is None and reply["error"]["code"] == -32700
    assert client.request("ping")["result"] == {}


def test_rejects_and_drains_oversized_input_lines(client):
    client.send({"jsonrpc": "2.0", "id": "long", "method": "ping", "params": {"padding": "x" * (12 * 1024 * 1024 + 65536)}})
    reply = client.receive()
    assert reply["id"] is None
    assert reply["error"] == {"code": -32600, "message": "Message is too large."}
    assert client.request("ping")["result"] == {}


def test_current_protocol_discovery_and_list_without_handshake(client):
    unknown = {"_meta": {**MODERN["_meta"], "io.modelcontextprotocol/protocolVersion": "2099-01-01"}}
    error = client.request("server/discover", unknown)["error"]
    assert error["code"] == -32022
    assert error["data"] == {"requested": "2099-01-01", "supported": ["2026-07-28"]}
    discovery = client.request("server/discover", MODERN)["result"]
    assert discovery["resultType"] == "complete"
    assert discovery["supportedVersions"] == ["2026-07-28"]
    assert discovery["capabilities"] == {"tools": {}}
    listed = client.request("tools/list", MODERN)["result"]
    assert len(client.last_line) < 1600
    assert listed["resultType"] == "complete"
    assert len(listed["tools"]) == 4
    assert listed["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "lessons-kb"


def test_tools_match_cli_text_and_leave_index_unchanged(client, db, env):
    client.initialize()
    before = db.read_bytes()
    cases = [
        ("kb_ask", dict(question=QUESTION, repo=REPO, path=PATH, limit=1),
         ["ask", QUESTION, "--repo", REPO, "--path", PATH, "-n", "1"], "Quartz cache policy"),
        ("kb_match", dict(diff=DIFF, repo=REPO), ["match", "--stdin", "--repo", REPO], "Unsafe call"),
        ("kb_pre_edit", dict(repo=REPO, paths=[PATH]), ["pre-edit", "--repo", REPO, PATH], "Do not repeat #7"),
        ("kb_closed", dict(repo=REPO, path=PATH), ["closed", "--repo", REPO, "--path", PATH], "#7 (curated,"),
    ]
    for name, args, command, expected in cases:
        message, is_error = client.call(name, **args)
        assert not is_error
        assert expected in message
        cli = kb(env, *command, stdin=DIFF)
        assert message == cli.stdout
        if name != "kb_match":      # the same file named by hand gives the same answer
            assert kb(env, "--db", db, *command).stdout == message
        # Only our notes hold this project, so an answer from the index says that and names the maintainer note.
        assert ("No pull requests, issues or reviews" in message) == (name != "kb_match")
        assert ("maintainers/widget.md\n" in message) == (name != "kb_match")
    assert db.read_bytes() == before


def test_an_old_index_says_so_in_the_answer(client, db):
    conn = sqlite3.connect(db)      # nothing else tells an agent that cannot rebuild it
    conn.execute("UPDATE meta SET value='2020-01-01T00:00:00+00:00' WHERE key='built_at'")
    conn.commit()
    conn.close()
    client.initialize()
    message, is_error = client.call("kb_ask", question=QUESTION, repo=REPO)
    assert not is_error and message.splitlines()[-1].startswith("kb: the index was last built ")
    message, is_error = client.call("kb_match", diff=DIFF, repo=REPO)      # reads plain files, not the index
    assert not is_error and "the index was last built" not in message


def test_answers_say_in_one_short_line_when_a_lesson_or_rule_was_skipped(client, db, env):
    client.initialize()
    match, edit = {"diff": DIFF, "repo": REPO}, {"repo": REPO, "paths": [PATH]}
    clean = [client.call("kb_match", **match)[0], client.call("kb_pre_edit", **edit)[0]]
    folder = Path(env["KB_HOME"]) / "kb/lessons"
    folder.mkdir()
    for number in range(1, 41):
        (folder / f"{number:03d}-old.md").write_text(
            f"---\nid: {number}\ntitle: Old\nask: Bounded?\nadded: (a|b)+\n---\nBody\n", encoding="utf-8")
    message, is_error = client.call("kb_match", **match)
    assert not is_error and message.startswith(clean[0])
    warning, = message[len(clean[0]):].splitlines()
    assert "40 lessons or rules were skipped" in warning and "001-old.md" in warning and len(warning) < 400
    assert client.call("kb_pre_edit", **edit) == (clean[1], False)      # lessons play no part in it

    rules = Path(env["KB_HOME"]) / "kb/rules/sample__widget.json"
    data = json.loads(rules.read_text(encoding="utf-8"))
    data["antipatterns"].append({"id": "broken\n" + "x" * 5000})
    data["checks"] = [{"x" * 5000: 1}]
    rules.write_text(json.dumps(data), encoding="utf-8")
    message, is_error = client.call("kb_pre_edit", **edit)
    assert not is_error
    warning, = [line for line in message.splitlines() if line not in clean[1].splitlines()]
    assert "2 lessons or rules were skipped" in warning and "antipatterns[1]" in warning and len(warning) < 400
    message, is_error = client.call("kb_match", diff=DIFF.replace("unsafe", "fine"), repo=REPO)
    assert not is_error and message.startswith("Nothing in the knowledge base matches this change.\n")
    assert "42 lessons or rules were skipped" in message


def test_before_the_first_build_the_tools_that_read_plain_files_work(client, env):
    client.initialize()
    for name, args in (("kb_ask", dict(question=QUESTION)), ("kb_closed", dict(repo=REPO))):
        message, is_error = client.call(name, **args)
        assert is_error and "kb build" in message
    match, edit = dict(diff=DIFF, repo=REPO), dict(repo=REPO, paths=[PATH])
    assert client.call("kb_match", **match) == ("Nothing in the knowledge base matches this change.\n", False)
    message, is_error = client.call("kb_pre_edit", **edit)
    assert not is_error and message.startswith("Nothing recorded about these files.\n") and "kb build" in message

    folder = Path(env["KB_HOME"]) / "kb"
    for name in ("rules", "lessons"):
        (folder / name).mkdir(parents=True)
    (folder / "rules/sample__widget.json").write_text(json.dumps({"repo": REPO, "closed_prs": [{
        "id": "old-fix", "pr_number": 7, "path": r"\.py$", "symbols": "unsafe", "title": "Unsafe call", "reason": "Breaks retries",
        "replacement": "Use safe()", "closed": "2026-12-01"}]}), encoding="utf-8")
    (folder / "lessons/001-old.md").write_text(
        "---\nid: 1\ntitle: Old call\nask: Is it bounded?\nadded: unsafe\n---\nBody\n", encoding="utf-8")
    message, is_error = client.call("kb_match", **match)
    assert not is_error and "Unsafe call" in message and "Is it bounded?" in message
    assert message == kb(env, "match", "--stdin", "--repo", REPO, stdin=DIFF).stdout
    message, is_error = client.call("kb_pre_edit", **edit)
    assert not is_error and "Do not repeat #7" in message
    assert message == kb(env, "pre-edit", "--repo", REPO, PATH).stdout
    assert not Path(env["KB_STATE"]).exists()


def test_the_console_script_ends_quietly_when_the_client_goes_away(env):
    read_end, write_end = os.pipe()
    os.close(read_end)
    try:        # as the installed script calls it: main() itself has to handle the closed pipe
        done = subprocess.run([sys.executable, "-c", "import sys; from lessons_kb.mcp import main; sys.exit(main())"], env=env,
                              input=b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n', stdout=write_end, stderr=subprocess.PIPE,
                              timeout=20, check=False)
    finally:
        os.close(write_end)
    assert (done.returncode, done.stderr) == (0, b"")


@pytest.mark.parametrize("table", ["docs", "docs_fts"])
def test_ask_reports_missing_required_table_in_the_selected_project_index(client, db, table):
    project = db.parent / "projects" / "sample__widget.db"
    project.parent.mkdir()
    with closing(sqlite3.connect(db)) as source, closing(sqlite3.connect(project)) as target:
        source.backup(target)
        target.execute("PRAGMA journal_mode=DELETE")
    client.initialize()
    message, is_error = client.call("kb_ask", question=QUESTION, repo=REPO, limit=50)
    assert not is_error, message
    assert "Quartz cache policy" in message
    with closing(sqlite3.connect(project)) as conn, conn:
        conn.execute(f"DROP TABLE {table}")
    assert client.call("kb_ask", question=QUESTION, repo=REPO) == (
        "The knowledge index is incomplete. Run `kb build --full`.", True,
    )


def test_bad_lines_methods_and_tool_exceptions_do_not_stop_server(client, env):
    client.initialize()
    client.proc.stdin.write("{broken\n")
    client.proc.stdin.flush()
    error = client.receive()
    assert error["id"] is None and error["error"]["code"] == -32700
    assert client.request("unknown")["error"]["code"] == -32601
    assert client.request("tools/call", {"name": "unknown"})["error"]["code"] == -32602
    path = Path(env["KB_STATE"]) / "global.db"
    path.parent.mkdir()
    path.write_text("not a database", encoding="utf-8")
    assert client.call("kb_closed", repo=REPO)[1]
    assert client.request("ping")["result"] == {}


def test_oversized_arguments_are_rejected_before_opening_index(client):
    client.initialize()
    for name, args, expected in [
        ("kb_ask", dict(question="q" * 2001), "2,000 characters"),
        ("kb_ask", dict(question=QUESTION, limit=0), "1 to 50"),
        ("kb_ask", dict(question=QUESTION, limit=51), "1 to 50"),
        ("kb_match", dict(diff="é" * 1048577, repo=REPO), "2 MiB"),
        ("kb_pre_edit", dict(repo=REPO, paths=[PATH] * 51), "50 paths"),
    ]:
        message, is_error = client.call(name, **args)
        assert is_error and expected in message
    assert client.request("ping")["result"] == {}


def test_all_projects_and_absolute_paths_are_understood(client, db, env, tmp_path):
    rules = Path(env["KB_HOME"]) / "kb/rules/sample__widget.json"
    rules.write_text(rules.read_text(encoding="utf-8").replace(r"\\.py$", r"^src/widget\\.py$"), encoding="utf-8")
    checkout = tmp_path / "clone"
    (checkout / "src").mkdir(parents=True)
    git(checkout, "init", "-q")
    client.initialize()
    edit = dict(repo=REPO, paths=[str(checkout / PATH)])
    assert "Do not repeat #7" not in client.call("kb_pre_edit", **edit)[0]     # not a checkout we know
    assert kb(env, "init", checkout, "--repo", REPO).returncode == 0
    assert client.call("kb_pre_edit", **edit) == client.call("kb_pre_edit", repo=REPO, paths=[PATH])
    assert "Do not repeat #7" in client.call("kb_pre_edit", **edit)[0]
    shell = kb(env, "pre-edit", checkout / PATH, "--repo", REPO)        # the command understands the same path
    assert shell.returncode == 0 and "Do not repeat #7" in shell.stdout
    for word in ("all", "ALL"):
        message, is_error = client.call("kb_ask", question=QUESTION, repo=word)
        assert not is_error and "Quartz cache policy" in message
        message, is_error = client.call("kb_closed", repo=word)
        assert not is_error and "#7 (curated," in message


def test_absolute_paths_are_only_shortened_for_the_project_they_belong_to(tmp_path, monkeypatch):
    monkeypatch.setenv("KB_STATE", str(tmp_path / "state"))
    a, b, linked = tmp_path / "a", tmp_path / "b", tmp_path / "linked"
    inside, unnamed = a / "vendor/c", a / "vendor/unnamed"
    for top in (a, b, inside, unnamed):
        (top / "src").mkdir(parents=True)
        git(top, "init", "-q")
    git(a, "commit", "-q", "--allow-empty", "-m", "base")
    git(a, "worktree", "add", "-q", "--detach", str(linked))
    for name, top in (("org/project-a", a), ("alias/project-a", a), ("org/project-b", b), ("org/project-c", inside)):
        home.register(name, top)
    for name in ("org/project-a", "ORG/Project-A", "alias/project-a"):
        assert home.from_top(name, str(a / "src/x.py")) == "src/x.py"
        assert home.from_top(name, str(linked / "x.py")) == "x.py"
        for other in (b, inside, unnamed):      # also a repository of its own inside the checkout
            assert home.from_top(name, str(other / "src/x.py")) == str(other / "src/x.py")
    assert home.from_top("org/project-c", str(inside / "src/x.py")) == "src/x.py"

    asked = []
    monkeypatch.setattr(rules, "pre_edit", lambda repo, paths, **_kw: asked.extend(paths) or {})
    monkeypatch.setattr(show, "pre_edit_lines", lambda _out: [])
    mcp._pre_edit(None, "org/project-a", [str(b / "src/x.py"), str(a / "src/x.py")])
    assert asked == [str(b / "src/x.py"), "src/x.py"]


def test_windows_line_ends_give_the_same_findings_in_the_command_and_the_tool(client, env):
    home_kb = Path(env["KB_HOME"]) / "kb"
    for folder in ("rules", "lessons"):
        (home_kb / folder).mkdir(parents=True)
    rule = dict(language="python", severity="high", title="Anchored", check="Look", citation="Guide")
    (home_kb / "rules/sample__widget.json").write_text(json.dumps({"repo": REPO, "checks": [
        dict(rule, id="LINE", path=r"^src/widget\.py$", added=r"unsafe\(\)$", removed=r"^old\(\)$"),
        dict(rule, id="NEW", path=r"\.py$", not_path=r"^tests/.*\.py$", added=r"^created$")]}))
    (home_kb / "lessons/001-a.md").write_text("---\nid: 1\ntitle: Anchored\nask: Safe?\npath: widget\\.py$\nadded: \\)$\n---\nBody\n")
    created = "--- /dev/null\n+++ b/{0}\n@@ -0,0 +1 @@\n+created\n"
    diff = DIFF + created.format("src/new.py") + created.format("tests/new.py")
    client.initialize()
    answers = []
    for text in (diff, diff.replace("\n", "\r\n")):
        answers.append(client.call("kb_match", diff=text, repo=REPO)[0])
        done = subprocess.run([sys.executable, "-m", "lessons_kb.cli", "match", "--stdin", "--repo", REPO], env=env, input=text.encode(),
                              capture_output=True, timeout=60, check=False)
        assert done.returncode == 0, done.stderr
        answers.append(done.stdout.decode())
    assert len(set(answers)) == 1 and all(name in answers[0] for name in ("LINE", "NEW", "L001")) and "tests/new.py" not in answers[0]


def _match_both_ways(client, env, diff):
    """(command, its exit code and output), (tool text, whether it is an error) for one diff."""
    done = subprocess.run([sys.executable, "-m", "lessons_kb.cli", "match", "--stdin", "--repo", REPO], env=env, input=diff.encode(),
                          capture_output=True, timeout=60, check=False)
    return (done.returncode, done.stdout.decode(), done.stderr.decode()), client.call("kb_match", diff=diff, repo=REPO)


def test_a_colored_diff_gives_the_same_findings_as_a_plain_one(client, db, env, tmp_path):
    repo = tmp_path / "colored"
    (repo / "src").mkdir(parents=True)
    git(repo.parent, "init", "-q", str(repo))
    (repo / PATH).write_bytes(b"old()\r\n")
    git(repo, "add", "src")
    (repo / PATH).write_bytes(b"unsafe()\r\n")
    rules_file = Path(env["KB_HOME"]) / "kb/rules/sample__widget.json"
    data = json.loads(rules_file.read_text(encoding="utf-8"))
    data["checks"] = [dict(id="END", language="python", path=r"^src/widget\.py$", added=r"^unsafe\(\)$", severity="high",
                           title="Anchored", check="Look", citation="Guide")]
    rules_file.write_text(json.dumps(data), encoding="utf-8")
    client.initialize()
    answers = []
    for color in ("never", "always"):
        diff = subprocess.run(["git", "-C", str(repo), "diff", f"--color={color}"], capture_output=True, check=True).stdout.decode()
        assert ("\x1b[" in diff) == (color == "always")
        command, tool = _match_both_ways(client, env, diff)
        assert command[0] == 0 and "Unsafe call" in command[1] and "Anchored" in command[1] and tool == (command[1], False)
        answers.append(command[1])
    plain = subprocess.run(["git", "-C", str(repo), "diff", "--color=never"], capture_output=True, check=True).stdout.decode()
    partial = plain.replace("+unsafe()", "+\x1b[32munsafe()\x1b[m")
    command, tool = _match_both_ways(client, env, partial)
    assert command[0] == 0 and command[1] == answers[0] and tool == (answers[0], False)
    assert answers[0] == answers[1]


COMBINED = "--cc src/widget.py\nindex 1,2..3\n--- a/src/widget.py\n+++ b/src/widget.py\n@@@ -1,1 -1,1 +1,1 @@@\n- a\n -b\n++unsafe()\n"


@pytest.mark.parametrize("diff,expected", [
    ("Please check my change to src/widget.py.\n", "no file header"),
    ("@@ -1 +1 @@\n-old()\n+unsafe()\n", "no file header"),
    ("diff " + COMBINED, "combined"),
    (COMBINED.split("\n", 2)[2], "combined"),
], ids=["prose", "no header", "combined", "combined hunk alone"])
def test_a_diff_that_cannot_be_read_is_an_error_not_a_clean_answer(client, db, env, diff, expected):
    client.initialize()
    (code, out, err), (message, is_error) = _match_both_ways(client, env, diff)
    assert (code, out) == (1, "") and err.startswith("kb: ") and expected in err and "git diff" in err and "Traceback" not in err
    assert is_error and expected in message and "git diff" in message and "server log" not in message


@pytest.mark.parametrize("diff", [
    "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n",
    "diff --git a/a.png b/a.png\nindex 1..2 100644\nBinary files a/a.png and b/a.png differ\n",
    "diff --git a/a.txt b/a.txt\n--- a/a.txt\n+++ b/a.txt\n@@ -0,0 +1,2 @@\n+@@@ -1 -1 +1 @@@\n+diff --cc a.txt\n",
], ids=["mode", "binary", "a file about combined diffs"])
def test_a_diff_with_nothing_to_report_stays_clean(client, db, env, diff):
    client.initialize()
    (code, out, err), tool = _match_both_ways(client, env, diff)
    assert (code, err) == (3, "") and out == "Nothing in the knowledge base matches this change.\n" and tool == (out, False)


def test_an_empty_diff_says_that_nothing_was_checked(client, db, env):
    diff = " \n\t\r\n"
    client.initialize()
    (code, out, err), tool = _match_both_ways(client, env, diff)
    assert (code, err) == (3, "") and tool == (out, False)
    assert out == "Nothing in the knowledge base matches this change.\nnote: the diff was empty, so nothing was checked\n"
    done = kb(env, "match", "--stdin", "--json", "--repo", REPO, stdin=diff)
    assert done.returncode == 3 and json.loads(done.stdout)["notes"] == ["the diff was empty, so nothing was checked"]
