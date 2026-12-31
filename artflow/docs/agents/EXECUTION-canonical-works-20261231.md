# APIX canonical owned works/history slice
Baseline exact stacked #456 3c474c8; no new migration, no previous branch changes.
Signed owner-only read routes, separately default-off APIX_CANONICAL_WORKS_ENABLED
and APIX_CANONICAL_WORKS_MAX_SUBJECTS (empty permit list) in addition to link gate.
The existing HMAC/nonce/rate chain verifies actor before feature/subject scope.
Current binding is checked on every list/media request; re-link creates a new
identity scope and old cursor is invalid. No write/generation/payment operation.
Pilot job DTO adds work_id = canonical Generation.id string only for done owned
job (null while processing/failed), never guessed from opaque job UUID.
GET /internal/v1/works?limit=1..50&cursor=... lists owned canonical history
including pending/processing/done/failed image/video/music. DTO contains
work_id, kind, model, status, created_at, finished_at, credits (decimal string
of recorded generation credits), is_public, can_publish, publication_revision,
and media entries {path,type}. No task/provider IDs, prompt, source IDs, external
URLs or reference locations. Credits on failed are recorded historical amounts,
not a new charge or current balance. Keyset created_at/id stable and opaque
HMAC cursor scoped to actor, current link identity, and works domain.
Media GET /internal/v1/works/{work_id}/media/{index} signed owner-only serves
only approved original local completed image/video result, same bounded root,
extension and file signature policy as public feed; missing, external, music
and unfinished assets remain empty. No arbitrary URL fetch or proxy.
Publication eligibility reuses canonical feed #456 _require_publishable and
requires local renderable result. Revision is owner-only; no publication writes.
Synthetic real PostgreSQL and actual signed ASGI tests include mixed statuses,
same timestamp keyset, public/private history, wrong actor denial, external/missing
and borrowed reference exclusion, local bytes, revoked/relinked binding and
cursor revocation, plus all adjacent NB2/identity checks. Full Ruff green.
No production media inspected, created or moved; no paid calls/deploy/main merge.
