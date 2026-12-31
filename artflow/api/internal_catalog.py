"""Finite reviewed canonical catalog, default off and owner scoped."""

import hashlib
import json

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from api.internal_identity import _error, _identity, authenticated_actor
from api.neironych_nano2 import MODEL
from core.config import settings
from db.canonical_generation import MAX_PROMPT_BYTES, REVISION, AdmissionError, _price
from db.models import User
from db.session import get_session

router = APIRouter(prefix="/internal/v1", include_in_schema=False)


def _nb2():
    return {
        "model_key": MODEL,
        "provider_model": MODEL,
        "kind": "image",
        "contract_revision": REVISION,
        "variants": [
            {
                "mode": "text",
                "settings": {"quality": "1K", "aspect_ratio": "1:1", "count": 1},
                "max_prompt_bytes": MAX_PROMPT_BYTES,
                "max_prompt_chars": None,
            }
        ],
    }


@router.get("/catalog")
async def catalog(
    principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)
):
    actor = principal[0]
    identity = await _identity(session, actor)
    user = await session.get(User, identity.user_id) if identity else None
    if not user or user.is_banned:
        raise _error(404, "not_found")
    items = []
    # Registry intentionally contains exactly the verified NB2 variant.
    # An admin allowlisting an unknown model cannot advertise it.
    if (
        settings.APIX_CANONICAL_GENERATION_ENABLED
        and settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
        and actor in settings.APIX_CANONICAL_GENERATION_MAX_SUBJECTS
        and MODEL in settings.APIX_CANONICAL_GENERATION_MODEL_KEYS
    ):
        try:
            await _price(session, user.id, lock=False)
        except (AdmissionError, ValueError):
            pass
        else:
            items.append(_nb2())
    revision = hashlib.sha256(
        json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"revision": revision, "items": items}
