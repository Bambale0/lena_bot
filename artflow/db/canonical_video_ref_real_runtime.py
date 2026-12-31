"""Explicit prep-only runtime factory; default app dependency remains absent."""

from datetime import timedelta

from api.public_files import UPLOAD_ROOT
from core.config import settings
from core.neironych_video_ref_prepare import (
    NeironychImagePreparation,
    PreparationRejected,
    TicketVault,
)
from db.canonical_photo_edit import EditStorage
from db.canonical_video_ref import VideoRefStorage
from db.canonical_video_ref_worker import VideoRefRuntime


def make_real_preparation_runtime(media_runtime, *, transport=None):
    # This factory never provisions storage or enables flags, and never creates
    # a paid provider worker. Caller must explicitly supply the private original
    # runtime and reviewed production host list later; no auto-mount.
    if not (
        settings.APIX_CANONICAL_VIDEO_REF_REAL_PREP_ENABLED
        and settings.APIX_CANONICAL_VIDEO_REF_REAL_PREP_MAX_SUBJECTS
        and settings.APIX_CANONICAL_VIDEO_REF_TICKET_DIR
        and settings.APIX_CANONICAL_VIDEO_REF_STORAGE_HOSTS
        and media_runtime is not None
    ):
        return None
    try:
        vault = TicketVault(
            settings.APIX_CANONICAL_VIDEO_REF_TICKET_DIR,
            other_roots=(UPLOAD_ROOT, media_runtime.storage.root),
        )
        adapter = NeironychImagePreparation(
            origin=settings.NEIRONYCH_API_BASE_URL.rstrip("/"),
            api_key=settings.NEIRONYCH_API_KEY,
            storage_hosts=settings.APIX_CANONICAL_VIDEO_REF_STORAGE_HOSTS,
            vault=vault,
            max_bytes=settings.APIX_CANONICAL_VIDEO_REF_MAX_BYTES,
            transport=transport,
        )
        return VideoRefRuntime(
            VideoRefStorage(
                EditStorage(media_runtime, settings.APIX_CANONICAL_VIDEO_REF_MAX_BYTES),
                adapter,
                timedelta(seconds=settings.APIX_CANONICAL_VIDEO_REF_TTL_SECONDS),
            ),
            None,
        )
    except (PreparationRejected, ValueError, OSError):
        return None
