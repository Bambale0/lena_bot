"""Signed supplier fetch for one fixed object; not mounted until P1 is ready."""
from __future__ import annotations

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import FileResponse

from api.happywan_canary_dispatch import require_canary_trial
from api.happywan_curated_dispatch import FETCH_PREFIX
from api.happywan_trend_fetch import SupplierAssetScope, supplier_fetch_matches
from api.happywan_trend_media import verify_private_publication_blob
from api.trend_assets import _asset_secret
from api.trends_routes import _get_public_trend
from db import repository as repo
from db.happywan_trend_repository import load_bound_public_trend
from db.models import Generation, GenerationStatus
from db.session import get_session

router = APIRouter(prefix=FETCH_PREFIX, include_in_schema=False)


class HideSupplierFetchAccessLog(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # Uvicorn access record args contain the original path including the
        # capability query, which must not reach logs.
        args = record.args
        path = args[2] if isinstance(args, tuple) and len(args) > 2 else None
        return not (isinstance(path, str) and path.startswith(FETCH_PREFIX + "/"))



@router.api_route("/{generation_id}/{asset_id}", methods=["GET", "HEAD"])
async def fetch_happywan_fixed_media(
    generation_id: int, asset_id: str, cap: Annotated[str, Query(min_length=66, max_length=80)],
    session: AsyncSession = Depends(get_session),
):
    missing = HTTPException(404, "Материал недоступен.")
    generation = await session.get(Generation, generation_id)
    if generation is None or generation.model != "happywan" or generation.status not in (
        GenerationStatus.pending, GenerationStatus.processing,
    ):
        raise missing
    receipt = repo.parse_input_params(generation.input_params).get("happywan_curated")
    if not isinstance(receipt, dict) or not isinstance(receipt.get("publication_assets"), dict):
        raise missing
    digest = receipt["publication_assets"].get(asset_id)
    if not isinstance(digest, str):
        raise missing
    scope = SupplierAssetScope(generation_id, receipt.get("trend_id"), receipt.get("revision"), asset_id, digest)
    if not supplier_fetch_matches(_asset_secret(), scope, cap):
        raise missing
    try:
        canary = "canary_trial_id" in receipt
        if canary:
            await require_canary_trial(
                session, generation_id=generation_id, owner_id=generation.user_id, receipt=receipt, dispatching=False,
            )
        elif scope.trend_id > 0:
            await _get_public_trend(session, scope.trend_id)
        bound = await load_bound_public_trend(
            session, scope.trend_id, expected_revision=scope.revision, private_canary=canary,
        )
        grant = bound.fixed_assets.get(asset_id)
        if grant is None or grant.digest != digest:
            raise missing
        path = await verify_private_publication_blob(
            trend_id=scope.trend_id, asset_id=asset_id, digest=digest, byte_size=grant.byte_size,
        )
    except (HTTPException, ValueError, OSError) as exc:
        raise missing from exc
    return FileResponse(path, media_type=grant.media_type,
                        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})
