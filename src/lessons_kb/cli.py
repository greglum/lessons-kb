"""kb: deterministic diff-time guardrails and on-demand lookup against human-curated repo lessons and closed PRs.

Reports nothing to act on when a diff does not match. Zero passive prompt dumps, zero session history dumps, zero vector DB.

  kb init [DIR]                                  register the git checkout in DIR as a project
  kb build [--full] [--repo R]                   read what changed and update the index (one file per project)
  kb add note --title T [--repo R] (--text FILE | -)           write a note into the knowledge home
  kb add lesson --title T [--repo R] [--ask Q] [--added RE] [--removed RE] [--path RE] [--not-path RE] (--text FILE | -)
                                                 write a lesson; with --ask and a pattern, `kb match` asks it
  kb mark <id> caught|false [--pr REF]           say what a matched lesson was worth: it caught something, or it was wrong
  kb stats [--noise]                             how often each lesson caught something or was wrong
  kb ask <words> [--repo owner/repo] [--path P] [--kind K] [--no-bots] [-n N]   search lessons, notes, records, history
                                                 (the project of the current checkout unless --repo says another;
                                                 `--repo all` searches lessons, notes, rules and
                                                 imported records across projects, without per-project git history)
  kb match [-C DIR] [--base REF] [--repo R]      what the knowledge says about the change in this checkout, with file:line
  kb match --stdin [--repo R]                    the same for a unified diff read from standard input
  kb pre-edit <path>... [-C DIR] [--repo R]      what to know before editing these files
  kb closed [--repo R] [--path P]                closed PRs not to repeat
  kb trends --repo R                             files that change most, and what they change with
  kb sql "<SELECT ...>"                          one read-only query over the tables and views (`kb sql --views`)
  kb status                                      what the index holds and how old it is
  kb hook <claude|codex|cursor>                  for a harness hook: reads its JSON on stdin, adds notes on the edited file
  kb snapshot export FILE [--repo R ...]         the built index as one file, to move to another machine; it may hold
                                                 project text and local paths, so mind who gets it
  kb snapshot load FILE [--keep]                 put a snapshot in place (checked before anything is replaced)

Plain text by default, `--json` for programs. Imported records and git text are always shown on one line inside « », as
a quote. Exit 0: answered. 1: something failed (no index, not a git checkout, a base that cannot be compared with).
2: the command was called the wrong way (an unknown option or command). 3: nothing relevant found (ask) or nothing to say (match, pre-edit).
130: stopped with Ctrl-C.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import sys
import threading

from . import __version__, home, search, show, text
from .ext import DEFAULT_EXTENSION, Extension

# index, rules and subprocess are imported only by the commands that need them: `kb ask` runs on every question,
# and each import it does not make is a few milliseconds less.
PACKAGE_PARENT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# Not `-m`: that looks in the current folder first, where a project's own json.py would be imported. This package goes
# last on the path, so nothing installed beside it can stand in for the standard library either.
REFRESH = ("import sys; sys.path[:] = [p for p in sys.path if p] + [sys.argv.pop(1)]; "
           "from lessons_kb.cli import main; sys.exit(main())")
# The same for the command of a package built on this one: its folders, and the module whose main() it runs.
REFRESH_MODULE = ("import importlib, os, sys; sys.path[:] = [p for p in sys.path if p] + sys.argv.pop(1).split(os.pathsep); "
                  "sys.exit(importlib.import_module(sys.argv.pop(1)).main())")
REFRESH_OPTIONS = ("build", "--quiet", "--no-wait", "--background", "--nice")
REFRESH_MINUTES = 30
REFRESH_GAP_SECONDS = 300       # at most one background refresh is started in this time, however many questions come
UNTRACKED_FILES = 50
UNTRACKED_CHARS = 200_000
BASES = ("upstream/HEAD", "upstream/main", "upstream/master", "origin/HEAD", "origin/main", "origin/master", "@{upstream}")


Problem = home.Problem


def refresh_command(repo: str | None, module: str, folders) -> list:
    """The argv for `Extension.refresh_argv`: runs main() of a module as a background build. `folders` are where that
    module and this package are imported from. Nothing is imported from the current folder."""
    return [sys.executable, "-c", REFRESH_MODULE, os.pathsep.join(map(str, folders)), module, *REFRESH_OPTIONS, "--repo", repo or "global"]


def _repo(args) -> str:
    return args.repo or home.repo_of(getattr(args, "C", None) or ".", args.ext)


def _scope(args) -> str:
    """The project a question is about: --repo, else the project of the current checkout when it has an index of
    its own. '' means the notes and records about every project."""
    if args.repo or args.db:
        return "" if (args.repo or "").lower() == "all" else args.repo or ""
    found = home.repo_of(getattr(args, "C", None) or ".", args.ext)
    return found if found and home.index_path(found, args.ext).is_file() else ""


def _unindexed(args) -> list:
    """What an extension says about the project asked about, when it has no index of its own."""
    return [] if args.db or not args.ext.unindexed_notice else search.unindexed(_repo(args), args.ext)


def _refresh_in_background(args, built_at: str, repo: str = "") -> None:
    """Start a detached, low-priority build of the index file that was asked (and the global one) when it is old.
    Never waits and never fails the command that asked. Not for a file named with --db: that one is the caller's."""
    ext = getattr(args, "ext", DEFAULT_EXTENSION)
    if ext is not DEFAULT_EXTENSION and not ext.refresh_argv:
        return
    try:
        limit = float(os.environ.get("KB_REFRESH_MINUTES", REFRESH_MINUTES))
        if limit <= 0 or not built_at or args.db:
            return
        import datetime as dt
        age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(built_at)).total_seconds() / 60
        if age < limit:
            return
        import time
        stamp = home.state(ext) / "refresh.stamp"      # many questions in a row start one refresh, not one each
        try:
            if time.time() - stamp.stat().st_mtime < REFRESH_GAP_SECONDS:
                return
        except OSError:
            pass
        stamp.touch()
        import subprocess
        command, where = [sys.executable, "-c", REFRESH, PACKAGE_PARENT, *REFRESH_OPTIONS, "--repo", repo or "global"], {}
        if ext.refresh_argv:        # not run in the current folder: `-m` would import a project's own json.py from it
            command, where = list(ext.refresh_argv(repo or None)), {"cwd": str(home.state(ext)), "env": _absolute_env()}
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, **where)
    except (OSError, ValueError):
        pass


