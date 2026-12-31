# Canonical NB2 private photo edit (synthetic foundation only)

The linked MAX actor can quote an ordered 1–3 image edit using existing committed owner-scoped canonical media IDs. This is intentionally a separate pilot: only Nano Banana 2, `image`, `1K`, `1:1`, count `1`. No caller URLs, raw provider URLs, prompt disclosure, real transport, fallback or runtime constructor. Do not enable this pilot in production.

Signed endpoints (same exact HMAC body protocol, <=64 KiB):

* `POST /internal/v1/generations/photo-edit/quote`: `{model:"nano-banana-2",mode:"image",prompt,quality:"1K",aspect_ratio:"1:1",count:1,media_ids:[uuid,...]}`. 201 `{quote_id,model,credits,expires_at}`.
* `POST /internal/v1/generations/photo-edit/admit`: `{quote_id,request_key}`. 202 standard owned receipt/job DTO. Same key/quote replays receipt, no second reservation. Existing GET job/media routes are unchanged. Generic/repeat admission cannot accept private-edit quotes. Missing foreign/private media returns generic 404, malformed bodies 422, disabled scope 404, missing fake runtime 503.

Default OFF: `APIX_CANONICAL_PHOTO_EDIT_ENABLED`, `APIX_CANONICAL_PHOTO_EDIT_WORKER_ENABLED`, `APIX_CANONICAL_PHOTO_EDIT_MAX_SUBJECTS=[]`; also requires existing link, media, generation worker, model and subject gates. Runtime DI returns None, no scheduler wiring.

Canonical TG quote and reservation are atomic. Resolve current linked owner and committed object IDs; verify the exact original bytes, digest, length, MIME and ordered slots at quote and admission, then verify original link and bytes before simulated submit. Duplicate IDs remain distinct multipart slots, with deterministic `image[]` part names and `ref-01.ext` etc. Persist only opaque ID + digest in legacy generation marker; never copy private URLs into legacy reference params. New private-marker own repeat/continue commands fail closed before debit; unrelated legacy rows unchanged. Existing media persists across failed edits.

Neironych source contract audited in partner reference and inference router: `/v1/images/edits` multipart supports repeated `image[]` fields and NB2; SHA256 ordered file descriptors and sorted request-body fingerprint match the router. No re-encoding. Model NB2.1 deduplicates URL references in its existing adapter; not admitted here. `/v1/media/uploads` provides upload and media URLs but no durable idempotent committed digest receipt; not used. We lack live proof of exact multipart completed/ambiguous receipt read semantics, so only a typed fake `EditProvider` and mock HTTP multipart fingerprint test exist. Production provider activation, recovery proof, multipart transport, MAX adapter and physical client remain blocked pending review. Ambiguous submits are parked and observed by original receipt, never POSTed again.

No new migration: depends on exact 071 canonical private media and existing canonical outbox. No provider request, real media, real data, real settlement, production write or deployment in this branch.
