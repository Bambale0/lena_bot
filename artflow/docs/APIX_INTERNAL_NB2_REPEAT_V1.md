# Canonical NB2 repeat — signed linked actor, default OFF

Only exact reviewed Nano Banana 2 text-only, 1K, 1:1, count1.
Independent APIX_CANONICAL_REPEAT_ENABLED plus identity/generation/worker
gates, existing global subject, model and exact NB2 per-model subject allowlists. No generation model expansion,
caller-provided prompt, source image substitution, references, edits or
provider URL. Global feed can_repeat stays false; evaluate per-detail only.

- GET /internal/v1/feed/{source_id}/repeat/availability
  → {can_repeat:boolean,source_revision:int|null}; linked actor, bounded
  exact source/recipe and tariff check, no quote, debit, provider or private data.
- POST /internal/v1/feed/{source_id}/repeat/quote
  body {expected_revision:int>=0}; response {quote_id:string,model:"nano-banana-2",
  credits:decimal string,expires_at:ISO,source_id:int,source_revision:int}.
- POST /internal/v1/feed/{source_id}/repeat/admit
  body {quote_id:string,request_key:string}; response existing canonical job
  DTO (job_id UUID, work_id null/decimal string, status, model, credits,
  media_path, recovery_required). Existing signed jobs/by-request paths apply.

Source must be public, done, approved local result media, original image with
no parent or derived/hidden recipe. Exact immutable proof only: completed
canonical original receipt+outbox matching the frozen NB2 body/hash, or TG
legacy persisted Neironych NB2 pre-submit snapshot with exact task/request
ID, endpoint, body SHA-256, explicit empty refs and exact matching reviewed
payload. Ambiguous historic session-only metadata and fallback fail closed.
No raw prompt, receipt payload, source user ID or media URL in any response.

Quote stores protected server body and binding source ID/revision/direct
owner/recipe hash + snapshot current configured TG reward. Admit locks linked
account, quote and source row and revalidates current recipe, owner,
publication, revision, current credit tariff and reward before reserve/outbox.
Direct generic admit cannot admit repeat quote; repeat admits cannot accept
ordinary quote or another source. New accepted job stores hidden/source
lineage; ImageSession contains no private source prompt/provenance.
Same accepted owned quote+request key replays original receipt after
unpublication; a fresh stale quote never reserves or dispatches. Distinct
idempotency key cannot consume same quote twice. Unpublish does not cancel
already accepted jobs.

Successful positive paid repeat credits direct owner once with configured
reward frozen at admission, no self payout. Later config changes cannot alter
accepted reward; changed reward before admission requires new quote. Existing
legacy payout setting and legacy behavior unchanged. No new schema migration.
Error detail.code: not_found for unavailable/private source or identity;
feed_revision_conflict for visible stale revision/changed binding;
quote_or_request_conflict for stale tariff/reward/quote or conflicting
idempotency, insufficient_funds, invalid_body, canonical_request_rejected.
Fresh signed nonce on each request; replay an admission with same request key.

Only synthetic PostgreSQL and fake provider tested. Do not enable until
integrated CI and separate release approval; no production or paid calls.
