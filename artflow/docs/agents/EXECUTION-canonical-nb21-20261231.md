# Narrow NB2.1 finite photo registry
Stacked on #462 exact c3de828. No new migration, older branch unchanged.
Registry contains only NB2 and NB2.1 text-only 1K 1:1 count=1.
NB2.1 contract_revision canonical-nb21-text-1k-1to1-v1, same raw UTF8 16000
bytes/signed JSON 64KiB limits and exact quote request shape. Both variants
require generation gates, global subject/model allowlists AND explicit
APIX_CANONICAL_GENERATION_MODEL_SUBJECTS mapping (default {}), which is shared
between catalog and new quote/admission. Previously admitted jobs continue
observation/refund even when model/subject scope removed.
Price is exact canonical TG active tier lookup; NB2.1 checks its own direct
Neironych route, no fallback. Frozen quote and outbox bind actual provider
model, prompt, variant revision and zero refs. Durable claimant commits same
provider UUID and body hash/credential scope before calling existing direct
NB2.1 adapter. Authenticated read-only receipt GET explicitly expects NB2.1.
Provider source evidence (Bambale0/ooo ecb23306, tests/test_nano_banana_durable_image.py):
NB2.1 successful sync reply is durably stored and by-client-request-id GET
returns completed receipt + exact original downloadable media, failed storage
not chargeable. Also app/api/partner_reference.py requires original Idempotency-
Key/body persisted before POST and UUID status GET for lost reply.
Unlike NB2 cached completed recovery, NB2.1 NEVER re-POSTs a lost response,
including completed missing result URL; read receipt until verified durable URL
or explicit terminal failure. Wrong credential scope holds without provider GET.
Exact synthetic PG/ASGI+fake transport tests prove one POST despite lost response,
not_found/missing-media hold, valid GET-only restore to durable local bytes,
actor-owned signed download, exact refund on definite refusal, revoked scope
blocks admission, 4000 emoji retained and payload snapshot <131072.
Full Ruff and adjacent focused tests green. No live paid requests or production.
