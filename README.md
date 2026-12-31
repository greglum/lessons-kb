# Lessons KB

**Deterministic diff-time guardrails and on-demand lookup against human-curated repo lessons and closed PRs.**

![Python 3.9+](https://img.shields.io/badge/Python-3.9%2B-3c4f5a?style=flat)
![Zero Dependencies](https://img.shields.io/badge/Dependencies-zero-3c4f5a?style=flat)
![CLI + MCP](https://img.shields.io/badge/Interface-CLI%20%2B%20MCP-3c4f5a?style=flat)
![macOS, Linux, WSL](https://img.shields.io/badge/Platform-macOS%20%C2%B7%20Linux%20%C2%B7%20WSL-3c4f5a?style=flat)
[![MIT License](https://img.shields.io/badge/License-MIT-3c4f5a?style=flat)](./LICENSE)

[Quick Start](#quick-start) · [Live Demo](#live-demo) · [Workflows](#workflows) · [Prompts](#prompts) · [Guides](#guides) · [Privacy](#privacy)

![Terminal recording. kb ask finds a lesson about bounded reads, kb pre-edit warns about closed pull request 412, and kb match flags ANTIPATTERN-acme-ledger-412, L001 and READER-BATCH-TEST in a new diff.](./docs/media/kb-intercept-demo.gif)

## Why Lessons KB

- **It stays out of the prompt.** Zero passive prompt dumps and zero session history dumps. Lessons, rules and closed
  PRs appear only when you ask, edit a matching file or check a diff.
- **It is deterministic.** `kb match` compares your diff with patterns you wrote. When nothing matches, it says so in
  one line.
- **It is plain files.** You write lessons and notes in Markdown and rules in JSON. A local SQLite index makes them
  searchable. There are zero vector databases.

Two sources are not curated: Git history, such as which files usually change together, and reviews you import,
including bot reviews. Results label both.

`kb` works in any shell. `kb-mcp` gives the same on-demand lookup to agents that support MCP.

## Quick Start

You need Python 3.9 or later and Git, on macOS, Linux or WSL.

### Option A: let your agent set it up

Paste this into Claude Code, Codex, Cursor, Antigravity or T3 Code:

```markdown
Set up Lessons KB for this repository. Clone https://github.com/greglum/lessons-kb. Clone it outside my projects.
Then open PROMPT.md in the clone and follow the prompt under "Full setup" step by step.
Check first whether I already have a command named kb, and do not replace it.
Show me each settings change before you make it, and back up the file.
```

The [full setup prompt](./PROMPT.md#1-full-setup) also adds your first lesson and tests the live MCP connection.

### Option B: install it yourself

Other tools also install a command named `kb`, so check first. If this prints a path, read
[the install guide](./docs/install.md#check-for-another-kb) before you go on.

```sh
command -v kb
```

Install with [uv](https://docs.astral.sh/uv/getting-started/installation/):

```sh
uv tool install git+https://github.com/greglum/lessons-kb
```

Or with pipx, or with pip inside a virtual environment:

```sh
pipx install git+https://github.com/greglum/lessons-kb
```

```sh
python -m pip install git+https://github.com/greglum/lessons-kb
```

Then register a project and build the index:

```sh
kb init /path/to/repo
kb build
```

Next, [save your first lesson](./docs/install.md#save-your-first-lesson) and
[connect your agent](./integrations/README.md).

## Live Demo

[examples/demo-home/](./examples/demo-home/) holds made-up knowledge about a fictional project, `acme/ledger`. An
unbounded read broke its nightly export last week, and an agent is about to write the same code again.

The demo needs `kb` on your `PATH`. Its files are in this repository, so clone it first:

```sh
git clone https://github.com/greglum/lessons-kb.git && cd lessons-kb
```

Then run this from the clone. It works in a temporary folder and leaves your own setup alone.

```sh
(
  set -e
  unset KB_JSONL
  demo=$(mktemp -d)
  cp -R examples/demo-home "$demo/home"
  export KB_HOME="$demo/home" KB_STATE="$demo/state"
  git init -q "$demo/ledger"
  kb init "$demo/ledger" --repo acme/ledger
  kb build

  kb ask "bounded batch reads" --repo acme/ledger
  kb pre-edit src/ledger/reader.py --repo acme/ledger

  mkdir -p "$demo/ledger/src/ledger"
  echo 'rows = conn.execute("SELECT * FROM entries").fetchall()' > "$demo/ledger/src/ledger/reader.py"
  git -C "$demo/ledger" add src
  git -C "$demo/ledger" diff --cached --no-color --src-prefix=a/ --dst-prefix=b/ | kb match --stdin --repo acme/ledger
)
```

The last command reports the closed pull request, the lesson and the missing test, each with a file and line. CI runs the
demo on every push to `main` and every pull request.

## Workflows

| Command | What it does |
| --- | --- |
| `kb ask "how should we read large tables"` | Search everything recorded |
| `kb pre-edit src/reader.py` | Show rules, closed PRs, imported reviews and Git activity for a file before you edit it |
| `kb match` | Check your current change against lessons and rules |
| `kb closed` | List closed pull requests not to repeat |
| `kb mark 12 caught --pr owner/name#34` | Record that lesson 12 caught a real problem. Use `false` for a false alarm. |
| `kb stats` | Count both for every lesson. `--noise` shows only lessons that are mostly false alarms. |
| `kb status` | Show what is indexed, and how old it is |
| `kb trends --repo owner/name` | List the files that change most |

Exit code 3 from `kb ask`, `kb pre-edit` or `kb match` means nothing was found in what was checked. It does not prove
that a change is safe. See [all exit codes](./docs/privacy-and-reference.md#exit-codes).

### Compounding Verification Loop

![Terminal recording. kb add lesson saves a lesson with Missed by and Verify sections, kb mark records two catches, kb stats counts them, and the lesson file is deleted once its check runs in CI.](./docs/media/kb-compounding-loop.gif)

1. **Record the escape.** Save a lesson with `## Missed by` (why the test did not see the bug) and `## Verify` (the
   check that would catch the whole class).
2. **Count real catches.** Run `kb mark 12 caught --pr acme/ledger#34` when `kb match` finds a real problem, then
   `kb stats`.
3. **Promote the check.** After a person reviews repeated catches, move the `Verify` check into CI and delete the lesson.

The [workflows guide](./docs/workflows.md#record-how-a-bug-escaped) has the full example and the review steps.

## Prompts

Replace `owner/name` with the project name that `kb init` printed. [PROMPT.md](./PROMPT.md) has longer versions.

**Set up Lessons KB and MCP:** use the prompt in [Quick Start](#option-a-let-your-agent-set-it-up).

**Add a lesson from an escaped bug**

```markdown
Turn the bug we just fixed into a lesson for owner/name. Explain what went wrong, then add "## Missed by" (why our
tests did not see it) and "## Verify" (the check that would catch the whole class). Show me the text and the trigger
first. After I agree, save it with kb add lesson, run kb build, and check that kb ask finds it.
```

**Run a pre-push diff check**

```markdown
Before you push, run kb match --base origin/main. Use the branch we will merge into if it is not origin/main.
Resolve each finding or explain why it does not apply. Read every "note:" and "kb skipped" line. Exit code 3 means
nothing matched in what was checked, not that the change is safe. Exit codes 1 and 2 are failures.
```

## Guides

| Guide | What it covers |
| --- | --- |
| [Install & Quick Start Guide](./docs/install.md) | Requirements, `kb` name conflicts, uv, pipx, pip, first lesson |
| [Workflows, Diff Matching & Compounding Loop](./docs/workflows.md) | What each command reads, `kb match` limits, marks, index refresh |
| [Knowledge Home, JSONL Imports & Snapshots](./docs/storage-and-imports.md) | File layout, `KB_HOME`, `KB_STATE`, import schema, moving an index |
| [Agent Integrations (MCP & Edit Hooks)](./integrations/README.md) | Claude Code, Codex, Cursor and Antigravity |
| [Project Rules Reference](./rules/README.md) | Checks, detectors, closed PRs and lesson gates |
| [Optional Companion Stack (QMD & CodeGraph)](./docs/stack.md) | Document search and a code graph beside Lessons KB |
| [Privacy, Trust Boundaries & Exit Codes](./docs/privacy-and-reference.md) | What leaves your machine, untrusted text, command summary |
| [Copy-Pasteable Agent Prompt Kit](./PROMPT.md) | Full setup, lesson capture and pre-push review |

## Privacy

Indexing and storage stay on your machine. **Results returned through an agent enter its model context.** When an agent
calls `kb` or `kb-mcp`, whatever comes back goes to whichever model the agent uses, including cloud models (standalone
shell runs stay local unless you paste or pipe them to a model). Do not store secrets in the knowledge home. Read
[Privacy, Trust Boundaries & Exit Codes](./docs/privacy-and-reference.md) before you import text or share a snapshot.

## Companion

[t3-sift](https://github.com/greglum/t3-sift) is a separate companion for managing T3 Code threads. Neither project
needs the other.

## License

[MIT](./LICENSE)
