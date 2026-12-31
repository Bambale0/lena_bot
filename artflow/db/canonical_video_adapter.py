"""One direct HappyWan async POST, then authenticated exact-receipt GETs only."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import httpx

from api import public_files
from api.happywan_contract import HAPPYWAN_MODEL, build_happywan_payload
from api.neironych_seedance import (
    NeironychSeedanceClient,
    NeironychSeedanceError,
    NeironychSubmissionUnknown,
)
from api.wan30_neironych_transport import post_wan30_neironych
from api.wan30_settlement import probe_wan30_output_seconds
from core.config import settings


@dataclass(frozen=True)
class VideoOutcome:
    status: str
    durable_url: str | None = None
    billed_seconds: object = None
    provider_id: str | None = None


SETTINGS = {"resolution": "480p", "duration": 4, "aspect_ratio": "9:16", "generate_audio": False, "count": 1}
REVISION = "canonical-happywan-text-480p-4s-9to16-silent-v1"


def payload_for(prompt: str) -> dict:
    return build_happywan_payload({
        "model": HAPPYWAN_MODEL, "scenario": "text", "prompt": prompt,
        "resolution": "480p", "duration": 4, "aspect_ratio": "9:16", "generate_audio": False, "n": 1,
    })


def _body(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class NeironychHappyWan:
    def prepare(self, payload, request_id):
        if payload != payload_for(payload.get("prompt")):
            raise ValueError("Invalid canonical HappyWan payload")
        base = settings.NEIRONYCH_API_BASE_URL.rstrip("/")
        key = settings.NEIRONYCH_API_KEY
        if not base.startswith("https://") or not key.strip():
            raise ValueError("Canonical HappyWan credential unavailable")
        body = _body(payload)
        return {
            "version": 1, "model_key": HAPPYWAN_MODEL, "request_id": request_id,
            "endpoint": "videos/generations", "body_json": body,
            "body_sha256": hashlib.sha256(body.encode()).hexdigest(),
            "credential_scope": hashlib.sha256((base + "\0" + key).encode()).hexdigest(),
        }

    def _matches(self, claim):
        expected = self.prepare(claim.payload, claim.request_id)
        return all(expected[k] == claim.snapshot.get(k) for k in expected if k != "credential_scope") and hmac.compare_digest(
            expected["credential_scope"], str(claim.snapshot.get("credential_scope", ""))
        )

    def _http(self):
        return httpx.AsyncClient(
            base_url=settings.NEIRONYCH_API_BASE_URL,
            timeout=httpx.Timeout(settings.NEIRONYCH_HTTP_TIMEOUT_SECONDS, connect=15.0),
            follow_redirects=False,
        )

    async def submit(self, claim):
        if not self._matches(claim):
            return VideoOutcome("unknown")

        async def verify(idem, digest):
            if idem != claim.request_id or digest != claim.snapshot["body_sha256"] or not self._matches(claim):
                raise NeironychSubmissionUnknown(claim.request_id, claim.request_id)

        async with self._http() as http:
            client = NeironychSeedanceClient(settings.NEIRONYCH_API_KEY, settings.NEIRONYCH_API_BASE_URL, client=http)
            if HAPPYWAN_MODEL not in await client.list_models():
                # No paid call happened on this invocation. Do not retry or use another model.
                return VideoOutcome("failed")
            try:
                provider_id = await post_wan30_neironych(
                    client=http, api_key=settings.NEIRONYCH_API_KEY, payload=claim.payload,
                    idempotency_key=claim.request_id, client_request_id=claim.request_id, before_submit=verify,
                )
            except NeironychSubmissionUnknown:
                return VideoOutcome("unknown")
            except NeironychSeedanceError as exc:
                # The reviewed POST helper raises this only for definite admission
                # rejection; ambiguous transport/body failures become Unknown.
                if exc.status_code is None:
                    return VideoOutcome("unknown")
                return VideoOutcome("failed")
        return VideoOutcome("accepted", provider_id=provider_id)

    async def observe(self, claim):
        if not self._matches(claim):
            return VideoOutcome("unknown")
        async with self._http() as http:
            client = NeironychSeedanceClient(settings.NEIRONYCH_API_KEY, settings.NEIRONYCH_API_BASE_URL, client=http)
            auth = {"Authorization": f"Bearer {settings.NEIRONYCH_API_KEY}"}
            response = await http.get(f"/api/v1/generations/by-client-request-id/{claim.request_id}", headers=auth)
            if response.status_code != 200:
                return VideoOutcome("unknown")
            body = response.json()
            if not isinstance(body, dict):
                return VideoOutcome("unknown")
            provider_id = body.get("id")
            if (not isinstance(provider_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}", provider_id)
                    or (claim.snapshot.get("provider_id") is not None and claim.snapshot["provider_id"] != provider_id)
                    or body.get("client_request_id") != claim.request_id
                    or body.get("idempotency_key") != claim.request_id
                    or body.get("model_slug") != HAPPYWAN_MODEL
                    or body.get("mode") != "videos/generations"
                    or body.get("resolution") != "480p"
                    or type(body.get("duration_seconds")) is not int or body["duration_seconds"] != 4
                    or body.get("aspect_ratio") not in (None, "9:16")):
                return VideoOutcome("unknown")
            if body.get("status") in ("queued", "submitting", "processing", "running"):
                return VideoOutcome("accepted", provider_id=provider_id)
            if body.get("status") not in ("completed", "failed", "cancelled"):
                # timeout / reconciliation_required / unknown may complete later.
                return VideoOutcome("unknown", provider_id=provider_id)
            reply = await http.get(f"/v1/videos/{provider_id}", headers=auth)
            if reply.status_code != 200:
                return VideoOutcome("unknown")
            state = reply.json()
            if (not isinstance(state, dict) or state.get("request_id") != provider_id
                    or state.get("client_request_id") != claim.request_id):
                return VideoOutcome("unknown")
            if body["status"] in ("failed", "cancelled"):
                if state.get("status") == "failed" and body.get("actual_charge_rub") in (None, "0", "0.00"):
                    return VideoOutcome("failed", provider_id=provider_id)
                return VideoOutcome("unknown")
            if state.get("status") != "done":
                return VideoOutcome("unknown")
            usage = state.get("usage")
            if not isinstance(usage, dict) or "billed_seconds" not in usage:
                return VideoOutcome("unknown")
            billed = usage["billed_seconds"]
            # Supplier's actual billing is decimal text. Strictly reject all
            # malformed/float data before any file fetch; settled with frozen rate later.
            from core.happywan_billing import calculate_reserve, settle_reserve
            if not isinstance(billed, (str, int)) or isinstance(billed, bool) or Decimal(str(billed)) < 2:
                return VideoOutcome("unknown")
            settle_reserve(calculate_reserve(rate=1, output_seconds=4), provider_billed_seconds=billed)
            url = await self._download(client, provider_id, claim.request_id)
            return VideoOutcome("done", url, billed, provider_id)

    async def _download(self, client, provider_id, request_id):
        root = public_files.get_static_upload_directory().resolve()
        folder = root / "provider-results" / "canonical-video"
        folder.mkdir(parents=True, exist_ok=True)
        if folder.resolve() != folder:
            raise ValueError("Canonical video output path invalid")
        # Unique staging path per attempt; same filesystem atomic rename.
        fd, tmp = tempfile.mkstemp(prefix=request_id + "-", suffix=".mp4", dir=folder)
        os.close(fd)
        path = Path(tmp)
        try:
            await client.download_content_to(provider_id, path, max_bytes=settings.NEIRONYCH_MAX_VIDEO_BYTES)
            url = public_files.public_upload_url(path.relative_to(root).as_posix())
            await probe_wan30_output_seconds(url)
            with path.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
                os.fsync(handle.fileno())
            final = folder / (request_id + "-" + digest + ".mp4")
            os.replace(path, final)
            directory = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
            return public_files.public_upload_url(final.relative_to(root).as_posix())
        finally:
            path.unlink(missing_ok=True)
