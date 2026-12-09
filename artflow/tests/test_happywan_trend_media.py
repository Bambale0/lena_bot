from __future__ import annotations

import io
import stat

import pytest
from PIL import Image

from api import happywan_trend_media as media
from api.media_gateway import MediaKind


@pytest.fixture
def private_root(tmp_path, monkeypatch):
    root, public = tmp_path / "private", tmp_path / "static"
    monkeypatch.setattr(media, "PUBLICATION_ROOT", root)
    monkeypatch.setattr(media, "UPLOAD_ROOT", public)
    return root, public


def synthetic_photo():
    data = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(data, format="PNG")
    return data.getvalue()


@pytest.mark.asyncio
async def test_publication_requires_explicit_grant_and_new_bytes(private_root):
    root, static = private_root
    with pytest.raises(ValueError):
        await media.stage_new_publication_asset(
            trend_id=1, data=synthetic_photo(), filename="photo.png", explicit_reuse_grant=False,
        )
    assert not root.exists()
    obj = await media.stage_new_publication_asset(
        trend_id=1, data=synthetic_photo(), filename="photo.png", explicit_reuse_grant=True,
    )
    path, probe = await media.verify_private_publication_asset(
        trend_id=1, asset_id=obj.id, digest=obj.digest, byte_size=obj.byte_size, kind=MediaKind.IMAGE,
    )
    assert path.is_relative_to(root) and not path.is_relative_to(static)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and probe.width == 4
    with pytest.raises(ValueError):
        await media.verify_private_publication_asset(
            trend_id=2, asset_id=obj.id, digest=obj.digest, byte_size=obj.byte_size, kind=MediaKind.IMAGE,
        )
    with pytest.raises(ValueError):
        await media.verify_private_publication_asset(
            trend_id=1, asset_id=obj.id, digest="f" * 64, byte_size=obj.byte_size, kind=MediaKind.IMAGE,
        )


@pytest.mark.asyncio
async def test_invalid_upload_is_removed_and_public_storage_is_refused(private_root, monkeypatch):
    root, static = private_root
    with pytest.raises(ValueError):
        await media.stage_new_publication_asset(
            trend_id=1, data=b"not a photograph", filename="photo.png", explicit_reuse_grant=True,
        )
    assert not any((root / "1").iterdir())
    monkeypatch.setattr(media, "PUBLICATION_ROOT", static / "fake-private")
    with pytest.raises(RuntimeError):
        await media.stage_new_publication_asset(
            trend_id=1, data=synthetic_photo(), filename="photo.png", explicit_reuse_grant=True,
        )
    assert not static.exists()
