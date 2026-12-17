"""Feed sources use -generation_id inside the existing signed checkout namespace.

Positive IDs always address curated trends. No public generation URL is ever
promoted to a grant. Fixed objects must be supplied anew by the publisher.
"""
from dataclasses import asdict
from pathlib import Path

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import select

from api.happywan_checkout import HappyWanInput
from api.happywan_trend_media import _private_asset_path, stage_new_publication_asset
from api.happywan_trend_recipe import Slot, TrendRecipe
from api.kling4_assets import EXTENSIONS, MAX_ASSET_BYTES
from db import repository as repo
from db.happywan_trend_repository import BoundTrend
from db.models import Generation, GenerationStatus, HappyWanFeedRevision, HappyWanTrendAsset

LABELS = {"image": "Фото", "video": "Видео", "audio": "Аудио"}


class FeedRecipe(TrendRecipe):
    prompt: str = Field(strict=True, min_length=1, max_length=20_000)


def source_recipe(gen, actor):
    if gen is None or gen.user_id != actor or gen.model != "happywan" or (
        gen.status != GenerationStatus.done or not gen.result_url
    ):
        raise HTTPException(404, "Готовая работа HappyWan не найдена.")
    params = repo.parse_input_params(gen.input_params)
    raw = params.get("happywan_recipe")
    parent_id = getattr(gen, "source_feed_gen_id", None)
    receipt = params.get("happywan_curated")
    if parent_id is not None:
        # A completed public remix has its own canonical server-only recipe.
        # Do not transfer a prior reader's uploads or fixed publication grants.
        if (type(parent_id) is not int or not 0 < parent_id < gen.id
                or not isinstance(receipt, dict) or receipt.get("trend_id") != -parent_id
                or receipt.get("source_feed_gen_id") != parent_id
                or type(receipt.get("revision")) is not int or receipt["revision"] < 1
                or "canary_trial_id" in receipt):
            raise HTTPException(409, "Нельзя передать права на этот рецепт.")
    elif params.get("hidden_prompt") or "happywan_curated" in params:
        raise HTTPException(409, "Нельзя передать права на этот рецепт.")
    if not isinstance(raw, dict) or raw.get("model") != "happywan":
        raise HTTPException(409, "Нельзя передать права на этот рецепт.")
    try:
        options = HappyWanInput.model_validate({k: v for k, v in raw.items() if k not in ("model", "prompt")})
        slots = []
        for kind, title in LABELS.items():
            refs = getattr(options, kind + "_urls")
            slots.extend(Slot(id=f"{kind}_{i}", kind=kind, title=f"{title} {i}") for i in range(1, len(refs) + 1))
            refs.clear()
        return FeedRecipe(prompt=raw["prompt"], options=options, slots=tuple(slots))
    except (ValueError, KeyError):
        raise HTTPException(409, "Исходный рецепт недоступен.") from None


