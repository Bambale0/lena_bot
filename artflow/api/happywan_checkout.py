"""HappyWan request validation and shared checkout for existing APIX surfaces."""
from __future__ import annotations

import logging
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from api.happywan_contract import HAPPYWAN_MODEL
from api.happywan_launch import HAPPYWAN_TARIFF_KEYS, get_happywan_quote, validate_happywan_tariffs
from core.config import settings
from db.happywan_repository import get_happywan_intent_generation, reserve_happywan
from db.models import ModelCost

logger = logging.getLogger(__name__)


class HappyWanInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scenario: Literal["text", "reference", "edit"] = "text"
    duration: Annotated[int, Field(strict=True, ge=2, le=45)] | None = None
    resolution: Literal["480p", "720p", "1080p"] = "720p"
    aspect_ratio: Literal["adaptive", "1:1", "16:9", "9:16", "4:3", "3:4", "21:9"] | None = None
    generate_audio: Annotated[bool, Field(strict=True)] = True
    image_urls: list[Annotated[str, Field(max_length=2048)]] = Field(default_factory=list, max_length=50)
    video_urls: list[Annotated[str, Field(max_length=2048)]] = Field(default_factory=list, max_length=10)
    audio_urls: list[Annotated[str, Field(max_length=2048)]] = Field(default_factory=list, max_length=10)

    def recipe(self, prompt: str) -> dict:
        return {"model": HAPPYWAN_MODEL, "prompt": prompt, **self.model_dump(exclude_none=True)}


def require_input(body) -> HappyWanInput:
    if body.prompt_id is not None:
        raise HTTPException(422, "HappyWan: для трендов пока нет проверенного переноса материалов.")
    if body.happywan is None:
        raise HTTPException(422, "HappyWan: заполни параметры HappyWan.")
    if (
        body.image_url or body.reference_urls or body.video_url or body.audio_ids or body.character_ids
        or body.seed is not None or body.video_start or body.video_end is not None or body.kling4 is not None
        or body.wan_reference_audio_urls or body.wan_reference_video_urls or body.wan_reference_file_urls
        or body.wan_reference_link_urls or body.wan_first_frame_url or body.wan_last_frame_url
    ):
        raise HTTPException(422, "HappyWan: передай материалы только в параметрах HappyWan.")
    return body.happywan


async def happywan_is_open(session) -> bool:
    if not settings.NEIRONYCH_API_KEY.strip():
        return False
    rows = await session.scalars(select(ModelCost).where(ModelCost.model_key.in_(HAPPYWAN_TARIFF_KEYS)))
    try:
        validate_happywan_tariffs(list(rows))
    except ValueError:
        return False
    return True


async def prepare_happywan(body, prompt: str, session, user):
    if not settings.NEIRONYCH_API_KEY.strip():
        raise HTTPException(503, "HappyWan временно недоступен.")
    data = require_input(body)
    recipe = data.recipe(prompt)

    async def load_costs(keys):
        return list(await session.scalars(select(ModelCost).where(ModelCost.model_key.in_(keys))))

    try:
        quote = await get_happywan_quote(get_model_costs=load_costs, user_id=user.id, recipe=recipe)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except (OSError, RuntimeError, TimeoutError) as exc:
        logger.warning("HappyWan read-only preflight failed kind=%s", type(exc).__name__)
        raise HTTPException(503, "Не удалось проверить материалы HappyWan; кредиты не списаны.") from exc
    return data, recipe, quote


async def happywan_quote_response(body, prompt, session, user) -> dict:
    data, _, quote = await prepare_happywan(body, prompt, session, user)
    balance = float(user.credits or 0)
    return {
        "model": HAPPYWAN_MODEL,
        "cost_credits": float(quote.reserve.credits),
        "balance_credits": balance,
        "can_run": Decimal(str(balance)) >= quote.reserve.credits,
        "billable_seconds": float(quote.reserve.billed_seconds),
        "reference_seconds": sum(quote.input_video_seconds),
        "reference_count": len(quote.input_video_seconds),
        "output_seconds": data.duration if data.scenario != "edit" else None,
        "rate_credits_per_second": float(quote.reserve.rate),
        "tariff_key": quote.tariff_key,
        "is_reserve": True,
    }


async def create_happywan_job(body, prompt, session, user, *, surface, max_active, admission_guard=None):
    data = require_input(body)
    recipe = data.recipe(prompt)
    try:
        prior = await get_happywan_intent_generation(
            session, user_id=user.id, intent_id=body.intent_id, recipe=recipe,
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if prior is not None:
        return prior
    _, recipe, quote = await prepare_happywan(body, prompt, session, user)
    if admission_guard:
        await admission_guard()
    confirmed = Decimal(str(body.quoted_credits)) if body.quoted_credits is not None else None
    gen, _ = await reserve_happywan(
        session, user_id=user.id, intent_id=body.intent_id, recipe=recipe, quote=quote,
        confirmed_credits=confirmed, surface=surface, max_active_generations=max_active,
    )
    return gen
