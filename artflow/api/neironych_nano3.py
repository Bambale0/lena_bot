"""Shared durable native multi-image submission; never create a second paid task."""
from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from datetime import datetime, timezone
from typing import Awaitable, Callable

from api import neironych_image_adapter as transport
from api.image_errors import ImageReferenceUnavailable
from api.neironych_nano2 import credential_scope
from api.public_files import download_public_url, local_upload_path_from_url
from core.neironych_nano3_contract import CONTRACTS, MAX_REFERENCE_BYTES, MODEL, build_payload

SNAPSHOT_KEY = "neironych_nano3_submission"


def snapshot_key(model_key: str) -> str:
    if model_key not in CONTRACTS:
        raise ValueError("Unsupported native image model")
    # Keep historical Nano3 recovery records unchanged.
    return SNAPSHOT_KEY if model_key == MODEL else "neironych_multi_image_submission"



def snapshot(payload: dict, request_id: str) -> dict:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return {
        "version": 1, "request_id": str(uuid.UUID(request_id)), "model_key": payload["model"],
        "endpoint": "edits" if payload.get("images") else "generations",
        "body_json": body, "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
        "credential_scope": credential_scope(),
        "submitted_at": datetime.now(timezone.utc).isoformat(),
    }


async def validate_reference_bytes(refs: list[str], max_bytes: int = MAX_REFERENCE_BYTES) -> None:
    total = 0
    for ref in refs:
        try:
            local = local_upload_path_from_url(ref)
            if local is not None:
                if not local.is_file():
                    raise ValueError("Missing local reference")
                size = local.stat().st_size
            else:
                data, _ = await download_public_url(ref)
                size = len(data)
            if not size:
                raise ValueError("Empty reference")
            total += size
        except (ValueError, OSError) as exc:
            raise ImageReferenceUnavailable("Не удалось загрузить исходное фото. Загрузи его заново.") from exc
        if total > max_bytes:
            raise ImageReferenceUnavailable(f"Общий размер исходных фото не должен превышать {max_bytes // (1024 * 1024)} МБ.")


async def generate(
    *, prompt: str, image_urls: list[str] | None = None,
    aspect_ratio: str | None = None, quality: str | None = None, n: int = 1,
    request_id: str, before_submit: Callable[[str, dict], Awaitable[None]],
    model_key: str = MODEL,
) -> list[str]:
    payload = build_payload(prompt=prompt, image_urls=image_urls, aspect_ratio=aspect_ratio, quality=quality, n=n, model_key=model_key)
    rid = str(uuid.UUID(request_id))
    await validate_reference_bytes(image_urls or [], CONTRACTS[model_key].max_reference_bytes)
    await before_submit(rid, snapshot(payload, rid))
    return await transport._generate_images(payload, request_id=rid, subdir=model_key)


async def recover_completed(saved: dict, request_id: str, *, model_key: str = MODEL) -> list[str]:
    """Only call after authenticated status confirms the original request completed."""
    rid = str(uuid.UUID(request_id))
    if not isinstance(saved, dict) or saved.get("version") != 1 or saved.get("model_key") != model_key or saved.get("request_id") != rid:
        raise ValueError("Missing original image snapshot")
    body = saved.get("body_json")
    if not isinstance(body, str) or len(body) > 131072:
        raise ValueError("Invalid original image body")
    if not hmac.compare_digest(str(saved.get("body_sha256", "")), hashlib.sha256(body.encode()).hexdigest()):
        raise ValueError("Original image body changed")
    if not hmac.compare_digest(str(saved.get("credential_scope", "")), credential_scope()):
        raise ValueError("Original image credential scope changed")
    payload = json.loads(body)
    refs = [item["image_url"] for item in payload.get("images", [])]
    expected = build_payload(prompt=payload["prompt"], image_urls=refs, aspect_ratio=payload["aspect_ratio"],
                             quality=payload["resolution"], n=payload["n"], model_key=model_key)
    if payload != expected or saved.get("endpoint") != ("edits" if refs else "generations"):
        raise ValueError("Original image contract changed")
    return await transport._generate_images(payload, request_id=rid, subdir=model_key)
