"""Synthetic AV ingress, signed identity/ownership, unchanged original bytes."""

import asyncio
import importlib
import json
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import func, select, text
from test_canonical_av_probe import silent_wav, synthetic_mp4
from test_canonical_nb2_admission import pg  # noqa:F401
from test_canonical_private_media import chunk_headers, require_ephemeral_db, sha  # noqa:F401
from test_internal_identity import SECRET, headers

from api import internal_identity, internal_media
from core.canonical_av_probe import BoundedAVProbe
from core.canonical_media_storage import PrivatePhotoStorage
from db.canonical_media import MediaRuntime
from db.canonical_media_models import CanonicalMediaObject
from db.session import get_session


@pytest.mark.asyncio
async def test_signed_av_private_ingress_gates_and_immutable_dedup(pg, monkeypatch, tmp_path):  # noqa:F811
    cfg = internal_identity.settings
    for flag in ("APIX_INTERNAL_LINK_ENABLED", "APIX_CANONICAL_MEDIA_ENABLED"):
        monkeypatch.setattr(cfg, flag, True)
    monkeypatch.setattr(cfg, "APIX_CANONICAL_MEDIA_MAX_SUBJECTS", [101, 102])
    monkeypatch.setattr(cfg, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    probe = BoundedAVProbe(max_duration_ms=10000, max_pixels=1000000, timeout_seconds=5)
    runtime = MediaRuntime(
        PrivatePhotoStorage(root, max_pixels=1000000, min_free_bytes=0, av_probe=probe),
        chunk_bytes=1024,
        max_object_bytes=32768,
        max_active_owner=10,
        max_active_global=20,
        max_reserved_bytes=100000,
        max_owner_bytes=80000,
        ttl_seconds=900,
        chunk_timeout_seconds=30,
    )
    app = FastAPI()
    app.include_router(internal_media.router)

    async def get_test_session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = get_test_session
    path = "/internal/v1/media"
    data = synthetic_mp4(tmp_path)

    def manifest(value, kind, mime):
        return {
            "request_key": uuid4().hex,
            "size_bytes": len(value),
            "sha256": sha(value),
            "kind": kind,
            "mime": mime,
        }

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://fixture.invalid"
    ) as c:

        async def req(method, target, value=None, actor=101):
            body = json.dumps(value).encode() if value is not None else b""
            for _ in range(3):
                r = await c.request(
                    method,
                    target,
                    content=body,
                    headers=headers(method, target, actor=actor, body=body),
                )
                if (
                    r.status_code != 409
                    or r.json().get("detail", {}).get("code") != "request_conflict"
                ):
                    break
            return r

        async def upload(value, spec, actor=101):
            start = await req("POST", path + "/uploads", spec, actor)
            assert start.status_code == 201, start.text
            u = path + "/uploads/" + start.json()["upload_id"]
            for index in range((len(value) + 1023) // 1024):
                part = value[index * 1024 : (index + 1) * 1024]
                target = u + "/chunks/" + str(index)
                r = await c.put(
                    target, content=part, headers=chunk_headers(target, part, actor=actor)
                )
                assert r.status_code == 200, r.text
            return u

        video = manifest(data, "video", "video/mp4")
        assert (await req("POST", path + "/uploads", video)).status_code == 503
        app.dependency_overrides[internal_media.get_media_runtime] = lambda: runtime
        assert (await req("POST", path + "/uploads", video)).status_code == 404
        monkeypatch.setattr(cfg, "APIX_CANONICAL_MEDIA_VIDEO_ENABLED", True)
        u = await upload(data, video)
        monkeypatch.setattr(cfg, "APIX_CANONICAL_MEDIA_VIDEO_ENABLED", False)
        assert (await req("GET", u)).status_code == 404
        assert (await req("POST", u + "/commit")).status_code == 404
        target = u + "/chunks/0"
        consumed = False

        async def body():
            nonlocal consumed
            consumed = True
            yield data[:1024]

        assert (
            await c.put(target, content=body(), headers=chunk_headers(target, data[:1024]))
        ).status_code == 404
        assert not consumed
        monkeypatch.setattr(cfg, "APIX_CANONICAL_MEDIA_VIDEO_ENABLED", True)
        assert (await req("GET", u, actor=102)).status_code == 404
        results = await asyncio.gather(*[req("POST", u + "/commit") for _ in range(3)])
        assert all(r.status_code == 200 for r in results), [r.text for r in results]
        video_meta = results[0].json()["media"]
        mid = video_meta["media_id"]
        assert all(r.json()["media"] == video_meta for r in results)
        assert (
            video_meta["width"],
            video_meta["height"],
            video_meta["duration_ms"],
            video_meta["metadata_version"],
        ) == (64, 48, 1000, 2)
        assert video_meta["sha256"] == sha(data)
        assert (await req("GET", path + "/" + mid + "/download")).content == data
        assert (await req("GET", path + "/" + mid + "/download", actor=102)).status_code == 404
        u2 = await upload(data, manifest(data, "video", "video/mp4"))
        assert (await req("POST", u2 + "/commit")).json()["media"]["media_id"] == mid
        # Other owner same digest has a separate opaque receipt.
        u3 = await upload(data, manifest(data, "video", "video/mp4"), actor=102)
        assert (await req("POST", u3 + "/commit", actor=102)).json()["media"]["media_id"] != mid
        audio = silent_wav()
        spec = manifest(audio, "audio", "audio/wav")
        assert (await req("POST", path + "/uploads", spec)).status_code == 404
        monkeypatch.setattr(cfg, "APIX_CANONICAL_MEDIA_AUDIO_ENABLED", True)
        u4 = await upload(audio, spec)
        r = await req("POST", u4 + "/commit")
        assert r.status_code == 200, r.text
        a = r.json()["media"]
        aid = a["media_id"]
        assert (a["width"], a["height"], a["duration_ms"], a["mime"]) == (
            None,
            None,
            1000,
            "audio/wav",
        )
        assert (await req("GET", path + "/" + aid + "/download")).content == audio
        forged = b"#EXTM3U\nhttps://fixture.invalid/playlist.m3u8\n"
        bad = await upload(forged, manifest(forged, "video", "video/mp4"))
        assert (await req("POST", bad + "/commit")).status_code == 422
        assert (await req("GET", bad)).json()["state"] == "active"
        # Shared no-follow object/staging port must also reject AV tickets.
        symlink = await req("POST", path + "/uploads", manifest(data, "video", "video/mp4"))
        assert symlink.status_code == 201
        sid = symlink.json()["upload_id"]
        outside = tmp_path / "outside"
        outside.mkdir()
        (root / "staging" / sid).symlink_to(outside, target_is_directory=True)
        target = path + "/uploads/" + sid + "/chunks/0"
        assert (
            await c.put(target, content=data[:1024], headers=chunk_headers(target, data[:1024]))
        ).status_code == 503
        assert not list(outside.iterdir())
        monkeypatch.setattr(cfg, "APIX_CANONICAL_MEDIA_AUDIO_ENABLED", False)
        assert (await req("GET", path + "/" + aid)).status_code == 404
        assert (await req("GET", path + "/" + aid + "/download")).status_code == 404
    async with pg() as s:
        assert await s.scalar(select(func.count()).select_from(CanonicalMediaObject)) == 3


@pytest.mark.asyncio
async def test_073_preserves_old_image_and_refuses_av_downgrade(pg):  # noqa:F811
    migration = importlib.import_module("db.migrations.versions.073_canonical_private_av")
    old = importlib.import_module("db.migrations.versions.071_canonical_private_media")

    def apply(conn, module, action):
        with Operations.context(MigrationContext.configure(conn)):
            getattr(module, action)()

    async with pg.begin() as s:
        conn = await s.connection()
        for table in (
            "canonical_media_chunks",
            "canonical_media_uploads",
            "canonical_media_objects",
        ):
            await conn.execute(text(f"DROP TABLE {table}"))
        await conn.run_sync(apply, old, "upgrade")
        owner = (await conn.execute(text("SELECT id FROM users WHERE tg_id=1"))).scalar_one()
        await conn.execute(
            text(
                "INSERT INTO canonical_media_objects(id,user_id,sha256,size_bytes,kind,mime,width,height) VALUES (:id,:owner,:digest,12,'image','image/png',1,1)"
            ),
            {"id": str(uuid4()), "owner": owner, "digest": "a" * 64},
        )
        await conn.run_sync(apply, migration, "upgrade")
        assert (
            await conn.execute(
                text(
                    "SELECT width,height,duration_ms,metadata_version FROM canonical_media_objects"
                )
            )
        ).one() == (1, 1, None, 1)
        nested = await conn.begin_nested()
        await conn.execute(
            text(
                "INSERT INTO canonical_media_objects(id,user_id,sha256,size_bytes,kind,mime,duration_ms,metadata_version) VALUES (:id,:owner,:digest,12,'audio','audio/wav',1000,2)"
            ),
            {"id": str(uuid4()), "owner": owner, "digest": "b" * 64},
        )
        with pytest.raises(Exception, match="Retain canonical AV evidence"):
            await conn.run_sync(apply, migration, "downgrade")
        await nested.rollback()
        await conn.run_sync(apply, migration, "downgrade")
        assert (
            await conn.execute(text("SELECT width,height,kind FROM canonical_media_objects"))
        ).one() == (1, 1, "image")
