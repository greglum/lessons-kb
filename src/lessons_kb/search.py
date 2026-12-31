"""Read-only answers from the index: search, closed PRs to avoid, hot files, and plain SQL over the views.

Search is words plus exact code names: a Porter-stemmed full-text index over everything and a trigram index over paths
and code names, joined by reciprocal rank, at most two results per PR. No model runs at question time.
"""

from __future__ import annotations

import collections
import datetime as dt
import errno
import fcntl
import functools
import math
import pathlib
import re
import sqlite3
import time

from . import home, text
from .ext import DEFAULT_EXTENSION, Extension

STOP = frozenset(
    ["a", "an", "and", "are", "as", "at", "be", "by", "can", "could", "did", "do", "does", "for", "from", "has", "have", "how", "i", "in", "is", "it", "of", "on", "or", "our", "should", "that", "the", "this", "to", "was", "we", "were", "what", "when", "where", "which", "who", "why", "with", "would", "you", "repo", "repository", "pull", "request", "pr", "about", "there", "any", "me", "tell", "please"])
SCHEMA = DEFAULT_EXTENSION.schema_version       # the layout this code reads, unless an extension names its own
WEIGHTS = "4.0, 1.0, 2.0, 1.0"      # title, body, identifiers, parts
COMMON = 0.1                        # a word in more than this share of all records is left out of the ranking
MAX_HITS = 50
LOOK = 20                           # ranked records weighed for coverage; each one costs a little time (60 doubled a search)
KEEP = 0.5                          # a candidate covering less than this share of what the best one covers is dropped
STEPS = 4                           # bands of coverage; fuller bands come first.
FLOOR = 0.40                        # below this share of the question covered, say "nothing relevant"
NAMED = 1                           # bands a record moves up when it carries a file or code name the question gives
SQL_SECONDS = 5.0
STALE_HOURS = 24                    # past this age an answer says how old the index is
SQL_CELL_BYTES = 1_000_000          # the longest string or blob a query may make, where Python can set that limit
SQL_HEAP_BYTES = 256 * 1024 * 1024  # SQLite memory for this process while a query runs, where SQLite honours it
SQL_RESULT_BYTES = 2_000_000        # all the text and blobs one answer may carry
SQL_STATEMENT_CHARS = 20_000
SQL_MAX_ROWS = 1000
_ALLOWED = {getattr(sqlite3, name, number) for name, number in
            (("SQLITE_SELECT", 21), ("SQLITE_READ", 20), ("SQLITE_FUNCTION", 31), ("SQLITE_RECURSIVE", 33))}
_READ, _FUNCTION, _PRAGMA = getattr(sqlite3, "SQLITE_READ", 20), getattr(sqlite3, "SQLITE_FUNCTION", 31), getattr(sqlite3, "SQLITE_PRAGMA", 19)
# Only functions whose result is never much longer than what goes in. Nothing that builds text (printf, replace,
# group_concat, hex, json builders) and nothing that touches files or extensions.
_SQL_FUNCTIONS = frozenset(
    ["count", "sum", "total", "avg", "min", "max", "length", "lower", "upper", "substr", "substring", "trim", "ltrim", "rtrim", "abs", "round", "sign", "coalesce", "ifnull", "nullif", "iif", "instr", "like", "glob", "match", "date", "time", "datetime", "julianday", "strftime", "unixepoch", "typeof", "bm25", "json_extract", "row_number", "rank", "dense_rank", "ntile", "lag", "lead", "first_value", "last_value", "likely", "unlikely"])


class NoIndex(Exception):
    """There is no index file to read."""


class Unusable(NoIndex):
    """There is an index file, but it is from another version, lacks its search tables or cannot be read."""


UNFINISHED = "its first build never finished; run `kb build`"


class _Reader(sqlite3.Connection):
    """A connection that reads a file as unchanging. It holds the writer's lock, shared, until it is closed."""
    held = stamp = file = None

    def untouched(self) -> bool:
        """Whether the file is as it was when it was opened: a writer that does not take the lock shows up here."""
        return _stamp(self.file) == self.stamp

    def close(self):
        try:
            super().close()
        finally:
            if self.held is not None:
                self.held.close()
                self.held = None


