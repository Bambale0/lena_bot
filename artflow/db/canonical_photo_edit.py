"""Private NB2 edit quote/ownership proof; no provider network transport."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass

from core.canonical_media_storage import MediaError
from core.canonical_private_edit import EDIT_REVISION, MODEL, ordered_descriptors
from db.canonical_generation import AdmissionError, _gate, _hash, _linked_owner, quote_in
from db.canonical_media import MediaRuntime, resolve_owned_refs_in


@dataclass(frozen=True)
class EditStorage:
    media_runtime: MediaRuntime
    max_total_ref_bytes: int

    def __post_init__(self):
        if type(self.max_total_ref_bytes) is not int or self.max_total_ref_bytes <= 0:
            raise ValueError("Explicit edit byte budget required")


async def verify_refs_in(session, storage, *, subject, user_id, media_ids):
    if not isinstance(media_ids, list) or not 1 <= len(media_ids) <= 3:
        raise AdmissionError("Private references unavailable")
    try:
        rows = await resolve_owned_refs_in(session, subject=subject, media_ids=media_ids, max_items=3)
        if any(row["kind"] != "image" for row in rows) or sum(row["size_bytes"] for row in rows) > storage.max_total_ref_bytes:
            raise MediaError("invalid_body")
        # No client URL, no filesystem path in quote/DTO. Actual byte hash
        # and length rechecked on private owner storage before any reserve.
        for row in rows:
            file = await asyncio.to_thread(storage.media_runtime.storage.open_verified,
                                           user_id, row["sha256"], row["size_bytes"])
            file.close()
        return ordered_descriptors(rows)
    except MediaError:
        raise AdmissionError("Private references unavailable") from None


async def quote_edit_in(session, storage, *, subject, prompt, media_ids, enabled=False):
    _gate(session, enabled)
    _, user = await _linked_owner(session, subject)
    refs = await verify_refs_in(session, storage, subject=subject, user_id=user.id, media_ids=media_ids)
    quote = await quote_in(session, subject=subject, prompt=prompt, model=MODEL, enabled=True)
    quote.payload = {
        **quote.payload, "revision": EDIT_REVISION, "refs": refs,
        "private_edit": {"subject": subject},
    }
    quote.payload_hash = _hash(quote.payload)
    await session.flush()
    return quote


async def validate_edit_quote(session, storage, quote, *, subject, user_id):
    if (quote.payload.get("private_edit") != {"subject": subject}
            or quote.payload.get("revision") != EDIT_REVISION
            or quote.payload.get("provider") != "neironych"):
        raise AdmissionError("Private references unavailable")
    refs = quote.payload.get("refs")
    if not isinstance(refs, list) or not all(isinstance(ref, dict) for ref in refs):
        raise AdmissionError("Private references unavailable")
    current = await verify_refs_in(
        session, storage, subject=subject, user_id=user_id, media_ids=[ref.get("media_id") for ref in refs],
    )
    if current != refs:
        raise AdmissionError("Private references unavailable")
