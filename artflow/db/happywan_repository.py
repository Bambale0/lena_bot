"""HappyWan wallet reservation and durable queue admission."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.happywan_contract import HAPPYWAN_MODEL, build_happywan_payload
from api.happywan_launch import HAPPYWAN_TARIFF_KEYS, HappyWanQuote, validate_happywan_tariffs
from core.happywan_billing import calculate_reserve
from core.happywan_canary import CANARY_CREDITS, CanaryScope, active_canary, enforce_canary_scenario
from core.model_pricing import pricing_variant_key
from db import repository as repo
from db.models import (
    CreditLedgerEntry,
    Generation,
    GenerationStatus,
    GenerationType,
    HappyWanCanaryUse,
    HappyWanIntent,
    ModelCost,
    Transaction,
    User,
)

READY_PREFIX = "happywan-ready:"


def canonical_intent(value: str) -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise HTTPException(422, "HappyWan: нужен корректный ID запуска.") from exc


def _payload_hash(payload: dict) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(),
    ).hexdigest()


async def get_happywan_intent_generation(
    session, *, user_id: int, intent_id: str, recipe: dict[str, Any],
) -> Generation | None:
    intent = await session.get(HappyWanIntent, (user_id, canonical_intent(intent_id)))
    if intent is None:
        return None
    if intent.payload_hash != _payload_hash(build_happywan_payload(recipe)):
        raise HTTPException(409, "HappyWan: ID запуска уже использован для другого запроса.")
    gen = await session.get(Generation, intent.generation_id)
    if gen is None or gen.user_id != user_id:
        raise RuntimeError("HappyWan intent lost its generation")
    return gen


async def reserve_happywan(
    session: AsyncSession, *, user_id: int, intent_id: str, recipe: dict[str, Any],
    quote: HappyWanQuote, confirmed_credits: Decimal | None, surface: str, max_active_generations: int,
    curated_receipt: dict[str, Any] | None = None,
    recheck_curated_grants: Callable[[], Awaitable[None]] | None = None,
    canary: CanaryScope | None = None,
) -> tuple[Generation, bool]:
    """One user-row lock serializes confirmed intents and wallet changes.

    No provider I/O here. For a known intent return the same durable job even
    if a tariff changed; a different request under the same ID is a conflict.
    """
    intent_id = canonical_intent(intent_id)
    payload = build_happywan_payload(recipe)
    payload_hash = _payload_hash(payload)
    if (curated_receipt is None) != (recheck_curated_grants is None):
        raise ValueError("Curated admission requires its transactional publication guard")
    if recheck_curated_grants is not None:
        # Legacy trend admissions lock the active category before touching the
        # wallet. Match that ordering to avoid a category↔wallet deadlock. A
        # previously committed immutable receipt remains readable after revoke.
        previous = await get_happywan_intent_generation(session, user_id=user_id, intent_id=intent_id, recipe=recipe)
        if previous is not None:
            await session.commit()
            return previous, False
        await recheck_curated_grants()

    owner = await session.scalar(
        select(User).where(User.id == user_id).with_for_update().execution_options(populate_existing=True),
    )
    if owner is None:
        raise HTTPException(401, "Unknown account")
    prior = await session.get(HappyWanIntent, (user_id, intent_id))
    if prior is not None:
        if prior.payload_hash != payload_hash:
            raise HTTPException(409, "HappyWan: ID запуска уже использован для другого запроса.")
        generation = await session.get(Generation, prior.generation_id)
        if generation is None or generation.user_id != user_id:
            raise RuntimeError("HappyWan intent lost its generation")
        await session.commit()
        return generation, False

    if canary is not None:
        if canary != active_canary() or not curated_receipt or not canary.allows(owner, curated_receipt.get("trend_id")):
            raise HTTPException(403, "Тестовый доступ HappyWan недоступен.")
        if await session.get(HappyWanCanaryUse, str(canary.trial_id)) is not None:
            raise HTTPException(409, "Разрешённая тестовая попытка уже использована.")
        # Do not debit any normal wallet or any real customer payment. The one
        # allowed source is an explicit 8-credit admin-created fixture ledger.
        entries = list(await session.scalars(select(CreditLedgerEntry).where(
            CreditLedgerEntry.user_id == user_id,
        ).limit(2)))
        prior_generations = await session.scalar(select(Generation.id).where(Generation.user_id == user_id).limit(1))
        prior_payments = await session.scalar(select(Transaction.id).where(Transaction.user_id == user_id).limit(1))
        if (len(entries) != 1 or entries[0].entry_type != "admin_adjustment" or entries[0].source_type != "admin"
                or entries[0].note != f"happywan-canary:{canary.trial_id}" or Decimal(str(entries[0].delta)) != CANARY_CREDITS
                or Decimal(str(entries[0].balance_after)) != CANARY_CREDITS or Decimal(str(owner.credits)) != CANARY_CREDITS
                or prior_generations is not None or prior_payments is not None):
            raise HTTPException(409, "Тест разрешён только на отдельном кошельке с 8 тестовыми кредитами.")
        try:
            enforce_canary_scenario(canary, recipe, quote, curated_receipt.get("publication_assets", {}))
        except ValueError as exc:
            raise HTTPException(403, "Сценарий не соответствует согласованному тесту.") from exc

    price_result = await session.scalars(
        select(ModelCost).where(ModelCost.model_key.in_(HAPPYWAN_TARIFF_KEYS))
        .order_by(ModelCost.model_key).with_for_update().execution_options(populate_existing=True),
    )
    try:
        rows = validate_happywan_tariffs(list(price_result), dark_canary_only=canary is not None)
        key = pricing_variant_key(HAPPYWAN_MODEL, resolution=payload["resolution"])
        current = calculate_reserve(
            rate=rows[key].credits, output_seconds=payload.get("duration"),
            input_video_seconds=quote.input_video_seconds,
        )
        if (
            quote.tariff_key != key or quote.reserve != current or confirmed_credits != current.credits
            or len(quote.input_video_seconds) != len(payload.get("reference_videos", ()))
        ):
            raise ValueError("HappyWan quote no longer matches")
    except ValueError as exc:
        raise HTTPException(409, "HappyWan: проверь текущую цену и подтверди запуск.") from exc

    if Decimal(str(owner.credits)) < current.credits:
        raise HTTPException(402, "Недостаточно кредитов")
    if await repo.count_user_active_generations(session, user_id) >= max_active_generations:
        raise HTTPException(429, "Слишком много активных генераций")
    params = {
        "happywan_recipe": recipe,
        "happywan_billing": {
            "tariff_key": key, "rate": str(current.rate), "reserved_seconds": str(current.billed_seconds),
            "reserved_credits": str(current.credits), "input_video_seconds": list(quote.input_video_seconds),
            "settled": False,
        },
    }
    if curated_receipt is not None:
        params["hidden_prompt"] = True
        params["happywan_curated"] = curated_receipt
    gen = Generation(
        user_id=user_id, model=HAPPYWAN_MODEL, gen_type=GenerationType.video,
        source_feed_gen_id=(curated_receipt or {}).get("source_feed_gen_id"),
        prompt="Закрытый сценарий HappyWan" if curated_receipt is not None else payload["prompt"],
        credits_spent=float(current.credits), status=GenerationStatus.pending,
        input_params=json.dumps(params, ensure_ascii=False),
        task_id=("web:" if surface == "web" else "") + READY_PREFIX + intent_id,
    )
    session.add(gen)
    await session.flush()
    owner.credits = float(Decimal(str(owner.credits)) - current.credits)
    await repo._insert_credit_ledger(
        session, user_id=user_id, delta=-float(current.credits), balance_after=owner.credits,
        entry_type="spend", source_type="generation", source_id=str(gen.id), note="happywan_reserve",
    )
    if canary is not None:
        session.add(HappyWanCanaryUse(trial_id=str(canary.trial_id), owner_id=user_id,
                                     trend_id=canary.trend_id, generation_id=gen.id))
    session.add(HappyWanIntent(
        user_id=user_id, intent_id=intent_id, generation_id=gen.id, payload_hash=payload_hash,
    ))
    await session.commit()
    await session.refresh(gen)
    return gen, True