def _stamp(path: pathlib.Path) -> tuple:
    st = path.stat()
    return st.st_ino, st.st_size, st.st_mtime_ns


def _no_writer(real: pathlib.Path, wait: float):
    """A shared hold on the lock a build takes, so none starts while the file is read as unchanging. None
    when no lock file exists. A writer that does not finish within `wait` seconds is an error, not a guess."""
    try:
        handle = open(str(real) + ".lock", "rb")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise sqlite3.OperationalError(f"cannot tell whether {real.name} is being written: {exc}") from exc
    until = time.monotonic() + max(wait, 0)
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return handle
        except OSError as exc:
            busy = exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR)
            if not busy or time.monotonic() >= until:
                handle.close()
                raise sqlite3.OperationalError(f"database is locked: {real.name} is being written" if busy else
                                               f"cannot tell whether {real.name} is being written: {exc}") from None
            time.sleep(0.05)


def _unsaved(real: pathlib.Path) -> bool:
    """Whether changes wait beside the file: a build's log, or the journal of a write that never finished. Not being
    able to tell counts as yes."""
    for suffix in ("-wal", "-journal"):
        try:
            if pathlib.Path(str(real) + suffix).stat().st_size > 0:
                return True
        except FileNotFoundError:
            continue
        except OSError:
            return True
    return False


def read_only(db_path, wait: float = 5, *, need_lock: bool = False) -> sqlite3.Connection:
    """An index file opened for reading. `wait` is how long to wait for a file that is locked.

    Index files are kept in a mode where a build never blocks a reader. In that mode SQLite needs a small side file
    next to the index, and makes it when it is missing, which fails in a folder the caller may not write to: an
    agent in a sandbox, a read-only mount. Only then, and only when nothing unsaved waits beside the file, the file
    alone holds everything and is read as a file that will not change. SQLite takes no locks in that mode, so the
    reader holds the build lock itself: a build waits for it to finish, and it waits for a build.

    `need_lock` is for a file that something else than our own build writes: without a lock file nothing proves that
    no one is writing, and the file is refused."""
    real = pathlib.Path(db_path).resolve()
    uri = real.as_uri()
    conn = sqlite3.connect(uri + "?mode=ro", uri=True, timeout=wait)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError as exc:
        conn.close()
        # SQLite words this differently from version to version; a locked file is not this case and is not retried
        if not any(said in str(exc) for said in ("unable to open", "readonly")):
            raise
        held = _no_writer(real, wait)
        try:
            if _unsaved(real):
                raise
            if need_lock and held is None:
                raise sqlite3.OperationalError(f"{exc}, and there is no {real.name}.lock to keep a writer out") from exc
            stamp = _stamp(real)
            conn = sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True, timeout=wait, factory=_Reader)
        except BaseException:
            if held is not None:
                held.close()
            raise
        conn.held, conn.stamp, conn.file = held, stamp, real
        return conn
    except BaseException:
        conn.close()
        raise


def stale_note(built_at: str, ext: Extension = DEFAULT_EXTENSION) -> str:
    """A line to show when the index is days old. The background refresh cannot run where the state folder may not
    be written (an agent in a sandbox), and then nothing else says that the answers are getting old."""
    try:
        built = dt.datetime.fromisoformat(built_at)
        built = built if built.tzinfo else built.replace(tzinfo=dt.timezone.utc)     # stored times are UTC
        hours = (time.time() - built.timestamp()) / 3600
    except (TypeError, ValueError, OverflowError):
        return ""
    if hours < STALE_HOURS:
        return ""
    return f"kb: the index was last built {int(hours)} hours ago; run `kb build` where {home.state(ext)} can be written"


def unindexed(repo: str, ext: Extension = DEFAULT_EXTENSION) -> list:
    """What an extension wants said about a project that has no index file of its own."""
    if not ext.unindexed_notice or repo.lower() in ("", "all", "global") or home.index_path(repo, ext).is_file():
        return []
    notice = text.one_line(ext.unindexed_notice(repo, home.home(ext)))
    return [notice] if notice else []


