from __future__ import annotations

from datetime import datetime
from typing import Any

from core.trend_user_fields import (
    legacy_trend_user_fields,
    normalize_configured_trend_user_fields,
)
from db.models import PromptStatus, UserPrompt

TREND_TAG = "trend"
TREND_VIDEO_TAG = "trend-video"
TREND_PREFIX = "trend-"
TREND_CATEGORY_PREFIX = "trend-category:"
DEFAULT_TREND_CATEGORY = "featured"
TREND_CATEGORIES: dict[str, dict[str, str]] = {
    "featured": {"title": "Тренды", "emoji": "🔥"},
    "photo-video": {"title": "Фото → видео", "emoji": "🎬"},
    "portrait": {"title": "Портреты", "emoji": "✨"},
    "cartoon": {"title": "Мультфильм", "emoji": "🎨"},
    "animals": {"title": "С животными", "emoji": "🦁"},
    "holidays": {"title": "Праздники", "emoji": "🎉"},
    "style": {"title": "Образы", "emoji": "💫"},
}


def normalized_tags(prompt_or_tags: UserPrompt | list[str] | tuple[str, ...] | None) -> set[str]:
    raw = getattr(prompt_or_tags, "tags", prompt_or_tags) or []
    return {str(item).strip().lower() for item in raw if str(item or "").strip()}


def is_trend_prompt(prompt: UserPrompt | None) -> bool:
    return bool(prompt and TREND_TAG in normalized_tags(prompt))


def trend_kind(prompt: UserPrompt) -> str:
    tags = normalized_tags(prompt)
    return "video" if TREND_VIDEO_TAG in tags else "image"


def _tag_value(tags: set[str], prefix: str) -> str | None:
    for tag in tags:
        if tag.startswith(prefix):
            value = tag[len(prefix):].strip()
            if value:
                return value
    return None


def normalize_trend_category(value: Any) -> str:
    category = str(value or "").strip().lower()
    return category if category in TREND_CATEGORIES else DEFAULT_TREND_CATEGORY


def trend_category(prompt: UserPrompt) -> str:
    relation = getattr(prompt, "trend_category_record", None)
    relation_key = str(getattr(relation, "key", "") or "").strip().lower()
    if relation_key:
        return relation_key
    # Preserve an unknown legacy key verbatim until an administrator resolves
    # it. Writers still use normalize_trend_category during the compatibility
    # phase, so unvalidated new keys cannot enter through the old endpoints.
    legacy_key = _tag_value(normalized_tags(prompt), TREND_CATEGORY_PREFIX)
    return legacy_key or DEFAULT_TREND_CATEGORY


def legacy_trend_category(prompt: UserPrompt) -> str | None:
    """Return the mirrored tag key without applying relation/fallback precedence."""

    return _tag_value(normalized_tags(prompt), TREND_CATEGORY_PREFIX)


def mirror_trend_category_tag(tags: list[str], category_key: str) -> list[str]:
    """Mirror an already validated DB key while preserving all other settings tags."""

    key = str(category_key or "").strip().lower()
    if not key:
        raise ValueError("Trend category is required")
    kept = [item for item in tags if not str(item).lower().startswith(TREND_CATEGORY_PREFIX)]
    return list(dict.fromkeys([*kept, f"{TREND_CATEGORY_PREFIX}{key}"]))


def trend_category_payload(category: str, relation: Any = None) -> dict[str, str]:
    key = str(category or "").strip().lower() or DEFAULT_TREND_CATEGORY
    relation_key = str(getattr(relation, "key", "") or "").strip().lower()
    if relation_key == key:
        return {
            "key": key,
            "title": str(getattr(relation, "title", "") or key),
            "emoji": TREND_CATEGORIES.get(key, {}).get("emoji", ""),
        }
    meta = TREND_CATEGORIES.get(key)
    if meta:
        return {"key": key, "title": meta["title"], "emoji": meta["emoji"]}
    return {"key": key, "title": key, "emoji": ""}


def trend_user_fields(prompt: UserPrompt) -> list[dict[str, Any]]:
    stored = getattr(prompt, "trend_user_fields", None)
    if stored is not None:
        return normalize_configured_trend_user_fields(stored)
    return legacy_trend_user_fields(str(getattr(prompt, "prompt_text", "") or ""))


