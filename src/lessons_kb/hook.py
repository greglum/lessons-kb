"""Hook adapter: print short knowledge-base notes for files a coding agent is about to edit (or just edited).

Run as:
    kb hook <claude|codex|cursor>

Reads one JSON object from stdin (at most 2 MB), finds the checkout of each edited file, asks the local
SQLite index for rules, closed anti-patterns, recent review notes and file history (without a usable index only the
first two, which are plain files), says each line once per session,
keeps what it prints under 1,800 UTF-8 bytes, and prints the harness JSON wrapper. Prints nothing and exits 0 on
silence or any error, and gives up after DEADLINE_SECONDS so it stays inside a harness timeout of five seconds.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shlex
import sys
import time

from .ext import DEFAULT_EXTENSION, Extension

HARNESSES = ("claude", "codex", "cursor")
MAX_STDIN_BYTES = 2 * 1024 * 1024
MAX_OUTPUT_BYTES = 1800
MAX_PATHS = 20
MAX_LINE_BYTES = 600
MAX_HEADER_BYTES = 300
HEADER_PATHS = 3
MAX_FOOTER_BYTES = 500
MAX_SEEN_BYTES = 256 * 1024
DEADLINE_SECONDS = 3.5
HELP = """usage: kb hook <claude|codex|cursor>

