"""Read Git unified diffs and locate structural changes without opening a checkout."""

from __future__ import annotations

import ast
import codecs
import math
import re
from dataclasses import dataclass, field

LINE = 500
TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec)/|[._-](test|spec)s?\.|(^|/)test_|(^|/)tests?\.rs$|Test\.(java|kt|scala)$|IT\.java$"
)
_COLOR = re.compile(r"\x1b\[[0-9;:]*[mK]")
_COLORED = re.compile(r"^(?:[+\- ]|--- |\+\+\+ )?\x1b\[[0-9;:]*[mK]", re.M)
_COMBINED = ("diff --cc ", "diff --combined ", "@@@")
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:$|[ \t](.*))$")
_DECL = re.compile(r"\b(?:fn|def|class|struct|enum|impl|interface|function)\s+([A-Za-z_][A-Za-z0-9_:<>]*)")
_METHOD = re.compile(r"\b([A-Za-z_]\w*)\s*\(")
_RUST_TOKEN = re.compile(
    r"""(?P<skip>//.*|->|=>|'(?:\\.[^']*|[^\\'])')|(?P<comment>/\*)|\b[bc]?r(?P<raw>\#*)"|(?P<string>")"""
    r"""|(?P<test>\#\[(?:cfg\(test\)|(?P<fn>(?:\w+::)*test)(?:\([^\]]{0,200}\))?)\]|\bmod\s+tests?\b)|(?P<module>\bmod\s+(?!\w*test)\w)"""
    r"""|(?P<named>\b(?:fn|mod)\s+(?:\w+_)?test_)"""
    r"""|(?P<sealed>\#\[non_exhaustive\])|(?P<type>(?P<pub>\bpub\s+)?\b(?:struct|enum)\b)|(?P<mark>[{}()\[\];>]|<(?!<?\ |=))"""
)
_COMMENT_MARK = re.compile(r"/\*|\*/")
_STRING_END = re.compile(r'(?<!\\)(?:\\\\)*"')
_TEST_NAME = re.compile(r"(?:^|_)test_", re.I)       # test_smoke and my_test_helper, but not latest_version
EXTENSIONS = {
    "python": ("py", "pyi"), "rust": ("rs",), "typescript": ("ts", "tsx", "js", "jsx"),
    "java": ("java", "kt", "scala"), "markdown": ("md", "mdx", "rst"),
    "config": ("toml", "json", "yml", "yaml"),
}


def detect_language(path: str) -> str:
    _, dot, suffix = path.lower().rpartition(".")
    if not dot:
        return "other"
    for language, extensions in EXTENSIONS.items():
        if suffix in extensions:
            return language
    return "other"


class UnreadableDiff(ValueError):
    """The text is not a diff that can be checked. The message says what to send instead, and never repeats the text."""


@dataclass
class DiffLine:
    kind: str
    lineno: int
    text: str
    hunk_header: str
    symbol: str = ""
    in_test_block: bool = False
    in_public_struct: bool = False


@dataclass
class DiffFile:
    path: str
    old_path: str
    language: str
    is_test: bool
    added: list[DiffLine] = field(default_factory=list)
    removed: list[DiffLine] = field(default_factory=list)
    hunks: list[dict] = field(default_factory=list)
    symbols_touched: list[str] = field(default_factory=list)


def _symbol(header: str) -> str:
    decl = _DECL.search(header)
    if decl:
        return decl[1]
    method = _METHOD.search(header)
    if method and method[1] not in {"if", "for", "while", "switch", "catch", "return"}:
        return method[1]
    return ""


def _path(raw: str, prefix: str) -> str:
    raw = raw.split("\t", 1)[0]
    if raw.startswith('"') and raw.endswith('"'):
        # Git prints non-ASCII bytes as octal escapes with core.quotePath enabled.
        try:
            decoded, _ = codecs.escape_decode(raw[1:-1].encode("utf-8"))
            raw = decoded.decode("utf-8", "replace")
        except ValueError:
            raw = raw[1:-1]
    return raw.removeprefix(prefix)


def _file(old: str, new: str) -> DiffFile:
    path = old if new == "/dev/null" else new
    return DiffFile(path, old, detect_language(path), bool(TEST_PATH_RE.search(path[:LINE])))


