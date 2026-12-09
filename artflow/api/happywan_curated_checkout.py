"""Server-only reconstruction of a rights-bound curated HappyWan quote."""
from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.happywan_launch import HappyWanQuote, get_happywan_quote
from api.happywan_trend_media import verify_private_publication_asset
from api.happywan_trend_recipe import Kind, assemble_authorized_recipe
from api.media_gateway import MediaKind
from api.trend_assets import verify_uploaded_asset
from core.happywan_canary import CanaryScope, enforce_canary_scenario
from db.happywan_trend_repository import BoundTrend
from db.models import ModelCost

# This reserved, unroutable address is only part of the persisted canonical
# recipe. The scheduler must replace it with a worker-generated read capability
# after verifying the linked generation/publication grant, before a supplier POST.
CURATED_PLACEHOLDER = "https://example.invalid/apix-happywan-publications/"


@dataclass(frozen=True, slots=True)
class CuratedCheckout:
    recipe: dict
    quote: HappyWanQuote
    publication_assets: dict[str, str]


async def resolve_curated_checkout(
    session: AsyncSession, bound: BoundTrend, *, user_id: int, reader_assets: dict[str, str],
    canary: CanaryScope | None = None,
) -> CuratedCheckout:
    verified: dict[str, tuple[MediaKind, float]] = {}
    publication_assets: dict[str, str] = {}

    async def resolve_publication(kind: Kind, handle: str) -> str:
        # Handles came from the validated revision and current nonrevoked DB
        # grant, not the incoming body or an author's generation/history.
        grant = bound.fixed_assets.get(handle)
        if grant is None or grant.trend_id != bound.trend_id or grant.kind != kind:
            raise ValueError("Разрешённый материал тренда недоступен.")
        url = CURATED_PLACEHOLDER + handle
        if url not in verified:
            media_kind = MediaKind(kind)
            _, probe = await verify_private_publication_asset(
                trend_id=bound.trend_id, asset_id=handle, digest=grant.digest,
                byte_size=grant.byte_size, kind=media_kind,
            )
            verified[url] = (media_kind, probe.duration_seconds or 0)
            publication_assets[handle] = grant.digest
        return url

    async def resolve_reader(kind: Kind, handle: str) -> str:
        # The signed id permits only a new upload by the current account and
        # declared media kind. HappyWan quote additionally verifies local path
        # ownership, canonical URL, real size, media type and duration.
        return str(verify_uploaded_asset(handle, user_id=user_id, expected_kind=kind)["url"])

    async def load_costs(keys):
        return list(await session.scalars(select(ModelCost).where(ModelCost.model_key.in_(keys))))

    try:
        recipe = await assemble_authorized_recipe(
            bound.recipe, reader_assets, resolve_publication_asset=resolve_publication, resolve_reader_asset=resolve_reader,
        )
        quote = await get_happywan_quote(
            get_model_costs=load_costs, user_id=user_id, recipe=recipe, verified_publication_media=verified,
            dark_canary_only=canary is not None,
        )
        if canary is not None:
            enforce_canary_scenario(canary, recipe, quote, publication_assets)
    except ValueError as exc:
        # Never pass a probe's detail, file paths or URLs from a fixed private
        # object into a public reply.
        raise HTTPException(422, "Не удалось проверить материалы или цену. Кредиты не списаны.") from exc
    except (OSError, RuntimeError, TimeoutError) as exc:
        raise HTTPException(503, "Не удалось проверить материалы. Кредиты не списаны.") from exc
    return CuratedCheckout(recipe, quote, publication_assets)
