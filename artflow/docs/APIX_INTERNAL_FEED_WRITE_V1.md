# Canonical linked MAX feed write contract

Independent default-OFF `APIX_CANONICAL_FEED_WRITE_ENABLED` plus identity gate.
Do not enable on an existing deployment until all legacy engagement writers
share the same locking protocol and 067 has passed an isolated schema rehearsal.
No feed writes are registered when startup flags are off.

Same HMAC, nonce, rate budget and linked MAX identity as the v1 identity API.
Only the exact PUT routes accept nonempty signed JSON (1 KiB max); duplicate,
unknown, non-strict types fail closed. No owner/viewer is accepted in a body.
Actor subject is resolved to the linked canonical account in the transaction.

| Method | Path after /internal/v1/feed | Request | Response |
|---|---|---|---|
| GET | /{id}/publication | empty | id, published, revision (owner-only) |
| PUT | /{id}/publication | published:bool, expected_revision:int | id, published, revision |
| GET | /{id}/like | empty | id, liked, likes_count (linked viewer only) |
| PUT | /{id}/like | liked:bool | id, liked, likes_count |
| POST | /{id}/share | empty or {} | id, shares_count |
| GET | /{id}/revision | empty | id, revision (public ready only) |

IDs are canonical generations.id. Errors return detail.code: not_found,
forbidden, invalid_body, feed_revision_conflict or standard identity auth/rate
codes. Retransmission needs a fresh HMAC nonce; desired state is idempotent.
A stale opposite publication state returns conflict if the desired publication
also passes eligibility. Publication true additionally re-validates local result
media under the locked owner row with the same approved media validator as the
works card. External, missing, or invalid local media returns forbidden and
does not change revision; withdrawing is permitted even if media disappeared. Existing publications'
initial revision is 0; a real visibility change advances it by 1. Unpublishing
revokes future common revision validation and existing native HappyWan repeat
grant; media retained; no cancellation or monetary write. Like requires public
ready; share is distinct-account count only. Share URL is intentionally omitted:
no verified separate bot identity config established here. No external post.
No trend API, raw prompt/refs, public media copying, generation admission, or
royalty settlement in this slice. Repeat/admission must verify the public
revision transactionally with full recipe, source, lineage and grant checks.
