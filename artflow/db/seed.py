# db/seed.py
"""
Автозаполнение начальных данных при старте.
Вызывается из run_polling.py и main.py после применения миграций.
Идемпотентно — не дублирует записи.
"""
from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.gemini_omni import (
    GEMINI_OMNI_PRICE_TABLE,
    GEMINI_OMNI_VIDEO_INPUT_PRICES,
    GEMINI_OMNI_VIDEO_MODEL,
)
from core.model_pricing import duration_label, pricing_variant_key, quality_label, resolution_label
from core.neironych_nano3_contract import MUSE_MODEL
from db.models import GenerationType, ModelCost, PricePlan
from db.session import AsyncSessionLocal

logger = logging.getLogger(__name__)

# ── Стартовые тарифы ──────────────────────────────────────────────────────────
DEFAULT_PRICE_PLANS = [
    {"key": "credits_100",  "label": "100 💋",  "credits": 100,  "price_rub": 199.0,  "sort_order": 1},
    {"key": "credits_300",  "label": "300 💋",  "credits": 300,  "price_rub": 499.0,  "sort_order": 2},
    {"key": "credits_1000", "label": "1000 💋", "credits": 1000, "price_rub": 1490.0, "sort_order": 3},
]

# ── Стоимость моделей ─────────────────────────────────────────────────────────
DEFAULT_MODEL_COSTS = [
    # ── Изображения (KIE.AI) ──────────────────────────────────────────────────
    {"model_key": "seedream/5-pro-text-to-image", "display_name": "🌸 Seedream 5.0 Pro",        "gen_type": GenerationType.image, "credits": 5},
    {"model_key": "seedream/5-pro-image-to-image", "display_name": "🌸 Seedream 5.0 Pro Edit",   "gen_type": GenerationType.image, "credits": 5},
    {"model_key": "seedream/4.5-text-to-image", "display_name": "🌸 Seedream 4.5",        "gen_type": GenerationType.image, "credits": 3},
    {"model_key": "seedream/4.5-edit",          "display_name": "🌸 Seedream 4.5 Edit",   "gen_type": GenerationType.image, "credits": 3},
    {"model_key": "grok-imagine/text-to-image", "display_name": "⚡ Grok Imagine",    "gen_type": GenerationType.image, "credits": 3},
    {"model_key": "grok-imagine/image-to-image","display_name": "⚡ Grok Imagine Edit",    "gen_type": GenerationType.image, "credits": 3},
    {"model_key": "wan/2-7-image",              "display_name": "🌊 WAN 2.7 Image",       "gen_type": GenerationType.image, "credits": 4},
    {"model_key": "wan/2-7-image-pro",          "display_name": "🌊 WAN 2.7 Image Pro",   "gen_type": GenerationType.image, "credits": 5},
    {"model_key": "google/nano-banana",         "display_name": "🍌 Nano Banana",         "gen_type": GenerationType.image, "credits": 2},
    {"model_key": "nano-banana-2",              "display_name": "🍌 Nano Banana 2",        "gen_type": GenerationType.image, "credits": 1.5},
    {"model_key": "nano-banana-2-lite",         "display_name": "🍌 Nano Banana 2 Lite 🔥", "gen_type": GenerationType.image, "credits": 1.0},
    {"model_key": "nano-banana-pro",            "display_name": "🍌 Nano Banana Pro",      "gen_type": GenerationType.image, "credits": 2},
    {"model_key": "nano-banana-pro-vip",        "display_name": "🍌 Нана Банано Про ВИП",  "gen_type": GenerationType.image, "credits": 8},
    {"model_key": "qwen/text-to-image",         "display_name": "🟣 Qwen",             "gen_type": GenerationType.image, "credits": 3},
    {"model_key": "qwen/image-to-image",        "display_name": "🟣 Qwen Edit",             "gen_type": GenerationType.image, "credits": 3},
    {"model_key": "qwen/image-edit",            "display_name": "🟣 Qwen Edit",            "gen_type": GenerationType.image, "credits": 3},
    {"model_key": "qwen2/text-to-image",        "display_name": "🟣 Qwen 2",            "gen_type": GenerationType.image, "credits": 4},
    {"model_key": "qwen2/image-edit",           "display_name": "🟣 Qwen2 Edit",           "gen_type": GenerationType.image, "credits": 4},
    # ── Видео (KIE.AI) ────────────────────────────────────────────────────────
    {"model_key": "kling-2.6/text-to-video",   "display_name": "⚙️ Kling 2.6",       "gen_type": GenerationType.video, "credits": 5},
    {"model_key": "kling-2.6/image-to-video",  "display_name": "⚙️ Kling 2.6 Animate",       "gen_type": GenerationType.video, "credits": 6},
    {"model_key": "kling-2.6/motion-control",  "display_name": "🕺 Kling 2.6 Motion",     "gen_type": GenerationType.video, "credits": 7},
    {"model_key": "kling-3.0/video",           "display_name": "⚡ Kling 3.0",             "gen_type": GenerationType.video, "credits": 6},
    {"model_key": "kling-3.0/motion-control",  "display_name": "🕺 Kling 3.0 Motion",     "gen_type": GenerationType.video, "credits": 9},
    {"model_key": "wan/2-7-text-to-video",     "display_name": "🌊 WAN Video",          "gen_type": GenerationType.video, "credits": 20},
    {"model_key": "wan/2-7-image-to-video",    "display_name": "🌊 WAN Animate",          "gen_type": GenerationType.video, "credits": 24},
    {"model_key": "bytedance/seedance-2",      "display_name": "🌱 Seedance 2",            "gen_type": GenerationType.video, "credits": 5},
    {"model_key": "bytedance/seedance-2-fast", "display_name": "🌱 Seedance 2 Fast",       "gen_type": GenerationType.video, "credits": 4},
    {"model_key": "grok-imagine/text-to-video","display_name": "⚡ Grok Video",              "gen_type": GenerationType.video, "credits": 35},
    {"model_key": "grok-imagine/image-to-video","display_name":"⚡ Grok Animate",              "gen_type": GenerationType.video, "credits": 35},
    {"model_key": "happyhorse/text-to-video",  "display_name": "🐎 HappyHorse Video",        "gen_type": GenerationType.video, "credits": 20},
    {"model_key": "happyhorse/image-to-video", "display_name": "🐎 HappyHorse Animate",        "gen_type": GenerationType.video, "credits": 25},
    {"model_key": "gemini-omni-video",        "display_name": "✨ Gemini Omni",               "gen_type": GenerationType.video, "credits": 90},
    {"model_key": "veo3_fast",                 "display_name": "🎬 Veo 3 Fast",            "gen_type": GenerationType.video, "credits": 40},
    {"model_key": "veo3",                      "display_name": "🎬 Veo 3",                 "gen_type": GenerationType.video, "credits": 55},
    {"model_key": "veo3_lite",                 "display_name": "🎬 Veo 3 Lite",            "gen_type": GenerationType.video, "credits": 28},
    {"model_key": "llm.video-prompt",          "display_name": "🎬 Видео → промпт",        "gen_type": GenerationType.video, "credits": 3},
    # ── GPT Image 2 ─────────────────────────────────────────────────────────
    {"model_key": "gpt-image-2-text-to-image",   "display_name": "🤖 GPT Image 2",                 "gen_type": GenerationType.image, "credits": 4},
    {"model_key": "gpt-image-2-image-to-image", "display_name": "🤖 GPT Image 2 Edit",                 "gen_type": GenerationType.image, "credits": 4},
    {"model_key": "gpt-image-2-vip",            "display_name": "🤖 ГПТ 2 ВИП",                         "gen_type": GenerationType.image, "credits": 5},
    # ── Музыка ────────────────────────────────────────────────────────────────
    {"model_key": "suno/v5.5",                  "display_name": "🎵 Suno 5.5",                    "gen_type": GenerationType.music, "credits": 10},
    {"model_key": "suno/v4.5",                  "display_name": "🎵 Suno 4.5",                    "gen_type": GenerationType.music, "credits": 10},
    # ── Midjourney ────────────────────────────────────────────────────────────
    {"model_key": "midjourney-imagine",  "display_name": "🖌️ Midjourney Imagine",  "gen_type": GenerationType.image, "credits": 10},
    {"model_key": "midjourney-action",   "display_name": "🖌️ MJ Action",   "gen_type": GenerationType.image, "credits": 3},
    {"model_key": "midjourney-blend",    "display_name": "🖼️ Midjourney Blend",    "gen_type": GenerationType.image, "credits": 12},
    {"model_key": "midjourney-describe", "display_name": "🔍 Midjourney Describe",  "gen_type": GenerationType.image, "credits": 5},
    {"model_key": "midjourney-video",    "display_name": "🎞️ Midjourney Video",    "gen_type": GenerationType.video,  "credits": 15},
]


