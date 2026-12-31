"""Private original-byte filesystem port, explicitly injected only."""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import warnings
from collections.abc import AsyncIterable
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from PIL import Image, UnidentifiedImageError

IO_BYTES = 64 * 1024
COMPONENT = re.compile(r"[a-zA-Z0-9_-]{1,128}")
SHA256 = re.compile(r"[0-9a-f]{64}")


class MediaError(RuntimeError):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ImageInfo:
    mime: str
    width: int
    height: int
    duration_ms: int | None = None
    metadata_version: int = 1


@dataclass(frozen=True)
class StagedChunk:
    directory_fd: int
    filename: str
    sha256: str
    size_bytes: int

    def publish(self, index: int):
        name = f"{index}-{self.sha256}"
        try:
            os.link(self.filename, name, src_dir_fd=self.directory_fd, dst_dir_fd=self.directory_fd, follow_symlinks=False)
        except FileExistsError:
            with _open_read(self.directory_fd, name) as existing:
                _verify(existing, self.size_bytes, self.sha256)
        os.fsync(self.directory_fd)


def _component(value):
    if not isinstance(value, str) or not COMPONENT.fullmatch(value):
        raise MediaError("storage_unavailable")
    return value


def _open_read(directory_fd, filename):
    fd = os.open(_component(filename), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) & 0o077):
            raise MediaError("storage_unavailable")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _verify(file, expected_size, expected_hash, destination=None, aggregate=None):
    digest = hashlib.sha256()
    size = 0
    while chunk := file.read(IO_BYTES):
        size += len(chunk)
        if size > expected_size:
            raise MediaError("media_integrity_failed")
        digest.update(chunk)
        if destination is not None:
            destination.write(chunk)
        if aggregate is not None:
            aggregate.update(chunk)
    if size != expected_size or digest.hexdigest() != expected_hash:
        raise MediaError("media_integrity_failed")
    return size


def _temp(directory_fd):
    name = "tmp-" + uuid4().hex
    fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
    return name, os.fdopen(fd, "w+b")