@dataclass
class _Item:
    """A Rust item being read: it ends at its closing brace, or at a semicolon when it has no body. For one that began
    above the hunk the depth is not known, so it ends at a line that starts with a brace left of `column`."""
    depth: float
    opened: bool = False
    column: float = 0
    generics: int = 0       # open < of the declaration: a brace in there is a constant such as { N + 1 }, not the body


class _RustScope:
    """Which lines on one side of a hunk belong to test code or to an open public struct. It starts from the hunk
    header, the last line above the hunk that Git took for a declaration."""

    def __init__(self, header: str):
        self.depth = 0
        self.until = None       # what ends the string this side is in
        self.comments = 0       # block comments nest
        # By kind: "test", "struct", "module" for one that is not for tests, "named" for one with test_ in its name.
        self.open: dict[str, _Item] = {}
        self.sealed = False     # #[non_exhaustive] was read, its item was not
        self.read(header)
        self.until, self.comments = None, 0     # Git cuts a long header, maybe inside a string
        # The header can be a struct that ended before the hunk, so any closing brace ends it.
        self.open = {kind: _Item(-math.inf, column=math.inf if kind == "struct" else 1) for kind in self.open}

    def _bracket(self, mark: str, column: int, first: bool) -> None:
        """`column` is where the mark stands, and `first` that only space comes before it."""
        if mark in "([{<>":
            for item in self.open.values():
                if item.depth == self.depth and not item.opened:
                    if mark in "<>":
                        item.generics = max(0, item.generics + (1 if mark == "<" else -1))
                    elif mark == "{" and not item.generics:
                        item.opened = True
            if mark not in "<>":
                self.depth += 1
            return
        if mark != ";":
            self.depth -= 1
        if mark == "}":
            self.sealed = False
        for kind, item in list(self.open.items()):
            if (self.depth < item.depth
                    or (self.depth == item.depth and mark == ("}" if item.opened else ";"))
                    or (mark == "}" and first and column < item.column)):
                del self.open[kind]

    def read(self, line: str) -> tuple[bool, bool, bool]:
        """(in test code, in a public struct without #[non_exhaustive], in an item named test_) for this line."""
        in_test, in_struct, named = "test" in self.open, "struct" in self.open, "named" in self.open
        pos = 0
        indent = len(line) - len(line.lstrip())     # once: cutting the line at every bracket is quadratic
        while True:
            token = (_COMMENT_MARK if self.comments else self.until or _RUST_TOKEN).search(line, pos)
            if not token:
                return in_test, in_struct, named
            pos = token.end()
            if self.comments:
                self.comments += 1 if token[0] == "/*" else -1
            elif self.until:
                self.until = None
            elif token["mark"]:
                self._bracket(token["mark"], token.start(), token.start() == indent)
            elif token["comment"]:
                self.comments = 1
            elif token["string"]:
                self.until = _STRING_END
            elif token["raw"] is not None:
                self.until = re.compile('"' + token["raw"])
            elif token["module"]:
                self.open.setdefault("module", _Item(self.depth))       # the outermost one
            elif token["named"]:
                self.open.setdefault("named", _Item(self.depth))
                named = True
            elif token["test"] and "test" not in self.open:
                # An indented test function stands in a module that is all tests, also when the hunk does not show it,
                # unless it shows a module that is not.
                inside = token["fn"] and line[:1].isspace() and "module" not in self.open
                self.open["test"] = _Item(-math.inf, column=token.start()) if inside else _Item(self.depth)
                in_test = True
            elif token["sealed"]:
                self.sealed = True
            elif token["type"]:
                if token["pub"] and token["type"].endswith("struct") and not self.sealed:
                    self.open["struct"] = _Item(self.depth)
                    in_struct = True
                self.sealed = False


def _cut_short() -> UnreadableDiff:
    return UnreadableDiff("a hunk does not have the lines that its `@@` header counts, so the diff was cut short or edited and "
                          "nothing was checked. Send the whole output of `git diff`.")


def _counts(match: re.Match) -> tuple[int, int, int, int]:
    return tuple(int(n or 1) for n in match.groups()[:4])