def about(conn: sqlite3.Connection, repo: str) -> list:
    """What an answer about this project cannot show by itself: that no pull request or review of the
    project was there to search, and where our own notes on it are. A search
    matches words, so it can miss a rule that the note states in other words."""
    repo = repo.lower()
    if repo in ("", "all", "global"):
        return []
    lines = []
    if not conn.execute("SELECT 1 FROM docs WHERE repo = ? AND kind IN ('peer_pr', 'issue', 'human_review', 'bot_review', "
                        "'closed_pr', 'pr_closed') LIMIT 1", (repo,)).fetchone():
        lines.append(f"No pull requests, issues or reviews of {repo} are indexed, so none were searched.")
    cited = conn.execute("SELECT citation FROM docs WHERE repo = ? AND kind = 'maintainer_rule' AND layer = 'kb'", (repo,))
    lines += [f"Project note, read it before a PR: {path}" for path in sorted({re.sub(r":\d+$", "", c[0]) for c in cited})]
    return lines


def _parts(name: str) -> set:
    """The words a code name is made of: `pkg.HTTPServer` is itself, `pkg`, `httpserver`, `http` and `server`."""
    split = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", text.split_camel(name))
    return {name.lower(), *re.findall(r"[^\W_]+", name.lower()), *re.findall(r"[^\W_]+", split.lower())}


def open_index(db_path=None, repo: str = "", wait: float = 5, ext: Extension = DEFAULT_EXTENSION) -> sqlite3.Connection:
    """One index file, read only: the given file, else the project's own, else the global one. A file without its
    search tables, or whose first build stopped partway (`built_at` is written last), is refused here, so a broken
    index is never mistaken for "nothing found"."""
    if not db_path:
        db_path = home.index_path(repo, ext)
        if repo and not db_path.is_file():
            db_path = home.index_path(ext=ext)
    db_path = pathlib.Path(db_path)
    if not db_path.is_file():
        raise NoIndex(f"no index at {db_path}; run `kb build`")
    try:
        conn = read_only(db_path, wait)
    except sqlite3.Error as exc:
        raise Unusable(f"cannot read the index at {db_path} ({exc}); run `kb build --full`") from exc
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=1")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name IN ('docs', 'docs_fts', 'meta')")}
        meta = dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('schema', 'built_at')")) if "meta" in tables else {}
    except sqlite3.Error as exc:
        conn.close()
        raise Unusable(f"cannot read the index at {db_path} ({exc}); run `kb build --full`") from exc
    found = meta.get("schema")
    if found != ext.schema_version or len(tables) < 3:
        conn.close()
        if found and found not in (ext.schema_version, *ext.compatible_upgrade_versions):
            raise Unusable(f"the index at {db_path} {other_layout(found, ext)}")
        raise Unusable(f"the index at {db_path} is incomplete or from another version; run `kb build --full`")
    if not meta.get("built_at"):
        conn.close()
        raise Unusable(f"the index at {db_path} is incomplete: {UNFINISHED}")
    return conn


def other_layout(found: str, ext: Extension) -> str:
    return (f"has the layout {text.quoted(found, 60)}, not {ext.schema_version!r}: another program or version made it, so it is "
            "left alone. Set KB_STATE to another folder, or move the file away yourself")


def words_of(question: str, repo: str = "") -> list:
    """Search words of a question: lower case, each CamelCase name both whole and in its parts, without filler and
    without the name of the project that is already the scope."""
    own = set(re.findall(r"[a-z0-9]+", repo.lower()))
    found = re.findall(r"[^\W_]+", (question[:4000] + " " + text.split_camel(question[:4000])).lower())
    return list(dict.fromkeys(w for w in found if len(w) > 1 and w not in STOP and w not in own))[:32]


