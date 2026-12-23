from __future__ import annotations

import pytest

from api.image_service import MODEL_ASPECT_RATIOS, ImageModel
from bot.keyboards.models import IMAGE_CAPS
from core.model_pricing import image_pricing_keys
from core.neironych_nano3_contract import build_payload


def test_muse_uses_shared_contract_for_text_and_edit():
    model = ImageModel("muse-image-2")
    caps = IMAGE_CAPS[model]
    assert caps["modes"] == ["text", "image"]
    assert caps["max_refs"] == 10
    assert caps["counts"] == [1, 2, 3, 4]
    assert [v for v, _ in caps["quality_options"]] == ["1K", "2K"]
    assert len(MODEL_ASPECT_RATIOS[model]) == 11
    refs = [f"https://example.test/{i}.jpg" for i in range(10)]
    payload = build_payload(model_key=model.value, prompt="edit", image_urls=refs,
                            quality="2K", aspect_ratio="9:21", n=4)
    assert payload["model"] == model.value
    assert payload["n"] == 4
    assert payload["images"] == [{"image_url": ref} for ref in refs]
    assert payload["resolution"] == "2k"
    assert payload["aspect_ratio"] == "9:21"
    for kwargs in ({"quality": "4K"}, {"n": 5}, {"aspect_ratio": "8:1"},
                   {"image_urls": refs + ["https://example.test/11.jpg"]}):
        with pytest.raises(ValueError):
            build_payload(model_key=model.value, prompt="edit", **kwargs)


def test_muse_has_exact_active_quality_keys():
    assert image_pricing_keys("muse-image-2", "basic") == ["muse-image-2"]
    assert image_pricing_keys("muse-image-2", "1K") == ["muse-image-2"]
    assert image_pricing_keys("muse-image-2", "2K") == ["muse-image-2__quality=2K"]
    assert image_pricing_keys("muse-image-2", "4K") == []


