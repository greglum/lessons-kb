"""What a Python package built on this one may change, in one place: an `Extension`, handed to each call as `ext`.

Internal: there is no plugin discovery, no environment variable and no entry point. A package that wants more sources
makes one `Extension` and passes it to `cli.main(argv, ext=...)`, `mcp.main(ext)` or any function here that takes `ext`.
Everything left out behaves as `DEFAULT_EXTENSION` does. An extension is trusted code: its SQL and callbacks run as is.

A build run makes one `ctx`, a dict, and hands it to every callback that takes one, for all the index files of the run.
Read shared things into it once, so the tables and the fingerprint saved with them come from the same read. The build
sets `ctx["shard"]` to the project whose file is being written ("global" or "" for the files that hold every project).

A source is named by its key. The key of a project's source must be `<kind>:<owner/repo>`, and no other key may look like
that. Callbacks get both: `repo` ("" for a source shared by all projects) and `source_name`, the whole key.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable

PUBLIC_SCHEMA = "1"
BLOCKING_VERDICTS = frozenset({"CHANGES_REQUESTED"})


@dataclasses.dataclass(frozen=True)
class Extension:
    # ---- where things are, and which projects there are
    resolve_home: Callable | None = None        # () -> Path, or None for the usual place
    resolve_state: Callable | None = None       # () -> Path, or None: beside a resolved home, else the usual place
    extra_rule_dirs: Callable | None = None     # () -> [Path]; the home's own rule file wins over one of the same name
    # (home_dir, projects) -> [Source]: in place of sources.notes(). sources.note_source() and sources.read_config()
    # do the reading, for other folders, other kinds and files to leave out.
    note_sources: Callable | None = None
    # (registered) -> projects, both {owner/repo: {"checkout": Path or None, "branch": str}}. Runs on every question.
    discover_projects: Callable | None = None
    find_checkout: Callable | None = None       # (repo) -> Path or None, for a project without one; only during a build
    resolve_repo_fallback: Callable | None = None       # (folder) -> owner/repo or None, when nothing else names it

    # ---- more to read
    build_context: Callable | None = None       # () -> dict: the ctx of one build run
    validate_build_inputs: Callable | None = None       # (ctx) -> [str]: what is wrong; reported, and the rest is built
    extra_shared_sources: Callable | None = None        # (ctx) -> [Source], for every index file
    extra_project_sources: Callable | None = None       # (repo, ctx) -> [Source]

    # ---- tables made from a source, and what may never be removed
    # (repo, source_name, base_fp, ctx) -> str: what those tables depend on, also besides the source itself. When it
    # changes, they are made again although the source did not change.
    derived_fingerprint: Callable | None = None
    # (conn, repo, source_name, source, ctx): in the transaction that writes the records of the source, or alone when
    # only the derived fingerprint changed. Raise sources.Unreadable to undo it all. Never commit; no executescript.
    on_source_written: Callable | None = None
    on_source_removed: Callable | None = None   # (conn, repo, source_name, ctx): in the transaction that removes it
    # (repo, source_name, error, ctx) -> bool, asked before a source that is no longer listed is removed. True keeps its
    # records and reports it. `error` is why it could not be read before, or None. One that fails to read is always kept.
    should_retain_source: Callable | None = None
    should_retain_shard: Callable | None = None         # (repo, db_path, ctx) -> bool, the same for a whole index file

    # ---- the layout of the index files
    schema_version: str = PUBLIC_SCHEMA         # a name of its own, such as "myext:6", for anything that changes a table or view
    # Older versions of this same layout. Such a file is deleted and built again, with whatever only it still held.
    compatible_upgrade_versions: tuple = ()
    extra_ddl: tuple = ()                       # CREATE TABLE and CREATE INDEX statements, each with IF NOT EXISTS
    # The SELECT of v_closed_prs, with the columns of schema.CLOSED_PRS. Rows with source 'curated' are our own words.
    closed_prs_view_sql: str | None = None
    # (conn, repo, pr_number, path) -> bool, for the rows of that view that are neither 'curated' nor 'imported'
    closed_pr_touches: Callable | None = None
    extra_views: tuple = ()                     # CREATE VIEW <name> AS ... statements
    # What `kb sql` may read besides our own. A view needs the tables under it here too.
    allowed_sql_tables: frozenset = frozenset()
    allowed_sql_views: frozenset = frozenset()

    # ---- answers
    blocking_verdicts: frozenset = frozenset()  # review verdicts that block, besides BLOCKING_VERDICTS
    extra_trends: Callable | None = None        # (conn, repo, days) -> [dict]; the text answer shows the "line" of each
    unindexed_notice: Callable | None = None    # (repo, home_dir) -> str or None, when the project has no index of its own

    # (repo or None) -> argv of a background build. See cli.refresh_command. Without it nothing is started, because
    # the usual command would build the usual index.
    refresh_argv: Callable | None = None

    def __post_init__(self):
        if not isinstance(self.schema_version, str) or not self.schema_version:
            raise ValueError("schema_version must be a nonempty text")
        changed = self.extra_ddl or self.extra_views or self.closed_prs_view_sql or self.blocking_verdicts - BLOCKING_VERDICTS
        if changed and self.schema_version == PUBLIC_SCHEMA:
            raise ValueError("an extension that changes a table or view needs a schema_version of its own")
        if PUBLIC_SCHEMA in self.compatible_upgrade_versions:
            raise ValueError(f"schema {PUBLIC_SCHEMA!r} is the public one, not an older version of an extension")


DEFAULT_EXTENSION = Extension()


def given(ext: Extension) -> dict:
    """`ext` as a keyword, or nothing for the default one: what stands in for a function need not know of extensions."""
    return {} if ext is DEFAULT_EXTENSION else {"ext": ext}