def names_of(question: str) -> list:
    """Paths and code names written out in a question, for the exact (trigram) lookup."""
    out = []
    for raw in re.findall(r"[\w./:-]{3,}", question):
        token = raw.strip(".,;:?!()[]{}'\"")
        if len(token) >= 3 and re.search(r"[/._:]|[a-z][A-Z]", token):
            out.append(token)
    return list(dict.fromkeys(out))[:10]


def _like(part: str) -> str:
    """A LIKE pattern that finds this text anywhere, with its own % and _ taken literally (ESCAPE '\\')."""
    return "%" + part.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _scope(repo, bots, kind, pr_number, path) -> tuple:
    clauses, params = [], []
    if repo:        # projects are stored in lower case
        clauses.append("d.repo = 'global'" if repo == "global" else "d.repo IN (?, 'global')")
        params += [] if repo == "global" else [repo]
    if not bots:
        clauses.append("d.is_bot = 0")
    if kind:
        clauses.append("d.kind = ?")
        params.append(kind)
    if pr_number is not None:
        clauses.append("d.pr_number = ?")
        params.append(int(pr_number))
    if path:
        clauses.append("EXISTS (SELECT 1 FROM doc_paths p WHERE p.doc = d.id AND p.path LIKE ? ESCAPE '\\')")
        params.append(_like(path))
    return "".join(" AND " + c for c in clauses), params


def _meta(conn: sqlite3.Connection) -> dict:
    try:
        return dict(conn.execute("SELECT key, value FROM meta WHERE key IN ('shard', 'docs', 'trigram')"))
    except sqlite3.Error:
        return {}


def frequency(conn: sqlite3.Connection, words: list) -> dict:
    """In how many records each word occurs. The full-text index counts, so `reverted` counts `revert` too. This walks
    one list per word and scores nothing, so it is cheap even for a word that is everywhere."""
    return {word: conn.execute("SELECT count(*) FROM docs_fts WHERE docs_fts MATCH ?", (f'"{word}"',)).fetchone()[0]
            for word in words}


def worth_ranking(words: list, counts: dict, total: int) -> list:
    """The words to rank by. A word found in a large share of all records says little about which record is best, yet
    scoring every record that has it is most of the work of a search. Such words are left out when at least two
    rarer ones remain; otherwise the rarest few are kept."""
    found = [w for w in words if counts.get(w)]
    rare = [w for w in found if counts[w] <= COMMON * total]
    return rare if len(rare) >= 2 else sorted(found, key=counts.get)[:3]


def weights(conn: sqlite3.Connection, words: list, rowids: list, total: int = 0, counts=None) -> tuple:
    """What each word of the question is worth, and which of these records have it. A rare word is worth more than
    a common one. A word no record has at all is worth most, so a question about something the index never saw
    scores low even when its everyday words match."""
    worth, has = {}, {rowid: set() for rowid in rowids}
    if not words or not rowids:
        return worth, has
    total = total or conn.execute("SELECT count(*) FROM docs").fetchone()[0] or 1
    counts = frequency(conn, words) if counts is None else counts
    marks = ",".join(str(int(rowid)) for rowid in rowids)
    for word in words:
        if word not in counts:
            continue
        worth[word] = math.log((total - counts[word] + 0.5) / (counts[word] + 0.5) + 1.0)
        if counts[word]:
            for (rowid,) in conn.execute(f"SELECT rowid FROM docs_fts WHERE docs_fts MATCH ? AND rowid IN ({marks})", (f'"{word}"',)):
                has[rowid].add(word)
    return worth, has


def by_coverage(rows: list, covered: dict, limit: int, carries=frozenset()) -> list:
    """The records to show, from candidates in ranked order. A record that covers less than KEEP of what the best
    candidate covers is noise next to it and is dropped. The rest are grouped into STEPS bands of coverage, fuller
    bands first, and keep their ranked order inside a band, so a small difference in coverage does not reorder them.
    A record that carries a file or code name the question gives (`carries`) counts NAMED bands higher: asked about
    a file, what was said on that file comes before a record that only shares more of the other words."""
    best = max((covered.get(r["id"], 0.0) for r in rows), default=0.0)
    if len(rows) < 2 or best <= 0:
        return rows[:limit]
    kept = [r for r in rows if covered.get(r["id"], 0.0) >= KEEP * best]
    kept.sort(key=lambda r: -(int(covered.get(r["id"], 0.0) / best * STEPS + 1e-9) + NAMED * (r["id"] in carries)))
    return kept[:limit]


