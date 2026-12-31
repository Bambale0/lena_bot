"""Signed chunk ingress against synthetic PostgreSQL and temporary originals."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib
import io
import json
import os
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image, PngImagePlugin
from pydantic import SecretStr
from sqlalchemy import func, select, text, update
from test_canonical_nb2_admission import pg  # noqa: F401
from test_internal_identity import SECRET, headers

from api import internal_identity, internal_media
from core.canonical_media_storage import MediaError, PrivatePhotoStorage
from db.canonical_media import MediaRuntime, commit_in, resolve_owned_refs_in
from db.canonical_media_models import CanonicalMediaObject, CanonicalMediaUpload
from db.models import User
from db.session import get_session


@pytest.fixture(autouse=True)
def require_ephemeral_db():
    dsn = os.environ.get("TEST_RECONCILIATION_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Requires isolated PostgreSQL")
    parsed = urlsplit(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.path not in {"/fixture", "/apix_session_migration_test"}:
        pytest.fail("Media tests require dedicated loopback DB")


def photo(fmt="PNG", color="red"):
    stream = io.BytesIO()
    image = Image.new("RGB", (20, 20), color)
    if fmt == "PNG":
        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("fixture", "x"*512)
        image.save(stream, format=fmt, pnginfo=metadata)
    else:
        image.save(stream, format=fmt)
    return stream.getvalue()


def sha(data):
    return hashlib.sha256(data).hexdigest()


def manifest(data, request_key=None, mime="image/png"):
    return {"request_key": request_key or uuid4().hex, "size_bytes": len(data),
            "sha256": sha(data), "kind": "image", "mime": mime}


def chunk_headers(path, data, *, actor=101, digest=None, length=None, nonce=None):
    digest = digest or sha(data)
    timestamp, nonce = str(int(time.time())), nonce or uuid4().hex
    signed = internal_identity.signing_bytes_digest("PUT", path, "sandbox", str(actor), timestamp, nonce, digest)
    return {"X-APIX-Key-Id": "sandbox", "X-APIX-Actor": str(actor), "X-APIX-Timestamp": timestamp,
            "X-APIX-Nonce": nonce, "X-APIX-Signature": hmac.new(SECRET, signed, hashlib.sha256).hexdigest(),
            "X-APIX-Body-SHA256": digest, "Content-Length": str(len(data) if length is None else length)}


@pytest.mark.asyncio
async def test_signed_private_original_upload_commit_and_ownership(pg, monkeypatch, tmp_path):  # noqa: F811
    async with pg.begin() as s:
        conn = await s.connection()
        for table in ("canonical_media_chunks", "canonical_media_uploads", "canonical_media_objects"):
            await conn.execute(text(f"DROP TABLE IF EXISTS {table}"))
        migration = importlib.import_module("db.migrations.versions.071_canonical_private_media")

        def upgrade(sync):
            with Operations.context(MigrationContext.configure(sync)):
                migration.upgrade()
                importlib.import_module("db.migrations.versions.073_canonical_private_av").upgrade()

        await conn.run_sync(upgrade)
        owner = await s.scalar(select(User).where(User.tg_id == 1))
        other = await s.scalar(select(User).where(User.tg_id == 2))
        owner_id, other_id = owner.id, other.id

    settings = internal_identity.settings
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_ENABLED", False)
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_MAX_SUBJECTS", [101, 102, 999])
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    runtime = MediaRuntime(PrivatePhotoStorage(private, max_pixels=1000000, min_free_bytes=0),
                           chunk_bytes=256, max_object_bytes=16384, max_active_owner=10,
                           max_active_global=20, max_reserved_bytes=100000,
                           max_owner_bytes=50000, ttl_seconds=900, chunk_timeout_seconds=30)
    app = FastAPI()
    app.include_router(internal_media.router)

    async def get_test_session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = get_test_session
    root = "/internal/v1/media"
    data = photo()
    spec = manifest(data)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test.example") as client:
        async def small(method, path, value=None, actor=101):
            body = json.dumps(value).encode() if value is not None else b""
            # Shared signer intentionally rejects first-minute rate bucket
            # insertion races. Retry the identical semantic request with a
            # fresh nonce, never reuse the rejected nonce.
            for _ in range(3):
                response = await client.request(method, path, content=body, headers=headers(method, path, actor=actor, body=body))
                if response.status_code != 409 or response.json().get("detail", {}).get("code") != "request_conflict":
                    return response
            return response

        async def chunk(upload_id, index, value, **kw):
            path = f"{root}/uploads/{upload_id}/chunks/{index}"
            return await client.put(path, content=value, headers=chunk_headers(path, value, **kw))

        async def transfer(value, info, actor=101):
            started = await small("POST", root+"/uploads", info, actor)
            assert started.status_code == 201, started.text
            upload_id = started.json()["upload_id"]
            for index in range((len(value)+255)//256):
                part = value[index*256:(index+1)*256]
                response = await chunk(upload_id, index, part, actor=actor)
                assert response.status_code == 200, response.text
            return upload_id

        assert (await small("POST", root+"/uploads", spec)).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_ENABLED", True)
        assert (await small("POST", root+"/uploads", spec)).status_code == 503
        app.dependency_overrides[internal_media.get_media_runtime] = lambda: runtime
        assert (await small("POST", root+"/uploads", spec, actor=999)).status_code == 404
        malformed = {**spec, "source_url": "https://not-allowed.invalid/"}
        assert (await small("POST", root+"/uploads", malformed)).status_code == 422
        starts = await asyncio.gather(*[small("POST", root+"/uploads", spec) for _ in range(3)])
        assert all(r.status_code == 201 for r in starts)
        assert len({r.json()["upload_id"] for r in starts}) == 1
        upload_id = starts[0].json()["upload_id"]
        assert (await small("POST", root+"/uploads", {**spec, "sha256": "0"*64})).status_code == 409
        assert (await small("GET", root+f"/uploads/{upload_id}", actor=102)).status_code == 404
        first = data[:256]
        assert (await chunk(upload_id, 0, first, actor=102)).status_code == 404
        assert (await chunk(upload_id, 0, first[:-1], length=256)).status_code == 422
        assert (await chunk(upload_id, 0, first, digest="0"*64)).status_code == 422
        assert (await chunk(upload_id, 9, first)).status_code == 422
        path = f"{root}/uploads/{upload_id}/chunks/0"
        consumed = False

        async def untrusted_body():
            nonlocal consumed
            consumed = True
            yield first

        invalid_signature = {**chunk_headers(path, first), "X-APIX-Signature": "0"*64}
        assert (await client.put(path, content=untrusted_body(), headers=invalid_signature)).status_code == 401
        assert consumed is False
        compressed = {**chunk_headers(path, first), "Content-Encoding": "gzip"}
        assert (await client.put(path, content=first, headers=compressed)).status_code == 422
        nonce = uuid4().hex
        assert (await chunk(upload_id, 0, first, nonce=nonce)).status_code == 200
        assert (await chunk(upload_id, 0, first, nonce=nonce)).status_code == 409
        assert (await chunk(upload_id, 0, first)).status_code == 200
        assert (await chunk(upload_id, 0, b"x"*256)).status_code == 409
        assert (await small("POST", root+f"/uploads/{upload_id}/commit")).status_code == 409
        for index in range(1, (len(data)+255)//256):
            assert (await chunk(upload_id, index, data[index*256:(index+1)*256])).status_code == 200

        # Simulated crash after atomic object write, before DB receipt commit.
        with pytest.raises(RuntimeError, match="simulated"):
            async with pg.begin() as s:
                await commit_in(s, runtime, subject=101, upload_id=upload_id)
                raise RuntimeError("simulated crash")
        async with pg() as s:
            assert await s.scalar(select(func.count()).select_from(CanonicalMediaObject)) == 0
        assert len(list((private/"objects"/str(owner_id)).iterdir())) == 1
        commits = await asyncio.gather(*[small("POST", root+f"/uploads/{upload_id}/commit") for _ in range(3)])
        assert all(r.status_code == 200 for r in commits), [r.text for r in commits]
        media = commits[0].json()["media"]
        mid = media["media_id"]
        assert {r.json()["media"]["media_id"] for r in commits} == {mid}
        assert media["sha256"] == sha(data) and media["size_bytes"] == len(data)
        assert (await small("GET", root+f"/{mid}", actor=102)).status_code == 404
        assert (await small("GET", root+f"/{mid}/download", actor=102)).status_code == 404
        download = await small("GET", root+f"/{mid}/download")
        assert download.content == data and download.headers["cache-control"] == "private, no-store"
        assert not list((private/"staging"/upload_id).iterdir())
        # Dedup only within owner; foreign same digest has independent opaque ID.
        same_upload = await transfer(data, manifest(data))
        same = await small("POST", root+f"/uploads/{same_upload}/commit")
        assert same.json()["media"]["media_id"] == mid
        foreign_upload = await transfer(data, manifest(data), actor=102)
        foreign = await small("POST", root+f"/uploads/{foreign_upload}/commit", actor=102)
        foreign_id = foreign.json()["media"]["media_id"]
        assert foreign_id != mid
        assert len(list((private/"objects"/str(owner_id)).iterdir())) == 1
        assert len(list((private/"objects"/str(other_id)).iterdir())) == 1
        # Original image formats are retained; generic MIME derives actual type.
        other_ids = []
        for fmt in ("JPEG", "WEBP", "GIF", "BMP"):
            value = photo(fmt)
            ticket = await transfer(value, manifest(value, mime="application/octet-stream"))
            response = await small("POST", root+f"/uploads/{ticket}/commit")
            assert response.status_code == 200, response.text
            obj = response.json()["media"]
            other_ids.append(obj["media_id"])
            assert (await small("GET", root+f"/{obj['media_id']}/download")).content == value
        async with pg.begin() as s:
            slots = await resolve_owned_refs_in(s, subject=101, media_ids=[mid, mid, other_ids[0]], max_items=3)
            assert [x["media_id"] for x in slots] == [mid, mid, other_ids[0]]
            with pytest.raises(MediaError, match="not_found"):
                await resolve_owned_refs_in(s, subject=101, media_ids=[foreign_id], max_items=3)
        bad = b"not an image"
        bad_ticket = await transfer(bad, manifest(bad))
        assert (await small("POST", root+f"/uploads/{bad_ticket}/commit")).status_code == 422
        expired = (await small("POST", root+"/uploads", manifest(data))).json()["upload_id"]
        async with pg.begin() as s:
            await s.execute(update(CanonicalMediaUpload).where(CanonicalMediaUpload.id == expired)
                            .values(expires_at=datetime.now(timezone.utc)-timedelta(seconds=1)))
        assert (await small("GET", root+f"/uploads/{expired}")).status_code == 410
        assert (await chunk(expired, 0, first)).status_code == 410
        assert (await small("POST", root+f"/uploads/{expired}/commit")).status_code == 410
        # No-follow staging directory: a crafted symlink must not write target.
        symlink_ticket = (await small("POST", root+"/uploads", manifest(data))).json()["upload_id"]
        outside = tmp_path/"outside"
        outside.mkdir()
        (private/"staging"/symlink_ticket).symlink_to(outside, target_is_directory=True)
        assert (await chunk(symlink_ticket, 0, first)).status_code == 503
        assert not list(outside.iterdir())


def test_exact_nginx_chunk_ingress_contract():
    from pathlib import Path

    config = Path("nginx.conf").read_text()
    expected = r"/internal/v1/media/uploads/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/chunks/(0|[1-9][0-9]?|1[0-9]{2}|2[0-4][0-9]|25[0-5])$"
    assert config.count('location ~ "^'+expected+'" {') == 2
    for part in config.split('location ~ "^'+expected+'" {')[1:]:
        block = part.split("}", 1)[0]
        assert all(item in block for item in ("client_max_body_size 2m;", "gzip off;", "access_log off;", "proxy_request_buffering off;"))
    assert config.count("location /internal/v1/ {") == 2
    assert config.count("location ^~ /internal/v1/generations/ {") == 2
    for part in config.split("location /internal/v1/ {")[1:]:
        assert "client_max_body_size 1k;" in part.split("}", 1)[0]
    for part in config.split("location ^~ /internal/v1/generations/ {")[1:]:
        assert "client_max_body_size 64k;" in part.split("}", 1)[0]
    valid = "/internal/v1/media/uploads/"+str(uuid4())+"/chunks/"
    assert internal_media.CHUNK_PATH.fullmatch(valid+"255")
    for bad in (valid+"256", valid+"01", valid+"1/other", valid.replace("/chunks/", "/commit/")+"0"):
        assert not internal_media.CHUNK_PATH.fullmatch(bad)


@pytest.mark.asyncio
async def test_private_media_manifest_quota_relink_and_corruption(pg, monkeypatch, tmp_path):  # noqa:F811
    from db.models import PlatformIdentity

    settings = internal_identity.settings
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_MAX_SUBJECTS", [101, 102, 1101])
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    runtime = MediaRuntime(PrivatePhotoStorage(private, max_pixels=1000000, min_free_bytes=0),
                           chunk_bytes=1024, max_object_bytes=4096, max_active_owner=3,
                           max_active_global=4, max_reserved_bytes=16384,
                           max_owner_bytes=50000, ttl_seconds=900, chunk_timeout_seconds=30)
    app = FastAPI()
    app.include_router(internal_media.router)

    async def get_test_session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = get_test_session
    app.dependency_overrides[internal_media.get_media_runtime] = lambda: runtime
    root = "/internal/v1/media"
    data = photo()
    assert len(data) < runtime.chunk_bytes
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test.example") as client:
        async def small(method, path, value=None, actor=101):
            body = json.dumps(value).encode() if value is not None else b""
            return await client.request(method, path, content=body, headers=headers(method, path, actor=actor, body=body))

        async def send(spec):
            start = await small("POST", root+"/uploads", spec)
            assert start.status_code == 201
            ticket = start.json()["upload_id"]
            path = root+f"/uploads/{ticket}/chunks/0"
            assert (await client.put(path, content=data, headers=chunk_headers(path, data))).status_code == 200
            return ticket

        bad_hash = await send({**manifest(data), "sha256": "0"*64})
        assert (await small("POST", root+f"/uploads/{bad_hash}/commit")).status_code == 422
        bad_mime = await send(manifest(data, mime="image/jpeg"))
        assert (await small("POST", root+f"/uploads/{bad_mime}/commit")).status_code == 422
        assert (await small("POST", root+"/uploads", {**manifest(data), "kind": "video"})).status_code == 422
        good = await send(manifest(data))
        # Active quota is checked without weakening or expiring existing sessions.
        assert (await small("POST", root+"/uploads", manifest(data))).status_code == 429
        receipt = await small("POST", root+f"/uploads/{good}/commit")
        assert receipt.status_code == 200
        mid = receipt.json()["media"]["media_id"]
        async with pg.begin() as s:
            await s.execute(update(User).where(User.tg_id == 1).values(is_banned=True))
        assert (await small("GET", root+f"/{mid}/download")).status_code == 404
        async with pg.begin() as s:
            await s.execute(update(User).where(User.tg_id == 1).values(is_banned=False))
            original = await s.scalar(select(PlatformIdentity).where(PlatformIdentity.subject == 101))
            owner_id = original.user_id
            original.subject = 1101
            new = User(tg_id=3, credits=0, referral_code="synthetic-media-relink")
            s.add(new)
            await s.flush()
            s.add(PlatformIdentity(id=str(uuid4()), platform="max", subject=101, user_id=new.id))
        # Signed subject now refers to a different canonical owner and has no rights.
        assert (await small("GET", root+f"/uploads/{good}")).status_code == 404
        assert (await small("GET", root+f"/{mid}/download")).status_code == 404
        assert (await small("GET", root+f"/{mid}/download", actor=1101)).content == data
        # Corrupted private fixture file cannot be downloaded or reused.
        path = private/"objects"/str(owner_id)/sha(data)
        path.write_bytes(b"corrupted")
        assert (await small("GET", root+f"/{mid}/download", actor=1101)).status_code == 422
        assert (await small("POST", root+f"/uploads/{good}/commit", actor=1101)).status_code == 422


@pytest.mark.asyncio
async def test_streaming_chunk_above_json_signer_limit(pg, monkeypatch, tmp_path):  # noqa:F811
    import random

    settings = internal_identity.settings
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_MAX_SUBJECTS", [101])
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    chunk_bytes = 128*1024
    runtime = MediaRuntime(PrivatePhotoStorage(private, max_pixels=1000000, min_free_bytes=0),
                           chunk_bytes=chunk_bytes, max_object_bytes=512*1024,
                           max_active_owner=3, max_active_global=4, max_reserved_bytes=2*1024*1024,
                           max_owner_bytes=1024*1024, ttl_seconds=900, chunk_timeout_seconds=30)
    rng = random.Random(42)
    raw = rng.randbytes(256*256*3)
    buffer = io.BytesIO()
    Image.frombytes("RGB", (256, 256), raw).save(buffer, "PNG")
    original = buffer.getvalue()
    assert len(original) > chunk_bytes > 65536
    app = FastAPI()
    app.include_router(internal_media.router)

    async def get_test_session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = get_test_session
    app.dependency_overrides[internal_media.get_media_runtime] = lambda: runtime
    root = "/internal/v1/media"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test.example") as client:
        body = json.dumps(manifest(original)).encode()
        response = await client.post(root+"/uploads", content=body, headers=headers("POST", root+"/uploads", body=body))
        assert response.status_code == 201
        ticket = response.json()["upload_id"]
        for index in range((len(original)+chunk_bytes-1)//chunk_bytes):
            part = original[index*chunk_bytes:(index+1)*chunk_bytes]
            path = root+f"/uploads/{ticket}/chunks/{index}"

            async def stream():
                for offset in range(0, len(part), 16*1024):
                    yield part[offset:offset+16*1024]

            response = await client.put(path, content=stream(), headers=chunk_headers(path, part))
            assert response.status_code == 200, response.text
        path = root+f"/uploads/{ticket}/commit"
        response = await client.post(path, headers=headers("POST", path))
        assert response.status_code == 200
        mid = response.json()["media"]["media_id"]
        path = root+f"/{mid}/download"
        response = await client.get(path, headers=headers("GET", path))
        assert response.content == original
