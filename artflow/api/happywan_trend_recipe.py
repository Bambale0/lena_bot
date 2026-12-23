"""Canonical curated HappyWan recipe; public views never serialize private fields.

Callers must enforce the current publication revision and resolve each opaque
asset with the appropriate owner/explicit publication grant. Resolvers must not
accept URLs supplied by a reader or import assets from generation history.
"""
from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.happywan_checkout import HappyWanInput
from api.happywan_contract import HAPPYWAN_PROMPT_MAX_CHARS, build_happywan_payload

Kind = Literal["image", "video", "audio"]
AssetHandle = Annotated[str, Field(strict=True, pattern=r"^[a-zA-Z0-9_-]{20,128}$")]
SlotId = Annotated[str, Field(strict=True, pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
CAP = {"image": 50, "video": 10, "audio": 10}
# Only used to check canonical prompt/controller validity at publication.
# These placeholders must never leave the validation function.
VALIDATION_ASSET = "https://example.invalid/validation-only/"


class Slot(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: SlotId
    kind: Kind
    title: Annotated[str, Field(strict=True, min_length=1, max_length=80)]
    fixed_publication_asset: AssetHandle | None = None
    required: Annotated[bool, Field(strict=True)] = True

    def public(self) -> dict:
        return {"id": self.id, "kind": self.kind, "title": self.title,
                "replaceable": self.fixed_publication_asset is None, "required": self.required}


class TrendRecipe(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    prompt: Annotated[str, Field(strict=True, min_length=1, max_length=HAPPYWAN_PROMPT_MAX_CHARS)]
    options: HappyWanInput
    slots: Annotated[tuple[Slot, ...], Field(max_length=70)]

    @model_validator(mode="after")
    def validate_publication(self) -> TrendRecipe:
        if self.options.image_urls or self.options.video_urls or self.options.audio_urls:
            raise ValueError("Каталог не принимает ссылки на закрытые материалы")
        if len({s.id for s in self.slots}) != len(self.slots):
            raise ValueError("Имена слотов должны быть уникальными")
        for kind, cap in CAP.items():
            if sum(s.kind == kind for s in self.slots) > cap:
                raise ValueError("Слишком много слотов одного типа")
        for kind in CAP:
            saw_optional = False
            for slot in (s for s in self.slots if s.kind == kind):
                if not slot.required:
                    if slot.fixed_publication_asset:
                        raise ValueError("Фиксированный файл должен быть обязательным")
                    saw_optional = True
                elif saw_optional:
                    raise ValueError("Необязательные позиции должны идти после обязательных своего типа")
        synthetic = {s.id: VALIDATION_ASSET + s.id for s in self.slots if s.required}
        # Omitting all optional inputs must be valid; a template may not bind a
        # required prompt token to an optional attachment.
        build_happywan_payload(self._assemble(synthetic))
        return self

    def public(self) -> dict:
        """Explicit projection; not model_dump(), which contains private fields."""
        return {"scenario": self.options.scenario, "resolution": self.options.resolution,
                "duration": self.options.duration, "aspect_ratio": self.options.aspect_ratio,
                "generate_audio": self.options.generate_audio,
                "slots": [s.public() for s in self.slots]}

    def _assemble(self, resolved: Mapping[str, str]) -> dict:
        payload = self.options.recipe(self.prompt)
        for kind in CAP:
            payload[f"{kind}_urls"] = [resolved[s.id] for s in self.slots if s.kind == kind and s.id in resolved]
        return payload


AssetResolver = Callable[[Kind, str], Awaitable[str]]


async def assemble_authorized_recipe(
    recipe: TrendRecipe,
    reader_assets: Mapping[str, str],
    *,
    resolve_publication_asset: AssetResolver,
    resolve_reader_asset: AssetResolver,
) -> dict:
    """Resolve all required inputs; fixed slots cannot be supplied by a reader.

    The audience/scope of each resolver is bound by the caller, not by a client.
    Returned URLs are private internal worker inputs.
    """
    reader_slots = {s.id for s in recipe.slots if s.fixed_publication_asset is None}
    required = {s.id for s in recipe.slots if s.fixed_publication_asset is None and s.required}
    if not required <= set(reader_assets) <= reader_slots:
        raise ValueError("Заполни свои обязательные слоты; фиксированные материалы заменять нельзя")
    if any(not isinstance(handle, str) or not re.fullmatch(r"[a-zA-Z0-9._-]{20,4096}", handle)
           for handle in reader_assets.values()):
        raise ValueError("Загрузи материалы в студии; прямые ссылки не принимаются")
    for kind in CAP:
        omitted = False
        for slot in (s for s in recipe.slots if s.kind == kind and not s.required):
            if slot.id not in reader_assets:
                omitted = True
            elif omitted:
                raise ValueError("Сначала заполни предыдущий необязательный слот такого типа")
    resolved = {}
    for slot in recipe.slots:
        if slot.fixed_publication_asset is None:
            if slot.id not in reader_assets:
                continue
            url = await resolve_reader_asset(slot.kind, reader_assets[slot.id])
        else:
            url = await resolve_publication_asset(slot.kind, slot.fixed_publication_asset)
        resolved[slot.id] = url
    result = recipe._assemble(resolved)
    build_happywan_payload(result)
    return result
