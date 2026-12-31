"""Finite canonical Seedream5 text adapter with immutable distinct product/wire IDs."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone

from api import neironych_image_adapter as transport
from api.neironych_nano2 import credential_scope

MODEL = "seedream/5-pro-text-to-image"
PROVIDER_MODEL = "seedream-5.0-pro"
REVISION = "canonical-seedream5-text-basic-1to1-v1"
QUALITY = "basic"


def canonical_payload(prompt):
    body = transport.build_seedream5_payload(prompt=prompt, image_urls=[], aspect_ratio="1:1", quality=QUALITY)
    if body.get("model") != PROVIDER_MODEL:
        raise ValueError("Seedream provider mapping changed")
    return {**body, "model": MODEL}


def _wire(payload):
    if payload != canonical_payload(payload.get("prompt")):
        raise ValueError("Canonical Seedream payload changed")
    return {**payload, "model": PROVIDER_MODEL}


def prepare(payload, request_id):
    body = json.dumps(_wire(payload), sort_keys=True, separators=(",", ":"))
    if len(body) > 131072:
        raise ValueError("Canonical Seedream snapshot too large")
    return {
        "version": 1,
        "request_id": request_id,
        "model_key": MODEL,
        "provider_model": PROVIDER_MODEL,
        "endpoint": "generations",
        "body_json": body,
        "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
        "credential_scope": credential_scope(),
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    }


def verify(claim):
    expected = prepare(claim.payload, claim.request_id)
    for key in ("version", "request_id", "model_key", "provider_model", "endpoint", "body_json", "body_sha256"):
        if expected[key] != claim.snapshot.get(key):
            raise ValueError("Canonical Seedream snapshot changed")
    if not hmac.compare_digest(expected["credential_scope"], str(claim.snapshot.get("credential_scope", ""))):
        raise ValueError("Canonical Seedream credential changed")


async def _read_original(claim):
    verify(claim)
    # The canonical outbox's claim committed the exact immutable body and key
    # before this invocation. Existing direct transport has no retry/fallback.
    # Use strict n=1, not the legacy helper which chooses a first image.
    urls = await transport._generate_images(
        json.loads(claim.snapshot["body_json"]), request_id=claim.request_id,
        subdir="seedream-5-pro", timeout_seconds=transport.settings.SEEDREAM_5_IMAGE_TIMEOUT_SECONDS,
    )
    if len(urls) != 1:
        raise ValueError("Canonical Seedream result count mismatch")
    return urls[0]


async def submit(claim):
    return await _read_original(claim)


async def observe(claim):
    verify(claim)
    state = await transport.fetch_nano_banana21_status(
        claim.request_id, expected_model=PROVIDER_MODEL, require_exact_receipt=True,
    )
    if state["status"] in {"failed", "cancelled"}:
        return "failed", None
    if state["status"] != "completed":
        # Missing, timeout, malformed or pending are not finality evidence.
        return "unknown", None
    if state.get("result_url"):
        return "done", await transport.mirror_verified_nano_banana21_result(state["result_url"])
    # Only an exact authenticated completed receipt permits cached response
    # lookup using the original idempotency key and bytes. A cache miss or
    # error is ambiguous; caller holds, never creates a new generation.
    return "done", await _read_original(claim)