def _fused(*lists, k: int = 60) -> list:
    score = collections.Counter()
    for ids in lists:
        for rank, rowid in enumerate(ids, 1):
            score[rowid] += 1.0 / (k + rank)
    return [rowid for rowid, _ in score.most_common()]


def ask(conn: sqlite3.Connection, question: str, *, repo: str = "", bots: bool = True, kind: str = "",
        pr_number=None, path: str = "", limit: int = 8, floor: float = FLOOR) -> dict:
    """The best records for a question. `abstained` is set when even the best one shares too few words with it,
    so "nothing relevant" is said plainly instead of showing noise. At most two records of one PR come first; more
    of the same PR only fill places nothing else took. A broken index raises NoIndex instead of answering."""
    started = time.perf_counter()
    limit = min(max(int(limit), 1), MAX_HITS) if isinstance(limit, int) else 8
    repo = repo.lower()
    depth = max(30, limit) * 2
    if pr_number is not None and not -2**63 <= int(pr_number) < 2**63:
        pr_number = -1      # no PR has such a number; SQLite could not even compare with it
    words, names = words_of(question, repo), names_of(question)
    mine = not conn.in_transaction
    try:
        if mine:        # one view of the file from ranking to the last read, also while a build writes
            conn.execute("BEGIN")
        meta = _meta(conn)
        # A project's own index file holds only that project and what applies everywhere, so the project filter is
        # already true there. With no filter left, the search tables answer alone, without reading the records.
        own = repo not in ("", "global") and meta.get("shard", "") == repo
        scope, params = _scope("" if own else repo, bots, kind, pr_number, path)
        total = int(meta.get("docs") or 0) or conn.execute("SELECT count(*) FROM docs").fetchone()[0] or 1
        counts = frequency(conn, words)
        found = [w for w in words if counts.get(w)]
        rare = worth_ranking(words, counts, total)
        match = " OR ".join(f'"{w}"' for w in rare)
        if len(rare) < len(found):
            # Only records with one of the rarer words are scored, and every word of the question counts in that score.
            match = f"({match}) AND ({' OR '.join(chr(34) + w + chr(34) for w in found)})"
        by_word = _ranked(conn, "docs_fts", WEIGHTS, match, scope, params, depth)
        if not by_word and len(rare) < len(found):
            # The counts are of the whole file. Under a filter the rarer words may exist only in records the filter
            # leaves out; then the common words are all there is to rank by.
            by_word = _ranked(conn, "docs_fts", WEIGHTS, " OR ".join(f'"{w}"' for w in found), scope, params, depth)
        by_name = []
        if names and meta.get("trigram", "1") != "0":
            try:        # exact names are an extra: a file built without the trigram table still answers by words
                by_name = _ranked(conn, "docs_tri", "", " OR ".join('"' + n.replace('"', "") + '"' for n in names),
                                  scope, params, depth)
            except sqlite3.Error:
                pass
        ranked = _fused(by_word, by_name)[:depth] if by_word and by_name else (by_word or by_name)

        rows = {}
        if ranked:
            marks = ",".join("?" * len(ranked))
            rows = {r["id"]: r for r in conn.execute(
                "SELECT id, doc_id, repo, kind, layer, is_bot, pr_number, author, verdict, title, body, identifiers, citation, updated_at "
                f"FROM docs WHERE id IN ({marks})", ranked)}
        ranked = ranked[:max(LOOK, 2 * limit)]      # what is weighed below; deeper ones are never shown
        worth, has = weights(conn, words, ranked, total, counts)
        possible = math.fsum(worth.values())
        # Sums go word by word in a fixed order: two records with the same words must get exactly the same number.
        share = lambda found: math.fsum(worth[w] for w in sorted(found))
        if words:       # only words a record really has count here: a matching code name alone is not an answer
            confidence = max((share(has[r]) for r in ranked), default=0.0) / possible if possible else 0.0
        else:
            confidence = float(bool(ranked))
        # For the order, a record found by an exact code name also covers the words of that name: the word index
        # knows whole words only, so `BatchSampler` inside `ShardedBatchSampler` is invisible to it.
        named, carries = set(by_name), set()
        # The words a name stands for are its own parts (`batch`, `sampler`), never a word that merely occurs inside
        # one of them (`log` in `catalog`).
        parts_of = {name: set(worth) & _parts(name) for name in names}
        for rowid in ranked:
            if rowid in named and rowid in rows:
                theirs = rows[rowid]["identifiers"].lower()
                for name in names:      # only the names this record really has
                    if name.lower() in theirs:
                        has[rowid].update(parts_of[name])
                        carries.add(rowid)
        covered = {rowid: share(found) for rowid, found in has.items()}
    except sqlite3.Error as exc:
        raise Unusable(f"the index could not answer ({exc}); run `kb build --full`") from exc
    finally:
        if mine and conn.in_transaction:
            conn.execute("ROLLBACK")
    abstained = confidence < floor

    picked, per_pr, overflow = [], collections.Counter(), []
    if not abstained:
        found = [rows[rowid] for rowid in ranked if rowid in rows]
        # Weak records go and fuller ones come first before anything else, so the per-PR rule below chooses among
        # the records worth showing and never lets two weak ones of a PR push out its best.
        for row in by_coverage(found, covered, len(found), carries) if words else found:
            key = (row["repo"], row["pr_number"])
            if pr_number is None and row["pr_number"] is not None and per_pr[key] >= 2:
                overflow.append(row)
                continue
            per_pr[key] += 1
            picked.append(row)
        picked = (picked + overflow)[:limit]
    return {
        "question": question, "repo": repo, "abstained": abstained, "confidence": round(confidence, 3),
        "ms": round((time.perf_counter() - started) * 1000, 2), "hits": [_shown(r, words) for r in picked],
    }


