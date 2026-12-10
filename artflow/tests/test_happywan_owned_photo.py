import hashlib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from api import happywan_checkout, happywan_owned_photo
from api.web import generations
from db.models import Base, Generation, GenerationStatus, GenerationType, User

URL = "https://apix.example/uploads/generated/" + "a" * 32 + ".png"
DIGEST = hashlib.sha256(URL.encode()).hexdigest()


@pytest_asyncio.fixture
async def photo_client(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite://")
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=[User.__table__, Generation.__table__]))
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        for actor in [1, 2]:
            session.add(User(id=actor, tg_id=actor, referral_code=f"fixture-{actor}"))
        for gid, owner, kind, status, public in [
            (10, 1, GenerationType.image, GenerationStatus.done, False),
            (11, 2, GenerationType.image, GenerationStatus.done, True),
            (12, 1, GenerationType.video, GenerationStatus.done, False),
            (13, 1, GenerationType.image, GenerationStatus.pending, False),
            (14, 1, GenerationType.image, GenerationStatus.done, False),
        ]:
            session.add(Generation(id=gid, user_id=owner, gen_type=kind, status=status, model="fixture",
                                   prompt="fixture", result_url=URL, is_public_feed=public,
                                   result_urls='["other"]' if gid == 14 else None))
        await session.commit()
        app = FastAPI()
        app.include_router(generations.router)
        actor = SimpleNamespace(id=1)
        app.dependency_overrides[generations.get_web_user_or_none] = lambda: actor
        app.dependency_overrides[generations.get_session] = lambda: session
        enabled = AsyncMock(return_value=True)
        copied = Mock(return_value={"url": "https://apix.example/uploads/happywan/1/opaque.png", "kind": "image"})
        monkeypatch.setattr(happywan_checkout, "happywan_is_open", enabled)
        monkeypatch.setattr(happywan_owned_photo, "store_imported_photo", copied)
        monkeypatch.setattr(happywan_owned_photo, "read_owned_photo", lambda url: (b"example", Path(url).name))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://apix.example") as client:
            yield client, enabled, copied
    await engine.dispose()


@pytest.mark.asyncio
async def test_import_only_current_owned_completed_photo(photo_client):
    client, _, copied = photo_client
    response = await client.post("/happywan/generations/10/import-photo", json={"owner_id": 1, "result_digest": DIGEST})
    assert response.status_code == 200 and response.json()["data"]["kind"] == "image"
    copied.assert_called_once_with(b"example", Path(URL).name, user_id=1, generation_id=10)


@pytest.mark.asyncio
@pytest.mark.parametrize(("generation", "body", "status"), [
    (11, {"owner_id": 1, "result_digest": DIGEST}, 404),
    (12, {"owner_id": 1, "result_digest": DIGEST}, 404),
    (13, {"owner_id": 1, "result_digest": DIGEST}, 404),
    (14, {"owner_id": 1, "result_digest": DIGEST}, 404),
    (10, {"owner_id": 2, "result_digest": DIGEST}, 409),
    (10, {"owner_id": 1, "result_digest": "0" * 64}, 404),
    (10, {"owner_id": 1, "result_digest": DIGEST, "url": URL}, 422),
])
async def test_import_denies_foreign_or_changed_selection(photo_client, generation, body, status):
    client, _, copied = photo_client
    assert (await client.post(f"/happywan/generations/{generation}/import-photo", json=body)).status_code == status
    copied.assert_not_called()


@pytest.mark.asyncio
async def test_import_rejects_multipart_and_disabled_model(photo_client):
    client, enabled, copied = photo_client
    path = "/happywan/generations/10/import-photo"
    assert (await client.post(path, files={"photo": ("image.png", b"fixture")})).status_code == 422
    enabled.return_value = False
    assert (await client.post(path, json={"owner_id": 1, "result_digest": DIGEST})).status_code == 403
    copied.assert_not_called()


@pytest.mark.parametrize("linked", [False, True])
def test_local_source_is_bounded_regular_generated_photo(monkeypatch, tmp_path, linked):
    root = tmp_path / "uploads"
    generated = root / "generated"
    generated.mkdir(parents=True)
    name = "b" * 32 + ".png"
    target = generated / name
    original = tmp_path / "original.png"
    original.write_bytes(b"fixture")
    if linked:
        target.symlink_to(original)
    else:
        target.write_bytes(b"fixture")
    monkeypatch.setattr(happywan_owned_photo, "UPLOAD_ROOT", root)
    monkeypatch.setattr(happywan_owned_photo, "local_upload_path_from_url", lambda url: target)
    if linked:
        with pytest.raises(OSError):
            happywan_owned_photo.read_owned_photo(URL)
    else:
        assert happywan_owned_photo.read_owned_photo(URL) == (b"fixture", name)



def test_imported_asset_is_immutable_reused_and_owner_scoped(monkeypatch, tmp_path):
    import io

    from PIL import Image

    monkeypatch.setattr(happywan_owned_photo, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(happywan_owned_photo, "_asset_secret", lambda: b"synthetic test key")
    data = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(data, format="PNG")
    first = happywan_owned_photo.store_imported_photo(data.getvalue(), "fixture.png", user_id=1, generation_id=10)
    stored = list((tmp_path / "happywan" / "1").iterdir())
    assert len(stored) == 1
    old_inode = stored[0].stat().st_ino
    assert happywan_owned_photo.store_imported_photo(data.getvalue(), "fixture.png", user_id=1, generation_id=10) == first
    assert stored[0].stat().st_ino == old_inode
    other = happywan_owned_photo.store_imported_photo(data.getvalue(), "fixture.png", user_id=2, generation_id=10)
    assert other["url"] != first["url"]
