"""Finite GPT direct text contracts with provider bill proof and hidden candidate bytes."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import re
import uuid
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

import httpx

from api import neironych_gpt_image as gpt
from api import neironych_image_adapter as transport
from api import public_files
from core import canonical_gpt_storage as storage
from core.config import settings

GPT2 = "gpt-image-2-text-to-image"
SUNBURST = "gpt-image-2.5-sunburst"
MODELS = {GPT2: "gpt-image-2", SUNBURST: "gpt-image-2.5-sunburst"}
REVISIONS = {GPT2: "canonical-gpt2-text-2k-1to1-v1", SUNBURST: "canonical-gpt25-sunburst-text-2k-1to1-v1"}
QUALITY = "2K"


@dataclass(frozen=True)
class GPTOutcome:
    status: str
    durable_url: str | None = None
    candidate: dict | None = None
    provider_id: str | None = None
    charge_receipt: dict | None = None


def canonical_payload(model, prompt):
    body = gpt.build_payload(model_key=model, prompt=prompt, image_urls=[], aspect_ratio="1:1", quality=QUALITY)
    if body.get("model") != MODELS[model] or body.get("size") != "2048x2048" or body.get("quality") != "medium":
        raise ValueError("GPT provider contract changed")
    return {**body, "model": model}


def _wire(payload):
    model = payload.get("model")
    if model not in MODELS or payload != canonical_payload(model, payload.get("prompt")):
        raise ValueError("Canonical GPT payload changed")
    return {**payload, "model": MODELS[model]}


def _immutable(payload, request_id):
    model = payload["model"]
    wire = _wire(payload)
    if str(uuid.UUID(request_id)) != request_id:
        raise ValueError("Invalid canonical GPT request")
    return {**gpt.snapshot(wire, request_id, model_key=model), "provider_model": MODELS[model]}


def prepare(payload, request_id):
    storage.private_root()
    snapshot = _immutable(payload, request_id)
    if len(snapshot["body_json"]) > 131072:
        raise ValueError("GPT snapshot too large")
    return {**snapshot, "candidate_slot": str(uuid.uuid4())}


def verify(claim):
    expected = _immutable(claim.payload, claim.request_id)
    for key in ("version", "request_id", "model_key", "provider_model", "endpoint", "body_json", "body_sha256"):
        if expected[key] != claim.snapshot.get(key):
            raise ValueError("Canonical GPT snapshot changed")
    if not hmac.compare_digest(expected["credential_scope"], str(claim.snapshot.get("credential_scope", ""))):
        raise ValueError("Canonical GPT credential changed")
    slot = claim.snapshot.get("candidate_slot")
    if not isinstance(slot, str) or str(uuid.UUID(slot)) != slot or uuid.UUID(slot).version != 4:
        raise ValueError("Invalid GPT candidate slot")
    return slot


def _amount(value):
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ValueError("Invalid supplier amount")
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Invalid supplier amount") from exc
    if not result.is_finite() or result < 0:
        raise ValueError("Invalid supplier amount")
    return result


def valid_proof(proof):
    if not isinstance(proof, dict) or set(proof) != {"reserve_tier", "partner_price_rub", "actual_charge_rub"} or proof["reserve_tier"] not in ("1K", "2K", "4K"):
        return False
    try:
        return 0 < _amount(proof["actual_charge_rub"]) <= _amount(proof["partner_price_rub"])
    except ValueError:
        return False


async def receipt(claim):
    verify(claim)
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as http:
        response = await http.get(
            f"{transport._https_base_url()}/api/v1/generations/by-client-request-id/{claim.request_id}",
            headers={"Authorization": f"Bearer {settings.NEIRONYCH_API_KEY.strip()}"},
        )
    if response.status_code != 200:
        return "unknown", None, None, None
    body = response.json()
    if not isinstance(body, dict):
        return "unknown", None, None, None
    provider_id = body.get("id")
    tier = body.get("resolution")
    if (not isinstance(provider_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", provider_id)
            or (claim.snapshot.get("provider_id") and claim.snapshot["provider_id"] != provider_id)
            or body.get("client_request_id") != claim.request_id or body.get("idempotency_key") != claim.request_id
            or body.get("model_slug") != claim.snapshot["provider_model"] or body.get("mode") != "images/generations"
            or tier not in ("1K", "2K", "4K") or body.get("aspect_ratio") not in (None, "1:1")):
        return "unknown", None, None, None
    status = body.get("status")
    # The receipt tier is maximum reserved provider price/cost, not requested
    # 2048x2048. Actual invoice proves settlement; missing/waived/pending cannot
    # be distinguished on current public receipt and therefore remain held.
    raw_actual = body.get("actual_charge_rub")
    if status in ("failed", "cancelled") and (raw_actual is None or _amount(raw_actual) == 0):
        return "failed", provider_id, None, None
    if status != "completed" or raw_actual is None:
        return "unknown", provider_id, None, None
    reserve = _amount(body.get("partner_price_rub"))
    actual = _amount(raw_actual)
    if not 0 < actual <= reserve:
        return "unknown", provider_id, None, None
    urls = body.get("result_urls") or []
    url = body.get("result_url")
    if not isinstance(urls, list) or len(urls) > 1 or (url and urls and url != urls[0]):
        return "unknown", provider_id, None, None
    url = url or (urls[0] if urls else None)
    if url is not None:
        if not isinstance(url, str):
            return "unknown", provider_id, None, None
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            return "unknown", provider_id, None, None
    return "done", provider_id, {"reserve_tier": tier, "partner_price_rub": str(reserve), "actual_charge_rub": str(actual)}, url


async def _original_candidate(claim):
    slot = verify(claim)
    candidate = None

    def persist(data):
        nonlocal candidate
        saved = claim.snapshot.get("candidate")
        expected = {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
        if saved and saved != expected:
            raise ValueError("Recovered GPT bytes differ from original candidate")
        candidate = storage.store_candidate(slot, data)
        return candidate["sha256"]

    result = await transport._generate_images(
        json.loads(claim.snapshot["body_json"]), request_id=claim.request_id,
        subdir="canonical-gpt", timeout_seconds=settings.GPT_IMAGE_TIMEOUT_SECONDS,
        persist_image=persist,
    )
    if not candidate or result != [candidate["sha256"]]:
        raise ValueError("Canonical GPT response count mismatch")
    return candidate


def _ready(candidate, provider_id, proof):
    # The canonical settlement transaction validates the current outbox slot
    # and candidate binding before any promotion into public result storage.
    return GPTOutcome("done", candidate=candidate, provider_id=provider_id, charge_receipt=proof)


async def submit(claim):
    verify(claim)
    try:
        candidate = await _original_candidate(claim)
    except transport.NeironychImageRejected:
        return GPTOutcome("failed")
    # Valid bytes from POST are not enough to settle GPT supplier usage.
    try:
        state, provider_id, proof, _ = await receipt(claim)
    except (ValueError, httpx.RequestError):
        return GPTOutcome("unknown", candidate=candidate)
    if state != "done":
        # Conflicting failure with valid bytes is not refund evidence.
        return GPTOutcome("unknown", candidate=candidate, provider_id=provider_id)
    return _ready(candidate, provider_id, proof)


async def observe(claim):
    verify(claim)
    state, provider_id, proof, result_url = await receipt(claim)
    saved = claim.snapshot.get("candidate")
    if state == "failed" and saved:
        return GPTOutcome("unknown", provider_id=provider_id)
    if state != "done":
        return GPTOutcome(state, provider_id=provider_id)
    if saved:
        try:
            storage.read_candidate(verify(claim), saved)
            return _ready(saved, provider_id, proof)
        except (ValueError, OSError, KeyError, TypeError):
            pass
    if result_url:
        try:
            data, _ = await public_files.download_public_url(result_url)
            if not data or len(data) > settings.NEIRONYCH_IMAGE_MAX_BYTES:
                raise ValueError("Invalid reconciled GPT result")
            await asyncio.to_thread(transport._verified_image_bytes, data)
            expected = {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
            if saved and saved != expected:
                raise ValueError("Reconciled GPT URL bytes differ from original candidate")
            candidate = storage.store_candidate(verify(claim), data)
            if not saved or candidate == saved:
                return _ready(candidate, provider_id, proof)
        except (ValueError, OSError, httpx.RequestError):
            pass
    # Only verified completed charge receipt permits same original cache query.
    # A missing/damaged candidate may recover *only* its original content hash.
    candidate = await _original_candidate(claim)
    if saved and candidate != saved:
        return GPTOutcome("unknown", provider_id=provider_id)
    return _ready(candidate, provider_id, proof)