def _ranked(conn: sqlite3.Connection, table: str, weights: str, match: str, scope: str, params: list, depth: int) -> list:
    if not match:
        return []
    join = f" JOIN docs d ON d.id = {table}.rowid" if scope else ""
    return [r[0] for r in conn.execute(
        f"SELECT {table}.rowid FROM {table}{join} WHERE {table} MATCH ? AND {table}.rank MATCH ?{scope} "
        f"ORDER BY {table}.rank LIMIT ?", (match, f"bm25({weights})", *params, depth))]


def _window(body: str, words: list, width: int = 300) -> str:
    """The part of a text around the first search word, cut at word ends."""
    flat = " ".join(body.split())
    if len(flat) <= width:
        return flat
    low = flat.lower()
    at = min((p for p in (low.find(w) for w in words) if p >= 0), default=0)
    start = max(0, at - width // 3)
    if start:
        start = flat.find(" ", start) + 1
    piece = flat[start:start + width]
    return ("... " if start else "") + piece.rsplit(" ", 1)[0] + (" ..." if start + width < len(flat) else "")


def _shown(row, words: list) -> dict:
    outside = row["layer"] != "kb"
    show = text.quoted if outside else text.one_line
    return {
        "id": row["id"], "doc_id": show(row["doc_id"], 300), "repo": text.one_line(row["repo"], 120),
        "kind": text.one_line(row["kind"], 40), "is_bot": bool(row["is_bot"]),
        "pr_number": row["pr_number"], "title": show(row["title"], 160),
        "excerpt": show(_window(text.safe_text(row["body"]), words), 320),
        "citation": show(row["citation"], 300) if row["citation"] else "", "updated_at": text.one_line(row["updated_at"], 40),
        "author": show(row["author"], 80) if row["author"] else "", "verdict": show(row["verdict"], 40) if row["verdict"] else "",
    }


def closed(conn: sqlite3.Connection, repo: str = "", path: str = "", limit: int = 15,
           ext: Extension = DEFAULT_EXTENSION) -> dict:
    """Closed PRs to learn from: the ones in our own rules first, then the others that touched the path."""
    started = time.perf_counter()
    repo, out, limit = repo.lower(), [], min(max(int(limit), 1), 200)
    for r in conn.execute("SELECT * FROM v_closed_prs WHERE (? = '' OR repo = ?) ORDER BY (source='curated') DESC, closed_date DESC",
                          (repo, repo)):
        curated = r["source"] == "curated"
        if path and curated:
            from . import lessons
            try:        # a loaded snapshot can hold a pattern that was never checked here
                if r["path_pattern"] and not lessons.pattern(r["path_pattern"]).search(path):
                    continue
            except lessons.UNREADABLE:
                continue
        elif path and r["source"] != "imported" and ext.closed_pr_touches:
            if not ext.closed_pr_touches(conn, r["repo"], r["pr_number"], path):
                continue
        elif path and not conn.execute("SELECT 1 FROM doc_paths p JOIN docs d ON d.id = p.doc WHERE d.doc_id = ? "
                                       "AND p.path LIKE ? ESCAPE '\\' LIMIT 1", (r["id"], _like(path))).fetchone():
            continue
        show = text.one_line if curated else text.quoted
        out.append({"id": show(r["id"], 200), "repo": text.one_line(r["repo"], 120), "pr_number": r["pr_number"], "source": r["source"],
                    "title": show(r["title"], 160), "reason": show(r["reason"], 240),
                    "instead": text.one_line(r["replacement_ref"], 200), "closed_date": text.one_line(r["closed_date"], 40)})
        if len(out) >= limit:
            break
    return {"repo": repo, "path": path, "ms": round((time.perf_counter() - started) * 1000, 2), "closed": out}


def trends(conn: sqlite3.Connection, repo: str, limit: int = 12, ext: Extension = DEFAULT_EXTENSION) -> dict:
    started = time.perf_counter()
    repo, limit = repo.lower(), min(max(int(limit), 1), 200)
    hot = [{"path": text.quoted(r["path"], 240), "commits": r["commits"], "churn_lines": r["churn_lines"],
            "reverts": r["revert_mentions"], "followups": r["followup_refs"], "days": r["days"],
            "changes_with": text.quoted(r["top_cochanges"], 300)}
           for r in conn.execute("SELECT * FROM git_trends WHERE repo=? ORDER BY commits DESC, churn_lines DESC LIMIT ?", (repo, limit))]
    out = {"repo": repo, "hot_files": hot}
    if ext.extra_trends:
        from .sources import TREND_DAYS
        out["extra"] = list(ext.extra_trends(conn, repo, TREND_DAYS))
    return dict(out, ms=round((time.perf_counter() - started) * 1000, 2))


def _readable(name: str, ext: Extension) -> bool:
    """Whether a query may read this table or view: ours, those an extension names, the tables SQLite's text search
    keeps for itself, and JSON as rows."""
    from . import schema
    return (name in ("meta", "also_in", "json_each", "json_tree") or name in schema.TABLE_NAMES or name in schema.VIEW_NAMES
            or name.startswith(("docs_fts", "docs_tri")) or name in {n.lower() for n in ext.allowed_sql_tables | ext.allowed_sql_views})


def _authorizer(action, arg1, arg2, *_, ext: Extension = DEFAULT_EXTENSION):
    if action == _PRAGMA and str(arg1).lower() == "data_version" and arg2 is None:
        return sqlite3.SQLITE_OK        # the search tables read it themselves on every query; it changes nothing
    if action not in _ALLOWED:
        return sqlite3.SQLITE_DENY
    if action == _READ and arg1 and not _readable(arg1.lower(), ext):
        return sqlite3.SQLITE_DENY
    if action == _FUNCTION and str(arg2 or "").lower() not in _SQL_FUNCTIONS:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _open(*_):
    return sqlite3.SQLITE_OK


def _code_only(statement: str) -> str:
    """The statement without its quoted texts, quoted names and comments, read left to right as SQLite reads it. A
    pattern cannot do this: a quote inside a comment, or a comment mark inside a quote, would hide what follows."""
    out, i, n = [], 0, len(statement)
    while i < n:
        two = statement[i:i + 2]
        if two == "--":
            end = statement.find("\n", i)
            i = n if end < 0 else end
        elif two == "/*":
            end = statement.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif statement[i] in "'\"`[":
            close = "]" if statement[i] == "[" else statement[i]
            i += 1
            while i < n:
                if statement[i] == close:
                    if close != "]" and statement[i + 1:i + 2] == close:
                        i += 1      # a doubled quote is a quote inside the text
                    else:
                        break
                i += 1
            i += 1
            out.append(" ")
        else:
            out.append(statement[i])
            i += 1
    return "".join(out)


def sql(conn: sqlite3.Connection, statement: str, max_rows: int = 100, ext: Extension = DEFAULT_EXTENSION) -> dict:
    """One read-only SELECT. SQLite's own authorizer refuses everything else, only functions that cannot build long
    text are allowed, a slow query is stopped, and the answer is bounded in rows and bytes."""
    statement = statement.strip().rstrip(";").strip()
    if not statement:
        raise ValueError("empty SQL")
    if len(statement) > SQL_STATEMENT_CHARS:
        raise ValueError("the statement is too long")
    max_rows = min(max(int(max_rows), 1), SQL_MAX_ROWS)
    started = time.perf_counter()
    deadline = time.monotonic() + SQL_SECONDS
    # Memory: Python 3.11 and later can cap the length of one value. Older ones cannot, and the system SQLite of a
    # Mac ignores the heap limit, so there the one operator that can still double a text is refused as well.
    if hasattr(conn, "setlimit"):
        conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, SQL_CELL_BYTES)
    elif "||" in _code_only(statement):
        raise ValueError("refused: `||` needs Python 3.11 or later, where the length of a value can be capped")
    conn.execute(f"PRAGMA hard_heap_limit={SQL_HEAP_BYTES}")
    # Older SQLite builds construct FTS5 and json1 eponymous vtables lazily on first query, which trips the authorizer.
    for probe in ("SELECT 1 FROM docs_fts LIMIT 0", "SELECT 1 FROM docs_tri LIMIT 0",
                  "SELECT 1 FROM json_each('{}') LIMIT 0", "SELECT 1 FROM json_tree('{}') LIMIT 0"):
        try:
            conn.execute(probe)
        except sqlite3.Error:
            pass
    conn.set_authorizer(functools.partial(_authorizer, ext=ext))
    conn.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 2_000)
    fetched, size, truncated = [], 0, False
    try:
        try:
            cursor = conn.execute(statement)
            columns = [c[0] for c in cursor.description or ()]
            for row in cursor:
                if len(fetched) >= max_rows:
                    truncated = True
                    break
                size += sum(
                    len(v.encode("utf-8")) if isinstance(v, str)
                    else v.nbytes if isinstance(v, memoryview)
                    else len(v)
                    for v in row
                    if isinstance(v, (str, bytes, bytearray, memoryview))
                )
                if size > SQL_RESULT_BYTES:
                    raise ValueError("refused: the answer is too large; select fewer or shorter columns")
                if time.monotonic() > deadline:
                    raise ValueError("refused: the query took too long")
                fetched.append(row)
        except sqlite3.Warning as exc:          # more than one statement
            raise ValueError(f"refused: {exc}") from exc
        except sqlite3.Error as exc:
            raise ValueError(f"refused or failed: {exc}") from exc
    finally:
        conn.set_progress_handler(None, 0)
        conn.set_authorizer(_open)      # not None: Python 3.9 would keep refusing everything on this connection

    def cell(value):
        if isinstance(value, (bytes, bytearray)):
            return f"<blob {len(value)} bytes>"
        return text.quoted(value[:2000], 300) if isinstance(value, str) else value
    return {"columns": [text.one_line(c, 80) for c in columns], "rows": [[cell(v) for v in row] for row in fetched],
            "truncated": truncated, "ms": round((time.perf_counter() - started) * 1000, 2)}
