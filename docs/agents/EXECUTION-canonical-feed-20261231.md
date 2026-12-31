# Canonical feed foundations (31 December 2026)

Baseline: `5aa68f822a8a6aa383739f406255fa8f079684cd`.
Development-only. No API router mounted; no paid operations, no deployment.
Depends on identity revision `065_platform_identity` and admission revision
`066_canonical_generation`, neither included in this branch. Revision
`067_canonical_feed` follows the exact latter revision. The draft must be
integrated into exact main after both prerequisites in order; a standalone
Alembic upgrade of this branch is intentionally not a valid release.

## Evidence and policy

- Repository publication permits own ready output, video derivatives, and
  image sources that are self-owned or absent. The Mini App additionally
  forbids hidden/source-derived images, while its video exception remains.
- Web publication is more permissive; the textual bot's combined
  feed/library action is a different product flow. Preserve those existing
  routes until reviewed parity rollout; never silently expand permissions or
  mutate historic publications.
- New common writer uses the restrictive Mini App photo rule, rejects malformed
  photo metadata rather than guessing, allows own ready videos (including
  derivatives), preserves library state and all stored media.
- An explicit publication change locks the Generation row; same-state desired
  writes are idempotent and do not advance the revision. Nonowners get generic
  not-found. Opposite stale state transitions return conflict.
- Migration 067 adds a metadata-only PostgreSQL trigger to record every
  real visibility transition, including old-route writes, without backfilling
  or modifying media. Existing rows start conceptually at revision zero.
  The common writer checks the trigger advanced revision exactly once.
  Native HappyWan revocation is the exact extracted helper within the caller's
  transaction. No stale grants reactivated, no trailing commit inside helper.
- Like and share are unique per canonical user and generation. Like assigns a
  Boolean desired state, changing aggregate counts only on actual insertion or
  deletion, with nonnegative lower bound. Share counts explicit share only,
  never a GET; no external communication performed. Legacy historical
  denormalized counts are preserved; no reconciliation.
- Signed identity adapter must resolve canonical actor before domain entry;
  never accept request body actor/user IDs or provider price/author/recipe.
  New DTOs expose only IDs, revision, desired visibility and counters.
- Existing legacy like/share guard does not follow identical lock ordering.
  Do NOT enable the common writer beside that old path: switch all applicable
  writers to the reviewed lock discipline before feature activation. Read-only
  trends and platform-specific link assembly remain integration work: use
  existing public visibility/category and configured platform deep-link
  contracts, same canonical Generation ID. Repeat admission must call the
  revision guard under the same transaction **and** enforce native
  lineage/grant, asset ownership, exact quote, and durable request claims.
  No raw prompt, input_params, original reference URLs or hidden settings.
- Withdrawal prevents new canonical links/repeats when checked and makes old
  revisions stale. Already copied public media URLs and previously accepted
  jobs cannot be retroactively recalled. Do not delete result storage or claim
  immutable legacy CDN cache invalidation from this metadata migration.

## Rollout and test evidence

Shared writer off / unmounted. Legacy site, Mini App and text bot unchanged;
new MAX service route unavailable until integration. No runtime or schema
changes on a production server.

1. RED: new module import absent and share function absent; local tests failed
   collection as expected.
2. Actual isolated PostgreSQL test fixture with unique schema and explicit
   test DSN, tested real migration upgrade, row locks, same-state idempotency,
   owner/ready/ban rules, restrictive images/video exception, trigger on legacy
   visibility transitions, native HappyWan revocation, stale quote, rollback,
   concurrent exact likes and shares, no negative counter, withdrawal racing
   with like/launch guard and missing-trigger failure. 5 passed.
3. Existing HappyWan publication, repository feed, feed engagement tests in
   normal API-first import order: 28 passed (one existing multipart warning).
   Direct legacy `db.repository` import before the application has a preexisting
   circular import; extracted helper lets the common module import standalone.
4. Ruff focused files clean. Exact PR CI/complete migration chain pending until
   prerequisite branches integrated. No provider calls; no physical MAX
   client or production checks requested. Caller must rollback on any exception.
5. Rollback feature-off with migration retained after visibility writes.
   Downgrade allowed only on empty revision staging schema, refuses historical
   revisions to avoid reset/revival of prior quote tokens. No production
   schema downgrade/delete.

Skills: project `.clinerules` TDD and verification-before-completion,
clean-architecture and DDIA consistency/transaction guidance. Read root and
artflow AGENTS; no checkout of private production data.
