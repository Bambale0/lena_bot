"""Convert only DB-bound fixed publication placeholders to private worker fetch URLs."""
from __future__ import annotations

from collections import Counter
from urllib.parse import urlsplit

from fastapi import HTTPException

from api.happywan_canary_dispatch import require_canary_trial
from api.happywan_contract import build_happywan_payload
from api.happywan_curated_checkout import CURATED_PLACEHOLDER
from api.happywan_launch import measure_owned_references
from api.happywan_trend_fetch import SupplierAssetScope, mint_supplier_fetch
from api.happywan_trend_media import verify_private_publication_asset
from api.media_gateway import MediaKind
from api.trend_assets import _asset_secret
from api.trends_routes import _get_public_trend
from core.config import settings
from db.happywan_trend_repository import load_bound_public_trend

FETCH_PREFIX = "/api/v1/happywan-fixed-media"


def build_supplier_asset_url(scope: SupplierAssetScope) -> str:
    base = settings.WEB_PUBLIC_URL.rstrip("/")
    parts = urlsplit(base)
    if parts.scheme != "https" or not parts.hostname or parts.path or parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError("Invalid HappyWan private-media host")
    ticket = mint_supplier_fetch(_asset_secret(), scope)
    return f"{base}{FETCH_PREFIX}/{scope.generation_id}/{scope.asset_id}?cap={ticket}"


async def prepare_curated_dispatch(session, *, generation_id: int, user_id: int, recipe: dict, receipt: dict) -> dict:
    try:
        trend_id, revision = receipt["trend_id"], receipt["revision"]
        canary = "canary_trial_id" in receipt
        if canary:
            await require_canary_trial(
                session, generation_id=generation_id, owner_id=user_id, receipt=receipt, dispatching=True,
            )
        elif trend_id > 0:
            await _get_public_trend(session, trend_id)
        bound = await load_bound_public_trend(session, trend_id, expected_revision=revision, private_canary=canary)
        if not isinstance(receipt.get("publication_assets"), dict):
            raise ValueError("Missing HappyWan fixed publication sources")
        grants = receipt["publication_assets"]
        expected = Counter(s.fixed_publication_asset for s in bound.recipe.slots if s.fixed_publication_asset)
        observed: Counter[str] = Counter()
        verified = {}
        replacements = {}
        final_recipe = {**recipe}
        for kind in (MediaKind.IMAGE, MediaKind.VIDEO, MediaKind.AUDIO):
            field = f"{kind.value}_urls"
            entries = []
            for source in recipe.get(field, []):
                if not source.startswith(CURATED_PLACEHOLDER):
                    entries.append(source)
                    continue
                handle = source.removeprefix(CURATED_PLACEHOLDER)
                grant = bound.fixed_assets.get(handle)
                if grant is None or grant.trend_id != trend_id or grant.kind != kind.value or grants.get(handle) != grant.digest:
                    raise ValueError("HappyWan fixed source not allowed")
                observed[handle] += 1
                if source not in verified:
                    _, probe = await verify_private_publication_asset(
                        trend_id=trend_id, asset_id=handle, digest=grant.digest,
                        byte_size=grant.byte_size, kind=kind,
                    )
                    verified[source] = (kind, probe.duration_seconds or 0)
                    replacements[source] = build_supplier_asset_url(
                        SupplierAssetScope(generation_id, trend_id, revision, handle, grant.digest),
                    )
                entries.append(replacements[source])
            final_recipe[field] = entries
        if observed != expected or grants.keys() != expected.keys():
            raise ValueError("HappyWan fixed media provenance does not match the admission")
        await measure_owned_references(
            build_happywan_payload(recipe), user_id=user_id, verified_publication_media=verified,
        )
        return final_recipe
    except (HTTPException, KeyError) as exc:
        # Changed permissions stop before a supplier request; only the
        # customer's own still-ready reserve can be refunded by the worker.
        raise ValueError("Curated HappyWan recipe is unavailable") from exc
