"""Finite signed canonical catalog: no unsupported or paid route disclosure."""

import hashlib
import json

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import update
from test_canonical_nb2_admission import pg  # noqa:F401
from test_internal_identity import SECRET, headers

from api import internal_catalog, internal_generation_read, internal_identity
from db.canonical_generation_models import CanonicalQuote
from db.models import ModelCost, ProviderRoutingSetting, User
from db.session import get_session


def _digest(items):
    return hashlib.sha256(
        json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


@pytest.mark.asyncio
async def test_catalog_active_exact_variant_and_signed_quote_limits(pg, monkeypatch):  # noqa:F811
    settings = internal_identity.settings
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(settings, "APIX_CANONICAL_CATALOG_ENABLED", False)
    monkeypatch.setattr(settings, "APIX_CANONICAL_CATALOG_MAX_SUBJECTS", [101, 102, 999])
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_WORKER_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MAX_SUBJECTS", [101])
    monkeypatch.setattr(
        settings, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {"nano-banana-2": [101, 102]}
    )
    monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_MODEL_KEYS", [])
    app = FastAPI()
    app.include_router(internal_catalog.router)
    app.include_router(internal_generation_read.router)

    async def session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = session
    path = "/internal/v1/catalog"
    quote_path = "/internal/v1/generations/quote"
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test.example"
    ) as client:

        async def get(actor=101):
            return await client.get(path, headers=headers("GET", path, actor=actor))

        async def quote(prompt):
            raw = json.dumps(
                {
                    "model": "nano-banana-2",
                    "prompt": prompt,
                    "quality": "1K",
                    "aspect_ratio": "1:1",
                    "count": 1,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode()
            return await client.post(
                quote_path, content=raw, headers=headers("POST", quote_path, body=raw)
            )

        def empty(response):
            assert response.status_code == 200 and response.json() == {
                "revision": _digest([]),
                "items": [],
            }

        assert (await get()).status_code == 404
        monkeypatch.setattr(settings, "APIX_CANONICAL_CATALOG_ENABLED", True)
        assert (await client.get(path)).status_code == 401
        assert (await get(999)).status_code == 404
        assert (await get(103)).status_code == 404
        empty(await get())
        assert (await quote("apple")).status_code == 503
        monkeypatch.setattr(
            settings,
            "APIX_CANONICAL_GENERATION_MODEL_KEYS",
            ["nano-banana-2", "happywan", "imaginary-model"],
        )
        expected = [
            {
                "model_key": "nano-banana-2",
                "provider_model": "nano-banana-2",
                "kind": "image",
                "contract_revision": "canonical-nb2-text-1k-1to1-v1",
                "variants": [
                    {
                        "mode": "text",
                        "settings": {"quality": "1K", "aspect_ratio": "1:1", "count": 1},
                        "max_prompt_bytes": 16000,
                        "max_prompt_chars": None,
                    }
                ],
            }
        ]
        actual = (await get()).json()
        assert actual == {"revision": _digest(expected), "items": expected}
        assert (await get()).json() == actual
        empty(await get(102))  # linked, catalog approved, not generation approved
        assert (await quote("x" * 16001)).status_code == 422
        assert (await quote("\x01" * 16000)).status_code == 413
        accepted = await quote("😀" * 4000)
        assert accepted.status_code == 201
        async with pg() as s:
            row = await s.get(CanonicalQuote, accepted.json()["quote_id"])
            assert row.payload["payload"]["prompt"] == "😀" * 4000
        async with pg.begin() as s:
            await s.execute(update(ModelCost).values(is_active=False))
        empty(await get())
        async with pg.begin() as s:
            await s.execute(update(ModelCost).values(is_active=True))
            await s.execute(update(ProviderRoutingSetting).values(primary_provider="nexus"))
        empty(await get())
        async with pg.begin() as s:
            await s.execute(update(ProviderRoutingSetting).values(primary_provider="neironych"))
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_WORKER_ENABLED", False)
        empty(await get())
        monkeypatch.setattr(settings, "APIX_CANONICAL_GENERATION_WORKER_ENABLED", True)
        async with pg.begin() as s:
            await s.execute(update(User).where(User.tg_id == 1).values(is_banned=True))
        assert (await get()).status_code == 404