_IMAGE_VARIANT_COSTS = [
    ("seedream/5-pro-text-to-image", "🌸 Seedream 5.0 Pro", [("basic", 5), ("high", 6)]),
    ("seedream/5-pro-image-to-image", "🌸 Seedream 5.0 Pro Edit", [("basic", 5), ("high", 6)]),
    ("seedream/4.5-text-to-image", "🌸 Seedream 4.5", [("basic", 3), ("high", 4)]),
    ("seedream/4.5-edit", "🌸 Seedream 4.5 Edit", [("basic", 3), ("high", 4)]),
    ("wan/2-7-image", "🌊 WAN 2.7 Image", [("1K", 3), ("2K", 4)]),
    ("wan/2-7-image-pro", "🌊 WAN 2.7 Image Pro", [("1K", 4), ("2K", 5), ("4K", 6)]),
    ("nano-banana-2", "🍌 Nano Banana 2", [("2K", 1.5), ("4K", 2.5)]),
    ("nano-banana-pro", "🍌 Nano Banana Pro", [("2K", 2), ("4K", 3)]),
    ("nano-banana-pro-vip", "🍌 Нана Банано Про ВИП", [("2K", 8), ("1K", 8)]),
]

# ─── Per-second pricing for video models ─────────────────────────────────────
# Format: (model_key, display_name, resolutions, credits_per_second_per_resolution)
# Base model entry remains a fallback; resolution variants are used for billing.
_VIDEO_RESOLUTION_VARIANTS = [
    (
        "kling-2.6/text-to-video",
        "⚙️ Kling 2.6",
        ["720p", "1080p"],
        {"720p": 5, "1080p": 7},
    ),
    (
        "kling-2.6/image-to-video",
        "⚙️ Kling 2.6 Animate",
        ["720p", "1080p"],
        {"720p": 6, "1080p": 8},
    ),
    (
        "kling-2.6/motion-control",
        "🕺 Kling 2.6 Motion",
        ["720p", "1080p"],
        {"720p": 7, "1080p": 9},
    ),
    (
        "kling-3.0/video",
        "⚡ Kling 3.0",
        ["std", "pro", "4K"],
        {"std": 6, "pro": 8, "4K": 10},
    ),
    (
        "kling-3.0/motion-control",
        "🕺 Kling 3.0 Motion",
        ["720p", "1080p"],
        {"720p": 9, "1080p": 11},
    ),
    (
        "wan/2-7-text-to-video",
        "🌊 WAN Video",
        ["720p", "1080p"],
        {"720p": 20, "1080p": 25},
    ),
    (
        "wan/2-7-image-to-video",
        "🌊 WAN Animate",
        ["720p", "1080p"],
        {"720p": 24, "1080p": 30},
    ),
    (
        "bytedance/seedance-2",
        "🌱 Seedance 2",
        ["480p", "720p", "1080p"],
        {"480p": 5, "720p": 7, "1080p": 9},
    ),
    (
        "bytedance/seedance-2-fast",
        "🌱 Seedance 2 Fast",
        ["480p", "720p"],
        {"480p": 4, "720p": 5},
    ),
    (
        "grok-imagine/text-to-video",
        "⚡ Grok Video",
        ["480p", "720p"],
        {"480p": 35, "720p": 45},
    ),
    (
        "grok-imagine/image-to-video",
        "⚡ Grok Animate",
        ["480p", "720p"],
        {"480p": 35, "720p": 45},
    ),
    (
        "happyhorse/text-to-video",
        "🐎 HappyHorse Video",
        ["720p", "1080p"],
        {"720p": 20, "1080p": 25},
    ),
    (
        "happyhorse/image-to-video",
        "🐎 HappyHorse Animate",
        ["720p", "1080p"],
        {"720p": 25, "1080p": 30},
    ),
    (
        "veo3_fast",
        "🎬 Veo 3 Fast",
        ["720p", "1080p"],
        {"720p": 40, "1080p": 50},
    ),
    (
        "veo3",
        "🎬 Veo 3",
        ["720p", "1080p"],
        {"720p": 55, "1080p": 70},
    ),
    (
        "veo3_lite",
        "🎬 Veo 3 Lite",
        ["720p", "1080p"],
        {"720p": 28, "1080p": 35},
    ),
]