class PrivatePhotoStorage:
    def __init__(self, root: Path, *, max_pixels: int, min_free_bytes: int, av_probe=None):
        self.root = root.absolute()
        info = self.root.stat(follow_symlinks=False)
        self.owner_uid = os.geteuid()
        if (self.root.resolve(strict=True) != self.root or not stat.S_ISDIR(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != self.owner_uid):
            raise ValueError("Dedicated private mode-0700 directory required")
        self._root_identity = (info.st_dev, info.st_ino)
        if type(max_pixels) is not int or max_pixels <= 0 or type(min_free_bytes) is not int or min_free_bytes < 0:
            raise ValueError("Explicit safe storage limits required")
        self.av_probe = av_probe
        self.max_pixels = max_pixels
        self.min_free_bytes = min_free_bytes

    @contextmanager
    def _directory(self, *parts, create=False):
        fd = None
        try:
            fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            info = os.fstat(fd)
            if (stat.S_IMODE(info.st_mode) != 0o700 or info.st_uid != self.owner_uid
                    or (info.st_dev, info.st_ino) != self._root_identity):
                raise MediaError("storage_unavailable")
            for part in parts:
                key = _component(part)
                if create:
                    try:
                        os.mkdir(key, mode=0o700, dir_fd=fd)
                        os.fsync(fd)
                    except FileExistsError:
                        pass
                child = os.open(key, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    child_info = os.fstat(child)
                    if stat.S_IMODE(child_info.st_mode) != 0o700 or child_info.st_uid != self.owner_uid:
                        raise MediaError("storage_unavailable")
                except BaseException:
                    os.close(child)
                    raise
                os.close(fd)
                fd = child
            yield fd
        except OSError:
            raise MediaError("storage_unavailable") from None
        finally:
            if fd is not None:
                os.close(fd)

    def check_space(self, needed):
        try:
            with self._directory() as fd:
                usage = os.fstatvfs(fd)
        except OSError:
            raise MediaError("storage_unavailable") from None
        if usage.f_bavail * usage.f_frsize < self.min_free_bytes + needed:
            raise MediaError("storage_quota")

    @asynccontextmanager
    async def stage_chunk(self, upload_id, *, size_bytes, sha256, source: AsyncIterable[bytes], timeout_seconds):
        if not SHA256.fullmatch(sha256):
            raise MediaError("invalid_body")
        self.check_space(size_bytes)
        with self._directory("staging", upload_id, create=True) as directory:
            name, file = _temp(directory)
            try:
                digest = hashlib.sha256()
                count = 0
                with file:
                    async with asyncio.timeout(timeout_seconds):
                        async for chunk in source:
                            count += len(chunk)
                            if count > size_bytes:
                                raise MediaError("media_integrity_failed")
                            file.write(chunk)
                            digest.update(chunk)
                    if count != size_bytes or digest.hexdigest() != sha256:
                        raise MediaError("media_integrity_failed")
                    file.flush()
                    os.fsync(file.fileno())
                yield StagedChunk(directory, name, sha256, size_bytes)
            finally:
                try:
                    os.unlink(name, dir_fd=directory)
                except FileNotFoundError:
                    pass

    def _photo_info(self, file, declared_mime):
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", Image.DecompressionBombWarning)
                file.seek(0)
                with Image.open(file) as im:
                    width, height = im.size
                    mime = im.get_format_mimetype() or Image.MIME.get(im.format)
                    if not mime or not mime.startswith("image/") or width < 1 or height < 1 or width * height > self.max_pixels:
                        raise MediaError("invalid_media")
                    im.verify()
                file.seek(0)
                with Image.open(file) as im:
                    im.load()
            aliases = {"image/x-ms-bmp": "image/bmp"}
            canonical = aliases.get(mime, mime)
            if aliases.get(declared_mime, declared_mime) not in (canonical, "application/octet-stream"):
                raise MediaError("invalid_media")
            return ImageInfo(canonical, width, height)
        except (UnidentifiedImageError, OSError, ValueError, SyntaxError,
                Image.DecompressionBombError, Image.DecompressionBombWarning):
            raise MediaError("invalid_media") from None

    def commit(self, *, upload_id, owner_id, size_bytes, sha256, mime, chunks, kind="image"):
        """Assemble verified chunks, fsync, publish no-replace. DB owns receipt."""
        self.check_space(size_bytes)
        with self._directory("objects", str(owner_id), create=True) as objects, self._directory("staging", upload_id) as stage:
            name, file = _temp(objects)
            try:
                with file:
                    aggregate = hashlib.sha256()
                    total = 0
                    for index, digest, size in chunks:
                        with _open_read(stage, f"{index}-{digest}") as source:
                            total += _verify(source, size, digest, file, aggregate)
                    if total != size_bytes or aggregate.hexdigest() != sha256:
                        raise MediaError("media_integrity_failed")
                    file.flush()
                    if kind == "image":
                        info = self._photo_info(file, mime)
                    elif kind in ("video", "audio") and self.av_probe is not None:
                        info = self.av_probe.inspect(file, kind=kind, declared_mime=mime)
                    else:
                        raise MediaError("storage_unavailable")
                    os.fsync(file.fileno())
                    try:
                        os.link(name, sha256, src_dir_fd=objects, dst_dir_fd=objects, follow_symlinks=False)
                    except FileExistsError:
                        with _open_read(objects, sha256) as existing:
                            _verify(existing, size_bytes, sha256)
                    os.fsync(objects)
                    return info
            finally:
                try:
                    os.unlink(name, dir_fd=objects)
                except FileNotFoundError:
                    pass

    def open_verified(self, owner_id, sha256, size_bytes):
        with self._directory("objects", str(owner_id)) as objects:
            file = _open_read(objects, sha256)
            try:
                _verify(file, size_bytes, sha256)
                file.seek(0)
                return file
            except BaseException:
                file.close()
                raise

    def discard_committed_chunks(self, upload_id, chunks):
        """Only exact temporary chunks after durable receipt commit; no objects."""
        try:
            with self._directory("staging", upload_id) as stage:
                for index, digest, _ in chunks:
                    try:
                        os.unlink(_component(f"{index}-{digest}"), dir_fd=stage)
                    except FileNotFoundError:
                        pass
                os.fsync(stage)
        except MediaError:
            # Receipt remains durable; later status/commit may retry cleanup.
            return