@pytest.mark.asyncio
async def test_muse_catalog_and_bot_menu_use_admin_rates(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api import miniapp_routes
    from api.web import generations
    from bot.handlers.image_wizard_v2 import _composer_screen
    from bot.keyboards.models import image_models_kb
    from db.seed import derive_muse_image_2_prices

    rows = [SimpleNamespace(**row) for row in derive_muse_image_2_prices([])]
    assert [(row.model_key, row.credits, row.is_active) for row in rows] == [
        ("muse-image-2", 1.0, True), ("muse-image-2__quality=2K", 1.0, True)
    ]
    assert derive_muse_image_2_prices(rows) == []
    rows[1].credits = 1.5  # existing operator edits must never be overwritten
    assert derive_muse_image_2_prices(rows) == []
    monkeypatch.setattr(miniapp_routes.repo, "get_all_model_costs", AsyncMock(return_value=rows))
    monkeypatch.setattr(miniapp_routes.repo, "resolve_image_model_cost", AsyncMock(
        side_effect=lambda *a, **kw: rows[0] if kw["quality"] == "1K" else rows[1]))
    user = SimpleNamespace(id=42, tg_id=42)
    catalog = await miniapp_routes.list_image_models(AsyncMock(), user)
    assert len(catalog) == 1
    model = catalog[0]
    assert model.key == "muse-image-2"
    assert model.quality_prices == {"1K": 1.0, "2K": 1.5}
    assert model.counts == [1, 2, 3, 4]
    assert model.max_refs == model.repeat_max_refs == 10
    assert model.price_per_output
    assert model.submission_timeout_ms == 110000
    assert any("Muse Image 2" in b.text for row in image_models_kb(rows).inline_keyboard for b in row)
    screen = _composer_screen({"model_key": model.key, "quality": "2K", "count": 4, "credits": 1.5})
    assert "Стоимость: 6" in screen.text and "Количество: 4" in screen.text
    assert "img_v2:count" in {b.callback_data for row in screen.reply_markup.inline_keyboard for b in row}
    result = await generations.image_models(session=AsyncMock(), user=user)
    row = result["data"][0]
    assert (row["key"] if isinstance(row, dict) else row.key) == model.key


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["web", "miniapp", "bot", "web_feed", "miniapp_feed"])
async def test_muse_all_launch_paths_freeze_payload_and_charge_per_image(monkeypatch, surface):
    import json
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api import miniapp_routes as routes
    from api import neironych_image_adapter as transport
    from api import neironych_nano3 as native
    from bot.handlers import image_gen
    from db import repository as repo
    from db.models import GenerationStatus, ImageGenerationAction
    from tests.test_nano_banana_pro_reference_transport import local_launch
    launch = local_launch.__wrapped__(monkeypatch)
    gen = launch.generation
    gen.model, gen.task_id, gen.input_params = "muse-image-2", None, None
    urls = [f"https://example.test/muse-{i}.png" for i in range(4)]
    refs = [f"https://example.test/ref-{i}.png" for i in range(10)]
    events = []
    async def mark(db, gid, marker, **kwargs):
        gen.task_id = marker
        return True

    async def freeze(db, gid, marker, saved):
        assert gen.task_id == marker
        assert saved["model_key"] == gen.model
        assert saved["request_id"] == transport.decode_task_id(marker)
        gen.input_params = json.dumps({native.snapshot_key(gen.model): saved})
        events.append("persist")
        return True

    async def post(payload, **kwargs):
        events.append("post")
        assert payload["model"] == gen.model
        assert payload["n"] == 4 and payload["resolution"] == "2k"
        assert json.loads(json.loads(gen.input_params)[native.snapshot_key(gen.model)]["body_json"]) == payload
        assert payload["images"] == [{"image_url": ref} for ref in refs]
        return urls

    async def finish(db, gid, url, **kwargs):
        assert kwargs["expected_task_id"] == gen.task_id
        assert kwargs["result_urls"] == urls
        gen.status = GenerationStatus.done
        gen.result_url, gen.result_urls = url, json.dumps(urls)
        return gen

    monkeypatch.setattr(repo, "update_generation_task", mark)
    monkeypatch.setattr(repo, "persist_neironych_nano3_submission", freeze)
    monkeypatch.setattr(repo, "finish_generation", finish)
    monkeypatch.setattr(repo, "update_image_session_last_result", AsyncMock())
    monkeypatch.setattr(repo, "resolve_image_model_cost", AsyncMock(return_value=SimpleNamespace(credits=1, is_active=True)))
    monkeypatch.setattr(routes, "_notify_direct_image_result_in_bot", AsyncMock())
    monkeypatch.setattr(native, "validate_reference_bytes", AsyncMock())
    monkeypatch.setattr(transport, "_generate_images", post)
    if surface.endswith("_feed"):
        body = routes.FeedRemixRequest(model=gen.model, reference_urls=refs, mode="image", quality="2K", aspect_ratio="9:16", count=4)
        quote = await routes.quote_feed_remix(77, body, session=launch.session, user=launch.user)
        assert quote["cost_credits"] == 4
        await routes.remix_feed_post(77, body, session=launch.session, user=launch.user, surface=surface.removesuffix("_feed"))
    elif surface == "bot":
        current = await repo.create_image_session(
            launch.session, launch.user.id, gen.model, "image", "9:16", "2K", 4, "Cup", reference_urls=refs)
        assert await image_gen._launch_session_generation(
            source_message=AsyncMock(), state=AsyncMock(), session=launch.session, db_user=launch.user,
            image_session=current, prompt="Cup", action_type=ImageGenerationAction.initial,
            reference_url=refs, parent_generation_id=None, launching_text="Starting", queued_text="Queued")
    else:
        await routes.create_image_generation(
            routes.ImageGenRequest(model=gen.model, prompt="Cup", aspect_ratio="9:16", quality="2K", count=4, reference_urls=refs),
            session=launch.session, user=launch.user, surface=surface)
    assert events == ["persist", "post"]
    assert repo.charge_image_generation.await_args.kwargs["amount"] == 4
    repo.charge_image_generation.assert_awaited_once()
    assert gen.status == GenerationStatus.done
    assert json.loads(gen.result_urls) == urls