async def _rows(session, generation_id, lock=False):
    if not 0 < generation_id <= 2147483647:
        raise HTTPException(404, "Работа не найдена.")
    query = select(Generation).where(Generation.id == generation_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    gen = await session.scalar(query)
    row = await session.scalar(select(HappyWanFeedRevision).where(
        HappyWanFeedRevision.generation_id == generation_id,
    ).order_by(HappyWanFeedRevision.revision.desc()).limit(1))
    return gen, row


def _automatic_revision(row) -> int | None:
    if row is None:
        return 1
    if row.recipe is None and (row.grants or {}).get("_feed_unpublished") is True:
        return row.revision + 1
    return None


async def _validate_lineage(session, gen, lock=False):
    """Keep author withdrawal effective across an arbitrary public remix chain."""
    while getattr(gen, "source_feed_gen_id", None) is not None:
        source_recipe(gen, gen.user_id)  # validates the receipt and decreasing IDs
        gen, row = await _rows(session, gen.source_feed_gen_id, lock)
        if (not gen or not gen.is_public_feed or (row and row.owner_id != gen.user_id)
                or gen.status != GenerationStatus.done or gen.model != "happywan" or not gen.result_url
                or (_automatic_revision(row) is None and not row.recipe)):
            raise HTTPException(404, "Исходная работа недоступна для повтора.")
        if _automatic_revision(row) is not None:
            source_recipe(gen, gen.user_id)


async def load_feed(session, source, expected_revision=None, lock=False):
    gen, row = await _rows(session, -source, lock)
    if (not gen or not gen.is_public_feed or (row and row.owner_id != gen.user_id)
            or gen.status != GenerationStatus.done or gen.model != "happywan" or not gen.result_url):
        raise HTTPException(404, "Работа недоступна для повтора.")
    automatic = _automatic_revision(row)
    revision = automatic if automatic is not None else row.revision
    if expected_revision is not None and revision != expected_revision:
        raise HTTPException(409, "Условия повтора изменились. Открой работу заново.")
    await _validate_lineage(session, gen, lock)
    if automatic is not None:
        # Publish only the replacement layout and server-only recipe. Never
        # grant access to original input URLs or reactivate prior fixed files.
        return BoundTrend(source, revision, source_recipe(gen, gen.user_id), {})
    if not row.recipe:
        raise HTTPException(404, "Повтор этой работы выключен.")
    try:
        recipe = FeedRecipe.model_validate(row.recipe)
        assets = {}
        for slot in recipe.slots:
            handle = slot.fixed_publication_asset
            if handle:
                grant = row.grants[handle]
                if grant["kind"] != slot.kind or grant["id"] != handle:
                    raise ValueError
                assets[handle] = HappyWanTrendAsset(trend_id=source, **grant)
        return BoundTrend(source, row.revision, recipe, assets)
    except (ValueError, KeyError, TypeError):
        raise HTTPException(409, "Рецепт недоступен.") from None


async def permissions(session, generation_id, user, *, revision=None, consent=False, fixed=()):
    gen, row = await _rows(session, generation_id, lock=revision is not None)
    if not gen or gen.user_id != user.id or gen.model != "happywan":
        raise HTTPException(404, "Работа не найдена.")
    current = row.revision if row else 0
    automatic = _automatic_revision(row) if gen.is_public_feed else None
    if automatic is not None:
        current = automatic
    if revision is None:
        active = bool(gen.is_public_feed and (automatic is not None or (
            row and row.owner_id == user.id and row.recipe
        )))
        recipe = (await load_feed(session, -generation_id, current)).recipe if active else source_recipe(gen, user.id)
        return {"revision": current, "owner_id": user.id, "active": active, "recipe": recipe.public()}
    if revision != current:
        raise HTTPException(409, "Обнови настройки публикации.")
    recipe, grants = None, {}
    if consent:
        if not gen.is_public_feed:
            raise HTTPException(409, "Сначала опубликуй работу в ленте.")
        await _validate_lineage(session, gen, lock=True)
        original = source_recipe(gen, user.id)
        slots = {slot.id: slot for slot in original.slots}
        seen = set()
        for name, file in fixed:
            slot = slots.get(name)
            extension = Path(getattr(file, "filename", "") or "").suffix.lower()
            if not slot or name in seen or EXTENSIONS.get(extension) != slot.kind:
                raise HTTPException(422, "Проверь выбранные материалы.")
            seen.add(name)
    try:
        if consent:
            for name, file in fixed:
                slot = slots[name]
                try:
                    asset = await stage_new_publication_asset(
                        trend_id=-generation_id, data=await file.read(MAX_ASSET_BYTES + 1),
                        filename=file.filename, explicit_reuse_grant=True,
                    )
                except (ValueError, OSError, RuntimeError):
                    raise HTTPException(422, "Не удалось проверить файл для этой позиции.") from None
                grants[asset.id] = {**asdict(asset), "kind": slot.kind}
                slots[name] = slot.model_copy(update={"fixed_publication_asset": asset.id})
            recipe = FeedRecipe(prompt=original.prompt, options=original.options, slots=tuple(slots.values()))
        session.add(HappyWanFeedRevision(
            generation_id=generation_id, revision=current + 1, owner_id=user.id,
            recipe=recipe.model_dump(mode="json") if recipe else None, grants=grants,
        ))
        await session.flush()
    except BaseException:
        for handle in grants:
            _private_asset_path(-generation_id, handle).unlink(missing_ok=True)
        raise
    # A lost COMMIT response may already have published these objects.
    await session.commit()
    return {"revision": current + 1, "active": bool(recipe),
            **({"recipe": recipe.public()} if recipe else {})}
