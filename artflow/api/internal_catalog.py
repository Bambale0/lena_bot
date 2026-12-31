"""Finite reviewed canonical catalog, default off and owner scoped."""

import hashlib
import json

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from api.internal_identity import _error, _identity, authenticated_actor
from core.config import settings
from db.canonical_generation import AdmissionError, _price
from db.canonical_photo_registry import CONTRACTS, allowed_models
from db.models import User
from db.session import get_session

router = APIRouter(prefix="/internal/v1", include_in_schema=False)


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
    if (
        settings.APIX_CANONICAL_GENERATION_ENABLED
        and settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
    ):
        for model in sorted(allowed_models(actor)):
            try:
                await _price(session, user.id, model=model, lock=False)
            except (AdmissionError, ValueError):
                continue
            items.append(CONTRACTS[model].item())
    revision = hashlib.sha256(
        json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"revision": revision, "items": items}
