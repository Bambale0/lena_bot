"""Finite text-only canonical photo contracts. Unknown models fail closed."""

from dataclasses import dataclass

from api import neironych_image_adapter as transport
from api import neironych_nano2 as nb2
from core.config import settings
from core.provider_routing import get_nano2_route, get_nano21_route

MAX_PROMPT_BYTES = 16000


@dataclass(frozen=True)
class Contract:
    model: str
    revision: str

    def payload(self, prompt):
        builder = (
            nb2.build_payload if self.model == nb2.MODEL else transport.build_nano_banana21_payload
        )
        return builder(prompt=prompt, image_urls=[], aspect_ratio="1:1", quality="1K")

    async def route(self, session):
        getter = get_nano2_route if self.model == nb2.MODEL else get_nano21_route
        return await getter(session)

    def item(self):
        return {
            "model_key": self.model,
            "provider_model": self.model,
            "kind": "image",
            "contract_revision": self.revision,
            "variants": [
                {
                    "mode": "text",
                    "settings": {"quality": "1K", "aspect_ratio": "1:1", "count": 1},
                    "max_prompt_bytes": MAX_PROMPT_BYTES,
                    "max_prompt_chars": None,
                }
            ],
        }


CONTRACTS = {
    nb2.MODEL: Contract(nb2.MODEL, "canonical-nb2-text-1k-1to1-v1"),
    transport.MODEL_NAME: Contract(transport.MODEL_NAME, "canonical-nb21-text-1k-1to1-v1"),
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
