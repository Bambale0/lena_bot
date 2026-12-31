# Mixed native / canonical feed writes

The existing authenticated legacy engagement wrapper formerly selected a
public generation without locking, inserted a unique engagement, then updated
the aggregate. Canonical writers acquire Generation first. Mixed requests
could deadlock on generation vs engagement locks; a withdrawal between old
SELECT and UPDATE could leave an engagement without a corresponding count.

All production authenticated legacy engagement paths (bot, Mini App and web)
already route through record_feed_engagement. Its new transaction-only core
acquires Generation FOR UPDATE first and refreshes the identity map, then
uses the unchanged unique insert and SQL counter delta. Legacy public API
commit/refresh behavior is preserved. The historical count baseline is not
reconstructed. Unauthenticated production fallback is read-only. Development
raw counter fallbacks use a direct Generation UPDATE, which obtains that row
lock before mutation; they do not create an engagement record.

Bot and web direct publication routes also explicitly set visibility with an
owner-scoped Generation UPDATE after their existing media preparation. A
loaded ORM True may be stale if a concurrent withdrawal happened during
mirror; explicit SET TRUE makes the later publication request a genuine
serialized visibility transition. Existing eligibility, URLs, return DTO and
independent library intent remain unchanged. No mirror request is made while
the new row lock is held. Mini App publication/removal already issue
owner-scoped UPDATEs; the canonical revision trigger covers real transitions.

Verification: real PostgreSQL mixed legacy/canonical desired-state writer
waits behind Generation lock, single count increment/decrement; legacy share
waits behind withdrawal, creates no engagement; stale owner publication after
withdrawal advances revision 2→3, non-owner fails, library preserved. Native
legacy regression + canonical tests: 63 passed. Web ASGI publication/privacy
tests: 18 passed. No production deployment or schema mutation beyond 067.
