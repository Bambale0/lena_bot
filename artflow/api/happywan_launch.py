"""Read-only HappyWan quote and ownership checks, before any wallet reservation."""
from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from api.happywan_contract import HAPPYWAN_MODEL, build_happywan_payload
from api.media_gateway import MediaKind, probe_local_media
from api.public_files import UPLOAD_ROOT, local_upload_path_from_url, public_upload_url
from core.happywan_billing import HappyWanReserve, calculate_reserve
from core.model_pricing import pricing_variant_key

_RESOLUTIONS = ("480p", "720p", "1080p")
HAPPYWAN_TARIFF_KEYS = (HAPPYWAN_MODEL,) + tuple(
    pricing_variant_key(HAPPYWAN_MODEL, resolution=value) for value in _RESOLUTIONS
)
_OWNED_MEDIA_PREFIX = "happywan"
_APIX_MEDIA_MAX_BYTES = 100 * 1024 * 1024


class ModelCostRow(Protocol):
    model_key: str
    credits: float
    is_active: bool
    gen_type: str


@dataclass(frozen=True, slots=True)
class HappyWanQuote:
    reserve: HappyWanReserve
    tariff_key: str
    input_video_seconds: tuple[float, ...]


async def measure_owned_references(
    payload: dict[str, Any], *, user_id: int,
    verified_publication_media: Mapping[str, tuple[MediaKind, float]] | None = None,
) -> tuple[float, ...]:
    """Only referenced files under the authenticated account's APIX upload area."""
    if type(user_id) is not int or user_id < 1:
        raise ValueError("HappyWan requires an authenticated media owner")
    root = UPLOAD_ROOT.resolve()
    owner = root / _OWNED_MEDIA_PREFIX / str(user_id)
    video_seconds: list[float] = []
    observed: dict[tuple[str, MediaKind], float] = {}
    async with asyncio.timeout(45):
        for kind, field in (
            (MediaKind.IMAGE, "reference_images"),
            (MediaKind.VIDEO, "reference_videos"),
            (MediaKind.AUDIO, "reference_audios"),
        ):
            for item in payload.get(field, ()):
                url = item["url"]
                fixed = (verified_publication_media or {}).get(url)
                if fixed is not None:
                    verified_kind, seconds = fixed
                    if verified_kind is not kind or (
                        kind is not MediaKind.IMAGE and (not math.isfinite(seconds) or seconds <= 0)
                    ):
                        raise ValueError("Разрешённый материал тренда не соответствует слоту.")
                    if kind is MediaKind.VIDEO:
                        video_seconds.append(seconds)
                    continue
                path = local_upload_path_from_url(url)
                if path is None:
                    raise ValueError("Сначала загрузи материалы HappyWan в APIX.")
                path = path.resolve()
                if (
                    not path.is_relative_to(owner)
                    or not path.is_file()
                    or url != public_upload_url(path.relative_to(root).as_posix())
                    or not 0 < path.stat().st_size <= _APIX_MEDIA_MAX_BYTES
                ):
                    raise ValueError("Материал HappyWan недоступен или не принадлежит аккаунту.")
                key = (url, kind)
                if key not in observed:
                    media = await probe_local_media(path, kind)
                    if kind is MediaKind.IMAGE:
                        if not media.width or not media.height or media.width * media.height > 40_000_000:
                            raise ValueError("Не удалось проверить изображение HappyWan.")
                    if kind is MediaKind.VIDEO and (not media.width or not media.height):
                        raise ValueError("Не удалось проверить видеопоток HappyWan.")
                    seconds = float(media.duration_seconds or 0)
                    if kind is not MediaKind.IMAGE and (not math.isfinite(seconds) or seconds <= 0):
                        raise ValueError("Не удалось определить длительность материала HappyWan.")
                    observed[key] = seconds
                # Preserve slot multiplicity even though duplicate files are probed once.
                if kind is MediaKind.VIDEO:
                    video_seconds.append(observed[key])
    return tuple(video_seconds)


def validate_happywan_tariffs(
    costs: Sequence[ModelCostRow], *, dark_canary_only: bool = False,
) -> dict[str, ModelCostRow]:
    rows = {row.model_key: row for row in costs}
    if any(
        key not in rows or rows[key].gen_type != "video" or
        rows[key].is_active != (not dark_canary_only or key != HAPPYWAN_MODEL)
        for key in HAPPYWAN_TARIFF_KEYS
    ):
        raise ValueError("HappyWan: тариф отключён или не полностью настроен администратором.")
    for key in HAPPYWAN_TARIFF_KEYS[1:]:
        # Validate all enabled rates before probing even if only one is selected.
        calculate_reserve(rate=rows[key].credits, output_seconds=2)
    return rows


async def get_happywan_quote(
    *,
    get_model_costs: Callable[[Sequence[str]], Awaitable[Sequence[ModelCostRow]]],
    user_id: int,
    recipe: dict[str, Any],
    verified_publication_media: Mapping[str, tuple[MediaKind, float]] | None = None,
    dark_canary_only: bool = False,
) -> HappyWanQuote:
    """Quote against one DB snapshot with complete, explicitly enabled tariffs."""
    payload = build_happywan_payload(recipe)
    rows = validate_happywan_tariffs(await get_model_costs(HAPPYWAN_TARIFF_KEYS), dark_canary_only=dark_canary_only)
    tariff_key = pricing_variant_key(HAPPYWAN_MODEL, resolution=payload["resolution"])
    lengths = (
        await measure_owned_references(payload, user_id=user_id, verified_publication_media=verified_publication_media)
        if verified_publication_media else await measure_owned_references(payload, user_id=user_id)
    )
    reserve = calculate_reserve(
        rate=rows[tariff_key].credits,
        output_seconds=payload.get("duration"),
        input_video_seconds=lengths,
    )
    return HappyWanQuote(reserve, tariff_key, lengths)
