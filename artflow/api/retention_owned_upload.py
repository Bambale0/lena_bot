"""Write a new non-deduplicated upload and collect producer identity."""
from __future__ import annotations

import hashlib
import os
import secrets
import stat

from api import public_files
from db.retention_observations import UploadReceipt


def write_observed_upload(data: bytes, content_type: str | None) -> tuple[str, UploadReceipt]:
    """Only receives user-authenticated, already validated newly uploaded data.

    Use the original miniapp URL shape, but an exclusive random suffix rather
    than rewriting a shared content-addressed file. No reads of existing bytes.
    """
    must_be_dir = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root = os.open(public_files.get_static_upload_directory(), must_be_dir)
    try:
        try:
            os.mkdir("miniapp", mode=0o755, dir_fd=root)
        except FileExistsError:
            pass
        folder = os.open("miniapp", must_be_dir, dir_fd=root)
        try:
            if os.fstat(root).st_dev != os.fstat(folder).st_dev:
                raise ValueError("unexpected upload device")
            if public_files.is_video_content_type(content_type):
                extension = public_files.detect_video_extension(data, content_type)
            elif public_files.is_audio_content_type(content_type):
                extension = public_files.detect_audio_extension(data, content_type)
            else:
                extension = public_files.detect_image_extension(data, content_type)
            digest = hashlib.sha256(data).hexdigest()
            filename = f"{digest[:32]}-{secrets.token_hex(8)}{extension}"
            temp = f".{filename}.upload"
            descriptor = os.open(
                temp, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, mode=0o600, dir_fd=folder,
            )
            try:
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                    written = os.fstat(stream.fileno())
                # Atomic visibility and no clobber are both required. Do not
                # remove existing files even if a filename collision occurs.
                os.link(temp, filename, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
            finally:
                os.unlink(temp, dir_fd=folder)
            final = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=folder)
            try:
                identity = os.fstat(final)
                if (
                    not stat.S_ISREG(identity.st_mode) or identity.st_nlink != 1
                    or identity.st_size != len(data)
                    or (identity.st_dev, identity.st_ino) != (written.st_dev, written.st_ino)
                ):
                    raise ValueError("unexpected new upload identity")
                os.fchmod(final, 0o644)
                os.fsync(final)
                identity = os.fstat(final)
            finally:
                os.close(final)
            os.fsync(folder)
            key = f"miniapp/{filename}"
            return public_files.public_upload_url(key), UploadReceipt(
                key, digest, identity.st_size, identity.st_dev, identity.st_ino,
                identity.st_mtime_ns, identity.st_ctime_ns,
            )
        finally:
            os.close(folder)
    finally:
        os.close(root)