@pytest.mark.asyncio
async def test_muse_recovery_cannot_replay_nano3_snapshot(monkeypatch):
    from unittest.mock import AsyncMock

    from api import neironych_image_adapter as transport
    from api import neironych_nano3 as native
    rid = "d9307625-cff7-4341-8280-5a778154ccef"
    monkeypatch.setattr(transport.settings, "NEIRONYCH_API_KEY", "synthetic-key")
    payload = build_payload(model_key="muse-image-2", prompt="cup", n=4)
    saved = native.snapshot(payload, rid)
    post = AsyncMock(return_value=["a", "b", "c", "d"])
    monkeypatch.setattr(transport, "_generate_images", post)
    with pytest.raises(ValueError):
        await native.recover_completed(saved, rid)
    post.assert_not_awaited()
    assert await native.recover_completed(saved, rid, model_key="muse-image-2") == ["a", "b", "c", "d"]
    post.assert_awaited_once_with(payload, request_id=rid, subdir="muse-image-2")


def test_muse_smoke_manifest_targets_real_ordinary_studio():
    import json

    import httpx

    from scripts.run_provider_live_smoke import _run_case
    requests = []
    def respond(request):
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["model"] == "muse-image-2"
            assert body["quality"] == "1K" and body["count"] == 1
            return httpx.Response(202, json={"status": "pending", "id": 123})
        return httpx.Response(200, json={"status": "done", "result_url": "https://example.test/result.png"})
    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        assert _run_case(http, "https://example.test", "image.muse2", poll_interval=0)["status"] == "completed"
    assert requests == [("POST", "/api/v1/generate/image"), ("GET", "/api/v1/generations/123")]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_refs", [False, True])
async def test_muse_http_transport_preserves_image_results(monkeypatch, with_refs):
    import base64
    import io
    import json
    from unittest.mock import AsyncMock, MagicMock

    import httpx
    from PIL import Image

    from api import neironych_image_adapter as transport
    from api import neironych_nano3 as native

    rid = "d9307625-cff7-4341-8280-5a778154ccef"
    original_bytes = []
    for fmt in ("PNG", "JPEG", "PNG", "JPEG"):
        f = io.BytesIO()
        Image.new("RGB", (16, 16), "blue").save(f, format=fmt)
        original_bytes.append(f.getvalue())
    refs = ["https://example.test/photo.png"] if with_refs else []
    snapshot = AsyncMock()

    def respond(request):
        snapshot.assert_awaited_once()
        expected_path = "/v1/images/edits" if refs else "/v1/images/generations"
        assert request.url.path == expected_path
        assert request.headers["Idempotency-Key"] == rid
        body = json.loads(request.content)
        assert body["model"] == "muse-image-2" and body["n"] == 4
        return httpx.Response(200, json={"data": [
            {"b64_json": base64.b64encode(raw).decode()} for raw in original_bytes
        ]})

    client = httpx.AsyncClient
    monkeypatch.setattr(transport.httpx, "AsyncClient", lambda **kw: client(
        transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(transport.settings, "NEIRONYCH_API_KEY", "synthetic-key")
    monkeypatch.setattr(native, "validate_reference_bytes", AsyncMock())
    save = MagicMock(side_effect=[f"https://example.test/{i}" for i in range(4)])
    monkeypatch.setattr(transport, "save_public_file", save)
    urls = await native.generate(model_key="muse-image-2", prompt="cup", image_urls=refs,
                                 n=4, request_id=rid, before_submit=snapshot)
    assert len(urls) == 4
    assert save.call_count == 4
    assert [call.args[0] for call in save.call_args_list] == original_bytes


@pytest.mark.asyncio
async def test_muse_disabled_admin_price_is_not_replaced_by_another_quality(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from db import repository as repo

    base = SimpleNamespace(credits=1)
    variant = SimpleNamespace(credits=2)
    costs = {"muse-image-2": base, "muse-image-2__quality=2K": variant}
    monkeypatch.setattr(repo, "get_first_active_model_cost", AsyncMock(
        side_effect=lambda session, keys: next((costs[k] for k in keys if k in costs), None)))
    assert await repo.resolve_image_model_cost(None, "muse-image-2", quality="2K") is variant
    costs.pop("muse-image-2__quality=2K")
    assert await repo.resolve_image_model_cost(None, "muse-image-2", quality="2K") is None
    assert await repo.resolve_image_model_cost(None, "muse-image-2", quality="1K") is base
    costs.pop("muse-image-2")
    costs["muse-image-2__quality=2K"] = variant
    assert await repo.resolve_image_model_cost(None, "muse-image-2", quality="2K") is None
