"""On-demand read-only MCP lookup for human-curated repo lessons, rules, and closed PRs."""

from __future__ import annotations

import json
import sys
from contextlib import closing

from . import __version__, home, search, show
from .ext import DEFAULT_EXTENSION, Extension

LEGACY_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MODERN_VERSION = "2026-07-28"
MCP_META = "io.modelcontextprotocol/"
SERVER_INFO = {"name": "lessons-kb", "version": __version__}
CAPABILITIES = {"tools": {}}
CACHE = {"ttlMs": 3600000, "cacheScope": "public"}
MAX_QUESTION = 2_000
MAX_DIFF_BYTES = 2 * 1024 * 1024
MAX_PATHS = 50
MAX_LIMIT = 50
# JSON can use six bytes to escape one ASCII byte of a diff.
MAX_LINE_BYTES = 6 * MAX_DIFF_BYTES + 65536


def _ask(conn, question, repo="", path="", limit=8, *, ext: Extension = DEFAULT_EXTENSION):
    return show.ask_lines(search.ask(conn, question, repo=repo, path=path, limit=limit))


def _skipped(problems):
    """One line for the caller, who cannot see the server log that gets them all."""
    if not problems:
        return []
    from .lessons import report
    from .text import one_line

    for problem in problems:
        report(None, problem)
    first = one_line(problems[0])[:200]
    return [f"note: {len(problems)} lessons or rules were skipped, so this answer may miss something. First: {first}"]


def _match(diff, repo, *, ext: Extension = DEFAULT_EXTENSION):
    from . import lessons, rules

    skipped = []
    out = rules.pre_push(repo, diff, lessons=lessons.load(skipped=skipped, ext=ext), marks=lessons.marks(ext=ext),
                         rules=rules.load(repo, skipped=skipped, ext=ext))
    empty = [] if diff.strip() else [f"note: {show.EMPTY_DIFF}"]
    return [*show.match_lines(out, 8), *empty, *_skipped(skipped)]


def _pre_edit(conn, repo, paths, *, ext: Extension = DEFAULT_EXTENSION):
    from . import rules

    skipped = []
    paths = [home.from_top(repo, path.strip(), ext) for path in paths]
    out = rules.pre_edit(repo, paths, rules=rules.load(repo, skipped=skipped, ext=ext), conn=conn, ext=ext)
    return [*(show.pre_edit_lines(out) or ["Nothing recorded about these files."]), *_skipped(skipped)]


def _closed(conn, repo, path="", *, ext: Extension = DEFAULT_EXTENSION):
    return show.closed_lines(search.closed(conn, repo, path, ext=ext))


def _schema(name, description, required, **properties):
    return {"name": name, "description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": required, "additionalProperties": False,
    }}


_STRING = {"type": "string"}
TOOLS = {
    "kb_ask": (_ask, _schema("kb_ask", "Search lessons, notes, imported reviews and git history. "
                             "Without repo, it searches notes, lessons and imported reviews across all projects, "
                             "but no project's git history.", ["question"],
                             question={**_STRING, "maxLength": MAX_QUESTION}, repo=_STRING, path=_STRING,
                             limit={"type": "integer", "minimum": 1, "maximum": MAX_LIMIT})),
    "kb_match": (_match, _schema("kb_match", "Check a unified diff for known issues.", ["diff", "repo"],
                                 diff={**_STRING, "description": "Unified diff, up to 2 MiB, from `git diff "
                                                "--no-color --src-prefix=a/ --dst-prefix=b/ "
                                                '"$(git merge-base <base> HEAD)"`.'}, repo=_STRING)),
    "kb_pre_edit": (_pre_edit, _schema("kb_pre_edit", "Find what to know before editing files.", ["repo", "paths"],
                                       repo=_STRING, paths={"type": "array", "items": _STRING, "description": "Relative to the "
                                                            "repo top, or absolute inside a registered checkout.",
                                                            "minItems": 1, "maxItems": MAX_PATHS})),
    "kb_closed": (_closed, _schema("kb_closed", "Find closed PRs to learn from.", ["repo"], repo=_STRING, path=_STRING)),
}


