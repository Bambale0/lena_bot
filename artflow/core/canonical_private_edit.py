"""Reviewed NB2 multipart plan; no transport, client URLs or bytes in metadata."""
from __future__ import annotations

import hashlib
import json

PRIVATE_REFS_MARKER = "canonical_private_refs"
EDIT_REVISION = "canonical-nb2-private-edit-1k-1to1-receipt-v1"
MODEL = "nano-banana-2"
MIME_EXTENSIONS = {
    "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp",
    "image/gif": "gif", "image/bmp": "bmp",
}


def generation_has_private_refs(generation):
    """Only newly created canonical private reference rows trigger this guard."""
    try:
        payload = getattr(generation, "input_params", None)
        if isinstance(payload, str):
            payload = json.loads(payload)
    except (ValueError, TypeError):
        return False
    return isinstance(payload, dict) and PRIVATE_REFS_MARKER in payload


def ordered_descriptors(media):
    """Duplicate media IDs are distinct ordered multipart fields."""
    return [
        {"media_id": item["media_id"], "sha256": item["sha256"],
         "size_bytes": item["size_bytes"], "mime": item["mime"],
         "kind": item["kind"], "field": "image[]",
         "filename": f"ref-{index+1:02d}.{MIME_EXTENSIONS.get(item['mime'], 'img')}"}
        for index, item in enumerate(media)
    ]


def files_digest(refs):
    """Exact Neironych multipart descriptor algorithm (order significant)."""
    hasher = hashlib.sha256()
    for ref in refs:
        descriptor = json.dumps([
            ref["field"], ref["filename"], ref["mime"], ref["size_bytes"], ref["sha256"],
        ]).encode()
        hasher.update(len(descriptor).to_bytes(8, "big") + descriptor)
    return hasher.hexdigest()


def exact_multipart_snapshot(payload, refs, request_id):
    body_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    digest = files_digest(refs)
    return {
        "version": 2, "receipt_version": "v1", "request_id": request_id, "model_key": MODEL, "endpoint": "edits",
        "body_json": body_json, "files_digest": digest,
        "request_hash": hashlib.sha256(("images/edits\n" + body_json + digest + "\nprivate-edit-receipt:v1").encode()).hexdigest(),
        "refs": refs,
    }
