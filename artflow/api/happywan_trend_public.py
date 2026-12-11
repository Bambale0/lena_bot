"""Shared HappyWan checkout for curated trends and consented public feed posts."""
from __future__ import annotations

from decimal import Decimal
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.happywan_canary_access import authorized_trend, canary_scope_for, private_trend
from api.happywan_checkout import happywan_is_open
from api.happywan_curated_checkout import resolve_curated_checkout
from api.happywan_trend_quote import QuoteSnapshot, issue_quote_token
from api.happywan_trend_recipe import SlotId
from api.kling4_assets import MAX_ASSET_BYTES, store_happywan_asset
from api.miniapp_auth import get_miniapp_user
from api.trend_assets import _asset_secret, sign_uploaded_asset, verify_uploaded_asset
from api.trends_routes import _get_public_trend
from core.trends import trend_public_payload
from db import repository as repo
from db.happywan_trend_repository import load_bound_public_trend
from db.models import Generation, User
from db.session import get_session

router = APIRouter(prefix="/api/v1/trends", tags=["curated-happywan"])


@router.get("/{trend_id}/happywan/prepare")
async def prepare_happywan_trend(
    trend_id: int, session: AsyncSession = Depends(get_session), user: User = Depends(get_miniapp_user),
    from_generation: Annotated[int | None, Query(gt=0)] = None, response: Response = None,
) -> dict:
    if response is not None:
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Vary"] = "Cookie, X-Telegram-Init-Data, X-Web-Auth-Token"
    # Browser open only restores the public form. It cannot measure media, ask
    # the supplier, obtain a quote or admit a job.
    if trend_id < 0:
        if not await happywan_is_open(session):
            raise HTTPException(404, "HappyWan временно недоступен.")
        bound = await load_bound_public_trend(session, trend_id)
        return {
            "trend": {"title": "Повтор из ленты HappyWan"}, "revision": bound.revision,
            "owner_id": user.id, "requires_confirmation": True, "recipe": bound.recipe.public(),
            **(await _restore_owned_inputs(
                session, bound, owner_id=user.id, generation_id=from_generation, include_options=True,
            ) if from_generation is not None else {}),
        }
    trend, canary = await authorized_trend(session, user, trend_id)
    bound = await load_bound_public_trend(session, trend_id, private_canary=canary is not None)
    return {
        "trend": trend_public_payload(trend),
        "revision": bound.revision,
        "owner_id": user.id,
        "requires_confirmation": True,
        "recipe": bound.recipe.public(),
        **({"reader_assets": await _restore_owned_inputs(
            session, bound, owner_id=user.id, generation_id=from_generation,
        )} if from_generation is not None else {}),
    }


async def _restore_owned_inputs(session, bound, *, owner_id: int, generation_id: int, include_options=False) -> dict:
    generation = await session.get(Generation, generation_id)
    if generation is None or generation.user_id != owner_id or generation.model != "happywan":
        raise HTTPException(404, "Рецепт этого запуска не найден.")
    receipt = repo.parse_input_params(generation.input_params).get("happywan_curated")
    if not isinstance(receipt, dict) or receipt.get("trend_id") != bound.trend_id:
        raise HTTPException(404, "Рецепт этого запуска не найден.")
    if receipt.get("revision") != bound.revision or not isinstance(receipt.get("reader_assets"), dict):
        return {}
    assets = {}
    optional_gap = set()
    for slot in bound.recipe.slots:
        if slot.fixed_publication_asset or slot.kind in optional_gap:
            continue
        handle = receipt["reader_assets"].get(slot.id)
        try:
            if not isinstance(handle, str):
                raise ValueError
            verify_uploaded_asset(handle, user_id=owner_id, expected_kind=slot.kind)
        except (ValueError, HTTPException):
            # Expired uploads simply have to be supplied again.
            if not slot.required:
                optional_gap.add(slot.kind)
            continue
        assets[slot.id] = handle
    if include_options:
        return {"reader_assets": assets, "options": FeedOptions.model_validate(
            receipt.get("feed_options", {}),
        ).model_dump(exclude_none=True)}
    return assets


class FeedOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")
    personalization: str = Field(default="", max_length=500)
    duration: int | None = Field(default=None, strict=True, ge=2, le=45)
    resolution: str | None = Field(default=None, max_length=8)
    aspect_ratio: str | None = Field(default=None, max_length=10)
    generate_audio: bool | None = Field(default=None, strict=True)


class CheckoutBody(BaseModel):
    options: FeedOptions | None = None
    model_config = ConfigDict(extra="forbid")
    owner_id: int = Field(strict=True, gt=0)
    revision: int = Field(strict=True, gt=0)
    reader_assets: dict[SlotId, Annotated[str, Field(strict=True, min_length=20, max_length=4096)]] = Field(
        default_factory=dict, max_length=70,
    )


