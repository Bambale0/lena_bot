# Canonical private media — photo-only synthetic foundation

Design approved: exact #470 56671574 base, stage 071 after 070_canonical_video_precision
once exact HappyWan branch is ready. No main/live storage/paid calls. Existing TG
public_files upload returns URL without durable ownership; do not reuse. Existing
MAX owner-scoped export_streamed_in verified original bytes is producer seam.
Private injected filesystem storage, PostgreSQL owner/identity-bound upload and
opaque dedup object receipts, chunk hash signed before streaming; current text-only
quote schemas unchanged. File format decode only for safe image type and resource
limits, no encoding, no public/static mapping; video/audio future. Detailed contract,
test plan and rollout gate in APIX_INTERNAL_MEDIA_V1.md.

Final stack parent #471 exact 34b1a4f4451d7abd8e5e617d7472749ec5a7165a,
tree 8190dc67756a1cf5f95a46826630d83e62d8f6f7. Exact head 071, no other
schema/precision or identity changes. All flags default OFF. Full Ruff clean.
Actual local PostgreSQL/ASGI/HappyWan/identity+chain suite 14 passed,
additional final media+chain suite 6 passed (overlap); all original valid
JPEG/PNG/WebP/GIF/BMP bytes verified. Final 128 KiB streamed part proves
request path bypasses 64 KiB JSON signer and uses signed digest. Test same
receipt lost response, concurrent idempotent commit, re-link and banned
actor, integrity/hash/length failure, full digest mismatch, malformed
media kind/MIME, quota/expiry, no-follow symlink, crash after object before
DB, no cross-owner dedup, exact ordered duplicate slots. Nginx narrowly
bounded regex static contract verified; actual syntax test runs in CI with
official Docker image (not available locally).
