# HappyWan from an owned photo in APIX Mini App
Separate from #417 Telegram release. No feature or pricing flags changed.

Existing Studio `from_generation` belongs to a curated trend recipe and requires
the same HappyWan model and generation owner. Its `repeat` argument also loads a
HappyWan recipe, not an ordinary photo. Neither should be widened.

Native POST on the Mini App's authenticated model namespace accepts a positive
result ID plus the current account and a fingerprint of the displayed media as
assertions (not authorization or asset selection). It never accepts a URL,
filename, or arbitrary asset handle. Fetch exact completed image result with owner predicate, obtain
a single sanctioned canonical image path, verify it points to an existing trusted
local-store regular file (no symlinks, no other mounts, bounded reads), validate and
copy into the existing owner-bound HappyWan upload namespace, with an immutable
secret-derived key scoped to owner, result, and content so retries do not duplicate
files. Return only
that owned new asset descriptor. Missing, foreign, inaccessible, and remote-only
results produce a generic unavailable response; the latter can still be uploaded
manually. Use the existing image dimensions/size bounds. Multi-result or contradictory
media fail closed rather than choosing an unnoticed photograph. No submit, quote, wallet, share, legacy URL importer, external
redirect, or storage exposure. Closed HappyWan cannot perform the import.

Mini App: use the owned result ID in existing authenticated app client; present
separate HappyWan action while preserving existing animation. Submit an import on
explicit click only; on asynchronous completion recheck latest actor and exact
selected result, never overwrite a dirty unrelated draft. Place returned asset
in a new native reference draft and send no quote/job until separate actions.
Existing dedicated Studio picker remains available when scope is unavailable.

Fixture acceptance: owner-local image -> one owned upload -> reference mode; busy
draft no replacement; cancelled/switched owner or result ignores late response;
disabled model, pending/non-image, foreign/result absent, symlink, remote URL,
unsupported bytes and oversize -> no writes/provider/wallet; private/auth checks
and output-only generic errors; Chromium synthetic route asserts no import or
quote before click and no paid request even after import. Legacy picker unchanged.

The imported material is an opaque, unlisted URL in the existing upload
namespace, not an authenticated file download. It never publishes to Feed.
Regular HappyWan quote and admission must still validate asset ownership.
