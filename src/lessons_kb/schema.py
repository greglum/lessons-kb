"""Tables and read-only views of the index, for the public layout and for one an extension adds to. The version of a
layout is `Extension.schema_version`. A file of any other layout is refused, never changed (`store.foreign`)."""

from __future__ import annotations

import re

from . import home
from .ext import BLOCKING_VERDICTS, DEFAULT_EXTENSION, Extension

VERSION = DEFAULT_EXTENSION.schema_version

# Marks are timed to the second, so `nth` counts the ones that are otherwise the same: 0, 1, 2.
MARKS = """CREATE TABLE IF NOT EXISTS lesson_marks (
    lesson_id INTEGER NOT NULL, verdict TEXT NOT NULL, pr_ref TEXT NOT NULL, marked_at TEXT NOT NULL,
    nth INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (lesson_id, verdict, pr_ref, marked_at, nth)
);
"""
# The same table in a file or snapshot made before `nth`. index.connect adds the column.
OLD_MARKS = """CREATE TABLE lesson_marks (
    lesson_id INTEGER NOT NULL, verdict TEXT NOT NULL, pr_ref TEXT NOT NULL, marked_at TEXT NOT NULL,
    PRIMARY KEY (lesson_id, verdict, pr_ref, marked_at)
)"""

WORDS = """
CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
    title, body, identifiers, parts, content='docs', content_rowid='id', tokenize='porter unicode61'
);
"""