def _stale(built_at: str, ext: Extension = DEFAULT_EXTENSION) -> str:
    return search.stale_note(built_at, ext)


def _absolute_env() -> dict:
    """The environment for a command that runs in another folder, where a relative path would name something else."""
    env = dict(os.environ)
    for name in ("KB_HOME", "KB_STATE", "KB_JSONL", "PYTHONPATH"):
        parts = env.get(name, "").split(os.pathsep) if name in ("KB_JSONL", "PYTHONPATH") else [env.get(name, "")]
        if any(parts):
            env[name] = os.pathsep.join(os.path.abspath(os.path.expanduser(p)) for p in parts if p)
    return env


def _emit(args, data: dict, lines: list) -> None:
    print(json.dumps(data, ensure_ascii=False) if args.json else "\n".join(lines))


def cmd_ask(args) -> int:
    repo = _scope(args)
    conn = search.open_index(args.db, repo, ext=args.ext)
    try:
        out = search.ask(conn, " ".join(args.words), repo=repo, bots=not args.no_bots, kind=args.kind or "",
                         pr_number=args.pr, path=args.path or "", limit=args.n)
        meta = dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('built_at', 'snapshot_loaded')"))
        out["about"] = search.about(conn, repo) + _unindexed(args)
    finally:
        conn.close()
    lines = show.ask_lines(out)
    _emit(args, out, lines + out["about"])
    built = meta.get("built_at", "")
    if "snapshot_loaded" not in meta:       # its sources may not be on this machine: only `kb build` replaces it
        _refresh_in_background(args, built, repo)
    note = "" if args.db else _stale(built, args.ext)      # a file named by hand is not ours to rebuild
    if note:
        print(note, file=sys.stderr)
    return 3 if out["abstained"] or not out["hits"] else 0


