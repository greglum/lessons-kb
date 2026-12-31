# Install & Quick Start Guide

Install Lessons KB, register a project and save a first lesson. Want an agent to do the setup? Paste the
[full setup prompt](../PROMPT.md#1-full-setup) into it.

## Requirements

- Python 3.9 or later. Lessons KB has no other Python dependencies.
- Git.
- macOS, Linux or WSL. Native Windows is not supported yet, because the code uses `fcntl` file locks and the `SIGALRM`
  timer, which Windows Python does not have.

You get two commands: `kb` for any shell, and `kb-mcp` for agents that support MCP.

## Check for another kb

Other tools also install a command named `kb`, so check first:

```sh
command -v kb
```

If that prints a path, you already have one. Decide which one your shell should find, and use the full path to this
one in your agent settings.

## Install with uv

Install it with [uv](https://docs.astral.sh/uv/getting-started/installation/):

```sh
uv tool install git+https://github.com/greglum/lessons-kb
```

If `uv` reports that `kb` already exists, set `UV_TOOL_BIN_DIR` to another folder and run it again. Use `--force`
only to replace the old `kb`.

If your shell cannot find `kb` after the install, run `uv tool update-shell` and open a new shell.

## Install with pipx

```sh
pipx install git+https://github.com/greglum/lessons-kb
```

If your shell cannot find `kb` after the install, run `pipx ensurepath` and open a new shell.

## Install with pip

Run pip inside a virtual environment:

```sh
python -m pip install git+https://github.com/greglum/lessons-kb
```

To install from a clone instead, run `pip install .` in it, inside a virtual environment. For an editable install,
update pip first, because the one that comes with Python 3.9 on macOS is too old for it:

```sh
python -m pip install --upgrade pip
pip install -e .
```

## Register a project

```sh
kb init /path/to/repo
```

The name comes from the Git remote. If the repository has no remote, or you want another name, give one:

```sh
kb init /path/to/repo --repo owner/name
```

## Save your first lesson

Save a lesson and a note, then build the index. For `--repo`, use the project name that `kb init` printed. A lesson or
note without `--repo` applies to every project.

```sh
cd /path/to/repo

kb add lesson --title "Read rows in bounded batches" \
  --repo owner/name \
  --path '^src/reader\.py$' \
  --added '\.fetchall\(' \
  --ask "Does this read stay bounded?" --text - <<'EOF'
An unbounded read ran out of memory on a full table.
Page by id with a LIMIT.
EOF

echo "Send the same idempotency key on every retry." |
  kb add note --title "Retry policy" --repo owner/name --text -

kb build
```

Add `--not-path '^tests/'` to leave files out. It only narrows a lesson, so it needs `--ask` and at least one of
`--added`, `--removed` or `--path`. If another lesson has a similar title, `kb add lesson` names it and saves yours.

`--text -` reads the text from standard input. You can also give it a file name.

Then ask, from inside the repository:

```sh
kb ask "how should we read large tables"
kb status
```

`kb status` shows what is indexed, and how old it is.

## Next steps

- [Connect your agent](../integrations/README.md) through MCP, an edit hook or an instructions file.
- Learn [what each command reads](./workflows.md#what-each-command-reads) and
  [what `kb match` checks](./workflows.md#what-kb-match-checks).
- Write a [project rule](../rules/README.md) for reminders that belong to certain files.
- See [where your knowledge lives](./storage-and-imports.md#where-your-knowledge-lives).

---

[Back to the README](../README.md)
