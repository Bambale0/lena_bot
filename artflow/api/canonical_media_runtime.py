"""Explicit staging media runtime assembly; no default storage or activation."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
from functools import lru_cache
from pathlib import Path

from api import public_files
from core.canonical_av_probe import BoundedAVProbe
from core.canonical_media_storage import PrivatePhotoStorage
from core.config import settings
from db.canonical_media import MediaRuntime

STORAGE_KEYS = frozenset({"max_pixels", "min_free_bytes"})
RUNTIME_KEYS = frozenset(
    {
        "chunk_bytes",
        "max_object_bytes",
        "max_active_owner",
        "max_active_global",
        "max_reserved_bytes",
        "max_owner_bytes",
        "ttl_seconds",
        "chunk_timeout_seconds",
    }
)
AV_KEYS = frozenset({"av_max_pixels", "av_max_duration_ms", "av_timeout_seconds"})
APP_DIR = Path(__file__).resolve().parents[1]
BINARIES = (Path("/usr/bin/prlimit"), Path("/usr/bin/ffprobe"))
REQUIRED_DEMUXERS = frozenset(
    {"mov", "mp4", "m4a", "3gp", "3g2", "mj2", "wav", "mp3", "flac", "ogg", "matroska", "webm"}
)


def _pairs(items):
    value = dict(items)
    if len(value) != len(items):
        raise ValueError("Duplicate limits")
    return value


def _limits(raw, *, av_enabled):
    if not isinstance(raw, str) or not raw or len(raw) > 4096:
        raise ValueError("Explicit media quotas required")
    limits = json.loads(raw, object_pairs_hook=_pairs)
    required = STORAGE_KEYS | RUNTIME_KEYS
    if (
        not isinstance(limits, dict)
        or not required <= set(limits)
        or not set(limits) <= required | AV_KEYS
    ):
        raise ValueError("Invalid media quota keys")
    av_present = bool(set(limits) & AV_KEYS)
    if (av_enabled or av_present) and not AV_KEYS <= set(limits):
        raise ValueError("Complete AV probe limits required")
    if any(type(v) is not int or not 1 <= v <= 2**63 - 1 for v in limits.values()):
        raise ValueError("Invalid media quota value")
    if limits["max_pixels"] > 2**31 - 1:
        raise ValueError("Invalid image pixel limit")
    if av_present:
        # Validate even if disabled, but never activate AV without its flags.
        BoundedAVProbe(
            max_duration_ms=limits["av_max_duration_ms"],
            max_pixels=limits["av_max_pixels"],
            timeout_seconds=limits["av_timeout_seconds"],
        )
    return limits


def _root(configured):
    if not isinstance(configured, str) or not configured or configured != configured.strip():
        raise ValueError("Explicit private media root required")
    root = Path(configured)
    if not root.is_absolute() or root.resolve(strict=True) != root:
        raise ValueError("Canonical absolute private root required")
    info = root.stat(follow_symlinks=False)
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != os.geteuid()
        or not os.access(root, os.R_OK | os.W_OK | os.X_OK)
    ):
        raise ValueError("Dedicated private media volume required")
    forbidden = [public_files.UPLOAD_ROOT, Path(settings.STATIC_UPLOAD_DIR)]
    for base in (Path.cwd(), APP_DIR):
        forbidden.extend(base / p for p in ("webapp/dist", "landing", "web/static/prompt-riot"))
    if settings.APIX_CANONICAL_GPT_CANDIDATE_DIR:
        forbidden.append(Path(settings.APIX_CANONICAL_GPT_CANDIDATE_DIR))
    for path in forbidden:
        resolved = path.resolve()
        if root.is_relative_to(resolved) or resolved.is_relative_to(root):
            raise ValueError("Private volume must not overlap a public or other private namespace")
    return root


def _probe_option(option):
    with tempfile.TemporaryFile() as output:
        proc = subprocess.run(
            [
                str(BINARIES[0]),
                "--as=805306368",
                "--cpu=3",
                "--fsize=65536",
                "--nofile=32",
                "--core=0",
                "--",
                str(BINARIES[1]),
                "-hide_banner",
                option,
            ],
            stdout=output,
            stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL,
            close_fds=True,
            cwd="/",
            env={"PATH": "/usr/bin", "LANG": "C", "LC_ALL": "C"},
            timeout=5,
        )
        if proc.returncode != 0:
            raise ValueError("Probe tool unavailable")
        output.seek(0)
        data = output.read(65537)
        if len(data) > 65536:
            raise ValueError("Probe capability response exceeded bound")
        return data.decode("ascii", errors="replace")


@lru_cache(maxsize=4)
def _cached_av_capabilities(binary_identity):
    # Cache only trusted fixed binary capability discovery; identity changes
    # invalidate. Runtime file-only actual probes still enforce all bounds.
    del binary_identity
    protocols = _probe_option("-protocols").split("Output:", 1)[0].splitlines()
    demuxers = set()
    for line in _probe_option("-demuxers").splitlines():
        parts = line.strip().split(maxsplit=2)
        if len(parts) >= 2 and parts[0] == "D":
            demuxers.update(parts[1].split(","))
    return any(line.strip() == "fd" for line in protocols) and REQUIRED_DEMUXERS <= demuxers


def av_capabilities_available():
    try:
        identity = []
        for path in BINARIES:
            info = path.stat()
            if not stat.S_ISREG(info.st_mode) or not os.access(path, os.X_OK):
                return False
            identity.append((info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size))
        return _cached_av_capabilities(tuple(identity))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False


def build_media_runtime():
    """Return None on any absent/invalid runtime config, not an app startup failure."""
    subjects = settings.APIX_CANONICAL_MEDIA_MAX_SUBJECTS
    if not (
        settings.APIX_INTERNAL_LINK_ENABLED
        and settings.APIX_CANONICAL_MEDIA_ENABLED
        and isinstance(subjects, list)
        and subjects
        and all(type(actor) is int and 0 < actor <= 2**63 - 1 for actor in subjects)
    ):
        return None
    try:
        root = _root(settings.APIX_CANONICAL_MEDIA_PRIVATE_ROOT)
        av_enabled = (
            settings.APIX_CANONICAL_MEDIA_VIDEO_ENABLED
            or settings.APIX_CANONICAL_MEDIA_AUDIO_ENABLED
        )
        limits = _limits(settings.APIX_CANONICAL_MEDIA_LIMITS, av_enabled=av_enabled)
        probe = None
        if av_enabled:
            if not av_capabilities_available():
                return None
            probe = BoundedAVProbe(
                max_duration_ms=limits["av_max_duration_ms"],
                max_pixels=limits["av_max_pixels"],
                timeout_seconds=limits["av_timeout_seconds"],
            )
        storage = PrivatePhotoStorage(
            root,
            max_pixels=limits["max_pixels"],
            min_free_bytes=limits["min_free_bytes"],
            av_probe=probe,
        )
        return MediaRuntime(storage, **{key: limits[key] for key in RUNTIME_KEYS})
    except (OSError, ValueError, TypeError, RuntimeError):
        return None
