"""Nano Banana 3 release action: only the three approved APiX prices."""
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

from api.neironych_seedance import NeironychSeedanceClient
from core.config import settings
from core.model_cost_admin import update_model_cost
from core.neironych_nano3_contract import MODEL
from db import repository as repo
from db.models import ModelCost
from db.session import AsyncSessionLocal

ORIGIN = "https://api.xn--e1aikcel5c5a.online"
TIERS = {"1K": (MODEL, 1.0), "2K": (f"{MODEL}__quality=2K", 1.0), "4K": (f"{MODEL}__quality=4K", 1.5)}
APPROVED = dict(TIERS.values())


async def catalog_check():
    key = settings.NEIRONYCH_API_KEY.strip()
    if not key or settings.NEIRONYCH_API_BASE_URL.rstrip("/") != ORIGIN:
        raise ValueError("Expected production partner endpoint is not configured")
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    async with httpx.AsyncClient(base_url=ORIGIN, headers=headers, timeout=10, follow_redirects=False) as client:
        supplier = NeironychSeedanceClient(key, base_url=ORIGIN, client=client)
        if MODEL not in await supplier.list_models():
            raise ValueError("Nano Banana 3 is not advertised by the production partner")
        response = await client.get("/api/v1/catalog/pricing/me")
        if not response.is_success:
            raise ValueError("Production partner rejected account pricing lookup")
        rows = response.json()
        if not isinstance(rows, list) or {
            str(row.get("resolution", "")).upper() for row in rows
            if isinstance(row, dict) and row.get("model_slug") == MODEL
            and row.get("billing_unit") == "generation" and float(row.get("price_rub", 0)) > 0
        } != set(TIERS):
            raise ValueError("Production partner response does not price all Nano Banana 3 resolutions")


async def change(session, *, mode):
    query = select(ModelCost).where(ModelCost.model_key.in_(APPROVED)).order_by(ModelCost.id)
    if mode == "enable":
        query = query.with_for_update()
    rows = (await session.execute(query)).scalars().all()
    if {r.model_key for r in rows} != APPROVED.keys() or any(r.gen_type != "image" for r in rows):
        raise ValueError("Nano Banana 3 catalog is incomplete")
    before = {r.model_key: {"active": r.is_active, "credits": r.credits} for r in rows}
    states = {r.is_active for r in rows}
    if len(states) != 1:
        raise ValueError("Nano Banana 3 has a partial activation; refuse to overwrite live tariff")
    active = next(iter(states))
    if any(r.credits != APPROVED[r.model_key] for r in rows):
        raise ValueError("Nano Banana 3 rates do not match the approved 1/1/1.5 schedule")
    action = "already_enabled" if active else "would_enable"
    if mode == "enable" and not active:
        for row in rows:
            await update_model_cost(session, row.id, {"is_active": True})
            await session.refresh(row)
        action = "enabled"
        active = True
    if active:
        for tier, (key, credits) in TIERS.items():
            resolved = await repo.resolve_image_model_cost(session, MODEL, quality=tier)
            if resolved is None or resolved.model_key != key or resolved.credits != credits:
                raise ValueError("Nano Banana 3 runtime tariff does not match the approved rate")
    return {"previous": before, "active": active, "action": action}


async def main(args):
    async with AsyncSessionLocal() as session, session.begin():
        await catalog_check()
        result = await change(session, mode=args.mode)
    print(json.dumps({"model": MODEL, "credits_per_image": [1, 1, 1.5],
                      "operator": args.operator, "run": args.run_id,
                      "sha": args.sha, "mode": args.mode, **result}, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preview", "enable"))
    parser.add_argument("--operator", required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--sha", required=True)
    args = parser.parse_args()
    if not (re.fullmatch(r"[A-Za-z0-9_\[\]-]{1,80}", args.operator)
            and re.fullmatch(r"[0-9]+-[0-9]+", args.run_id)
            and re.fullmatch(r"[0-9a-f]{40}", args.sha)):
        parser.error("GitHub production run identity and exact SHA required")
    asyncio.run(main(args))
