# Durable Telegram inbox for #395 and #403

Baseline: APIX main df13a4967df95e20c0db50054b78aa0f8408b761. The original implementation in PR #395 used a migration branching from revision 059, imported the database session at module load, and routed every update through a single worker. On production, synchronous dispatch yielded repeated 503 responses while slow callbacks were in flight.

## Storage preparation

- Reuse the inbox model and worker from #395. The revised migration follows revision 063. It creates an empty inbox table and index.
- Enqueue commits before returning. Only a conflict on the update identity counts as a duplicate. Claim transition and payload retrieval use one SQL statement.
- Preserve the receipt after completion, terminal failure or unknown outcome, and clear the update body. An expired or ambiguous processing attempt remains unknown and cannot be replayed automatically.
- The current webhook route and payment dispatch stay on the baseline implementation during this slice.

## Integration and release gates

1. Verify upgrade on PostgreSQL, including one Alembic head and two concurrent worker transactions.
2. Connect webhook admission and worker lifecycle. Prove 200 after durable commit, 503 on a failed commit, and restart recovery. Preserve chat/FSM ordering and keep Telegram pre-checkout off the slow worker path.
3. Prove safe handling of a crash after a paid provider call and retrying result delivery independently of generation. Define retention for receipt metadata and a procedure for unknown outcomes.
4. Run all required CI jobs and verify exact-SHA production deployment, public health, webhook latency and ordinary-user /start. No production migration was run for storage preparation.

## Local verification

PostgreSQL 16.2 applied the full migration chain to 064. Eight concurrent inserts produced one receipt, and eight concurrent claim attempts produced one claimant. A duplicate after completion was rejected by the existing receipt. The live database check exposed a second import cycle on first use; the inbox now uses the shared engine module without importing API route setup. Ruff and 20 targeted tests passed after this change.
