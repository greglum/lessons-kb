# Workflows, Diff Matching & Compounding Loop

How to use `kb` day to day, what each command can see, and how a lesson becomes a check in CI.

## The daily loop

1. Run `kb ask "<question>"` when a past mistake or decision may matter.
2. Run `kb pre-edit <path>` before you edit a file. It has nothing to show until the project has a rule, a closed pull
   request, an imported review or enough Git history for that file.
3. Run `kb match` before you push. Resolve each finding or explain why it does not apply.
4. Run `kb mark` on each lesson that matched, so `kb stats` can show which ones help.

`kb closed` lists closed pull requests not to repeat. See the
[command summary](./privacy-and-reference.md#command-summary) for the rest.

## What each command reads

| Command | Reads |
| --- | --- |
| `kb ask` | Lessons, notes, closed pull requests, imported records and Git activity |
| `kb pre-edit` | Project rules (checks and closed pull requests), imported reviews and Git activity |
| `kb match` | Lessons that have a trigger, and project rules, compared with your diff |
| `kb closed` | Closed pull requests from rules and imported records |

`kb pre-edit` does not show Markdown lessons or notes. Lessons and notes appear in `kb ask`. A lesson also appears in
`kb match` when it has a question (`--ask`) and a pattern (`--added`, `--removed` or `--path`). If something should show
for a file before anyone edits it, write it as a [project rule](../rules/README.md).

`kb pre-edit` lists matching checks by severity, `high` first. Checks of equal severity keep the order of the rule file.
It shows up to 4 checks and 4 closed pull requests, and says how many more of each it left out.

Edit hooks run the same lookup, but the agent reads the notes together with the result of the edit, not before it. When
you want guidance first, have the agent run `kb pre-edit <path>` itself. This applies to every agent.

Before the first `kb build`, `kb pre-edit` reads only project rules. Imported reviews and Git activity need the index.

Search matches words, not meaning. When nothing fits, `kb ask` says so.

See [exit codes](./privacy-and-reference.md#exit-codes) for what a result means to a script or an agent.

## What `kb match` checks

`kb match` compares your checkout with the point where it left the main branch. That covers commits, uncommitted
changes and new files that Git does not track yet.

- If it finds no upstream branch to compare with, it checks only uncommitted changes and says so in a `note:` line.
  Pass `--base <ref>` to include committed work.
- If only the branch's own upstream (`@{upstream}`) is left to compare with, commits you already pushed may be missing.
  A `note:` line says so. Pass `--base <ref>` there too.
- It reads the first 50 untracked files and the first 200,000 bytes of each, and notes when it left some out. It
  skips binary files and links, and files that Git ignores.
- It reads only the first 500 characters of each changed line, and does not note when a line is longer.
- With `--stdin` it checks only the diff you give it. It cannot tell you about commits or untracked files that the diff
  leaves out. A hunk with fewer or more lines than its `@@` header counts is an error, not a clean answer, and so is
  a malformed `@@` header. A diff cut between two files or hunks, or after a `+++` line, still looks whole, so
  `kb match` cannot tell that the rest is missing. Without `diff --git` headers, a hunk cut right before another file's
  `---` and `+++` lines can also be indistinguishable from changed content if the following hunk's line numbers still
  fit the first file.

## Keeping the index fresh

`kb match` reads lessons and rules live from your files, so changes to them count at once. `kb pre-edit` reads rules
live too. Search results, reviews and Git history come from the index and need `kb build`.

When you run `kb ask` and the index is over 30 minutes old, it answers from the current index and starts one
low-priority build in the background. That build is a separate process that ends when it is done. Set
`KB_REFRESH_MINUTES` to change the age, or to `0` to turn this off. An index loaded from a snapshot is not refreshed
this way.

Only `kb ask` in a shell does this. The MCP server, edit hooks, `kb match` and `kb pre-edit` never start a build.

## Keep notes short and turn rules into checks

Use Markdown notes for judgment that lasts, and keep them short. Turn a mistake that keeps coming back into a lesson
with a pattern for `kb match`, then a rule for its files that `kb pre-edit` shows, and in the end a lint, type or test
check in the repository itself. Delete a lesson or rule once code enforces it, or when it no longer helps.

After `kb match` shows a lesson, record what it was worth with `kb mark`. `kb stats --noise` then lists the lessons with
at least three false alarms and more than twice as many false alarms as catches. Narrow their trigger or drop them.

### Record how a bug escaped

When a bug gets past your tests, you can add two optional sections to its lesson. `Missed by` says why the existing
test did not see it. `Verify` names the check that would catch the whole class of bug, such as a property test or a lint
rule. For example, in the fictional `acme/ledger`, an export skipped rows:

```sh
kb add lesson --title "Page by id, not by OFFSET" \
  --repo acme/ledger \
  --path '^src/' \
  --added '(?i:\boffset\b)' \
  --ask "Can rows change between pages? Page by id instead." --text - <<'EOF'
The export skipped rows when others were deleted between two pages.

## Missed by
The export test read a fixed table, so no row moved between pages.

## Verify
Property test: delete random rows between pages. Every row that remains comes back exactly once.
EOF

kb build
```

The headings are plain Markdown, not special fields. After `kb build`, `kb ask` searches them like the rest of the text.
`kb match` shows the title and the short `--ask` question, not these sections, so keep the question useful on its own.

### Review catches and promote the check

Record each real catch with the pull request where it happened. If the lesson above has number 12:

```sh
kb mark 12 caught --pr acme/ledger#34
kb mark 12 caught --pr acme/ledger#41
kb stats
```

`kb stats` then includes this line:

```text
  12  2 caught, 0 false  Page by id, not by OFFSET
```

It counts marks, not incidents. Before you act on a repeated catch, have a person review it:

1. Find the lesson's lines in `kb/lesson-marks.jsonl` in your knowledge home and open each `pr`. Two marks for the same
   mistake in one pull request are one incident. Here, #34 and #41 are separate changes that both added `OFFSET`.
2. Move the `Verify` check into the repository. Here, that is the property test, or a lint rule that rejects `OFFSET` in
   `src/`. Check that it fails on the old bug and passes on the fix.
3. Once that check runs in CI, delete the lesson file and run `kb build`. Its marks stay, and `kb stats` shows them as
   `(no such lesson)`. Remove its marks too if you want to prevent a future lesson from inheriting them. Lesson numbers
   can be reused.

---

[Back to the README](../README.md)