def _build_variant_model_costs() -> list[dict]:
    records: list[dict] = []

    for model_key, display_name, tiers in _IMAGE_VARIANT_COSTS:
        for quality, credits in tiers:
            label = "1K" if model_key.startswith("seedream/5-pro") and quality == "basic" else "2K" if model_key.startswith("seedream/5-pro") and quality == "high" else quality_label(quality)
            records.append(
                {
                    "model_key": pricing_variant_key(model_key, quality=quality),
                    "display_name": f"{display_name} · {label}",
                    "gen_type": GenerationType.image,
                    "credits": credits,
                }
            )

    for model_key, display_name, resolutions, prices_per_sec in _VIDEO_RESOLUTION_VARIANTS:
        for resolution in resolutions:
            records.append(
                {
                    "model_key": pricing_variant_key(model_key, resolution=resolution),
                    "display_name": f"{display_name} · {resolution_label(resolution)} · за сек",
                    "gen_type": GenerationType.video,
                    "credits": prices_per_sec[resolution],
                }
            )

    for resolution, prices_by_duration in GEMINI_OMNI_PRICE_TABLE.items():
        for duration, credits in prices_by_duration.items():
            records.append(
                {
                    "model_key": pricing_variant_key(GEMINI_OMNI_VIDEO_MODEL, duration=duration, resolution=resolution),
                    "display_name": f"✨ Gemini Omni · {duration_label(duration)} · {resolution_label(resolution)}",
                    "gen_type": GenerationType.video,
                    "credits": credits,
                }
            )

    for resolution, credits in GEMINI_OMNI_VIDEO_INPUT_PRICES.items():
        records.append(
            {
                "model_key": pricing_variant_key(GEMINI_OMNI_VIDEO_MODEL, resolution=resolution),
                "display_name": f"✨ Gemini Omni · видео-референс · {resolution_label(resolution)}",
                "gen_type": GenerationType.video,
                "credits": credits,
            }
        )

    return records