def _personalize(bound, body):
    if body.options is None:
        return bound
    from dataclasses import replace

    from api.happywan_feed import FeedRecipe

    if bound.trend_id >= 0:
        raise HTTPException(422, "Этот рецепт нельзя изменить.")
    data = bound.recipe.model_dump()
    options = body.options.model_dump(exclude_none=True)
    note = options.pop("personalization").strip()
    if note:
        data["prompt"] += "\n" + note
    data["options"].update(options)
    try:
        return replace(bound, recipe=FeedRecipe.model_validate(data))
    except ValueError:
        raise HTTPException(422, "Проверь параметры повтора.") from None


def _signed_inputs(body):
    if body.options is None:
        return body.reader_assets
    return {**body.reader_assets, "$options": body.options.model_dump_json()}


async def authorize_public_checkout(session, trend_id, user, submitted_owner_id, revision):
    if user.id != submitted_owner_id:
        raise HTTPException(409, "Аккаунт изменился. Открой тренд заново.")
    if trend_id < 0:
        if not await happywan_is_open(session):
            raise HTTPException(404, "HappyWan временно недоступен.")
        return await load_bound_public_trend(session, trend_id, expected_revision=revision), None
    _, canary = await authorized_trend(session, user, trend_id)
    bound = await load_bound_public_trend(
        session, trend_id, expected_revision=revision, private_canary=canary is not None,
    )
    return bound, canary


@router.post("/{trend_id}/happywan/assets", status_code=201)
async def upload_happywan_reader_asset(
    trend_id: int, owner_id: int = Form(...), revision: int = Form(...), slot_id: str = Form(...),
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_session), user: User = Depends(get_miniapp_user),
) -> dict:
    bound, canary = await authorize_public_checkout(session, trend_id, user, owner_id, revision)
    if canary is not None:
        raise HTTPException(403, "Тест разрешает только закреплённый синтетический файл.")
    slot = next((value for value in bound.recipe.slots if value.id == slot_id), None)
    if slot is None or slot.fixed_publication_asset is not None:
        raise HTTPException(422, "Этот слот нельзя заменить.")
    data = await file.read(MAX_ASSET_BYTES + 1)
    try:
        # The slot must match the extension before persistent upload. The
        # storage function probes the body, and checkout re-probes owner media.
        from pathlib import Path

        from api.kling4_assets import EXTENSIONS

        if EXTENSIONS.get(Path(file.filename or "").suffix.lower()) != slot.kind:
            raise ValueError("Wrong upload kind")
        saved = await store_happywan_asset(data, file.filename or "", user_id=owner_id)
    except ValueError as exc:
        raise HTTPException(422, "Не удалось проверить файл для этого слота.") from exc
    asset_id = sign_uploaded_asset(user_id=owner_id, kind=slot.kind, url=saved["url"], size=saved["size"])
    return {"slot_id": slot_id, "asset_id": asset_id, "kind": slot.kind}


