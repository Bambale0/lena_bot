"""Private GPT candidates, no public bytes until authenticated charge proof."""

from __future__ import annotations

import hashlib
import os
import re
import stat
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path

from api import public_files
from core.config import settings


def private_root():
    configured = settings.APIX_CANONICAL_GPT_CANDIDATE_DIR
    if not configured:
        raise ValueError("GPT private candidate storage unavailable")
    root = Path(configured)
    public = public_files.UPLOAD_ROOT.resolve()
    if (not root.is_absolute() or root.resolve() != root or not root.is_dir()
            or stat.S_IMODE(root.stat().st_mode) != 0o700 or root.stat().st_uid != os.geteuid()
            or not os.access(root, os.W_OK | os.X_OK)
            or root.is_relative_to(public) or public.is_relative_to(root)):
        raise ValueError("Dedicated private GPT candidate directory required")
    return root


def available():
    try:
        private_root()
        return True
    except (ValueError, OSError):
        return False


def valid_candidate(candidate):
    return (isinstance(candidate, dict) and set(candidate) == {"sha256", "size_bytes"}
            and isinstance(candidate["sha256"], str) and re.fullmatch(r"[0-9a-f]{64}", candidate["sha256"]) is not None
            and type(candidate["size_bytes"]) is int and 0 < candidate["size_bytes"] <= settings.NEIRONYCH_IMAGE_MAX_BYTES)


@contextmanager
def _slot(slot, *, create=False):
    if not isinstance(slot, str) or str(uuid.UUID(slot)) != slot or uuid.UUID(slot).version != 4:
        raise ValueError("Invalid GPT candidate slot")
    root_fd = os.open(private_root(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if stat.S_IMODE(os.fstat(root_fd).st_mode) != 0o700 or os.fstat(root_fd).st_uid != os.geteuid():
            raise ValueError("GPT private root permissions changed")
        if create:
            try:
                os.mkdir(slot, 0o700, dir_fd=root_fd)
            except FileExistsError:
                pass
        fd = os.open(slot, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        try:
            if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700 or os.fstat(fd).st_uid != os.geteuid():
                raise ValueError("GPT private slot permissions changed")
            yield fd
        finally:
            os.close(fd)
    finally:
        os.close(root_fd)


def _read(fd, candidate):
    if not valid_candidate(candidate):
        raise ValueError("Invalid GPT candidate metadata")
    file_fd = os.open(candidate["sha256"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(file_fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_size != candidate["size_bytes"]:
            raise ValueError("GPT candidate size or permissions changed")
        data = stream.read(candidate["size_bytes"] + 1)
    if len(data) != candidate["size_bytes"] or hashlib.sha256(data).hexdigest() != candidate["sha256"]:
        raise ValueError("GPT candidate integrity failed")
    return data


def read_candidate(slot, candidate):
    with _slot(slot) as fd:
        return _read(fd, candidate)


def store_candidate(slot, data):
    candidate = {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
    if not valid_candidate(candidate):
        raise ValueError("Invalid GPT candidate bytes")
    with _slot(slot, create=True) as fd:
        name = candidate["sha256"]
        try:
            existing = _read(fd, candidate)
        except FileNotFoundError:
            pass
        except ValueError:
            # Same content-addressed slot may be repaired only with these
            # verified original bytes. Never replace a symlink/nonregular file.
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
                raise
        else:
            if existing != data:
                raise ValueError("GPT candidate digest collision")
            return candidate
        tmp = "tmp-" + uuid.uuid4().hex
        writer = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd)
        try:
            with os.fdopen(writer, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, name, src_dir_fd=fd, dst_dir_fd=fd)
            os.fsync(fd)
        finally:
            try:
                os.unlink(tmp, dir_fd=fd)
            except FileNotFoundError:
                pass
    return candidate


def promote(slot, candidate):
    """Only called after verified terminal positive supplier charge receipt."""
    data = read_candidate(slot, candidate)
    root = public_files.get_static_upload_directory().resolve()
    folder = root / "generated" / "canonical-gpt" / slot
    folder.mkdir(parents=True, exist_ok=True)
    if folder.resolve() != folder:
        raise ValueError("Invalid GPT terminal result path")
    dest = folder / (candidate["sha256"][:32] + public_files.detect_image_extension(data))
    file_fd, tmp_name = tempfile.mkstemp(prefix=".terminal-", dir=folder)
    temp = Path(tmp_name)
    try:
        with os.fdopen(file_fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fchmod(stream.fileno(), 0o644)
            os.fsync(stream.fileno())
        try:
            os.link(temp, dest, follow_symlinks=False)
        except FileExistsError:
            if dest.is_symlink() or not dest.is_file() or dest.stat().st_size != len(data):
                raise ValueError("Existing GPT terminal result invalid")
            with dest.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != candidate["sha256"]:
                    raise ValueError("Existing GPT terminal result changed")
        directory = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return public_files.public_upload_url(dest.relative_to(root).as_posix())
    finally:
        temp.unlink(missing_ok=True)