DEFAULT_MODEL_COSTS.extend(_build_variant_model_costs())

LEGACY_MODEL_ALIASES_TO_DISABLE = {
    "google/nano-banana",
    "seedream-4.5",
    "nano-banano-2",
    "nano-banano-pro",
    "wan-2.7",
    "wan-2.7-pro",
    "gpt-image-1",
    # Old 1K quality variants for nano banana
    "nano-banana-2__quality=1K",
    "nano-banana-pro__quality=1K",
    # Old duration-based Kling 3.0 variants (replaced by per-second / resolution-only)
    "kling-3.0/video__duration=3__resolution=std",
    "kling-3.0/video__duration=3__resolution=pro",
    "kling-3.0/video__duration=3__resolution=4K",
    "kling-3.0/video__duration=5__resolution=std",
    "kling-3.0/video__duration=5__resolution=pro",
    "kling-3.0/video__duration=5__resolution=4K",
    "kling-3.0/video__duration=10__resolution=std",
    "kling-3.0/video__duration=10__resolution=pro",
    "kling-3.0/video__duration=10__resolution=4K",
    # Old duration-only Kling 2.6 variants
    "kling-2.6/text-to-video__duration=5",
    "kling-2.6/text-to-video__duration=10",
    "kling-2.6/image-to-video__duration=5",
    "kling-2.6/image-to-video__duration=10",
}