class RpcError(Exception):
    def __init__(self, code, message, **data):
        self.error = {"code": code, "message": message}
        if data:
            self.error["data"] = data


def _invalid_argument(schema, arguments):
    properties = schema["properties"]
    for key in schema["required"]:
        if key not in arguments:
            return f"Provide {key}."
    if arguments.keys() - properties.keys():
        return "Send only the arguments listed for this tool."
    for key, value in arguments.items():
        kind = properties[key]["type"]
        if kind == "string" and not isinstance(value, str):
            return f"Send {key} as text."
        if kind == "integer" and (type(value) is not int or not 1 <= value <= MAX_LIMIT):
            return f"Send {key} as an integer from 1 to {MAX_LIMIT}."
        if kind == "array" and (not isinstance(value, list) or not 1 <= len(value) <= MAX_PATHS
                                or not all(isinstance(path, str) for path in value)):
            return f"Send between 1 and {MAX_PATHS} paths as text."
    if len(arguments.get("question", "")) > MAX_QUESTION:
        return f"Keep question to {MAX_QUESTION:,} characters."
    try:
        if "diff" in arguments and len(arguments["diff"].encode("utf-8")) > MAX_DIFF_BYTES:
            return "Keep diff to 2 MiB of UTF-8 text."
    except UnicodeEncodeError:
        return "Send diff as valid UTF-8 text."
    return ""


def _tool_result(message, *, is_error=False):
    return {"content": [{"type": "text", "text": message}], "isError": is_error}


def _call_tool(params, ext: Extension = DEFAULT_EXTENSION):
    name = params.get("name")
    arguments = params.get("arguments", {})
    if not isinstance(name, str) or not isinstance(arguments, dict):
        raise RpcError(-32602, "Provide a tool name and an arguments object.")
    if name not in TOOLS:
        raise RpcError(-32602, "Unknown tool.")
    run, spec = TOOLS[name]
    problem = _invalid_argument(spec["inputSchema"], arguments)
    if problem:
        return _tool_result(problem, is_error=True)
    if name in ("kb_ask", "kb_closed") and arguments.get("repo", "").lower() == "all":       # as in the command
        arguments = {**arguments, "repo": ""}
    repo = str(arguments.get("repo") or "")
    try:
        if name == "kb_match":      # reads the lessons and rules, which are plain files, and needs no index
            from .diffs import UnreadableDiff
            try:
                return _tool_result("\n".join(run(**arguments, ext=ext)) + "\n")
            except UnreadableDiff as exc:
                return _tool_result(f"Could not read the diff: {exc}", is_error=True)
        try:        # opened for each call: the project named in the call picks its own index file
            conn = search.open_index(repo=repo, ext=ext)
        except search.NoIndex:
            if name != "kb_pre_edit":
                raise
            return _tool_result("\n".join([*run(None, **arguments, ext=ext), *search.unindexed(repo, ext), show.NO_INDEX]) + "\n")
        with closing(conn):
            lines = list(run(conn, **arguments, ext=ext))
            built = conn.execute("SELECT value FROM meta WHERE key='built_at'").fetchone()
            note = search.stale_note(built[0] if built else "", ext)     # a sandboxed agent cannot refresh the index
            return _tool_result("\n".join(lines + search.about(conn, repo) + search.unindexed(repo, ext) + ([note] if note else [])) + "\n")
    except search.Unusable:
        return _tool_result("The knowledge index is incomplete. Run `kb build --full`.", is_error=True)
    except search.NoIndex:
        return _tool_result("No knowledge index found. Run `kb build`.", is_error=True)
    except Exception as exc:
        print(f"kb-mcp: {name} failed ({type(exc).__name__})", file=sys.stderr)
        return _tool_result("Could not read the knowledge base. See the server log.", is_error=True)


