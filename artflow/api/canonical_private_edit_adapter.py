"""One paid multipart dispatch; exact private charged receipt is GET-only recovery."""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import stat
import tempfile
import uuid
import warnings
from dataclasses import dataclass

import httpx
from PIL import Image

from api import public_files
from core.canonical_private_edit import MODEL, exact_multipart_snapshot
from db.canonical_generation_worker import Claim
from db.canonical_photo_registry import CONTRACTS

SHA = re.compile(r"[0-9a-f]{64}")
PATH = re.compile(r"/api/v1/media/([0-9a-f-]{36})/content")
RECEIPT_KEYS = {"generation_id", "client_request_id", "idempotency_key", "protocol", "model", "request_fingerprint", "status", "result"}


def _uuid(value):
    try:
        return isinstance(value, str) and str(uuid.UUID(value)) == value
    except (ValueError, TypeError):
        return False


@dataclass(frozen=True)
class PrivateEditObservation:
    status: str
    provider_generation_id: str | None = None
    proof: dict | None = None
    content: bytes | None = None
    durable_url: str | None = None


class PrivateEditProvider:
    def __init__(self, base_url, key, timeout, max_bytes, max_pixels):
        self.base_url, self.key = base_url, key
        self.timeout, self.max_bytes, self.max_pixels = timeout, max_bytes, max_pixels
        self.credential_scope = hashlib.sha256((base_url + "\0" + key).encode()).hexdigest()

    def _client(self):
        return httpx.AsyncClient(base_url=self.base_url, headers={"Authorization": "Bearer " + self.key},
                                 timeout=self.timeout, follow_redirects=False, trust_env=False)

    def _plan(self, claim):
        refs = claim.snapshot["refs"]
        expected = exact_multipart_snapshot(claim.payload, refs, claim.request_id)
        expected["credential_scope"] = self.credential_scope
        previous = claim.snapshot.get("provider_generation_id")
        if previous is not None:
            if not _uuid(previous):
                raise ValueError("Invalid prior receipt")
            expected["provider_generation_id"] = previous
        if (claim.snapshot != expected or not _uuid(claim.request_id) or not 1 <= len(refs) <= 3
                or claim.payload != CONTRACTS[MODEL].payload(claim.payload.get("prompt"))):
            raise ValueError("Private edit plan mismatch")
        return refs

    @staticmethod
    def _validate_files(refs, files):
        if len(files) != len(refs):
            raise ValueError("Private edit slots changed")
        for ref, (field, (name, file, mime)) in zip(refs, files, strict=True):
            if (field, name, mime) != (ref["field"], ref["filename"], ref["mime"]):
                raise ValueError("Private edit slot changed")
            digest, size = hashlib.sha256(), 0
            while chunk := file.read(65536):
                size += len(chunk)
                if size > ref["size_bytes"]:
                    raise ValueError("Private edit length changed")
                digest.update(chunk)
            if size != ref["size_bytes"] or digest.hexdigest() != ref["sha256"]:
                raise ValueError("Private edit bytes changed")
            file.seek(0)

    async def submit(self, claim, files):
        try:
            refs = self._plan(claim)
            await asyncio.to_thread(self._validate_files, refs, files)
        except (ValueError, OSError, TypeError, KeyError):
            return PrivateEditObservation("local_rejected")  # proven pre-submit only
        try:
            async with self._client() as client:
                # Never depend on HTTP response body or replay POST. Upstream
                # may complete after disconnect, so reconcile by original key.
                async with client.stream("POST", "/v1/images/edits", data=claim.payload, files=files,
                                         headers={"Idempotency-Key": claim.request_id, "X-Client-Request-Id": claim.request_id,
                                                  "X-Private-Edit-Receipt": "v1", "X-Submission-Receipt": "v1"}):
                    pass
        except httpx.HTTPError:
            pass
        return await self.observe(claim)

    def _receipt(self, claim, value):
        if (not isinstance(value, dict) or set(value) != RECEIPT_KEYS or not _uuid(value["generation_id"])
                or value["client_request_id"] != claim.request_id or value["idempotency_key"] != claim.request_id
                or value["protocol"] != "images/edits" or value["model"] != MODEL
                or value["request_fingerprint"] != claim.snapshot["request_hash"]
                or claim.snapshot.get("provider_generation_id", value["generation_id"]) != value["generation_id"]):
            raise ValueError("Private edit receipt mismatch")
        return value["generation_id"]

    def _result(self, result):
        if not isinstance(result, dict) or set(result) != {"content_path", "sha256", "size_bytes", "mime"}:
            raise ValueError("Invalid result receipt")
        match = PATH.fullmatch(result["content_path"]) if isinstance(result["content_path"], str) else None
        if (not match or not _uuid(match[1]) or not isinstance(result["sha256"], str) or not SHA.fullmatch(result["sha256"])
                or type(result["size_bytes"]) is not int or not 0 < result["size_bytes"] <= self.max_bytes
                or not isinstance(result["mime"], str) or not re.fullmatch(r"(?:image/[a-z0-9.+-]+|application/octet-stream)", result["mime"])):
            raise ValueError("Invalid protected result")
        return result

    def _verified_bytes(self, data, result):
        if len(data) != result["size_bytes"] or hashlib.sha256(data).hexdigest() != result["sha256"]:
            raise ValueError("Protected image bytes mismatch")
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as im:
                if not 0 < im.width * im.height <= self.max_pixels:
                    raise ValueError("Unsafe image dimensions")
                mime = Image.MIME.get(im.format, "application/octet-stream")
                if mime == "image/x-ms-bmp":
                    mime = "image/bmp"
                if mime != result["mime"]:
                    raise ValueError("Protected image MIME mismatch")
                im.verify()
            with Image.open(io.BytesIO(data)) as im:
                im.load()
        return data

    async def observe(self, claim):
        gid = None
        try:
            self._plan(claim)
            async with self._client() as client:
                async with client.stream("GET", f"/api/v1/generations/by-client-request-id/{claim.request_id}/private-edit-receipt",
                                         headers={"Accept-Encoding": "identity"}) as response:
                    if response.status_code != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        return PrivateEditObservation("unknown")
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > 16384:
                            return PrivateEditObservation("unknown")
                    value = json.loads(data)
                gid = self._receipt(claim, value)
                if value["status"] == "failed" and value["result"] is None:
                    return PrivateEditObservation("failed", gid, value)
                if value["status"] != "completed":
                    return PrivateEditObservation("unknown", gid)
                result = self._result(value["result"])
                async with client.stream("GET", result["content_path"], headers={"Accept-Encoding": "identity"}) as response:
                    if (response.status_code != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity"
                            or response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != result["mime"]
                            or response.headers.get("Content-Length", str(result["size_bytes"])) != str(result["size_bytes"])):
                        return PrivateEditObservation("unknown", gid)
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        data.extend(chunk)
                        if len(data) > result["size_bytes"]:
                            return PrivateEditObservation("unknown", gid)
                content = await asyncio.to_thread(self._verified_bytes, bytes(data), result)
                return PrivateEditObservation("done", gid, value, content)
        except (ValueError, TypeError, KeyError, OSError, httpx.HTTPError, Image.DecompressionBombError, Image.DecompressionBombWarning):
            return PrivateEditObservation("unknown", gid)

    def promote(self, claim: Claim, observation: PrivateEditObservation):
        """Called exclusively under locked terminal DB transaction, no provider I/O."""
        if self._receipt(claim, observation.proof) != observation.provider_generation_id or observation.proof["status"] != "completed":
            raise ValueError("Unproven private edit result")
        result = self._result(observation.proof["result"])
        data = self._verified_bytes(observation.content, result)
        ext = {"image/png":"png", "image/jpeg":"jpg", "image/webp":"webp", "image/gif":"gif", "image/bmp":"bmp"}.get(result["mime"], "img")
        relative = f"generated/canonical-private-edit/{claim.request_id}/{result['sha256']}.{ext}"
        root = public_files.UPLOAD_ROOT.resolve(strict=True)
        path = root / relative
        if path.parent.resolve() != path.parent:
            raise ValueError("Unsafe result path")
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.parent.resolve(strict=True) != path.parent:
            raise ValueError("Unsafe result path")
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
                file.flush()
                os.fchmod(file.fileno(), 0o644)
                os.fsync(file.fileno())
            try:
                os.link(tmp, path, follow_symlinks=False)
            except FileExistsError:
                existing_fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                with os.fdopen(existing_fd, "rb") as existing:
                    info = os.fstat(existing.fileno())
                    if not stat.S_ISREG(info.st_mode) or info.st_size != len(data) or existing.read(len(data)+1) != data:
                        raise ValueError("Immutable result conflict") from None
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            os.unlink(tmp)
        return public_files.public_upload_url(relative)
