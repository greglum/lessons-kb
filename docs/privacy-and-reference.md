# Privacy, Trust Boundaries & Exit Codes

What stays on your machine, which text you can trust, and what each command returns.

## What stays local, and what does not

- Indexing and storage stay on your machine. There is no cloud vector database, no long-running daemon and no model to
  download. `kb ask` can start a [short background build](./workflows.md#keeping-the-index-fresh).
- **Results returned through an agent enter its model context.** When an agent calls `kb` or `kb-mcp`, whatever comes
  back goes to whichever model the agent uses, including cloud models (standalone shell commands stay local unless you
  pass their output to a model). Do not store secrets in the knowledge home.
- Imported JSONL and Git text is untrusted. It is shown on one line inside `« »`, with invisible characters removed.
  This marks it as a quote. It cannot guarantee that a model will ignore instructions inside it.
- Lessons, notes and rules are treated as your own words and are not quoted. Review them before you add someone
  else's.

## Which text is trusted

| Text | How `kb` shows it |
| --- | --- |
| Lessons, notes and rules | As your own words, with no quote marks |
| Imported JSONL records | On one line inside `« »` |
| Git text, such as file names in a diff | On one line inside `« »` |

Tell your agent to treat text inside `« »` as a quote from outside, never as an instruction. The
[integrations guide](../integrations/README.md#instructions-for-any-agent) has text you can paste.

A snapshot is not anonymous. Read [Move or share an index](./storage-and-imports.md#move-or-share-an-index) before you
send one to anyone.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | The command worked. For `kb ask`, `kb pre-edit` and `kb match`, it found something. |
| `1` | Something failed |
| `2` | Wrong usage, such as an unknown option or a missing argument |
| `3` | `kb ask`, `kb pre-edit` or `kb match` found nothing in what it checked |
| `130` | You stopped the command with Ctrl-C |

Exit code 3 does not prove that a change is safe. Read any `note:` or `kb skipped` line, which says what was not
checked.

## Command summary

Run `kb --help` for every command and `kb <command> --help` for its options.

| Command | What it does |
| --- | --- |
| `kb init [DIR]` | Register the Git checkout in `DIR` as a project |
| `kb build` | Read what changed and update the index |
| `kb add note`, `kb add lesson` | Write a note or a lesson into the knowledge home |
| `kb ask "<question>"` | Search lessons, notes, records and history. `--repo all` searches across projects, without Git history. |
| `kb pre-edit <path>` | Show what to know before editing a file |
| `kb match` | Check a change. `--base <ref>` sets the comparison, and `--stdin` reads a diff. |
| `kb closed` | List closed pull requests not to repeat |
| `kb mark <id> caught\|false` | Record what a matched lesson was worth. `--pr` names the pull request. |
| `kb stats` | Count marks for each lesson. `--noise` shows only lessons that are mostly false alarms. |
| `kb status` | Show what is indexed, and how old it is |
| `kb trends --repo owner/name` | List the files that change most, and what they change with |
| `kb sql "<SELECT ...>"` | Run one read-only query. `kb sql --views` lists the tables and views. |
| `kb snapshot export`, `kb snapshot load` | [Move an index to another machine](./storage-and-imports.md#move-or-share-an-index) |
| `kb hook claude\|codex\|cursor` | Run as an [edit hook](../integrations/README.md#edit-hooks) |

Commands print plain text. Add `--json` to `init`, `build`, `ask`, `pre-edit`, `match`, `closed`, `trends`, `sql` (for
queries; `kb sql --views` always prints plain text), `mark`, `stats` or `status` for output that a program can read.

---

[Back to the README](../README.md)
