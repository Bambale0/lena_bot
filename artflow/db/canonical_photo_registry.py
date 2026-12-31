"""Finite text-only canonical photo contracts. Unknown models fail closed."""

from dataclasses import dataclass

from api import neironych_image_adapter as transport
from api import neironych_nano2 as nb2
from api import neironych_nano3 as nb3
from api import neironych_nano_pro_runtime as pro
from core.config import settings
from core.provider_routing import (
    ProviderRoute,
    get_nano2_route,
    get_nano21_route,
    get_nano_pro_route,
)
from db import canonical_video_adapter as video
from db.models import ProviderRoutingSetting

MAX_PROMPT_BYTES = 16000


@dataclass(frozen=True)
class Contract:
    model: str
    revision: str
    kind: str = "image"

    def payload(self, prompt):
        if self.model == video.HAPPYWAN_MODEL:
            return video.payload_for(prompt)
        params = dict(prompt=prompt, image_urls=[], aspect_ratio="1:1", quality="1K")
        if self.model == nb2.MODEL:
            return nb2.build_payload(**params)
        if self.model == transport.MODEL_NAME:
            return transport.build_nano_banana21_payload(**params)
        if self.model == nb3.MODEL:
            return nb3.build_payload(**params, n=1, model_key=self.model)
        if self.model == pro.MODEL:
            return pro.build_payload(**params)
        raise ValueError("Unsupported canonical photo contract")

    async def route(self, session):
        if self.model == video.HAPPYWAN_MODEL:
            row = await session.get(ProviderRoutingSetting, self.model)
            return ProviderRoute(self.model, row.primary_provider if row else "neironych", "database" if row else "hardwired")
        if self.model == nb3.MODEL:
            # Existing TG image_service is hardwired to direct Neironych for
            # multi-image models; no alternate route. Refuse contradictory
            # explicit routing data if configured in future.
            row = await session.get(ProviderRoutingSetting, self.model)
            return ProviderRoute(
                self.model,
                row.primary_provider if row else "neironych",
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
            "provider_model": self.model,
            "kind": self.kind,
            "contract_revision": self.revision,
            "variants": [
                {
                    "mode": "text",
                    "settings": dict(video.SETTINGS) if self.kind == "video" else {"quality": "1K", "aspect_ratio": "1:1", "count": 1},
                    "max_prompt_bytes": 60000 if self.kind == "video" else MAX_PROMPT_BYTES,
                    "max_prompt_chars": 20000 if self.kind == "video" else None,
                }
            ],
        }


CONTRACTS = {
    video.HAPPYWAN_MODEL: Contract(video.HAPPYWAN_MODEL, video.REVISION, "video"),
    nb2.MODEL: Contract(nb2.MODEL, "canonical-nb2-text-1k-1to1-v1"),
    transport.MODEL_NAME: Contract(transport.MODEL_NAME, "canonical-nb21-text-1k-1to1-v1"),
    nb3.MODEL: Contract(nb3.MODEL, "canonical-nb3-text-1k-1to1-v1"),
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
