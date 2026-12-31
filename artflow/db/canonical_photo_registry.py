"""Finite text-only canonical photo contracts. Unknown models fail closed."""

from dataclasses import dataclass

from api import neironych_image_adapter as transport
from api import neironych_nano2 as nb2
from api import neironych_nano3 as nb3
from api import neironych_nano_pro_runtime as pro
from core.canonical_gpt_storage import available as gpt_storage_available
from core.config import settings
from core.neironych_nano3_contract import MULTI_IMAGE_MODELS, MUSE_MODEL
from core.provider_routing import (
    ProviderRoute,
    get_gpt2_route,
    get_gpt25_route,
    get_nano2_route,
    get_nano21_route,
    get_nano_pro_route,
    get_seedream5_route,
)
from db import canonical_gpt_adapter as gpt
from db import canonical_seedream5_adapter as seedream5
from db import canonical_video_adapter as video
from db.models import ProviderRoutingSetting

MAX_PROMPT_BYTES = 16000


@dataclass(frozen=True)
class Contract:
    model: str
    revision: str
    kind: str = "image"
    provider_model: str | None = None
    max_prompt_bytes: int = MAX_PROMPT_BYTES
    max_prompt_chars: int | None = None
    quality: str = "1K"

    def payload(self, prompt):
        if self.model in video.VIDEO_ADAPTERS:
            return video.VIDEO_ADAPTERS[self.model]().canonical_payload(prompt)
        if self.model == seedream5.MODEL:
            return seedream5.canonical_payload(prompt)
        if self.model in gpt.MODELS:
            return gpt.canonical_payload(self.model, prompt)
        params = dict(prompt=prompt, image_urls=[], aspect_ratio="1:1", quality="1K")
        if self.model == nb2.MODEL:
            return nb2.build_payload(**params)
        if self.model == transport.MODEL_NAME:
            return transport.build_nano_banana21_payload(**params)
        if self.model in MULTI_IMAGE_MODELS:
            return nb3.build_payload(**params, n=1, model_key=self.model)
        if self.model == pro.MODEL:
            return pro.build_payload(**params)
        raise ValueError("Unsupported canonical photo contract")

    async def route(self, session):
        if self.model in gpt.MODELS:
            try:
                route = await (get_gpt2_route(session) if self.model == gpt.GPT2 else get_gpt25_route(session))
            except ValueError:
                return ProviderRoute(self.model, "unavailable", "database")
            if not settings.NEIRONYCH_API_KEY.strip() or not gpt_storage_available():
                return ProviderRoute(self.model, "unavailable", route.source)
            return route
        if self.model == seedream5.MODEL:
            route = await get_seedream5_route(session)
            if not settings.NEIRONYCH_API_KEY.strip():
                return ProviderRoute(self.model, "unavailable", route.source)
            return route
        if self.model in video.VIDEO_ADAPTERS:
            row = await session.get(ProviderRoutingSetting, self.model)
            primary = settings.SEEDANCE_PRIMARY_PROVIDER if self.model == video.SEEDANCE_MODEL else "neironych"
            # Never override the configured primary with a conflicting route row.
            if row and row.primary_provider != primary:
                primary = "unavailable"
            return ProviderRoute(self.model, primary, "database" if row else "configured")
        if self.model in MULTI_IMAGE_MODELS:
            # Existing TG image_service is hardwired to direct Neironych for
            # multi-image models; no alternate route. Refuse contradictory
            # explicit routing data if configured in future.
            row = await session.get(ProviderRoutingSetting, self.model)
            primary = row.primary_provider if row else "neironych"
            if self.model == MUSE_MODEL and not settings.NEIRONYCH_API_KEY.strip():
                primary = "unavailable"
            return ProviderRoute(
                self.model,
                primary,
                "database" if row else "hardwired",
            )
        getter = {
            nb2.MODEL: get_nano2_route,
            transport.MODEL_NAME: get_nano21_route,
            pro.MODEL: get_nano_pro_route,
        }[self.model]
        return await getter(session)

    def item(self):
        return {
            "model_key": self.model,
            "provider_model": self.provider_model or self.model,
            "kind": self.kind,
            "contract_revision": self.revision,
            "variants": [
                {
                    "mode": "text",
                    "settings": dict(video.SETTINGS) if self.kind == "video" else {"quality": self.quality, "aspect_ratio": "1:1", "count": 1},
                    "max_prompt_bytes": self.max_prompt_bytes,
                    "max_prompt_chars": self.max_prompt_chars,
                }
            ],
        }


CONTRACTS = {
    video.HAPPYWAN_MODEL: Contract(video.HAPPYWAN_MODEL, video.REVISION, "video", max_prompt_bytes=60000, max_prompt_chars=20000),
    video.SEEDANCE_MODEL: Contract(video.SEEDANCE_MODEL, video.SEEDANCE_REVISION, "video", video.SEEDANCE_PROVIDER_MODEL, 40000),
    nb2.MODEL: Contract(nb2.MODEL, "canonical-nb2-text-1k-1to1-v1"),
    transport.MODEL_NAME: Contract(transport.MODEL_NAME, "canonical-nb21-text-1k-1to1-v1"),
    nb3.MODEL: Contract(nb3.MODEL, "canonical-nb3-text-1k-1to1-v1"),
    MUSE_MODEL: Contract(MUSE_MODEL, "canonical-muse2-text-1k-1to1-v1"),
    seedream5.MODEL: Contract(seedream5.MODEL, seedream5.REVISION, provider_model=seedream5.PROVIDER_MODEL, max_prompt_bytes=20000, max_prompt_chars=5000, quality=seedream5.QUALITY),
    gpt.GPT2: Contract(gpt.GPT2, gpt.REVISIONS[gpt.GPT2], provider_model=gpt.MODELS[gpt.GPT2], quality=gpt.QUALITY),
    gpt.SUNBURST: Contract(gpt.SUNBURST, gpt.REVISIONS[gpt.SUNBURST], provider_model=gpt.MODELS[gpt.SUNBURST], quality=gpt.QUALITY),
    pro.MODEL: Contract(pro.MODEL, "canonical-nbpro-text-1k-1to1-v1"),
}


def allowed_models(subject):
    """Intersection only; a configured unknown model never becomes a contract."""
    if subject not in settings.APIX_CANONICAL_GENERATION_MAX_SUBJECTS:
        return frozenset()
    return frozenset(
        model
        for model in CONTRACTS
        if model in settings.APIX_CANONICAL_GENERATION_MODEL_KEYS
        and subject in settings.APIX_CANONICAL_GENERATION_MODEL_SUBJECTS.get(model, ())
    )
