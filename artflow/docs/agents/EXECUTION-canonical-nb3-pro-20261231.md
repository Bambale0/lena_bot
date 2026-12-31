# Narrow NB3 and Nano Banana Pro finite photo registry
Stacked on exact #466 f587380. No new migration or prior branch mutation.
Adds only nano-banana-3 and nano-banana-pro text-only 1K/1:1/count1; revision
canonical-nb3-text-1k-1to1-v1 and canonical-nbpro-text-1k-1to1-v1. Same exact
raw prompt 16000 UTF8 / signed JSON 64KiB caps and quote/admit DTO as earlier.
Existing global+per-model subject/model allowlists remain empty by default.
NB3 direct route is hardwired per TG api/image_service.py multi-image branch,
reject contradictory explicit provider route; Pro uses get_nano_pro_route,
must be Neironych. Exact active canonical tariff, no fallback or fabricated
prices; reject all unimplemented variants. Uses existing direct
api/neironych_nano3 and api/neironych_nano_pro_runtime builder/snapshot/generate
and recover_completed contracts with count=1.
Provider evidence: Bambale0/ooo b3fc0bb6 source app/inference/router.py stores
durable b64 MediaAsset automatically only for NB2.1, so NB3/Pro completed status
may lack media URL. Existing provider cached response/idempotency tests prove
one upstream generation for exact same key/body. Explicitly authorized recovery
is only after authenticated GET proves original completed receipt with exact
client_request_id and idempotency_key equal stored UUID, exact model, generation
mode, resolution 1K and aspect 1:1 if provider persisted it (frozen request
contains aspect even if receipt omits it). Wrong/malformed/unknown/pending/404
never access cache. Completed durable result URL is mirrored and validated;
if absent, use existing exact cached-response recovery with same original
body hash/key/credential scope, no new key/provider/fallback. Cached transport
error or malformed response leaves unknown held; only a newly verified exact
completed receipt can retry cached retrieval, never another upstream generation.
NB2.1 remains GET-only recovery as prior.
Tests: 22 actual synthetic PostgreSQL/ASGI tests including both direct HTTP
adapters via MockTransport fake supplier; seven invalid/unknown receipts never
POST, cached failure+malformed body hold, recovered bytes exact and one upstream
call/one canonical debit, next definite preadmission refusal refund once, wrong
actor denied, route conflict removes variant. Full application Ruff green.
Ran 33 unchanged actual Neironych provider fake tests in local b3fc0bb6 source:
NB3 1K/generations/count1/b64 replay, Pro exact idempotent replay, 27 reviewed
Pro text-frame/resolution contracts. No third-repo modifications, no paid calls.
Future prerequisite improvement: generalize Neironych durable b64 MediaAsset
storage for all reviewed models for GET-only result access, separate project
and explicit approval; do not make that change here.
