"""Protected production operation; never submits or charges a generation."""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

import httpx
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from api.happywan_contract import HAPPYWAN_MODEL
from api.happywan_launch import HAPPYWAN_TARIFF_KEYS, get_happywan_quote, validate_happywan_tariffs
from api.miniapp_routes import list_video_models, public_models_summary
from api.neironych_seedance import NeironychSeedanceClient
from core.config import settings
from core.model_cost_admin import update_model_cost
from db.models import ModelCost
from db.session import AsyncSessionLocal

EXPECTED_CREDITS = (4, 2, 4, 6)
PROVIDER_ORIGIN = "https://api.xn--e1aikcel5c5a.online"


def approved_costs(costs):
    base = next((row for row in costs if row.model_key == HAPPYWAN_MODEL), None)
    if base is None or len(costs) != len(HAPPYWAN_TARIFF_KEYS):
        raise ValueError("HappyWan catalog is incomplete")
    rows = validate_happywan_tariffs(costs, dark_canary_only=not base.is_active)
    if tuple(rows[key].credits for key in HAPPYWAN_TARIFF_KEYS) != EXPECTED_CREDITS:
        raise ValueError("HappyWan tariffs differ from the approved 2/4/6 schedule")
    return base


async def catalog_check():
    if settings.HAPPYWAN_CANARY_SCOPE.strip():
        raise ValueError("The one-shot QA cohort must remain unarmed")
    key = settings.NEIRONYCH_API_KEY.strip()
    if not key or settings.NEIRONYCH_API_BASE_URL.rstrip("/") != PROVIDER_ORIGIN:
        raise ValueError("Expected production partner endpoint is not configured")
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    async with httpx.AsyncClient(
        base_url=PROVIDER_ORIGIN, headers=headers, timeout=10, follow_redirects=False
    ) as client:
        supplier = NeironychSeedanceClient(key, base_url=PROVIDER_ORIGIN, client=client)
        if HAPPYWAN_MODEL not in await supplier.list_models():
            raise ValueError("HappyWan is not advertised by the production partner")
        prices = await client.get("/api/v1/catalog/pricing/me")
        if not prices.is_success:
            raise ValueError("Production partner rejected account pricing lookup")
        rows = prices.json()
        if not isinstance(rows, list) or {
            row.get("resolution") for row in rows
            if isinstance(row, dict) and row.get("model_slug") == HAPPYWAN_MODEL
            and row.get("billing_unit") == "second" and float(row.get("price_rub", 0)) > 0
        } != {"480p", "720p", "1080p"}:
            raise ValueError("Production partner response does not price all HappyWan resolutions")


async def change(session, *, mode):
    query = select(ModelCost).where(ModelCost.model_key.in_(HAPPYWAN_TARIFF_KEYS)).order_by(ModelCost.id)
    if mode in {"enable", "disable"}:
        query = query.with_for_update()
    costs = (await session.execute(query)).scalars().all()
    base = approved_costs(costs)
    previous = base.is_active
    action = "already_enabled" if previous else "would_enable"
    if mode == "enable" and not previous:
        await update_model_cost(session, base.id, {"is_active": True})
        await session.refresh(base)
        action = "enabled"
    if mode == "disable":
        if previous:
            await update_model_cost(session, base.id, {"is_active": False})
            await session.refresh(base)
        return {"previous": previous, "active": base.is_active,
                "action": "disabled" if previous else "already_disabled"}
    if base.is_active:
        async def read_costs(_keys):
            return costs

        quote = await get_happywan_quote(
            get_model_costs=read_costs, user_id=1,
            recipe={"model": HAPPYWAN_MODEL, "prompt": "Quote only, no submission",
                    "duration": 2, "resolution": "480p"},
        )
        if quote.tariff_key != HAPPYWAN_TARIFF_KEYS[1] or quote.reserve.credits != 4:
            raise ValueError("HappyWan production quote chose an unexpected tariff")
    return {"previous": previous, "active": base.is_active, "action": action}


async def main(args):
    async with AsyncSessionLocal() as session, session.begin():
        if args.mode != "disable":
            await catalog_check()
        result = await change(session, mode=args.mode)
        if args.mode == "enable":
            cards = await list_video_models(session=session, user=None)
            card = next((item for item in cards if item.key == HAPPYWAN_MODEL), None)
            landing = await public_models_summary(session=session)
            if (card is None or card.display_name not in landing["video"]
                    or card.price_table.get("480p", {}).get(2) != 4
                    or card.price_table.get("720p", {}).get(2) != 8
                    or card.price_table.get("1080p", {}).get(2) != 12):
                raise ValueError("HappyWan catalog failed non-admin readiness; activation rolled back")
    print(json.dumps({"model": HAPPYWAN_MODEL, "credits_per_second": [2, 4, 6],
                      "operator": args.operator, "run": args.run_id,
                      "sha": args.sha, "mode": args.mode, **result}, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preview", "enable", "disable"))
    parser.add_argument("--operator", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--sha", required=True)
    args = parser.parse_args()
    if not (re.fullmatch(r"[A-Za-z0-9_\[\]-]{1,80}", args.operator)
            and re.fullmatch(r"[0-9]+-[0-9]+", args.run_id)
            and re.fullmatch(r"[0-9a-f]{40}", args.sha)):
        parser.error("GitHub production run identity and exact SHA required")
    asyncio.run(main(args))