def _next_file_took_the_last_lines(rows: list, end: int, old_no: int, new_no: int) -> bool:
    """A hunk that ends in `--- x` and `+++ y` holds changed `-- x` and `++ y` lines, or was cut one line of each side
    short and took the names of the next file. In the first case the next hunk is of the same file, and starts as far
    below this one on the old side as on the new side."""
    if not (rows[end - 2].startswith("--- ") and rows[end - 1].startswith("+++ ")):
        return False
    match = _HUNK.match(rows[end][:LINE]) if end < len(rows) else None
    if not match:
        return False
    old, old_count, new, new_count = _counts(match)
    # A side without lines gives the number of the line before the hunk.
    old_gap, new_gap = old + (not old_count) - old_no, new + (not new_count) - new_no
    return old_gap != new_gap or old_gap < 0


def _read_hunk(file: DiffFile, match: re.Match, lines, rows: list, at: int) -> None:
    old_no, old_left, new_no, new_left = _counts(match)
    header = (match[5] or "").strip()
    old_symbol = new_symbol = _symbol(header)
    file.hunks.append({"old_start": old_no, "new_start": new_no, "header": header, "symbol": new_symbol})
    if new_symbol:
        file.symbols_touched.append(new_symbol)
    scopes = {side: _RustScope(header) for side in "-+"} if file.language == "rust" else {}
    while old_left > 0 or new_left > 0:
        at, raw = next(lines, (0, None))
        if raw is None:
            raise _cut_short()
        kind = raw[:1]
        if kind == "\\":
            continue
        # Context can be a bare empty line, or start with a tab where the space before it was lost.
        if kind not in " \t+-" or (kind != "+" and old_left <= 0) or (kind != "-" and new_left <= 0):
            raise _cut_short()
        text = raw[1:LINE + 1]
        decl = _DECL.search(text)
        if kind != "-" and decl:
            new_symbol = decl[1]
        if kind != "+" and decl:
            old_symbol = decl[1]
        # The whole line: one cut inside a string would leave the scope in that string.
        scope = {side: scopes[side].read(raw[1:]) for side in scopes if kind != ("+" if side == "-" else "-")}
        if kind in ("+", "-"):
            symbol = new_symbol if kind == "+" else old_symbol
            if symbol:
                file.symbols_touched.append(symbol)
            # Only Rust shows where an item ends. Elsewhere a name counts until the next declaration.
            test_block, public_struct, named = scope.get(kind, (False, False, True))
            in_test = file.is_test or test_block or (named and bool(_TEST_NAME.search(symbol)))
            if kind == "+":
                file.added.append(DiffLine("added", new_no, text, header, symbol, in_test, public_struct))
            else:
                file.removed.append(DiffLine("removed", old_no, text, header, symbol, in_test))
        if kind != "+":
            old_no += 1
            old_left -= 1
        if kind != "-":
            new_no += 1
            new_left -= 1
    if _next_file_took_the_last_lines(rows, at + 1, old_no, new_no):
        raise _cut_short()
    if at + 1 < len(rows) and rows[at + 1].startswith("\\"):
        next(lines)     # `\ No newline at end of file` belongs to the last line


def _is_mail_signature(rows: list, at: int) -> bool:
    """`git format-patch` ends a patch with `-- ` and the version of Git."""
    return rows[at].rstrip() == "--" and at + 1 < len(rows) and rows[at + 1][:1] not in " \t+-@\\"


def _plain(diff_text: str) -> str:
    """The diff without the colors of a terminal. A diff without them keeps every escape that its files contain."""
    return _COLOR.sub("", diff_text) if _COLORED.search(diff_text) else diff_text


def _unix_lines(diff_text: str) -> str:
    """The diff with Unix line ends, so a pattern that ends in $ also fits a file with Windows ones. A carriage return
    inside a line stays: a line break there would shift every line after it."""
    if "\r" not in diff_text:
        return diff_text
    if "\n" not in diff_text:
        return diff_text.replace("\r", "\n")
    return "\n".join(line.rstrip("\r") for line in diff_text.split("\n"))


