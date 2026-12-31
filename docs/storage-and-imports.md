# Knowledge Home, JSONL Imports & Snapshots

Where Lessons KB keeps your files, how to import reviews, and how to move an index to another machine.

## Where your knowledge lives

Everything you write is a plain file in the knowledge home:

```text
~/.local/share/lessons-kb/
  kb/lessons/001-bounded-reads.md    lessons
  kb/notes/retry-policy.md           notes
  kb/maintainers/*.md                one note per project on its maintainers, with `repo: owner/name` inside `---` front matter
  kb/projects/*.md                   the same (`---` front matter with `repo: owner/name`), for a project's own conventions
  kb/rules/owner__name.json          rules for one project
  kb/records/*.jsonl                 reviews and other records you import
  kb/lesson-marks.jsonl              what matched lessons were worth, one line per `kb mark`
  config.json                        more note folders: {"sources": [{"path": "/more/notes"}]}
```

Every part is optional.

The index is built from these files. By default it sits apart from them, in `~/.local/state/lessons-kb`, with the
list of projects you registered.

You can set `KB_HOME` to use another folder. The index then moves to `$KB_HOME/state/kb`, unless you also set
`KB_STATE`. This happens even if you set `KB_HOME` to the default folder. Give your shell, MCP servers and hooks the
same settings, or they will look for different indexes.

Lessons KB never changes or deletes an index that another program or version made. If `kb build` or `kb snapshot load`
says that a file was left alone, set `KB_STATE` to another folder or move the file away yourself.

## Import reviews and other records

Lessons KB does not fetch reviews for you. To add them, write one JSON object per line to a file in `kb/records/`, then
run `kb build`. `KB_JSONL` can name more files.

```json
{"doc_id": "review:acme/ledger:412:1", "repo": "acme/ledger", "kind": "human_review", "verdict": "CHANGES_REQUESTED", "pr_number": 412, "author": "example-reviewer", "title": "Review on #412", "body": "Keep the bounded batch cursor.", "paths": ["src/ledger/reader.py"], "updated_at": "2026-12-21"}
```

| Field | Required | Format |
| --- | --- | --- |
| `doc_id` | Yes | Your own unique name for the record, up to 300 characters |
| `title`, `body` | At least one | Text. Only the first 8,000 characters of `body` are kept. |
| `repo` | No | `owner/name`. Without it, the record applies to every project. |
| `kind` | No | Lowercase slug, up to 40 characters. The default is `note`. |
| `updated_at` | No | ISO date, such as `2026-12-21` or `2026-12-21T09:00:00Z` |
| `verdict`, `author`, `citation` | No | Text |
| `pr_number` | No | Positive whole number |
| `paths`, `symbols` | No | Lists of text |

`kb ask` searches every kind. Some kinds do more:

- `human_review` and `bot_review` with the verdict `CHANGES_REQUESTED` also show in `kb pre-edit`, when `repo` is the
  project and `paths` names the file.
- `closed_pr` also shows in `kb closed`.

`kb build` skips an invalid line, names it, keeps the valid ones and exits with 1. The
[demo records](../examples/demo-home/kb/records/reviews.jsonl) are a longer example.

## Move or share an index

```sh
kb snapshot export backup.tar.gz
kb snapshot export ledger.tar.gz --repo acme/ledger
kb snapshot load backup.tar.gz
```

- Without `--repo`, the archive is a complete backup of the index: the global index and every project.
- With `--repo owner/name`, it holds only that project and the shared material that applies to it. It leaves out other
  projects' records, untagged imported records, and unrelated marks and pull request references. Repeat `--repo` for
  more projects. If the export cannot guarantee that separation, it refuses.
- `--repo global` exports only the global index, which can hold records from every project.
- `load` checks the archive before it replaces anything. Add `--keep` to leave index files you already have.

**A snapshot is not anonymous.** Every snapshot, also one made with `--repo`, contains indexed project text, applicable
shared content and local file paths. Share it only with people who are allowed to read all of it.

A snapshot holds the index, not the files it was built from. Back up the knowledge home as well.

---

[Back to the README](../README.md)