def _git(cwd: str, *args, timeout: int = 30) -> tuple:
    """(worked, output) of a git command. Unlike home.git this tells a failure from an empty answer."""
    import subprocess
    try:
        out = subprocess.run(["git", "-C", cwd, "-c", "core.quotepath=off", *args], capture_output=True, timeout=timeout,
                             env=home.git_env())
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    return out.returncode == 0, out.stdout.decode("utf-8", "replace")


def _diff(cwd: str, base: str) -> tuple:
    """(diff, notes): the change in a checkout against the branch it will merge into: committed, staged, unstaged, and
    new files not yet tracked. The branch's own remote copy is the last choice of base, because a pushed topic branch
    equals it and the comparison would leave out every commit; a note says so. Notes say what was left out."""
    ok, top = _git(cwd, "rev-parse", "--show-toplevel", timeout=5)
    if not ok:
        raise Problem(f"{cwd} is not a git checkout")
    cwd = top.rstrip("\n")       # git lists new files from the folder it runs in; the diff names them from the top
    start = ""
    for candidate in ([base] if base else BASES):
        ok, out = _git(cwd, "merge-base", candidate, "HEAD", timeout=10)
        if ok and out.strip():
            start = out.strip()
            break
    based = bool(start)
    if base and not start:
        raise Problem(f"cannot compare with {base}: no such ref, or no common history with HEAD")
    if not start and not _git(cwd, "rev-parse", "--verify", "--quiet", "HEAD", timeout=5)[0]:       # no commit yet
        start = _git(cwd, "hash-object", "-t", "tree", os.devnull, timeout=5)[1].strip()
    ok, diff = _git(cwd, "diff", "--no-ext-diff", "--no-color", "--src-prefix=a/", "--dst-prefix=b/", "-U3",
                    "--submodule=short", start or "HEAD")
    if not ok:
        raise Problem(f"git diff failed in {cwd}")
    notes = [] if based else ["no upstream branch found, so only uncommitted changes were checked; pass --base"]
    if based and not base and candidate == "@{upstream}":
        notes.append("no default branch was found, so the change was compared with `@{upstream}`. That may point at this branch's "
                     "pushed tip, and then commits already pushed were not checked; pass `--base <ref>`")
    ok, listed = _git(cwd, "ls-files", "-z", "--others", "--exclude-standard", timeout=10)
    if not ok:
        notes.append("untracked files could not be listed and were not checked")
    names = [n for n in listed.split("\0") if n] if ok else []
    if len(names) > UNTRACKED_FILES:
        notes.append(f"only the first {UNTRACKED_FILES} of {len(names)} new files were checked")
    for path in names[:UNTRACKED_FILES]:
        full = os.path.join(cwd, path)
        if "\n" in path or os.path.islink(full) or not os.path.isfile(full):
            continue            # a link is recorded by git as a link, never as the text it points to
        try:
            with open(full, "rb") as handle:
                raw = handle.read(UNTRACKED_CHARS + 1)
        except OSError:
            continue
        if b"\0" in raw[:8000]:
            continue            # binary
        if len(raw) > UNTRACKED_CHARS:
            notes.append(f"only the start of {text.quoted(path, 240)} was checked")
        lines = raw[:UNTRACKED_CHARS].decode("utf-8", "replace").split("\n")       # as git counts lines
        added = [line.removesuffix("\r") for line in lines]
        if not added[-1]:
            added.pop()
        diff += (f"diff --git a/{path} b/{path}\nnew file mode 100644\n--- /dev/null\n+++ b/{path}\n"
                 f"@@ -0,0 +1,{len(added)} @@\n" + "".join("+" + line + "\n" for line in added))
    return diff, notes


def _hooks():
    from . import lessons, rules
    return lessons, rules