class Server:
    def __init__(self, ext: Extension = DEFAULT_EXTENSION):
        self.ext = ext
        self.legacy_version = None
        self.ready = False

    def _request(self, method, params):
        meta = params.get("_meta")
        version_key = MCP_META + "protocolVersion"
        modern = method == "server/discover" or (isinstance(meta, dict) and version_key in meta)
        if modern:
            if not (isinstance(meta, dict) and isinstance(meta.get(version_key), str)
                    and isinstance(meta.get(MCP_META + "clientCapabilities"), dict)):
                raise RpcError(-32602, "Provide the protocol version and client capabilities in _meta.")
            requested = meta[version_key]
            if requested != MODERN_VERSION:
                raise RpcError(-32022, "Unsupported protocol version", supported=[MODERN_VERSION], requested=requested)
        elif method == "initialize":
            requested = params.get("protocolVersion")
            if self.legacy_version or not isinstance(requested, str):
                raise RpcError(-32602, "Initialize once with a protocol version.")
            self.legacy_version = requested if requested in LEGACY_VERSIONS else LEGACY_VERSIONS[0]
            return {"protocolVersion": self.legacy_version,
                    "capabilities": CAPABILITIES, "serverInfo": SERVER_INFO}
        elif method == "ping":
            return {}

        if method == "server/discover":
            result = {"supportedVersions": [MODERN_VERSION], "capabilities": CAPABILITIES, **CACHE}
        elif method in ("tools/list", "tools/call"):
            if not (modern or self.ready):
                raise RpcError(-32602, "Complete initialization or send the protocol version in _meta.")
            if method == "tools/list":
                result = {"tools": [spec for _, spec in TOOLS.values()]}
                if modern:
                    result.update(CACHE)
            else:
                result = _call_tool(params, self.ext)
        else:
            raise RpcError(-32601, "Method not found.")
        if modern:
            result.update(resultType="complete", _meta={MCP_META + "serverInfo": SERVER_INFO})
        return result

    def handle(self, message):
        if isinstance(message, list) and self.legacy_version == "2025-03-26":
            # Only this revision requires receiving batches. Bound work per line.
            if not 1 <= len(message) <= 50:
                return _error(None, -32600, "Send between 1 and 50 messages per batch.")
            responses = [self._handle_message(item) for item in message]
            return [response for response in responses if response is not None] or None
        return self._handle_message(message)

    def _handle_message(self, message):
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or not isinstance(message.get("method"), str)):
            return _error(None, -32600, "Invalid request.")
        method = message["method"]
        params = message.get("params", {})
        if "id" not in message:
            if method == "notifications/initialized" and self.legacy_version and isinstance(params, dict):
                self.ready = True
            return None
        request_id = message["id"]
        if type(request_id) not in (int, str):
            return _error(None, -32600, "Request ID must be a string or integer.")
        if not isinstance(params, dict):
            return _error(request_id, -32602, "Params must be an object.")
        try:
            result = self._request(method, params)
        except RpcError as exc:
            return {"jsonrpc": "2.0", "id": request_id, "error": exc.error}
        return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id, code, message):
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


def _parse_integer(value):
    if len(value) > 1000:
        raise ValueError("JSON integer is too long")
    return int(value)


def _serve(ext: Extension = DEFAULT_EXTENSION):
    server = Server(ext)
    stdin = sys.stdin.buffer
    while True:
        line = stdin.readline(MAX_LINE_BYTES + 1)
        if not line:
            return
        if len(line) > MAX_LINE_BYTES:
            while line and not line.endswith(b"\n"):
                line = stdin.readline(65536)
            response = _error(None, -32600, "Message is too large.")
        else:
            try:
                message = json.loads(line.decode("utf-8"), parse_constant=_invalid_constant,
                                     parse_int=_parse_integer)
            except (ValueError, RecursionError):
                response = _error(None, -32700, "Parse error.")
            else:
                response = server.handle(message)
        if response is not None:
            print(json.dumps(response, separators=(",", ":")), flush=True)


def main(ext: Extension = DEFAULT_EXTENSION) -> int:
    try:
        _serve(ext)
    except BrokenPipeError:     # the client went away
        home.drop_output()
    return 0


if __name__ == "__main__":
    sys.exit(main())