def derive_nano_banana_21_prices(rows: Iterable[ModelCost]) -> list[dict[str, Any]]:
    """Bootstrap new 2.1 tiers using live, admin-configured Nano Banana 2 prices.

    Existing 2.1 prices are never overwritten by seed on later deployments.
    """
    by_key = {row.model_key: row for row in rows}
    created: list[dict[str, Any]] = []
    for suffix in ("", "__quality=2K", "__quality=4K"):
        source = by_key.get(f"nano-banana-2{suffix}")
        target_key = f"nano-banana-2.1{suffix}"
        if source is None or target_key in by_key:
            continue
        name = "🍌 Nano Banana 2.1" + (f" · {suffix.split('=')[-1]}" if suffix else "")
        created.append({
            "model_key": target_key,
            "display_name": name,
            "gen_type": source.gen_type,
            "credits": source.credits,
            "is_active": True,
        })
    return created


async def _seed_nano_banana_21_prices(session: AsyncSession) -> None:
    rows = (await session.execute(
        select(ModelCost).where(ModelCost.model_key.like("nano-banana-2%"))
    )).scalars().all()
    additions = derive_nano_banana_21_prices(rows)
    if not additions:
        return
    for values in additions:
        session.add(ModelCost(**values))
    await session.commit()
    logger.info("Seed: initialized %s Nano Banana 2.1 price entries from live pricing", len(additions))


def derive_gpt25_prices(rows: Iterable[ModelCost]) -> list[dict[str, Any]]:
    by_key = {row.model_key: row for row in rows}
    source_prefix = "gpt-image-2-text-to-image"
    additions = []
    for key, source in by_key.items():
        if key != source_prefix and not key.startswith(source_prefix + "__"):
            continue
        target = key.replace(source_prefix, "gpt-image-2.5-sunburst", 1)
        if target not in by_key:
            additions.append({
                "model_key": target, "display_name": source.display_name.replace("GPT Image 2", "GPT Image 2.5"),
                "gen_type": source.gen_type, "credits": source.credits, "is_active": source.is_active,
            })
    return additions


async def _seed_gpt25_prices(session: AsyncSession) -> None:
    rows = (await session.execute(select(ModelCost))).scalars().all()
    for values in derive_gpt25_prices(rows):
        session.add(ModelCost(**values))
    await session.commit()


def derive_nano_banana_3_prices(rows: Iterable[ModelCost]) -> list[dict[str, Any]]:
    by_key = {row.model_key: row for row in rows}
    additions = []
    for suffix in ("", "__quality=2K", "__quality=4K"):
        key = f"nano-banana-3{suffix}"
        source = by_key.get(f"nano-banana-2{suffix}")
        if key in by_key:
            continue
        additions.append({
            "model_key": key,
            "display_name": "🍌 Nano Banana 3 · " + (suffix.split("=")[-1] if suffix else "1K"),
            "gen_type": GenerationType.image,
            "credits": float(source.credits) if source else 0,
            "is_active": False,
        })
    return additions