def cmd_match(args) -> int:
    lessons, rules = _hooks()
    cwd, repo = args.C or ".", _repo(args)
    if args.stdin:
        diff, notes = sys.stdin.buffer.read().decode("utf-8", "replace"), []
    else:
        diff, notes = _diff(cwd, args.base)
    if not diff.strip():
        notes.append(show.EMPTY_DIFF)
    from .diffs import UnreadableDiff
    try:
        out = rules.pre_push(repo, diff, lessons=lessons.load(ext=args.ext), marks=lessons.marks(ext=args.ext),
                             rules=rules.load(repo, ext=args.ext))
    except UnreadableDiff as exc:
        raise Problem(str(exc)) from exc
    out["notes"] = notes
    lines = show.match_lines(out, args.n) + [f"note: {n}" for n in notes]
    _emit(args, out, lines)
    return 0 if out["findings"] else 3


def _from_top(cwd: str, paths: list) -> list:
    """Paths as the project names them, from its top folder, also when the command runs in a folder below it."""
    here = top = os.path.realpath(cwd)
    while not os.path.exists(os.path.join(top, ".git")):
        if os.path.dirname(top) == top:
            return paths        # not in a checkout: taken as given
        top = os.path.dirname(top)
    out = []
    for path in paths:
        full = os.path.realpath(os.path.join(here, path))
        out.append(os.path.relpath(full, top) if full.startswith(top + os.sep) else path)
    return out


def cmd_pre_edit(args) -> int:
    _, rules = _hooks()
    repo = _repo(args)
    if args.repo:       # relative paths are that project's own; without --repo they are relative to here
        args.paths = [home.from_top(repo, path, args.ext) for path in args.paths]
    else:
        args.paths = _from_top(getattr(args, "C", None) or ".", args.paths)
    try:
        conn = search.open_index(args.db, repo, ext=args.ext)
    except search.NoIndex:
        conn = None
    try:
        out = rules.pre_edit(repo, args.paths, rules=rules.load(repo, ext=args.ext), conn=conn, ext=args.ext)
        out["about"] = (search.about(conn, repo) if conn else [show.NO_INDEX]) + _unindexed(args)
    finally:
        if conn:
            conn.close()
    lines = show.pre_edit_lines(out)
    _emit(args, out, (lines or ["Nothing recorded about these files."]) + out["about"])
    return 0 if lines else 3


def cmd_closed(args) -> int:
    repo = _scope(args)
    conn = search.open_index(args.db, repo, ext=args.ext)
    try:
        out = search.closed(conn, repo, args.path or "", args.n, ext=args.ext)
        out["about"] = search.about(conn, repo) + _unindexed(args)
    finally:
        conn.close()
    _emit(args, out, show.closed_lines(out) + out["about"])
    return 0


def cmd_trends(args) -> int:
    conn = search.open_index(args.db, args.repo, ext=args.ext)
    try:
        out = search.trends(conn, args.repo, args.n, ext=args.ext)
    finally:
        conn.close()
    lines = [f"{h['commits']:>3} commits {h['churn_lines']:>6} lines  {h['path']}" + (f"  with {h['changes_with']}" if len(h["changes_with"]) > 2 else "")
             for h in out["hot_files"]] + [text.one_line(item["line"]) for item in out.get("extra", ()) if item.get("line")]
    _emit(args, out, lines or ["No git history indexed for this project. `kb init <checkout>` registers a clone."])
    return 0


def cmd_sql(args) -> int:
    if args.views:
        from . import schema
        print("Views: " + ", ".join((*schema.VIEW_NAMES, *sorted(args.ext.allowed_sql_views)))
              + "\nTables: " + ", ".join((*schema.TABLE_NAMES, *sorted(args.ext.allowed_sql_tables))))
        return 0
    conn = search.open_index(args.db, _scope(args), ext=args.ext)
    pressed = []        # SQLite hides a Ctrl-C that lands in its time limit check, and says only "interrupted"

    def note(*_):
        pressed.append(True)
        raise KeyboardInterrupt
    noting = threading.current_thread() is threading.main_thread() and \
        signal.getsignal(signal.SIGINT) is signal.default_int_handler
    try:
        if noting:
            signal.signal(signal.SIGINT, note)
        out = search.sql(conn, args.statement or "", args.n, ext=args.ext)
    except ValueError as exc:
        if pressed:
            raise KeyboardInterrupt from None
        print(f"kb sql: {exc}", file=sys.stderr)
        return 1
    finally:
        if noting:
            signal.signal(signal.SIGINT, signal.default_int_handler)
        conn.close()
    lines = [" | ".join(out["columns"])] + [" | ".join("" if v is None else str(v) for v in row) for row in out["rows"]]
    if out["truncated"]:
        lines.append(f"... more rows; only the first {args.n} are shown.")
    _emit(args, out, lines)
    return 0