def parse_unified_diff(diff_text: str) -> list[DiffFile]:
    """Hunk counts distinguish changed lines starting with ++ or -- from filename headers. UnreadableDiff when text that
    is not blank names no file, holds a combined diff, or has a hunk that does not fit its header: an empty answer
    would look like a change without problems."""
    if "\n" not in diff_text and "\r" in diff_text:
        diff_text = diff_text.replace("\r", "\n")
    diff_text = _unix_lines(_plain(diff_text))      # colors before CRLF stripping: Git puts one after a carriage return
    files = []
    current = None
    old_path = None
    git_header = False
    in_file = False     # between the header of a file and the first line that is not part of a diff
    rows = diff_text.removesuffix("\n").split("\n")       # the last line end starts no line, which would count as context
    lines = iter(enumerate(rows))
    for at, raw in lines:
        if raw.startswith("diff --git "):
            pair = raw[11:]
            boundary = pair.rfind(' "b/') if ' "b/' in pair else pair.rfind(" b/")
            current = _file(_path(pair[:boundary], "a/"), _path(pair[boundary + 1:], "b/"))
            files.append(current)
            git_header = in_file = True
        elif raw.startswith("--- ") and at + 1 < len(rows) and rows[at + 1].startswith("+++ "):
            old_path = _path(raw[4:], "a/")
        elif raw.startswith("+++ ") and old_path is not None:
            current = _file(old_path, _path(raw[4:], "b/"))
            if git_header:
                files[-1] = current
            else:
                files.append(current)
            old_path = None
            git_header = False
            in_file = True
        elif raw.startswith(_COMBINED):
            raise UnreadableDiff("combined diffs (`diff --cc` or `@@@`) cannot be checked, so nothing was. Compare with one "
                                 "commit instead: `git diff HEAD` during a merge, `git diff HEAD^1 HEAD` after it.")
        elif current and (raw.startswith("@@") or raw == "@"):
            match = _HUNK.match(raw[:LINE])
            if not match:
                raise _cut_short()
            _read_hunk(current, match, lines, rows, at)
            git_header = False
            in_file = True
        elif in_file and raw:
            # A changed or context line that no hunk header counts. Other text, such as the next commit of `git log -p`,
            # ends the file.
            if raw[0] in " \t+-\\" and not _is_mail_signature(rows, at):
                raise _cut_short()
            in_file = False
    if not files and diff_text.strip():
        raise UnreadableDiff("no file header was found, so nothing was checked. Send a unified diff that is not indented, "
                             "such as the output of `git diff --no-color --src-prefix=a/ --dst-prefix=b/`.")
    for file in files:
        file.symbols_touched = list(dict.fromkeys(file.symbols_touched))
    return files


def rust_public_field(file: DiffFile) -> DiffLine | None:
    return next((x for x in file.added if x.in_public_struct and re.match(r"\s*pub\s+\w+\s*:", x.text)), None)


def python_except_to_raise(file: DiffFile) -> DiffLine | None:
    if file.language != "python" or not any(re.match(r"\s*except\b.*:", x.text) for x in file.removed):
        return None
    for line in file.added:
        if "raise" not in line.text:
            continue
        try:
            if any(isinstance(n, ast.Raise) for n in ast.walk(ast.parse(line.text.strip()))):
                return line
        except (SyntaxError, ValueError, RecursionError):
            # A multiline raise is often incomplete in a diff.
            if re.match(r"\s*raise\s+\w+", line.text):
                return line
    return None


def rust_swallowed_to_err(file: DiffFile) -> DiffLine | None:
    if file.language != "rust" or not any(
        not x.in_test_block and re.search(r"\.unwrap_or(?:_else|_default)?\(|\.ok\(\)", x.text) for x in file.removed
    ):
        return None
    return next((x for x in file.added if not x.in_test_block and re.search(r"\b(?:Err\(|bail!\()", x.text)), None)


def ts_jsdoc(file: DiffFile) -> DiffLine | None:
    if file.language == "typescript":
        return next((x for x in file.added if "/**" in x.text or x.text.lstrip().startswith("* ")), None)
    return None


DETECTORS = {
    "rust_public_field": rust_public_field,
    "python_except_to_raise": python_except_to_raise,
    "rust_swallowed_to_err": rust_swallowed_to_err,
    "ts_jsdoc": ts_jsdoc,
}
