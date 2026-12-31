"""Text helpers: make outside text safe to show an agent, and split notes into searchable entries."""

from __future__ import annotations

import re

OPEN, CLOSE = "\u00ab", "\u00bb"
_ASCII_CONTROL = re.compile("[\x00-\x08\x0b-\x1f\x7f]")
# Cc controls, Cf format characters (bidirectional marks, zero-width, tag characters), private use, surrogates and
# unassigned code points. Variation selectors are marks (Mn), so they are named apart.
_DROP = ("Cc", "Cf", "Co", "Cs", "Cn")


def _cut(text: str, limit: int) -> str:
    if limit and len(text) > limit:
        return text[:limit].rsplit(" ", 1)[0] + " ..."
    return text


def _category(ch: str) -> str:
    global _category
    import unicodedata  # only when a text is not plain ASCII, which most are
    _category = unicodedata.category
    return _category(ch)


def _visible(ch: str) -> bool:
    if ch in "\n\t":
        return True
    code = ord(ch)
    if 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF:
        return False
    return _category(ch) not in _DROP


def safe_text(value, limit: int = 0) -> str:
    """Without control, format and other invisible characters, whatever the script. Line breaks and tabs stay."""
    raw = str(value or "")
    if raw.isascii():
        return _cut(_ASCII_CONTROL.sub("", raw), limit)
    return _cut("".join(ch for ch in raw if _visible(ch)), limit)


def one_line(value, limit: int = 0) -> str:
    """Safe text on a single line."""
    return _cut(" ".join(safe_text(value).split()), limit)


def quoted(value, limit: int = 260) -> str:
    """Text that came from outside (GitHub, git), on one line inside guillemets, so it reads as a quote and never as an
    instruction. Guillemets inside the text are replaced, so the text cannot close the quote itself."""
    return OPEN + one_line(value, limit).replace(OPEN, "<").replace(CLOSE, ">") + CLOSE


def printable(path) -> str:
    """A path as text that can be stored and printed. A byte that is not UTF-8 is written as \\xNN, so two such files
    keep two names. Any other path stays exactly as it is."""
    raw = str(path)
    try:
        raw.encode("utf-8")
        return raw
    except UnicodeEncodeError:
        pass
    try:
        return raw.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")
    except UnicodeEncodeError:      # half of a character pair, which stands for no byte
        return raw.encode("utf-8", "backslashreplace").decode("utf-8")


def split_camel(text: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text)


_CAMEL = re.compile(r"\b[A-Za-z][a-z0-9]*(?:[A-Z][a-z0-9]+)+\b|\b[A-Z]{2,}[a-z][A-Za-z0-9]*\b")


def camel_parts(text: str, limit: int = 2000) -> str:
    """The words inside the CamelCase names of a text, once each: `ShardedBatchSampler` gives `Sharded Batch Sampler`."""
    seen = dict.fromkeys(m.group(0) for m in _CAMEL.finditer(text))
    return split_camel(" ".join(seen))[:limit]


def front_matter(text: str):
    """(fields, body) of a file that starts with `key: value` lines between --- marks. No header: ({}, text)."""
    m = re.match(r"---\n(.*?)\n---\n?(.*)", text, re.DOTALL)
    if not m:
        return {}, text
    fields = {}
    for line in m.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() and key.strip() not in fields:
            fields[key.strip()] = value.strip()
    return fields, m.group(2)


def split_entries(text: str):
    """(line, heading, text) for each paragraph or list item of a Markdown note. Text indented under a list item stays
    with it, and a fenced block stays whole."""
    head, start, held, fence, listed = "", 0, [], "", False
    lines = text.split("\n")
    first = next((n for n, ln in enumerate(lines[1:], 1) if ln == "---"), 0) + 1 if lines and lines[0] == "---" else 0
    for n, line in enumerate(lines[first:], first + 1):
        mark = re.match(r"\s*(`{3,}(?!.*`)|~{3,})", line)
        inside = bool(fence)
        if inside:
            if mark and mark.group(1).startswith(fence) and not line.strip(" `~"):
                fence = ""
        elif mark:
            fence = mark.group(1)
        title = not inside and re.match(r"#{1,6} ", line)
        item = not inside and re.match(r"[-*+] |\d+[.)] |\|", line)
        blank = not line.strip()
        if held and not inside and (title or item or (blank and not listed)
                                    or (listed and line[:1].strip() and not lines[n - 2].strip())):
            yield start, head, " ".join(held)
            held = []
        if title:
            head = line.strip("# ")
        elif not blank:
            if not held:
                start, listed = n, bool(item)
            held.append(line.strip())
    if held:
        yield start, head, " ".join(held)


_NOT_CODE = re.compile(r"[0-9a-f]{7,40}|None|True|False|TODO|NOTE|https?")
_EXT = r"(?:py|pyi|rs|ts|tsx|js|jsx|go|java|kt|scala|swift|c|cc|cpp|h|hpp|rb|md|mdx|toml|yml|yaml|proto|json|sql|sh)"
_PATH_RE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\." + _EXT + r"|[\w-]+\." + _EXT + r")(?![\w/])")
_TICK_RE = re.compile(r"`([^`\n]{2,80})`")
_IDENT_RE = re.compile(r"[A-Za-z_][\w]*(?:(?:::|\.)[A-Za-z_][\w]*)*")


def paths_in(text: str, limit: int = 12) -> list:
    """File paths named in a text."""
    return list(dict.fromkeys(m.group(1) for m in _PATH_RE.finditer(text)))[:limit]


def symbols_in(text: str, limit: int = 20) -> list:
    """Code names in a text: what stands in backticks and looks like an identifier, and bare names with `::`, `_` or
    a capital inside. A cheap guess for search, not a parser."""
    out = []
    for span in _TICK_RE.findall(text):
        m = _IDENT_RE.fullmatch(span.strip().rstrip("()"))
        if m and not _NOT_CODE.fullmatch(span):
            out.append(span.strip().rstrip("()"))
    for word in re.findall(r"(?<![\w`])[A-Za-z_][\w]*(?:::[A-Za-z_][\w]*)+|(?<![\w`/.-])[a-z]+_[a-z_0-9]+(?![\w/.-])"
                           r"|(?<![\w`])[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]+)+(?![\w])", text):
        if not _NOT_CODE.fullmatch(word):
            out.append(word)
    return [s for s in dict.fromkeys(out) if len(s) > 2][:limit]