def cmd_build(args) -> int:
    from . import index
    if args.nice:           # a refresh nobody waits for: give way to everything else on the machine
        try:
            os.nice(15)
        except OSError:
            pass
    log = None if args.quiet else (lambda line: print(line, file=sys.stderr))
    only = [args.repo] if args.repo else None
    if args.db:
        out = index.build(args.db, only=only, full=args.full, wait=not args.no_wait, log=log, step=log, ext=args.ext)
    else:
        out = index.build_all(only=only, full=args.full, wait=not args.no_wait, log=log, step=log,
                              background=args.background, ext=args.ext)
    if out["failed"]:
        print(f"kb build: could not read {', '.join(out['failed'])}; what the index had of it is kept (`kb status` says why)",
              file=sys.stderr)
    if not args.quiet:
        _emit(args, out, ["Another build is running."] if out.get("busy") else [
            f"{out.get('docs', 0)} records in {out['db']} ({out['ms']} ms; {len(out['sources'])} sources read, {out['skipped']} unchanged)",
            *(f"problem: {p}" for p in out["problems"])])
    return 1 if out["failed"] else 0


def cmd_init(args) -> int:
    import pathlib
    folder = pathlib.Path(args.dir or ".").resolve()
    if not folder.is_dir():
        raise Problem(f"{folder} is not a folder")
    ok, top = _git(str(folder), "rev-parse", "--show-toplevel", timeout=5)
    if not ok or not top.strip():
        raise Problem(f"{folder} is not inside a git repository")
    checkout = pathlib.Path(top.rstrip("\n")).resolve()
    repo = args.repo or home.repo_of(checkout, args.ext)
    if not repo:
        raise Problem(f"{checkout} has no git remote to name the project; pass --repo owner/name")
    if not home.REPO_NAME.fullmatch(repo):
        raise Problem("--repo must look like owner/name")
    saved = home.register(repo, checkout, args.branch or "", args.ext)
    _emit(args, {"repo": repo, "checkout": str(checkout), "registry": str(saved)},
          [f"Registered {repo} at {checkout} in {saved}. Run `kb build --repo {repo}`."])
    return 0


def cmd_add(args) -> int:
    from . import add
    if len(args.text) != 1:
        raise Problem("give the text once: --text FILE, or - to read it from standard input")
    body = add.read_body(args.text[0])
    triggers = {key: getattr(args, key) for key in ("ask", *add.TRIGGERS, "not_path") if getattr(args, key) is not None}
    alike = []
    if args.what == "lesson":
        alike = add.similar(args.title, args.ext)
        path = add.lesson(args.title, body, repo=args.repo, ext=args.ext, **triggers)
    elif triggers:
        raise Problem(f"a note takes no --{next(iter(triggers)).replace('_', '-')}; use `kb add lesson`")
    else:
        path = add.note(args.title, body, repo=args.repo, ext=args.ext)
    _emit(args, {"path": str(path)}, [str(path)])
    for name, title in alike:
        print(f"kb: {name} has a similar title: {title}", file=sys.stderr)
    print("Run `kb build` to make it searchable.", file=sys.stderr)
    return 0


def _lesson_id(value: str) -> int:
    """12, 012, or L012 as `kb match` prints it."""
    return int(value[1:] if value[:1] in "Ll" else value)


def cmd_mark(args) -> int:
    from . import add
    item = add.mark(args.id, args.verdict, pr=args.pr, ext=args.ext)
    _emit(args, item, [f"Marked lesson {item['id']}: {item['verdict']}."])
    return 0