Reads the hook's JSON on standard input and prints notes on the edited files for that harness.
Prints nothing and exits 0 when there is nothing to say or something fails."""
LOCK_WAIT_SECONDS = 1.0
SEEN_MAX_AGE_SECONDS = 2 * 24 * 60 * 60
_PATCH_FILE_RE = re.compile(r"^\*\*\* (?:(?:Update|Add|Delete) File|Move to):[ \t]*(.+?)[ \t]*$", re.MULTILINE)


def _read_payload() -> dict | None:
    stream = getattr(sys.stdin, "buffer", None)
    if stream is not None:
        raw = stream.read(MAX_STDIN_BYTES + 1)
        if len(raw) > MAX_STDIN_BYTES or not raw.strip():
            return None
        text_in = raw.decode("utf-8", "replace")
    else:
        text_in = sys.stdin.read(MAX_STDIN_BYTES + 1)
        if len(text_in.encode("utf-8")) > MAX_STDIN_BYTES or not text_in.strip():
            return None
    data = json.loads(text_in)
    return data if isinstance(data, dict) else None


def _raw_paths(tool_input: dict) -> list:
    found = []
    for key in ("file_path", "path", "notebook_path"):
        val = tool_input.get(key)
        if isinstance(val, str):
            found.append(val)
    paths = tool_input.get("paths")
    if isinstance(paths, list):
        found.extend(item for item in paths if isinstance(item, str))
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for edit in edits:
            if isinstance(edit, dict) and isinstance(edit.get("file_path"), str):
                found.append(edit["file_path"])
    for key in ("input", "patch", "command"):
        patch = tool_input.get(key)
        if isinstance(patch, str) and "*** " in patch:
            found.extend(_PATCH_FILE_RE.findall(patch))
    return found


def _folder(payload: dict, raw_list: list) -> str:
    """The folder the edit happens in. Harnesses name it differently and some leave it out: `cwd` or a workspace
    folder (of several, the closest one that holds the edited file), else the folder of the first edited file given with
    its full path, else where this runs."""
    roots = []
    for key in ("cwd", "workspaceRoot", "workspace_roots", "workspacePaths"):
        val = payload.get(key)
        for one in val if isinstance(val, list) else [val]:
            if isinstance(one, str) and one.strip() and "\x00" not in one:
                roots.append(one.strip())
    full = [raw.strip() for raw in raw_list if isinstance(raw, str) and "\x00" not in raw and os.path.isabs(raw.strip())]
    real = os.path.realpath(full[0]) + "/" if full else ""
    holding = [root for root in roots if real and real.startswith(os.path.realpath(root).rstrip("/") + "/")]
    if holding:
        return max(holding, key=lambda root: len(os.path.realpath(root)))       # the closest one
    if roots:
        return roots[0]
    return os.path.dirname(full[0]) if full else os.getcwd()


def _extract_paths(payload: dict) -> tuple:
    """(top of the checkout the harness works in, {top of a checkout: edited paths in it}). Each file belongs to the
    checkout it lies in, which need not be the one the agent was started in."""
    from . import home

    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None, {}
    raw_list = _raw_paths(tool_input)
    if not raw_list:
        return None, {}
    cwd_str = _folder(payload, raw_list)
    try:
        cwd = pathlib.Path(cwd_str).resolve()
    except (OSError, RuntimeError, ValueError):
        return None, {}
    main = home.top_of(cwd) or cwd
    out, seen = {}, set()
    for raw in raw_list:
        raw = raw.strip()
        if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
            continue
        try:
            candidate = pathlib.Path(raw)
            if not candidate.is_absolute():
                candidate = cwd / candidate
            resolved = candidate.resolve()
            top = home.top_of(resolved.parent) or main
            rel = resolved.relative_to(top).as_posix()
        except (ValueError, OSError, RuntimeError):
            continue
        if not rel or rel == "." or resolved in seen:
            continue
        seen.add(resolved)
        out.setdefault(top, []).append(rel)
        if len(seen) >= MAX_PATHS:
            break
    return main, out


def _session_id(payload: dict) -> str:
    """A file name for the session: a digest of the whole id, so two ids never share a file and none leaves the folder."""
    for key in ("session_id", "sessionId", "conversation_id", "conversationId"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return hashlib.blake2b(val.encode("utf-8", "replace"), digest_size=16).hexdigest()
    return ""


def _line_hash(line: str) -> str:
    return hashlib.blake2b(line.encode("utf-8", "replace"), digest_size=8).hexdigest()


def _prune_seen(folder: pathlib.Path) -> None:
    cutoff = time.time() - SEEN_MAX_AGE_SECONDS
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        try:
            if (
                entry.is_file(follow_symlinks=False)
                and entry.name.endswith(".txt")
                and entry.stat(follow_symlinks=False).st_mtime < cutoff
            ):
                os.unlink(entry.path)
        except OSError:
            pass


@contextlib.contextmanager
def _seen(path):
    """What this session was already told, held under a lock from reading to writing, so two hooks that run at the
    same moment never both say the same line. Yields (lines already said, a function that records more). Without a
    session, or when the file cannot be used, nothing is remembered and everything is said."""
    if path is None:
        yield set(), lambda hashes: None
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        _prune_seen(path.parent)
        handle = open(path, "a+", encoding="utf-8")
    except OSError:
        yield set(), lambda hashes: None
        return
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            size = handle.seek(0, os.SEEK_END)
            if size > MAX_SEEN_BYTES:       # a session that long starts over rather than grow without end
                handle.truncate(0)
            handle.seek(0)
            said = {line.strip() for line in handle.read().splitlines() if line.strip()}
        except OSError:
            said = set()

        def record(hashes):
            try:
                if hashes:
                    handle.seek(0, os.SEEK_END)
                    handle.write("\n".join(hashes) + "\n")
                    handle.flush()
            except OSError:
                pass
        yield said, record


def _truncate_utf8(value: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ""
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    return encoded[:max_bytes].decode("utf-8", "ignore")


def _header(paths: list) -> str:
    """The first line, short whatever was edited. A path that is cut keeps its end, which names the file."""
    shown, left = paths[:HEADER_PATHS], len(paths) - HEADER_PATHS
    start, end = "Knowledge base notes for ", f" and {left} more:" if left > 0 else ":"
    room = MAX_HEADER_BYTES - len(start) - len(end) - 2 * (len(shown) - 1)
    if sum(len(path.encode("utf-8")) for path in shown) > room:
        most = room // len(shown)
        shown = [path if len(path.encode("utf-8")) <= most else
                 "..." + path.encode("utf-8")[3 - most:].decode("utf-8", "ignore") for path in shown]
    return start + ", ".join(shown) + end


def _fit_text(paths: list, lines: list, max_bytes: int = MAX_OUTPUT_BYTES, more: str = "") -> tuple:
    header = _header(paths)
    full = "\n".join([header, *lines])
    if len(full.encode("utf-8")) <= max_bytes:
        return full, list(lines)
    footer = f"More: kb pre-edit {more or paths[0]}"
    if len(footer.encode("utf-8")) > MAX_FOOTER_BYTES:      # a command that is cut would not work
        footer = "More: kb pre-edit <path>"
    footer_bytes = len(footer.encode("utf-8"))
    if len(header.encode("utf-8")) + 1 + footer_bytes > max_bytes:
        if footer_bytes + 2 >= max_bytes:
            return _truncate_utf8(footer, max_bytes), []
        return _truncate_utf8(header, max_bytes - footer_bytes - 1) + "\n" + footer, []
    kept, shown = [], []
    used = len(header.encode("utf-8")) + 1 + footer_bytes
    for line in lines:
        short = _truncate_utf8(line, MAX_LINE_BYTES)
        if short != line:       # say that it was cut, and close a quote the cut left open
            short = short.rstrip() + " ..."
            if short.count("\u00ab") > short.count("\u00bb"):
                short += "\u00bb"
        cost = 1 + len(short.encode("utf-8"))
        if used + cost > max_bytes:
            continue        # a long line must not hide the shorter ones after it
        kept.append(line)
        shown.append(short)
        used += cost
    return "\n".join([header, *shown, footer]), kept


def _wrap(harness: str, payload: dict, message: str) -> dict:
    if harness == "cursor":
        return {"additional_context": message}
    event = payload.get("hook_event_name")
    event_name = event if isinstance(event, str) and event.strip() else "PreToolUse"
    return {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": message}}


def _run(harness: str, ext: Extension) -> int:
    payload = _read_payload()
    if payload is None:
        return 0
    main, edited = _extract_paths(payload)
    if not edited:
        return 0

    from . import home, rules, search, show, text

    raw_lines, clean_paths, more = [], [], ""
    for top, paths in edited.items():
        repo = home.repo_of(top, ext)
        try:        # a short wait: a locked index must not hold an edit up
            conn = search.open_index(repo=repo, wait=LOCK_WAIT_SECONDS, ext=ext)
        except search.NoIndex:      # the rules are plain files and need no index
            conn = None
        try:
            lines = show.pre_edit_lines(rules.pre_edit(repo, paths, rules=rules.load(repo, ext=ext), conn=conn, ext=ext))
        finally:
            if conn is not None:
                conn.close()
        if not lines:
            continue
        name = text.one_line(repo or top.name)
        many = len(edited) > 1          # then every line says which project it is about
        raw_lines += [f"[{name}] {line}" if many else line for line in lines]
        clean_paths += [f"{name}: {text.one_line(p)}" if many else text.one_line(p) for p in paths]
        if not more and (many or top != main):      # `kb pre-edit` counts paths from the checkout it runs in
            more = text.one_line(f"-C {shlex.quote(str(top))} {shlex.quote(paths[0])}")
    if not raw_lines:
        return 0

    session = _session_id(payload)
    with _seen(home.state(ext) / "hook-seen" / (session + ".txt") if session else None) as (said, record):
        fresh = [(digest, line) for digest, line in ((_line_hash(line), line) for line in dict.fromkeys(raw_lines))
                 if digest not in said]
        if not fresh:
            return 0
        budget = MAX_OUTPUT_BYTES
        for _ in range(8):      # the wrapper and its escapes count too: shrink until the whole output fits
            message, shown = _fit_text(clean_paths, [line for _, line in fresh], budget, more)
            printed = json.dumps(_wrap(harness, payload, message), ensure_ascii=False)
            over = len(printed.encode("utf-8")) + 1 - MAX_OUTPUT_BYTES
            if over <= 0:
                break
            budget -= over + 8
        else:
            return 0
        if not shown:       # nothing fits: better silent than a heading with no notes under it
            return 0
        shown_set = set(shown)
        record([digest for digest, line in fresh if line in shown_set])
    print(printed)
    return 0


def _give_up(*_):
    os._exit(0)


def main(argv=None, deadline: bool = False, ext: Extension = DEFAULT_EXTENSION) -> int:
    """Always 0. `deadline` is set when this runs as its own process: past DEADLINE_SECONDS the process ends quietly."""
    args = sys.argv[1:] if argv is None else list(argv)
    if "-h" in args or "--help" in args:
        print(HELP)
        return 0
    if len(args) != 1 or args[0] not in HARNESSES:
        return 0
    armed = False
    if deadline or argv is None:
        with contextlib.suppress(Exception):
            import signal
            signal.signal(signal.SIGALRM, _give_up)
            signal.setitimer(signal.ITIMER_REAL, DEADLINE_SECONDS)
            armed = True
    try:
        _run(args[0], ext)
        sys.stdout.flush()
    except BaseException as exc:        # nothing here may fail the tool call it runs beside
        if not isinstance(exc, (BrokenPipeError, KeyboardInterrupt, SystemExit)):
            with contextlib.suppress(Exception):
                print("kb hook: " + " ".join(str(exc).splitlines())[:200], file=sys.stderr)
        if isinstance(exc, BrokenPipeError):
            from . import home
            home.drop_output()
    finally:
        if armed:       # a caller that goes on living must not be ended by this timer
            with contextlib.suppress(Exception):
                signal.setitimer(signal.ITIMER_REAL, 0)
    return 0


if __name__ == "__main__":
    sys.exit(main())