@router.post("/{trend_id}/happywan/quote")
async def quote_happywan_trend(
    trend_id: int, body: CheckoutBody, session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    bound, canary = await authorize_public_checkout(session, trend_id, user, body.owner_id, body.revision)
    checkout = await resolve_curated_checkout(
        session, _personalize(bound, body), user_id=user.id, reader_assets=body.reader_assets, canary=canary,
    )
    quote = checkout.quote
    return {
        "revision": bound.revision,
        "cost_credits": float(quote.reserve.credits),
        "billable_seconds": float(quote.reserve.billed_seconds),
        "reference_seconds": sum(quote.input_video_seconds),
        "can_run": Decimal(str(user.credits or 0)) >= quote.reserve.credits,
        "confirmation": issue_quote_token(_asset_secret(), QuoteSnapshot(
            user.id, trend_id, bound.revision, _signed_inputs(body), quote.reserve.credits,
        )),
    }


class ConfirmBody(CheckoutBody):
    confirmation: str = Field(strict=True, min_length=64, max_length=160)


def _confirmation_hash(body: ConfirmBody) -> str:
    import hashlib
    import json

    return hashlib.sha256(json.dumps(
        {"confirmation": body.confirmation, "slots": _signed_inputs(body)},
        sort_keys=True, ensure_ascii=True, separators=(",", ":"),
    ).encode("ascii")).hexdigest()


async def _previous_receipt(session, *, trend_id, viewer_id, body):
    # Return only a known same-owner job for precisely this request, including
    # after quote expiry/archival. This path cannot admit or debit.
    from db.happywan_repository import canonical_intent
    from db.models import HappyWanIntent

    parts = body.confirmation.split(".")
    if len(parts) != 4 or parts[0] != "apix-hw-trend-v1":
        return None
    try:
        intent_id = canonical_intent(parts[2])
    except HTTPException:
        return None
    intent = await session.get(HappyWanIntent, (viewer_id, intent_id))
    if intent is None:
        return None
    generation = await session.get(Generation, intent.generation_id)
    if generation is None or generation.user_id != viewer_id:
        raise HTTPException(409, "Не удалось восстановить историю запуска.")
    receipt = repo.parse_input_params(generation.input_params).get("happywan_curated")
    if not isinstance(receipt, dict) or (
        receipt.get("trend_id") != trend_id or receipt.get("revision") != body.revision
        or receipt.get("confirmation_hash") != _confirmation_hash(body)
    ):
        raise HTTPException(409, "Это подтверждение относится к другому запуску.")
    return generation


@router.post("/{trend_id}/happywan/run", status_code=202)
async def run_happywan_trend(
    trend_id: int, body: ConfirmBody, session: AsyncSession = Depends(get_session),
    user: User = Depends(get_miniapp_user),
) -> dict:
    return await admit_happywan_trend(trend_id, body, session, user, surface="miniapp")


async def admit_happywan_trend(trend_id: int, body: ConfirmBody, session, user, *, surface: str) -> dict:
    from api.happywan_trend_quote import quote_token_intent
    from api.miniapp_routes import MAX_CONCURRENT, _gen_out
    from api.trends_routes import _lock_public_trend_category
    from db.happywan_repository import reserve_happywan
    from db.models import UserPrompt

    if user.id != body.owner_id:
        raise HTTPException(409, "Аккаунт изменился. Открой тренд заново.")
    previous = await _previous_receipt(session, trend_id=trend_id, viewer_id=user.id, body=body)
    if previous is not None:
        return {"task": _gen_out(previous).model_dump(mode="json"), "replayed": True}
    bound, canary = await authorize_public_checkout(session, trend_id, user, body.owner_id, body.revision)
    checkout = await resolve_curated_checkout(
        session, _personalize(bound, body), user_id=user.id, reader_assets=body.reader_assets, canary=canary,
    )
    quote = checkout.quote
    try:
        intent_id = quote_token_intent(_asset_secret(), body.confirmation, QuoteSnapshot(
            user.id, trend_id, bound.revision, _signed_inputs(body), quote.reserve.credits,
        ))
    except ValueError as exc:
        raise HTTPException(409, "Проверь актуальные материалы и цену и подтверди запуск заново.") from exc

    async def recheck():
        if trend_id < 0:
            original_category = None
        elif canary is not None:
            if await canary_scope_for(session, user, trend_id) != canary:
                raise HTTPException(403, "Тестовый доступ HappyWan недоступен.")
            await private_trend(session, trend_id)
            original_category = None
        else:
            original_category = (await _get_public_trend(session, trend_id)).trend_category_id
            trend = await session.get(UserPrompt, trend_id)
            await _lock_public_trend_category(session, trend)
        current = await load_bound_public_trend(
            session, trend_id, expected_revision=bound.revision, lock=True, private_canary=canary is not None,
        )
        current_category = None if trend_id < 0 or canary is not None else (await session.get(UserPrompt, trend_id)).trend_category_id
        if original_category != current_category or current.recipe != bound.recipe or any(
            handle not in current.fixed_assets or current.fixed_assets[handle].digest != digest
            for handle, digest in checkout.publication_assets.items()
        ):
            raise HTTPException(409, "Рецепт или права на материалы изменились. Кредиты не списаны.")

    generation, created = await reserve_happywan(
        session, user_id=user.id, intent_id=intent_id, recipe=checkout.recipe, quote=quote,
        confirmed_credits=quote.reserve.credits, surface=surface, max_active_generations=MAX_CONCURRENT,
        curated_receipt={
            "trend_id": trend_id, "revision": bound.revision, "confirmation_hash": _confirmation_hash(body),
            **({"source_feed_gen_id": -trend_id, "feed_options": body.options.model_dump(exclude_none=True)
                if body.options else {}} if trend_id < 0 else {}),
            "publication_assets": checkout.publication_assets,
            "reader_assets": dict(body.reader_assets),
            **({"canary_trial_id": str(canary.trial_id)} if canary is not None else {}),
        },
        recheck_curated_grants=recheck, canary=canary,
    )
    return {"task": _gen_out(generation).model_dump(mode="json"), "replayed": not created}


@router.get("/feed/{generation_id}/permissions")
async def read_permissions(generation_id: int, response: Response, session: AsyncSession = Depends(get_session),
                           user: User = Depends(get_miniapp_user)):
    from api.happywan_feed import permissions

    response.headers["Cache-Control"] = "private, no-store"
    return await permissions(session, generation_id, user)


@router.post("/feed/{generation_id}/permissions")
async def change_permissions(generation_id: int, request: Request, revision: int = Form(...),
                             owner_id: int = Form(...), consent: str = Form(...),
                             session: AsyncSession = Depends(get_session), user: User = Depends(get_miniapp_user)):
    from api.happywan_feed import permissions

    actor = user
    if actor.id != owner_id or consent not in ("grant", "revoke"):
        raise HTTPException(409, "Проверь аккаунт и разрешение.")
    form = await request.form()
    fixed = [(key, value) for key, value in form.multi_items() if key not in ("revision", "owner_id", "consent")]
    return await permissions(session, generation_id, actor, revision=revision, consent=consent == "grant", fixed=fixed)
