# Canonical private photo media — signed pilot, original bytes

Design approved for synthetic photo-only first slice. Feature defaults OFF:
APIX_INTERNAL_LINK_ENABLED and APIX_CANONICAL_MEDIA_ENABLED, explicit
APIX_CANONICAL_MEDIA_MAX_SUBJECTS. get_media_runtime returns None by default;
no live volume/object backend, no real uploads, provider or payment wiring.
A dedicated mode-0700 private directory outside static publication roots is
mandatory. Configured operational storage limits / per-owner and global active
quota / disk reserve, chunk <=2 MiB, bounded chunk count and short ticket TTL.
No provider format restrictions at upload; safe decoder confirms image type,
dimensions and decode under configured pixel safety bound. Original media bytes
preserved, no re-encoding. Video/audio and reviewed provider reference admission
remain separate; existing 4 text-only quotes still reject reference fields.

## Signed JSON control (same existing HMAC and nonce, 1 KiB)

- POST /internal/v1/media/uploads
  {request_key:16..128 ASCII token, kind:"image", mime:image/* or application/octet-stream,
  size_bytes:positive int, sha256:64 lower hex}.
  Response {upload_id:UUID,state:"active",chunk_bytes:int,size_bytes:int,
  expires_at:ISO,received:[{index:int,sha256:string}]}.
- GET /internal/v1/media/uploads/{upload_id}: same active DTO or completed receipt.
- POST /internal/v1/media/uploads/{upload_id}/commit (empty or {}):
  {upload_id,state:"complete",media:{media_id:opaque UUID,kind,mime,size_bytes,
  sha256,width,height}}.
- GET /internal/v1/media/{media_id}: same media metadata. GET .../download:
  verified original image bytes with actual MIME, Content-Length,
  private/no-store, nosniff.

Ticket owner and identity are bound server-side; unique identity+request key,
same metadata retries return same ticket/receipt. Conflict if same key differs.
Expired tickets do not reopen. Different owner has separate opaque object
even same digest. Same owner and digest dedup one physical stored object and UUID.
No paths, raw URLs, filenames, account ID, provider or secrets in responses.

## Raw chunk transport

PUT /internal/v1/media/uploads/{lowercase UUID}/chunks/{index 0..255}.
Exact Content-Length for ticket's configured part, no transfer encoding or
compression; X-APIX-Body-SHA256 lower hex. Existing canonical HMAC frame last line
is this declared digest; server verifies timestamp, fresh nonce, key/actor/gate
before any storage or body read, then verifies actual streamed bytes' SHA and
length. Body not passed through JSON signer. Auth nonce consumed before upload;
retry semantic request with fresh signed nonce. Streaming only to exclusive
private temp, no DB lock during network read. Recheck owner/identity, TTL, slot
size under lock before attach; duplicate same chunk is idempotent, wrong
digest/length/index/conflict rejected. Bounded timeout. Exact Nginx ingress
regex only for chunks: 2m, no request buffering, gzip/access logging off;
all other internal JSON remains 1k, generation 64k.

Commit requires complete ordered chunks, validates each digest and exact total
size/SHA, safe image decode, fsync and atomic no-replace object publishing
before DB receipt. Metadata and object association transaction; crash after
object before DB commit leaves private orphan reusable only by same owner+
digest after verification. Repeat commit returns same verified receipt.
After durable commit only exact temporary chunk bytes discarded; no object
delete or scheduled cleanup. Expired staging/orphan cleanup is a separate
bounded reviewed task; tests use temporary fixture teardown. Signed downloads
re-hash bytes before streaming; already accepted streams not retrospectively
revocable. No cross-owner dedup info or arbitrary URL fetch.

Future reviewed model variant will accept ordered opaque media_ids; internal
resolve_owned_refs_in verifies linked owner and preserves duplicate slot order.
Quote/admission freeze and recheck media IDs/digest/kind, worker only authorized
provider upload transport from private bytes; existing text-only contracts
unchanged. No migration of existing public media or MAX local data.

Error detail.code: not_found/unauthorized, upload_conflict, upload_expired,
invalid_body, invalid_media, media_integrity_failed, upload_timeout,
storage_quota, storage_unavailable/canonical_media_unavailable, standard
rate_limited/request_conflict. 071 additive metadata after 070; no destructive
downgrade after evidence, operational rollback flag OFF and retain storage.