def cmd_stats(args) -> int:
    from . import lessons
    out = lessons.stats(ext=args.ext)
    for problem in out["problems"]:
        print(f"kb: not read: {problem}", file=sys.stderr)
    if args.noise:
        out["lessons"] = [one for one in out["lessons"] if one["noisy"]]
    marked = [one for one in out["lessons"] if one["caught"] or one["false"]]
    lines = [f"{one['id']:>4}  {one['caught']} caught, {one['false']} false  {one['title'] or '(no such lesson)'}"
             + ("\n      Mostly false alarms: narrow its trigger, or drop it." if one["noisy"] else "") for one in marked]
    if args.noise:
        lines = lines or ["No lesson is mostly false alarms."]
    elif len(marked) < len(out["lessons"]):
        lines.append(f"Lessons without marks: {len(out['lessons']) - len(marked)}. `kb mark <id> caught|false` adds one.")
    _emit(args, out, lines or ["No lessons yet."])
    return 0


def cmd_hook(args) -> int:
    from . import hook
    return hook.main(args.rest, deadline=True, ext=args.ext)


def cmd_snapshot(args) -> int:
    from . import snapshot
    return snapshot.main(args.rest, args.ext)


def cmd_status(args) -> int:
    from . import index
    out = index.status(args.db, args.ext)
    if args.json:
        print(json.dumps(out, ensure_ascii=False))
    elif not out["exists"]:
        print(f"No index at {out['db']}. Run `kb build`. Knowledge home: {out['home']}")
    else:
        kinds = ", ".join(f"{k} {n}" for k, n in out.get("by_kind", {}).items())
        print(f"{out.get('docs', 0)} records, {out.get('bytes', 0) / 1e6:.1f} MB, built {out.get('built_at', '?')}\n"
              f"index: {out['db']}\nhome: {out['home']}\nkinds: {kinds}\nprojects: {', '.join(out.get('repos', []))}"
              + "".join(f"\n  {s['name']}: {s['docs']} records, {s['bytes'] / 1e6:.1f} MB, built {s['built_at']}" for s in out.get("shards", []))
              + "".join(f"\nproblem in {s['key']}: {s['note']}" for s in out.get("sources", []) if s["note"])
              + "".join(f"\ncannot read {s.get('name') or s.get('db') or out['db']}: {s['error']}" for s in [out, *out.get("shards", [])] if s.get("error")))
    return 0 if out["exists"] else 1


COMMANDS = ("ask", "match", "pre-edit", "closed", "trends", "sql", "build", "init", "add", "mark", "stats", "status", "snapshot", "hook")


class _NotAsked:
    """Stands in for the parser of a command that was not called, so its options are never built."""

    def add_argument(self, *_, **__):
        return None


def _command(argv: list) -> str:
    """The command word of a call, or '' when it is not plain (then every command is set up, as for --help)."""
    skip = False
    for word in argv:
        if skip or word == "--json":
            skip = False
        elif word == "--db":
            skip = True
        else:
            return word if word in COMMANDS else ""
    return ""


def _bare_dash(argv: list) -> list:
    """`kb add` takes a bare `-` for standard input. Before Python 3.12 argparse refuses an optional word after the
    options, so it is handed over as the option it stands for. A `-` that is the value of an option stays."""
    return ["--text=-" if word == "-" and not (before.startswith("--") and before != "--json" and "=" not in before) else word
            for before, word in zip(["", *argv], argv)]


