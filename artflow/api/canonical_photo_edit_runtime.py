"""Explicit private multipart runtime constructor. Defaults are non-operational."""
from api.canonical_media_runtime import build_media_runtime
from api.canonical_private_edit_adapter import PrivateEditProvider
from api.neironych_image_adapter import _https_base_url
from core.config import settings
from db.canonical_photo_edit import EditStorage
from db.canonical_photo_edit_worker import EditRuntime
from db.canonical_photo_registry import allowed_models


def edit_subject_allowed(actor):
    return (settings.APIX_INTERNAL_LINK_ENABLED and settings.APIX_CANONICAL_PHOTO_EDIT_ENABLED
            and settings.APIX_CANONICAL_PHOTO_EDIT_WORKER_ENABLED
            and settings.APIX_CANONICAL_PHOTO_EDIT_LIVE_RECEIPT_ENABLED
            and settings.APIX_CANONICAL_GENERATION_ENABLED and settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
            and settings.APIX_CANONICAL_MEDIA_ENABLED and actor in settings.APIX_CANONICAL_MEDIA_MAX_SUBJECTS
            and actor in settings.APIX_CANONICAL_PHOTO_EDIT_MAX_SUBJECTS
            and 'nano-banana-2' in allowed_models(actor))


def build_edit_runtime():
    if (settings.APIX_CANONICAL_PHOTO_EDIT_RECEIPT_VERSION != 'v1'
            or not any(edit_subject_allowed(subject) for subject in settings.APIX_CANONICAL_PHOTO_EDIT_MAX_SUBJECTS)):
        return None
    try:
        media = build_media_runtime()
        if media is None:
            return None
        budget = settings.APIX_CANONICAL_PHOTO_EDIT_MAX_TOTAL_REF_BYTES
        key = settings.NEIRONYCH_API_KEY
        if (not isinstance(budget, str) or not budget.isascii() or not budget.isdecimal() or len(budget) > 19
                or not 0 < int(budget) <= min(3 * media.max_object_bytes, media.max_owner_bytes)
                or not isinstance(key, str) or not key or not all(32 < ord(c) < 127 for c in key)):
            return None
        provider = PrivateEditProvider(_https_base_url(), key, settings.NEIRONYCH_IMAGE_TIMEOUT_SECONDS,
                                       settings.NEIRONYCH_IMAGE_MAX_BYTES, settings.NEIRONYCH_IMAGE_MAX_PIXELS)
        return EditRuntime(EditStorage(media, int(budget)), provider, live_contract=True)
    except (ValueError, OSError, TypeError, AttributeError):
        return None


def start_edit_scheduler(stop):
    """Lifespan's only startup seam; no task for absent/invalid config."""
    if build_edit_runtime() is None:
        return None
    import asyncio

    from db.canonical_photo_edit_worker import run_edit_scheduler

    return asyncio.create_task(run_edit_scheduler(stop))