async def _seed_nano_banana_3_prices(session: AsyncSession) -> None:
    rows = (await session.execute(select(ModelCost).where(ModelCost.model_key.like("nano-banana-%")))).scalars().all()
    for values in derive_nano_banana_3_prices(rows):
        session.add(ModelCost(**values))
    await session.commit()


def derive_muse_image_2_prices(rows: Iterable[ModelCost]) -> list[dict[str, Any]]:
    """One-time approved initial tariff; subsequent admin changes are authoritative."""
    keys = (MUSE_MODEL, pricing_variant_key(MUSE_MODEL, quality="2K"))
    existing = {row.model_key for row in rows}
    # Never silently repair a partial or operator-managed tariff.
    if existing.intersection(keys):
        return []
    return [
        {"model_key": key, "display_name": f"🎨 Muse Image 2 · {tier}",
         "gen_type": GenerationType.image, "credits": 1.0, "is_active": True}
        for key, tier in zip(keys, ("1K", "2K"), strict=True)
    ]


async def _seed_muse_image_2_prices(session: AsyncSession) -> None:
    rows = (await session.execute(select(ModelCost).where(ModelCost.model_key.like("muse-image-2%")))).scalars().all()
    for values in derive_muse_image_2_prices(rows):
        session.add(ModelCost(**values))
    await session.commit()


async def run_seed() -> None:
    """Вставляет данные только если таблицы пустые."""
    async with AsyncSessionLocal() as session:
        await _seed_price_plans(session)
        await _seed_model_costs(session)
        await _seed_nano_banana_21_prices(session)
        await _seed_nano_banana_3_prices(session)
        await _seed_muse_image_2_prices(session)
        await _seed_gpt25_prices(session)
        await _disable_legacy_model_aliases(session)


async def _seed_price_plans(session: AsyncSession) -> None:
    count = (await session.execute(select(func.count()).select_from(PricePlan))).scalar_one()
    if count > 0:
        return

    logger.info("Seed: вставляем %d тарифов...", len(DEFAULT_PRICE_PLANS))
    for data in DEFAULT_PRICE_PLANS:
        session.add(PricePlan(
            key=data["key"],
            label=data["label"],
            credits=data["credits"],
            price_rub=data["price_rub"],
            sort_order=data["sort_order"],
            is_active=True,
        ))
    await session.commit()
    logger.info("Seed: тарифы вставлены ✓")


async def _seed_model_costs(session: AsyncSession) -> None:
    """Upsert: добавляет только отсутствующие модели (идемпотентно)."""
    existing_keys: set[str] = set(
        (await session.execute(select(ModelCost.model_key))).scalars().all()
    )
    new_models = [d for d in DEFAULT_MODEL_COSTS if d["model_key"] not in existing_keys]

    if not new_models:
        return

    logger.info("Seed: вставляем %d новых моделей...", len(new_models))
    for data in new_models:
        session.add(ModelCost(
            model_key=data["model_key"],
            display_name=data["display_name"],
            gen_type=data["gen_type"],
            credits=data["credits"],
            is_active=True,
        ))
    await session.commit()
    logger.info("Seed: модели вставлены ✓")


async def _disable_legacy_model_aliases(session: AsyncSession) -> None:
    result = await session.execute(
        update(ModelCost)
        .where(ModelCost.model_key.in_(LEGACY_MODEL_ALIASES_TO_DISABLE), ModelCost.is_active.is_(True))
        .values(is_active=False)
        .returning(ModelCost.model_key)
    )
    disabled = list(result.scalars().all())
    if not disabled:
        await session.rollback()
        return

    await session.commit()
    logger.info("Seed: отключены legacy model aliases: %s", ", ".join(sorted(disabled)))
