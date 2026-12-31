---
id: 1
title: Read ledger entries in bounded batches
repo: acme/ledger
date: 2026-12-23
path: ^src/ledger/reader\.py$
added: \.fetchall\(|(?i:select \*(?!.*\blimit\b))
ask: Does this read stay bounded? Name the columns, add a LIMIT, and page by id instead of loading every row.
---
The reader in `src/ledger/reader.py` once ran `SELECT * FROM entries` and called
`.fetchall()`. It passed every test, because the test ledger had 40 rows. The
nightly export then loaded a full ledger into memory and the worker was killed.

The fix reads one batch at a time and starts the next batch after the last id:

```python
def read_entries(conn, batch_size=1000):
    last_id = 0
    while True:
        cursor = conn.execute(
            "SELECT id, account, amount FROM entries WHERE id > ? ORDER BY id LIMIT ?",
            (last_id, batch_size),
        )
        rows = cursor.fetchmany(batch_size)
        if not rows:
            return
        yield from rows
        last_id = rows[-1][0]
```

Paging by id keeps each query small. `OFFSET` is not a substitute, because the
database still walks past every skipped row.

Test it with more rows than one batch, and check that each id comes back once.
