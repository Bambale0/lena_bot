"""Owner-only import of a completed image into a separate HappyWan draft."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import re
import stat
import tempfile
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image, UnidentifiedImageError

from api.kling4_assets import MAX_ASSET_BYTES
from api.public_files import UPLOAD_ROOT, local_upload_path_from_url, public_upload_url
from api.trend_assets import _asset_secret

_IMAGE = re.compile(r"[0-9a-f]{24,64}(?:-[0-9a-f]{8,32})?\.(?:png|jpe?g|webp)")


def single_result_url(primary: str | None, others: str | list | None) -> str | None:
    """Do not guess which image the user means on a multi-result card."""
    try:
        urls = json.loads(others) if isinstance(others, str) else others
    except ValueError:
        return None
    if urls is None:
        urls = []
    if not isinstance(urls, list) or not all(isinstance(url, str) and url for url in urls):
        return None
    candidates = set(urls)
    if primary:
        candidates.add(primary)
    return candidates.pop() if len(candidates) == 1 else None


def read_owned_photo(url: str) -> tuple[bytes, str]:
    """Read only a canonical local result, without following links or fetching remote URLs."""
    parsed = urlparse(url)
    if (parsed.scheme not in {"", "https"} or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.params or (parsed.netloc and not parsed.scheme)):
        raise ValueError("invalid result location")
    result = local_upload_path_from_url(url)
    if result is None:
        raise ValueError("result is not local")
    relative = result.relative_to(UPLOAD_ROOT)
    if (not _IMAGE.fullmatch(relative.name) or (len(relative.parts) > 1
            and relative.parts[0] not in {"generated", "feed", "provider-results"})):
        raise ValueError("not a supported generated image")
    with ExitStack() as stack:
        def opened(path: str | Path, flags: int, parent: int | None = None) -> int:
            fd = os.open(path, flags | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            return fd

        directory = opened(UPLOAD_ROOT, os.O_RDONLY | os.O_DIRECTORY)
        device = os.fstat(directory).st_dev
        for part in relative.parts[:-1]:
            directory = opened(part, os.O_RDONLY | os.O_DIRECTORY, directory)
            if os.fstat(directory).st_dev != device:
                raise ValueError("unsupported storage")
        fd = opened(relative.name, os.O_RDONLY | os.O_NONBLOCK, directory)
        before = os.fstat(fd)
        if (before.st_dev != device or not stat.S_ISREG(before.st_mode)
                or before.st_nlink != 1 or not 0 < before.st_size <= MAX_ASSET_BYTES):
            raise ValueError("unsupported photo")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(MAX_ASSET_BYTES + 1)
        after = os.fstat(fd)
        if len(data) != before.st_size or after.st_mtime_ns != before.st_mtime_ns or after.st_ctime_ns != before.st_ctime_ns:
            raise ValueError("photo changed")
    return data, relative.name



def store_imported_photo(data: bytes, filename: str, *, user_id: int, generation_id: int) -> dict:
    """Validate first and reuse the opaque owner/content-bound copy on repeated imports."""
    if user_id < 1 or generation_id < 1 or not 0 < len(data) <= MAX_ASSET_BYTES:
        raise ValueError("invalid input")
    suffix = Path(filename).suffix.lower()
    formats = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}
    try:
        with Image.open(io.BytesIO(data)) as photo:
            if not formats.get(suffix) or photo.format != formats[suffix] or photo.width * photo.height > 40_000_000:
                raise ValueError("invalid image format or dimensions")
            photo.verify()
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("invalid photo") from exc
    key = f"happywan-owned-photo/v1:{user_id}:{generation_id}:{hashlib.sha256(data).hexdigest()}".encode()
    token = hmac.new(_asset_secret(), key, hashlib.sha256).hexdigest()[:48]
    relative = f"happywan/{user_id}/{token}{suffix}"
    target = UPLOAD_ROOT / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.parent.resolve() != target.parent.absolute():
        raise ValueError("invalid target")
    def verify_existing() -> None:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != len(data) or source.read(len(data) + 1) != data:
                raise ValueError("invalid stored photo")

    try:
        verify_existing()
    except FileNotFoundError:
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".import-") as staged:
                staged.write(data)
                staged.flush()
                os.fchmod(staged.fileno(), 0o644)
                os.link(staged.name, target, follow_symlinks=False)
        except FileExistsError:
            verify_existing()
    return {"url": public_upload_url(relative), "kind": "image"}
