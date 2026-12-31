# Canonical integration — review-only, no main merge/deploy

Exact common base #456: 3c474c8b188087709c8ae1eee02530fa2498f3cf.
The integrated tree includes all three exact sibling heads:

| Stack | GitHub head | Tested tree |
|---|---|---|
| #457 → #460 → #461 feed/locks/trends/local publication parity | 2cea94089917631212a9e6583a87ea9c2863f502 | 572646017cf2910b7d40c8e07ce47d5d984d7962 |
| #459 → #462 works/catalog | c3de82889b7c67620d480baeb81bc2439c4de61c | 64c5818dcd492220dde20e002363ba2a8d26a7d9 |
| #458 → #463 payments foundation and signed fake-only API | 53663af944ac6325d23bb773d838672ef365d518 | 8559568bba8d13cf6b88ecec16353303c76504f4 |

Only four overlapping files: .env.example, api/internal_identity.py,
core/config.py, main.py. Union of route scopes and explicit signed body
allowlists; 64 KiB only generation quote/admit, 1 KiB otherwise, payment
scope method/query restrictions retained. Actor allowlists for generation,
works, catalog and payments retained separately; new independent flags for
feed writes and public trends; no permissive defaults. All 32 non-overlap
source blobs byte-identical to their exact sibling tree. Actual startup
mounts each new router only if identity and its independent flag are enabled.
Payment runtime remains absent. Model allowlist empty, finite catalog remains
NB2 text 1K/1:1/count1; no NB2.1 or generic model expansion. Publication
true rechecks approved local media under row lock; unpublish remains possible
after missing media.

Single Alembic head 069_canonical_checkout; exact 064→065→066→067→068→069
ancestry asserted. Synthetic isolated PostgreSQL rehearsal upgraded 065–069
from selected established 064 base table metadata with synthetic user/result,
verified existing rows preserved, actual visibility trigger and checkout columns,
then downgraded empty 069→065; 065 refuses destructive downgrade by design.
Operational rollback is feature-off with new evidence retained; rehearsal
does not represent a full production clone or authorize prod application.

Local full Ruff clean. Focused combined PostgreSQL+ASGI+legacy and migration
suite 126 passed, 4 skipped, one existing multipart warning; separate
integrated default route inventory test also passed (no duplicate routes,
seven flags false, allowlists empty, no real merchant runtime). No real
provider, paid generation, payment, user data, production DB, or deploy.
Full GitHub CI required on the exact integrated head before any approval;
main push is auto-production deploy and this PR must remain draft/unmerged.
