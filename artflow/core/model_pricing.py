from __future__ import annotations

from typing import Iterable

from core.neironych_nano3_contract import CONTRACTS

QUALITY_LABELS: dict[str, str] = {
    "basic": "2K",
    "high": "4K",
    "1K": "1K",
    "2K": "2K",
    "4K": "4K",
}

RESOLUTION_LABELS: dict[str, str] = {
    "std": "Std",
    "pro": "Pro",
    "2K": "2K",
    "4K": "4K",
    "480p": "480p",
    "720p": "720p",
    "1080p": "1080p",
    "4k": "4K",
}

_PRICING_OPTION_NAMES = {"quality", "duration", "resolution"}


def split_pricing_variant_key(model_key: str) -> tuple[str, dict[str, str]]:
    """Separate a database pricing key from the provider runtime model id.

    Pricing rows may add ``__quality=...``, ``__duration=...`` or
    ``__resolution=...`` suffixes. Those suffixes are lookup metadata and must
    never be sent to a provider as part of the model id.
    """

    base, separator, suffix = str(model_key or "").partition("__")
    if not separator or not base or not suffix:
        return model_key, {}
    options: dict[str, str] = {}
    for part in suffix.split("__"):
        name, equals, value = part.partition("=")
        if not equals or name not in _PRICING_OPTION_NAMES or not value:
            return model_key, {}
        options[name] = value
    return base, options


def pricing_variant_key(
    model_key: str,
    *,
    quality: str | None = None,
    duration: int | None = None,
    resolution: str | None = None,
) -> str:
    parts: list[str] = []
    if quality:
        parts.append(f"quality={quality}")
    if duration is not None:
        parts.append(f"duration={duration}")
    if resolution:
        parts.append(f"resolution={resolution}")
    if not parts:
        return model_key
    return f"{model_key}__{'__'.join(parts)}"


def image_pricing_keys(model_key: str, quality: str | None = None) -> list[str]:
    if model_key in CONTRACTS:
        resolved = str(quality or "1K").upper()
        if resolved == "BASIC":
            resolved = "1K"
        if resolved == "1K":
            return [model_key]
        if resolved in CONTRACTS[model_key].qualities:
            return [pricing_variant_key(model_key, quality=resolved)]
        return []
    keys: list[str] = []
    if quality:
        keys.append(pricing_variant_key(model_key, quality=quality))
    keys.append(model_key)
    return _unique(keys)


def video_pricing_keys(
    model_key: str,
    *,
    duration: int | None = None,
    resolution: str | None = None,
) -> list[str]:
    """Pricing lookup: full match → resolution-only → duration-only → base."""
    keys: list[str] = []
    if resolution and duration is not None:
        keys.append(pricing_variant_key(model_key, duration=duration, resolution=resolution))
    if resolution:
        keys.append(pricing_variant_key(model_key, resolution=resolution))
    if duration is not None:
        keys.append(pricing_variant_key(model_key, duration=duration))
    keys.append(model_key)
    return _unique(keys)


def quality_label(value: str | None) -> str | None:
    if not value:
        return None
    return QUALITY_LABELS.get(value, value)


def resolution_label(value: str | None) -> str | None:
    if not value:
        return None
    return RESOLUTION_LABELS.get(value, value)


def duration_label(value: int | None) -> str | None:
    if value is None:
        return None
    return f"{value} сек"


def _unique(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result