TABLES = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS source (                 -- one row per thing read; unchanged fingerprint = skipped next time
    key TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, docs INTEGER NOT NULL, read_at TEXT NOT NULL, note TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS docs (
    id INTEGER PRIMARY KEY,
    doc_id TEXT NOT NULL UNIQUE,                    -- stable across rebuilds
    source_key TEXT NOT NULL,
    repo TEXT NOT NULL,                             -- owner/repo, or 'global'
    kind TEXT NOT NULL,                             -- lesson, maintainer_rule, history_entry, note, closed_antipattern,
                                                    -- git_trend, or what an imported record says it is
    layer TEXT NOT NULL,                            -- kb (our own words) | external | git (outside text, shown quoted)
    is_bot INTEGER NOT NULL DEFAULT 0,
    pr_number INTEGER,
    author TEXT NOT NULL DEFAULT '',
    verdict TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    identifiers TEXT NOT NULL,                      -- paths and code names, for the trigram index
    parts TEXT NOT NULL,                            -- the words inside CamelCase names, so `BatchSampler` is found by `sampler`
    citation TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    extra TEXT NOT NULL DEFAULT '{}'                -- JSON: whatever else the source knew
);
CREATE INDEX IF NOT EXISTS docs_source ON docs(source_key);
CREATE INDEX IF NOT EXISTS docs_scope ON docs(repo, kind, is_bot);
CREATE INDEX IF NOT EXISTS docs_pr ON docs(repo, pr_number) WHERE pr_number IS NOT NULL;

CREATE TABLE IF NOT EXISTS doc_paths (doc INTEGER NOT NULL, path TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS doc_paths_path ON doc_paths(path);
CREATE INDEX IF NOT EXISTS doc_paths_doc ON doc_paths(doc);

-- A record two sources both offer is kept by the one read last. The other is noted here, so it is read again when
-- the keeper drops the record or goes away.
CREATE TABLE IF NOT EXISTS also_in (doc_id TEXT NOT NULL, source_key TEXT NOT NULL, PRIMARY KEY (doc_id, source_key)) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS antipatterns (
    id TEXT NOT NULL, repo TEXT NOT NULL, pr_number INTEGER, path_pattern TEXT NOT NULL, symbol_pattern TEXT NOT NULL,
    title TEXT NOT NULL, reason TEXT NOT NULL, replacement_ref TEXT NOT NULL, closed_date TEXT NOT NULL,
    PRIMARY KEY (repo, id)
);

""" + MARKS + """CREATE TABLE IF NOT EXISTS git_trends (
    repo TEXT NOT NULL, path TEXT NOT NULL, commits INTEGER NOT NULL, churn_lines INTEGER NOT NULL,
    revert_mentions INTEGER NOT NULL, followup_refs INTEGER NOT NULL, top_cochanges TEXT NOT NULL, days INTEGER NOT NULL,
    PRIMARY KEY (repo, path)
);
""" + WORDS

# Kept apart: the trigram tokenizer needs SQLite 3.34. Without it, search still works on words.
TRIGRAM = """
CREATE VIRTUAL TABLE IF NOT EXISTS docs_tri USING fts5(
    identifiers, content='docs', content_rowid='id', tokenize='trigram'
);
"""

CLOSED_PRS = """SELECT 'rule:' || id AS id, repo, pr_number, path_pattern, symbol_pattern, title, reason, replacement_ref,
       closed_date, 'curated' AS source
FROM antipatterns
UNION ALL
SELECT doc_id, repo, pr_number, '', '', title, substr(body, 1, 240), '', updated_at, 'imported'
FROM docs WHERE kind IN ('closed_pr', 'pr_closed')"""

_VIEW_NAME = re.compile(r"\s*CREATE\s+VIEW\s+(\w+)\s+AS\b", re.IGNORECASE)


def _is_one_of(verdicts) -> str:
    """The SQL test for a verdict. Sorted, because the text of a view is compared when a snapshot is loaded."""
    quoted = ["'" + str(v).replace("'", "''") + "'" for v in sorted(verdicts)]
    return f"= {quoted[0]}" if len(quoted) == 1 else f"IN ({', '.join(quoted)})"


def _extra_view(statement: str) -> str:
    name = _VIEW_NAME.match(statement)
    if not name:
        raise home.Problem("an extra view must read CREATE VIEW <name> AS ...")
    return f"DROP VIEW IF EXISTS {name.group(1)};\n{statement.strip().rstrip(';')};\n"


def views(ext: Extension = DEFAULT_EXTENSION) -> str:
    """The script that replaces every view, in one transaction: a reader sees the old views or the new ones, never a
    moment without them."""
    return f"""
BEGIN IMMEDIATE;
DROP VIEW IF EXISTS v_closed_prs;
CREATE VIEW v_closed_prs AS
{(ext.closed_prs_view_sql or CLOSED_PRS).strip().rstrip(';')};

DROP VIEW IF EXISTS v_bot_blockers;
CREATE VIEW v_bot_blockers AS
SELECT repo, pr_number, author, verdict, updated_at AS created_at, title, citation, substr(body, 1, 240) AS excerpt
FROM docs
WHERE kind = 'bot_review' AND verdict {_is_one_of(BLOCKING_VERDICTS | ext.blocking_verdicts)};

DROP VIEW IF EXISTS v_reviewer_pushback;
CREATE VIEW v_reviewer_pushback AS
SELECT repo, pr_number, author AS reviewer, verdict, updated_at AS created_at, citation, substr(body, 1, 240) AS excerpt
FROM docs
WHERE kind = 'human_review'
  AND (verdict = 'CHANGES_REQUESTED' OR lower(body) LIKE '%blocking%' OR lower(body) LIKE '%breaking change%');

DROP VIEW IF EXISTS v_lesson_precision;
CREATE VIEW v_lesson_precision AS
SELECT CAST(json_extract(d.extra, '$.lesson_id') AS INTEGER) AS id, d.title,
       COALESCE(SUM(m.verdict = 'caught'), 0) AS caught_count,
       COALESCE(SUM(m.verdict = 'false'), 0) AS false_count
FROM docs d
LEFT JOIN lesson_marks m ON m.lesson_id = CAST(json_extract(d.extra, '$.lesson_id') AS INTEGER)
WHERE d.kind = 'lesson' AND d.layer = 'kb'
GROUP BY d.doc_id;
{''.join(map(_extra_view, ext.extra_views))}COMMIT;
"""


VIEWS = views()

def reference(ext: Extension = DEFAULT_EXTENSION) -> set:
    """Every table, index and view of this layout, as SQLite records them: (type, name, table, sql)."""
    if ext not in _REFERENCE:
        import contextlib
        import sqlite3
        with contextlib.closing(sqlite3.connect(":memory:")) as conn:
            conn.executescript(TABLES)
            for statement in ext.extra_ddl:
                conn.executescript(statement)
            with contextlib.suppress(sqlite3.Error):
                conn.executescript(TRIGRAM)
            conn.executescript(views(ext))
            found = set(conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master"))
            _COLUMNS[ext] = {row[1]: columns(conn, row[1]) for row in found if row[0] == "table"}
        unknown = (ext.allowed_sql_tables | ext.allowed_sql_views) - {row[1] for row in found if row[0] in ("table", "view")}
        if unknown:
            raise home.Problem(f"the extension allows queries on {', '.join(sorted(unknown))}, which its layout does not have")
        _REFERENCE[ext] = found
    return _REFERENCE[ext]


_REFERENCE, _COLUMNS = {}, {}


def columns(conn, table: str) -> tuple:
    """(name, type, place in the primary key) of every column, generated ones too. Unlike the SQL text, this does not
    change when only a comment in the statement does."""
    quoted = '"' + table.replace('"', '""') + '"'
    return tuple((row[1], row[2].upper(), row[5]) for row in conn.execute(f"PRAGMA table_xinfo({quoted})"))


def tables(ext: Extension = DEFAULT_EXTENSION) -> dict:
    """{table: its columns()} of this layout."""
    reference(ext)
    return _COLUMNS[ext]


TABLE_NAMES = ("docs", "doc_paths", "antipatterns", "lesson_marks", "git_trends", "source")
VIEW_NAMES = ("v_closed_prs", "v_bot_blockers", "v_reviewer_pushback", "v_lesson_precision")
