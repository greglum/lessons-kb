---
title: Retry posting with jitter and one idempotency key
repo: acme/ledger
date: 2026-12-30
---
# Retry backoff for ledger posting

- Create the idempotency key once, before the first attempt, and send the same key on every retry. A new key per attempt can post the same entry twice.
- Wait a random time between zero and `min(30, 0.5 * 2 ** attempt)` seconds. Without this jitter, workers that failed together retry together.
- Retry timeouts, 429 and 503 responses. Do not retry a validation error, because the same entry will fail again.
- Stop after five attempts and keep the entry in the outbox so a person can inspect it.