def main(argv=None, ext: Extension = DEFAULT_EXTENSION) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    asked = _command(argv)
    if asked == "add":
        argv = _bare_dash(argv)
    if asked == "hook" and argv[0] == "hook":       # called on every edit: straight to the adapter
        return cmd_hook(argparse.Namespace(rest=argv[1:], ext=ext))

    def formatter(prog):        # a fixed width: asking the terminal for it would import shutil on every call
        return argparse.RawDescriptionHelpFormatter(prog, width=120)
    parser = argparse.ArgumentParser(prog="kb", description=__doc__, formatter_class=formatter)
    parser.add_argument("--version", action="version", version=f"lessons-kb {__version__}")
    parser.add_argument("--db", help="index file (default: the state folder)")
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add(name, fn, **kw):
        if asked and name != asked:     # only the command that was called is set up: a few milliseconds less
            return _NotAsked()
        p = sub.add_parser(name, formatter_class=formatter, **kw)
        p.set_defaults(fn=fn)
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        return p

    def text_options(p, *names):
        for name in names:
            p.add_argument(name)

    p = add("ask", cmd_ask)
    p.add_argument("words", nargs="+")
    text_options(p, "--repo", "--path", "--kind")
    p.add_argument("--pr", type=int)
    p.add_argument("--no-bots", action="store_true")
    p.add_argument("-n", type=int, default=8)
    p = add("match", cmd_match)
    text_options(p, "-C", "--repo")
    p.add_argument("--base", default="")
    p.add_argument("-n", type=int, default=8)
    p.add_argument("--stdin", action="store_true", help="read a unified diff from standard input")
    p = add("pre-edit", cmd_pre_edit)
    p.add_argument("paths", nargs="+")
    text_options(p, "-C", "--repo")
    p = add("closed", cmd_closed)
    text_options(p, "--repo", "--path")
    p.add_argument("-n", type=int, default=15)
    p = add("trends", cmd_trends)
    p.add_argument("--repo", required=True)
    p.add_argument("-n", type=int, default=12)
    p = add("sql", cmd_sql)
    p.add_argument("statement", nargs="?")
    p.add_argument("--repo")
    p.add_argument("--views", action="store_true")
    p.add_argument("-n", type=int, default=100)
    p = add("build", cmd_build)
    p.add_argument("--full", action="store_true")
    p.add_argument("--repo")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--no-wait", action="store_true", help="give up at once when another build holds the lock")
    p.add_argument("--nice", action="store_true", help="run at the lowest priority")
    p.add_argument("--background", action="store_true", help=argparse.SUPPRESS)       # leaves loaded snapshots alone
    p = add("init", cmd_init)
    p.add_argument("dir", nargs="?")
    text_options(p, "--repo", "--branch")
    p = add("add", cmd_add)
    p.add_argument("what", choices=("note", "lesson"))
    p.add_argument("--title", required=True)
    p.add_argument("--text", action="append", default=[], metavar="FILE", help="the text; a bare - reads standard input")
    text_options(p, "--repo", "--ask", "--added", "--removed", "--path", "--not-path")
    p = add("mark", cmd_mark)
    p.add_argument("id", type=_lesson_id)
    p.add_argument("verdict", choices=("caught", "false"))
    p.add_argument("--pr", default="", metavar="REF", help="the pull request it was matched on")
    add("stats", cmd_stats).add_argument("--noise", action="store_true", help="only the lessons that are mostly false alarms")
    add("status", cmd_status)
    add("snapshot", cmd_snapshot).add_argument("rest", nargs=argparse.REMAINDER)
    add("hook", cmd_hook).add_argument("rest", nargs=argparse.REMAINDER)

    if argv[:1] == ["snapshot"]:        # has a parser of its own, which also answers --help
        args = argparse.Namespace(fn=cmd_snapshot, rest=argv[1:])
    else:
        args = parser.parse_args(argv)
    args.ext = ext
    try:
        code = args.fn(args)
        sys.stdout.flush()
        return code
    except (search.NoIndex, Problem) as exc:
        print(f"kb: {exc}", file=sys.stderr)
        return 1
    except sqlite3.Error as exc:        # locked, unreadable, or in a folder that cannot be written
        print(f"kb: the index cannot be used: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        safe = {cmd_build: " Sources that were finished are saved, and an unfinished one is rolled back. Run `kb build` again.",
                cmd_snapshot: " No file is left half written" + (
                    ", but some index files may be replaced already." if getattr(args, "rest", [])[:1] == ["load"] else ".")}
        print("kb: stopped." + safe.get(args.fn, ""), file=sys.stderr)
        return 130
    except BrokenPipeError:     # the reader went away, as in `kb ask ... | head -1`
        home.drop_output()
        return 0


if __name__ == "__main__":
    sys.exit(main())
