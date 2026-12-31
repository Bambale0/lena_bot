"""Signed canonical works history against synthetic isolated PostgreSQL."""

import json
import uuid
from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image
from pydantic import SecretStr
from sqlalchemy import delete, select
from test_canonical_nb2_admission import pg  # noqa: F401
from test_internal_identity import SECRET, headers

from api import internal_identity, internal_works, public_files
from db.canonical_feed import CanonicalFeedRevision
from db.models import Generation, GenerationStatus, GenerationType, PlatformIdentity, User
from db.session import get_session


@pytest.mark.asyncio
async def test_owned_history_keyset_media_and_revoked_binding(pg, monkeypatch, tmp_path):  # noqa: F811
    settings = internal_identity.settings
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(settings, "APIX_CANONICAL_WORKS_ENABLED", False)
    monkeypatch.setattr(settings, "APIX_CANONICAL_WORKS_MAX_SUBJECTS", [101, 102, 999])
    monkeypatch.setattr(settings, "WEB_PUBLIC_URL", "https://test.example")
    monkeypatch.setattr(settings, "STATIC_UPLOAD_PUBLIC_BASE_URL", "https://test.example")
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(internal_identity, "UPLOAD_ROOT", tmp_path)
    for name, color in [("private.png", "red"), ("public.png", "green"), ("borrowed.png", "blue")]:
        Image.new("RGB", (3, 4), color).save(tmp_path / name)

    def url(name):
        return public_files.public_upload_url(name)

    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    async with pg.begin() as s:
        owner = await s.scalar(select(User).where(User.tg_id == 1))
        other = await s.scalar(select(User).where(User.tg_id == 2))

        def work(user, **kw):
            return Generation(
                user_id=user.id,
                prompt="private-prompt",
                task_id="secret-provider-id",
                model="nano-banana-2",
                credits_spent=1.25,
                created_at=stamp,
                **kw,
            )

        public = work(
            other,
            gen_type=GenerationType.image,
            status=GenerationStatus.done,
            result_url=url("borrowed.png"),
            is_public_feed=True,
        )
        s.add(public)
        await s.flush()
        private = work(
            owner,
            gen_type=GenerationType.image,
            status=GenerationStatus.done,
            result_url=url("private.png"),
            result_urls=json.dumps([url("private.png"), "https://other.invalid/private-image"]),
            input_params=json.dumps({"references": [url("borrowed.png")]}),
        )
        published = work(
            owner,
            gen_type=GenerationType.image,
            status=GenerationStatus.done,
            result_url=url("public.png"),
            is_public_feed=True,
        )
        derived = work(
            owner,
            gen_type=GenerationType.image,
            status=GenerationStatus.done,
            result_url=url("private.png"),
            source_feed_gen_id=public.id,
            input_params='{"hidden_prompt":true}',
        )
        failed = work(
            owner,
            gen_type=GenerationType.image,
            status=GenerationStatus.failed,
            error_msg="secret error",
            result_url=url("borrowed.png"),
        )
        pending = work(owner, gen_type=GenerationType.video, status=GenerationStatus.pending)
        music = work(
            owner,
            gen_type=GenerationType.music,
            status=GenerationStatus.done,
            result_url=url("public.png"),
        )
        external = work(
            owner,
            gen_type=GenerationType.image,
            status=GenerationStatus.done,
            result_url="https://evil.invalid/image.png",
        )
        s.add_all([private, published, derived, failed, pending, music, external])
        await s.flush()
        s.add(CanonicalFeedRevision(generation_id=published.id, revision=7))
        own_id = owner.id
        ids = {
            n: str(x.id)
            for n, x in [
                ("private", private),
                ("published", published),
                ("derived", derived),
                ("failed", failed),
                ("pending", pending),
                ("music", music),
                ("external", external),
                ("other", public),
            ]
        }
    app = FastAPI()
    app.include_router(internal_works.router)

    async def session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = session
    path = "/internal/v1/works"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test.example"
    ) as client:

        async def get(target, actor=101):
            return await client.get(target, headers=headers("GET", target, actor=actor))

        assert (await get(path)).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_WORKS_ENABLED", True)
        assert (await client.get(path)).status_code == 401
        assert (await get(path, 999)).status_code == 404
        assert (await get(path, 103)).status_code == 404
        assert (await get(path + "?limit=51")).status_code == 422
        first = await get(path + "?limit=2")
        assert first.status_code == 200
        page = first.json()
        cursor = page["next_cursor"]
        assert cursor
        assert (await get(path + "?limit=2&cursor=" + cursor, 102)).status_code == 422
        assert (
            await get(path + "?cursor=" + cursor[:-1] + ("a" if cursor[-1] != "a" else "b"))
        ).status_code == 422
        items = list(page["items"])
        while page["next_cursor"]:
            page = (await get(path + "?limit=2&cursor=" + page["next_cursor"])).json()
            items += page["items"]
        assert [int(item["work_id"]) for item in items] == sorted(
            [int(v) for k, v in ids.items() if k != "other"], reverse=True
        )
        assert set(items[0]) == {
            "work_id",
            "kind",
            "model",
            "status",
            "credits",
            "created_at",
            "finished_at",
            "is_public",
            "can_publish",
            "publication_revision",
            "media",
        }
        raw = json.dumps(items)
        for secret in (
            "private-prompt",
            "secret-provider-id",
            "borrowed.png",
            "https://",
            "secret error",
            "input_params",
            "source_feed_gen_id",
        ):
            assert secret not in raw
        cards = {c["work_id"]: c for c in items}
        assert cards[ids["private"]]["can_publish"] is True
        assert (
            cards[ids["published"]]["is_public"] is True
            and cards[ids["published"]]["publication_revision"] == 7
        )
        assert cards[ids["derived"]]["can_publish"] is False
        for key in ("failed", "pending", "music", "external"):
            assert cards[ids[key]]["media"] == [] and not cards[ids[key]]["can_publish"]
        media = cards[ids["private"]]["media"][0]["path"]
        result = await get(media)
        assert (
            result.status_code == 200 and result.content == (tmp_path / "private.png").read_bytes()
        )
        assert result.headers["cache-control"] == "private, no-store"
        assert (await get(media, 102)).status_code == 404
        assert (await get(path + "/" + ids["other"] + "/media/0")).status_code == 404
        assert (await get(path + "/" + ids["failed"] + "/media/0")).status_code == 404
        assert (await get(path + "/" + ids["external"] + "/media/0")).status_code == 404
        async with pg.begin() as s:
            await s.execute(delete(PlatformIdentity).where(PlatformIdentity.subject == 101))
        assert (await get(path)).status_code == 404
        assert (await get(media)).status_code == 404
        async with pg.begin() as s:
            s.add(
                PlatformIdentity(id=str(uuid.uuid4()), platform="max", subject=101, user_id=own_id)
            )
        assert (await get(path + "?cursor=" + cursor)).status_code == 422
        assert (await get(media)).status_code == 200
