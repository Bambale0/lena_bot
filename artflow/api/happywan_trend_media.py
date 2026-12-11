"""Private immutable disk objects for explicitly curated HappyWan materials."""
from __future__ import annotations

import asyncio
import hashlib
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from api.kling4_assets import EXTENSIONS, MAX_ASSET_BYTES
from api.media_gateway import MediaKind, MediaProbe, probe_local_media
from api.public_files import UPLOAD_ROOT

# The production app already mounts /app/data as a persistent volume, separate
# from both public upload mounts. This directory must never be mounted by nginx.
PUBLICATION_ROOT = Path("data/happywan-trend-assets")
_MEDIA_TYPES = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
    ".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".aac": "audio/aac",
    ".flac": "audio/flac", ".ogg": "audio/ogg", ".oga": "audio/ogg", ".opus": "audio/ogg",
}


@dataclass(frozen=True, slots=True)
class NewPublicationAsset:
    id: str
    kind: MediaKind
    digest: str
    byte_size: int
    media_type: str


def _root() -> Path:
    root = PUBLICATION_ROOT.resolve()
    static = UPLOAD_ROOT.resolve()
    if root.is_relative_to(static) or static.is_relative_to(root):
        raise RuntimeError("HappyWan publication storage must not overlap a public upload directory")
    return root


def _private_asset_path(trend_id: int, asset_id: str) -> Path:
    if type(trend_id) is not int or trend_id == 0:
        raise ValueError("Invalid publication identity")
    uuid = UUID(asset_id)
    if uuid.version != 4 or str(uuid) != asset_id:
        raise ValueError("Invalid publication asset identity")
    root = _root()
    path = root / str(trend_id) / asset_id
    if path.resolve() != path:
        raise ValueError("Publication asset must not use a linked path")
    return path


def _write_private(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as target:
        target.write(data)


def _sha256_file(path: Path) -> str:
    with path.open("rb") as media:
        return hashlib.file_digest(media, "sha256").hexdigest()


def _validate_probe(kind: MediaKind, probe: MediaProbe) -> None:
    if kind in (MediaKind.IMAGE, MediaKind.VIDEO) and (
        not probe.width or not probe.height or probe.width * probe.height > 40_000_000
    ):
        raise ValueError("Не удалось проверить размер изображения или видеопотока.")
    if kind is not MediaKind.IMAGE and (
        not probe.duration_seconds or not math.isfinite(probe.duration_seconds) or probe.duration_seconds <= 0
    ):
        raise ValueError("Не удалось определить длительность файла.")


async def stage_new_publication_asset(
    *, trend_id: int, data: bytes, filename: str, explicit_reuse_grant: bool,
) -> NewPublicationAsset:
    """Only explicit new upload bytes. Caller is the authenticated publisher."""
    if explicit_reuse_grant is not True:
        raise ValueError("Подтверди разрешение на использование файла в публичном рецепте.")
    extension = Path(filename).suffix.lower()
    if extension not in EXTENSIONS or not 0 < len(data) <= MAX_ASSET_BYTES:
        raise ValueError("Поддерживаются фото, видео и аудио до 100 МБ.")
    kind = MediaKind(EXTENSIONS[extension])
    asset_id = str(uuid4())
    path = _private_asset_path(trend_id, asset_id)
    try:
        await asyncio.to_thread(_write_private, path, data)
        probe = await probe_local_media(path, kind, private_publication=True)
        _validate_probe(kind, probe)
    except FileExistsError:
        # The caller must never unlink a private object it did not create.
        raise RuntimeError("Publication asset identity unavailable") from None
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return NewPublicationAsset(asset_id, kind, hashlib.sha256(data).hexdigest(), len(data), _MEDIA_TYPES[extension])


async def verify_private_publication_blob(*, trend_id: int, asset_id: str, digest: str, byte_size: int) -> Path:
    """Check the immutable byte identity already tied to a current scoped DB grant."""
    path = _private_asset_path(trend_id, asset_id)
    if not (
        re.fullmatch(r"[a-f0-9]{64}", digest) and 0 < byte_size <= MAX_ASSET_BYTES
        and path.is_file() and path.stat().st_size == byte_size
        and await asyncio.to_thread(_sha256_file, path) == digest
    ):
        raise ValueError("Разрешённый материал тренда недоступен.")
    return path


async def verify_private_publication_asset(
    *, trend_id: int, asset_id: str, digest: str, byte_size: int, kind: MediaKind,
) -> tuple[Path, MediaProbe]:
    path = await verify_private_publication_blob(trend_id=trend_id, asset_id=asset_id, digest=digest, byte_size=byte_size)
    probe = await probe_local_media(path, kind, private_publication=True)
    _validate_probe(kind, probe)
    return path, probe