def trend_settings(prompt: UserPrompt) -> dict[str, Any]:
    """Structured resolver for legacy tag-backed trends.

    This remains server-side only for normal user flows. Public trend payloads must
    never expose these settings because they include generation parameters that the
    frontend must not be able to alter.
    """
    tags = normalized_tags(prompt)
    kind = trend_kind(prompt)
    duration_raw = _tag_value(tags, "trend-duration:")
    try:
        duration = int(duration_raw) if duration_raw else None
    except (TypeError, ValueError):
        duration = None

    requires_reference = "trend-requires-reference" in tags
    scenario = _tag_value(tags, "trend-scenario:")
    if scenario in {"image", "imgtxt", "i2v"}:
        requires_reference = True

    return {
        "scenario": scenario or ("image" if requires_reference else "text"),
        "duration": duration,
        "ratio": _tag_value(tags, "trend-ratio:"),
        "quality": _tag_value(tags, "trend-quality:"),
        "resolution": _tag_value(tags, "trend-resolution:"),
        "requires_reference": True,
        "kind": kind,
        "category": trend_category(prompt),
        "settings_version": 1,
        "user_fields": trend_user_fields(prompt),
    }


def build_trend_tags(kind: str, settings: dict[str, Any] | None = None) -> list[str]:
    kind = "video" if str(kind).lower() == "video" else "image"
    settings = dict(settings or {})
    tags = [TREND_TAG, f"{TREND_CATEGORY_PREFIX}{normalize_trend_category(settings.get('category'))}"]
    if kind == "video":
        tags.append(TREND_VIDEO_TAG)

    scenario = str(settings.get("scenario") or "").strip().lower()
    if scenario:
        tags.append(f"trend-scenario:{scenario}")
    duration = settings.get("duration")
    if duration not in (None, ""):
        tags.append(f"trend-duration:{int(duration)}")
    ratio = str(settings.get("ratio") or "").strip()
    if ratio:
        tags.append(f"trend-ratio:{ratio}")
    quality = str(settings.get("quality") or "").strip()
    if quality:
        tags.append(f"trend-quality:{quality}")
    resolution = str(settings.get("resolution") or "").strip()
    if resolution:
        tags.append(f"trend-resolution:{resolution}")
    if bool(settings.get("requires_reference")):
        tags.append("trend-requires-reference")
    return list(dict.fromkeys(tags))


def trend_is_public(prompt: UserPrompt | None) -> bool:
    return bool(
        is_trend_prompt(prompt)
        and prompt.status == PromptStatus.approved
        and prompt.is_public
    )


def trend_public_payload(prompt: UserPrompt) -> dict[str, Any]:
    created_at: datetime | None = getattr(prompt, "created_at", None)
    category = trend_category_payload(
        trend_category(prompt), getattr(prompt, "trend_category_record", None)
    )
    kind = trend_kind(prompt)
    return {
        "id": int(prompt.id),
        "kind": kind,
        "category": category["key"],
        "category_title": category["title"],
        "category_emoji": category["emoji"],
        "title": prompt.title,
        "description": prompt.description,
        **({"studio": "happywan-curated"} if getattr(prompt, "model", None) == "happywan" else {}),
        "user_photo_hint": "Загрузите одно чёткое фото. Остальные настройки тренда уже сохранены.",
        "user_fields": trend_user_fields(prompt),
        "preview_url": prompt.preview_url,
        "status": "active" if trend_is_public(prompt) else "inactive",
        "uses_count": int(prompt.uses_count or 0),
        "likes": int(prompt.likes or 0),
        "created_at": created_at.isoformat() if created_at else "",
    }


def trend_admin_payload(prompt: UserPrompt) -> dict[str, Any]:
    payload = trend_public_payload(prompt)
    payload.update({
        "prompt_template": prompt.prompt_text,
        "model": prompt.model,
        "settings": trend_settings(prompt),
        "status": getattr(prompt.status, "value", str(prompt.status)),
        "is_public": bool(prompt.is_public),
        "author_id": int(prompt.author_id),
    })
    return payload
