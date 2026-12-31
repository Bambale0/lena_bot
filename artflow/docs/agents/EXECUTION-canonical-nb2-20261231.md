# Canonical NB2 admission foundation (inactive)
Baseline TG 5aa68f8; MAX separate 43310394. First phase links identity only.
No endpoint/worker invokes these transaction-only functions; admission default false.
Existing TG web/Mini App and bot behavior unchanged.
Canonical MAX actor is a verified platform subject, looked up/locked against
account_platform_identities; no caller-provided canonical user ID. No shared DB.
Phase one migration must precede this migration in final integration.
NB2 1K single 1:1 text-only payload via existing contract, central active tariff
and direct Neironych route; no references or free/unlimited admission in pilot.
Quote, single-use admission/receipt, locked wallet debit, image session, canonical
generation, ledger and held submission outbox share a transaction; no POST in
transaction. Replays return same receipt; quote/price mismatch fail closed.
Future worker must claim held outbox atomically, persist exact NB2 snapshot via
existing durable receipt and reconcile by original provider request ID; no
duplicate provider submission or automatic fallback on unknown response. Until
then no paid route may be enabled. Existing legacy task scheduler must explicitly
exclude canonical marker before activation; no current consumer is modified.
Future MAX delivery uses owner-bound result API, durable MAX delivery and local
mapping only (no local reserve/charge). Reference upload must be owner-scoped
bounded streams, server-side typed slots, digest/expiry and no arbitrary URL fetch.
Feed payout helper is transaction-only: existing configured fixed 5 RUB policy,
direct source poster, exactly one positive paid completion, no self/failure/free;
existing TG publication eligibility stays unchanged. No historical payout repair.
Tests use isolated real PostgreSQL, synthetic actors and no provider calls.

## Integrated vertical slice (066 → 065_platform_identity)
Independent generation API/worker flags default false. Both flags and identity flag
must be true for writes; prod router mounted only when identity+generation enabled;
worker lifecycle starts only with all three. No deployment from this stacked PR.
Signed API uses exact body bytes (64 KiB only on canonical quote/admit endpoints)
and existing nonce/rate/actor verification. All amounts decimal strings.
POST /internal/v1/generations/quote {model:"nano-banana-2",prompt,quality:"1K",
aspect_ratio:"1:1",count:1} → quote_id/model/credits/expires_at.
POST /internal/v1/generations/admit {quote_id,request_key} → job_id/status/model/
credits/media_path/recovery_required. GET /generations/by-request/{request_key}
and /generations/{job_id} return same DTO, GET /generations/{job_id}/media serves
verified owner-bound original local bytes only. All paths relative to /internal/v1.
No provider credentials/IDs in responses. The canonical worker keeps the legacy
web:canonical-held marker even after claiming, the legacy reconciler excludes it
explicitly. A committed immutable NB2 snapshot precedes the only paid POST.
Reconcile observes original request ID with strict model/credential/body scope;
only confirmed completed receipt can use exact cached-response recovery. A 30s
durable reconciliation schedule prevents concurrent immediate duplicate polling
and oldest-unknown starvation. Definitive failures refund the exact reservation
once; unknowns remain held, never resubmitted. Result transaction stores durable
URL, marks done, updates image session and fixed payout helper (if attributed).
Tests use actual synthetic PostgreSQL and HMAC API; no network provider calls.
Pilot additionally requires explicit APIX_CANONICAL_GENERATION_MAX_SUBJECTS
(default empty); scope checked after HMAC verification. Workers continue settling
already-admitted jobs while worker/gen/link gates remain enabled, even if a
subject is removed from pilot scope. Do not disable reconciliation with held jobs.
Canonical debit, refund and referral reward arithmetic uses Decimal(str(current))
under PG row lock/CAS; legacy Float storage conversion happens only at the
boundary and fails closed if roundtrip would lose precision. Actual PG test
0.3−0.1−0.2=0, insufficient denial leaves no rows, two definitive refunds
return 0.3 exactly. No existing balance schema or legacy flow rewritten.
