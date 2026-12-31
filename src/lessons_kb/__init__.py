"""lessons-kb: one local, rebuildable index of what is known about a project, for coding agents to ask before they
edit, push or open a pull request.

The knowledge itself stays in plain files (lessons, notes, rules, imported records) and in git history. This package
reads them, builds small SQLite files, and answers from those. Delete the index and `kb build` makes it again.

Standard library only, Python 3.9 or later.
"""

__version__ = "0.1.0"
