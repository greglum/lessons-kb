# Add project rules

A rule tells an agent what to check for certain files. Rules appear in `kb pre-edit` and in edit hooks, and
`kb match` compares them with your diff. Use a lesson for the story of a mistake. Use a rule when the reminder belongs
to certain files.

An agent reads hook notes together with the result of the edit. To see a rule before the edit, run `kb pre-edit <path>`.

Create `kb/rules/owner__name.json` in your knowledge home, which is `~/.local/share/lessons-kb` unless you set
`KB_HOME`. Replace the slash in the project name with two underscores. Only `repo` is required.

```json
{
  "repo": "owner/name",
  "checks": [
    {
      "id": "PUBLIC-DOCS",
      "language": "typescript",
      "path": "^src/.*\\.ts$",
      "not_path": "^src/internal/",
      "detector": "ts_jsdoc",
      "unless_changed": "^docs/",
      "severity": "medium",
      "title": "Public documentation changed",
      "check": "Regenerate the API pages.",
      "citation": "CONTRIBUTING.md, API docs"
    }
  ],
  "closed_prs": [
    {
      "id": "owner-name-42",
      "pr_number": 42,
      "closed": "2026-12-01",
      "path": "reader\\.py$",
      "symbols": "read_all|fetchall",
      "title": "Unbounded read",
      "reason": "Large files exhausted memory.",
      "replacement": "Use the batch reader from PR 51."
    }
  ],
  "exclude_lessons": [9],
  "lesson_gates": [
    {
      "id": 12,
      "language": "python",
      "detector": "python_except_to_raise",
      "reason": "No exception handler replaced by a raise"
    }
  ],
  "always_show_reviewers": ["example-reviewer"]
}
```

The [demo rules](../examples/demo-home/kb/rules/acme__ledger.json) are a smaller working example.

## Checks

Each check needs `id`, `language`, `path`, `severity` (`high`, `medium` or `info`), `title`, `check` and `citation`.
It also needs at least one of `added`, `removed` or `detector`.

- `added` and `removed` are patterns for added and removed lines.
- `not_path` leaves out matching paths.
- `skip_tests: true` ignores tests.
- `unless_changed` skips the check when another changed file matches.

In `kb match`, every condition must hold in the same file. `kb pre-edit` runs before there is a diff, so it uses only
`path`, `not_path`, `language` and `skip_tests`. Two checks may share an `id` to give alternatives. `kb match` reports
each `id` once per file.

`kb pre-edit` lists checks by severity: `high`, then `medium`, then `info`. Checks of equal severity keep the order of
this file. It shows up to 4 checks and says how many more it left out. Closed pull requests, reviews and Git activity do
not count toward the 4.

Languages are `python`, `rust`, `typescript` (includes JavaScript), `java` (includes Kotlin and Scala), `markdown`,
`config` and `other`.

| Detector | Finds |
| --- | --- |
| `rust_public_field` | A new public field |
| `python_except_to_raise` | An exception handler replaced by a raise |
| `rust_swallowed_to_err` | A swallowed error that is now returned |
| `ts_jsdoc` | Added JSDoc lines |

## Closed pull requests

Use `closed_prs` for an approach that was tried and turned down. All the fields shown are required. `kb pre-edit`
shows an entry when the path matches. `kb match` also needs `symbols` to match a changed line, in upper or lower case.

## Lessons and reviewers

- `exclude_lessons` turns lessons off for this project, by number.
- `lesson_gates` narrows a noisy lesson. Each gate needs a lesson `id`, a `reason` and at least one of `added`,
  `removed` or `detector`. It applies after the lesson was marked false and before its first real catch. `kb mark 12 false`
  adds a mark. Marks are lines in `kb/lesson-marks.jsonl`, such as `{"id": 12, "verdict": "false"}`.
- `kb pre-edit` shows recent imported reviews with the verdict `CHANGES_REQUESTED`. Reviewers listed in
  `always_show_reviewers` appear whatever their verdict.

## Patterns

Paths, symbols and changed lines use Python regular expressions. Double each backslash in JSON. Only the first 500
characters of a line are searched. Do not repeat a group with `*`, `+`, a range such as `{2,5}` or a fixed
count such as `(ab){3}`. Write `ababab`, or repeat a character class such as `[ab]{6}`.

An invalid entry is reported and skipped, and the valid ones still work.

## Test a rule

From the project's checkout, with `origin/main` replaced by the branch you will merge into:

```sh
kb pre-edit src/reader.py
kb match --base origin/main --json
```

To pass a diff yourself, compare with the merge base. This covers committed and uncommitted changes. Plain `git diff`
leaves out commits and staged changes.

```sh
git diff --no-color --src-prefix=a/ --dst-prefix=b/ "$(git merge-base origin/main HEAD)" |
  kb match --stdin --repo owner/name --json
```

A diff does not include untracked files. Run `git add` on them first, or use `kb match` without `--stdin`.

Exit code 3 means nothing matched in what was checked. If you expected a match, look for a `kb skipped` line, which
names an entry that could not be used.
