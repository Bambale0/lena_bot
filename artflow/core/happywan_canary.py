"""A fail-closed one-shot production QA scope, separate from public model activation."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Annotated
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from core.config import settings

CANARY_PROMPT = "Use @Video 1 as the motion guide for a two-second clip of abstract colored shapes. No people or text."
CANARY_VIDEO_SHA256 = "f6e20fb437c65e1a2ea67eec1be7deedd0629f50510977ac2435221eebed7de7"
CANARY_RATE = Decimal("2")
CANARY_SECONDS = Decimal("4.00")
CANARY_CREDITS = Decimal("8.000000")


class CanaryScope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    trial_id: UUID
    owner_id: Annotated[int, Field(strict=True, gt=0)]
    telegram_id: Annotated[int, Field(strict=True, gt=0)]
    trend_id: Annotated[int, Field(strict=True, gt=0)]
    video_sha256: Annotated[str, Field(strict=True, pattern=r"^[a-f0-9]{64}$")]
    max_provider_rate_rub: Annotated[Decimal, Field(gt=0, le=Decimal("3.063125"))]
    expires_at: datetime

    @field_validator("trial_id")
    @classmethod
    def _trial_must_be_v4(cls, value: UUID) -> UUID:
        if value.version != 4:
            raise ValueError("Invalid trial ID")
        return value

    @field_validator("video_sha256")
    @classmethod
    def _only_the_reviewed_synthetic_asset(cls, value: str) -> str:
        if value != CANARY_VIDEO_SHA256:
            raise ValueError("Unreviewed canary media")
        return value

    def live(self, now: datetime) -> bool:
        return bool(self.expires_at.utcoffset() is not None
                    and now < self.expires_at <= now + timedelta(hours=2))

    def allows(self, user, trend_id: int) -> bool:
        return self.trend_id == trend_id and self.owner_id == user.id and self.telegram_id == user.tg_id


def active_canary(now: datetime | None = None) -> CanaryScope | None:
    raw = settings.HAPPYWAN_CANARY_SCOPE
    if not raw:
        return None
    try:
        scope = CanaryScope.model_validate_json(raw)
    except ValidationError:
        return None
    return scope if scope.live(now or datetime.now(timezone.utc)) else None


def enforce_canary_scenario(scope: CanaryScope, recipe: dict, quote, grants: dict[str, str]) -> None:
    # Only the approved synthetic fixture, no client references/real people,
    # no alternate resolution, no second run, no configurable customer price.
    if (
        recipe.get("scenario") != "reference" or recipe.get("prompt") != CANARY_PROMPT
        or recipe.get("resolution") != "480p" or recipe.get("duration") != 2 or recipe.get("generate_audio") is not False
        or recipe.get("image_urls") or recipe.get("audio_urls") or len(recipe.get("video_urls", [])) != 1
        or list(grants.values()) != [scope.video_sha256]
        or len(quote.input_video_seconds) != 1 or Decimal(str(quote.input_video_seconds[0])) != 2
        or quote.reserve.rate != CANARY_RATE or quote.reserve.billed_seconds != CANARY_SECONDS
        or quote.reserve.credits != CANARY_CREDITS
    ):
        raise ValueError("Canary is limited to one synthetic 480p 2s trend run")
