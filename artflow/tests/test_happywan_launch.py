import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from api.happywan_contract import HAPPYWAN_MODEL
from api.happywan_launch import get_happywan_quote
from core.model_pricing import pricing_variant_key


def tariff(key, credits, active=True):
    return SimpleNamespace(model_key=key, credits=credits, is_active=active, gen_type="video")


def book():
    rows = {HAPPYWAN_MODEL: tariff(HAPPYWAN_MODEL, 999)}
    for resolution, rate in [("480p", 2), ("720p", 4), ("1080p", 6)]:
        key = pricing_variant_key(HAPPYWAN_MODEL, resolution=resolution)
        rows[key] = tariff(key, rate)
    return rows


class HappyWanQuoteTests(unittest.IsolatedAsyncioTestCase):
    async def test_exact_resolution_not_base_row(self):
        rows = book()
        loader = AsyncMock(return_value=list(rows.values()))
        with patch("api.happywan_launch.measure_owned_references", new=AsyncMock(return_value=())) as probe:
            quote = await get_happywan_quote(
                get_model_costs=loader, user_id=15,
                recipe={"prompt": "Fly over the city", "duration": 3, "resolution": "1080p"},
            )
        loader.assert_awaited_once()
        probe.assert_awaited_once()
        self.assertEqual(quote.reserve.credits, Decimal("18.000000"))
        self.assertEqual(quote.tariff_key, "happywan__resolution=1080p")

    async def test_partial_or_disabled_tariff_blocks_before_media_probe(self):
        for bad_key in [HAPPYWAN_MODEL, "happywan__resolution=480p", "happywan__resolution=1080p"]:
            with self.subTest(bad_key=bad_key):
                rows = book()
                rows[bad_key].is_active = False
                loader = AsyncMock(return_value=list(rows.values()))
                with patch("api.happywan_launch.measure_owned_references", new=AsyncMock()) as probe:
                    with self.assertRaisesRegex(ValueError, "тариф"):
                        await get_happywan_quote(
                            get_model_costs=loader, user_id=15,
                            recipe={"prompt": "Fly over the city", "duration": 3},
                        )
                probe.assert_not_awaited()

    async def test_ref_duration_not_a_client_input(self):
        loader = AsyncMock(return_value=list(book().values()))
        with self.assertRaisesRegex(ValueError, "Unsupported HappyWan control"):
            await get_happywan_quote(
                get_model_costs=loader, user_id=15,
                recipe={"prompt": "Animate the city", "input_video_seconds": 0.1},
            )
        loader.assert_not_awaited()


    async def test_owned_video_measured_once_but_each_slot_is_counted(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from api.happywan_launch import measure_owned_references

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "happywan" / "15" / "source.mp4"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"fixture")
            url = "https://api.example/uploads/happywan/15/source.mp4"
            item = {"url": url}
            probe = AsyncMock(return_value=SimpleNamespace(width=320, height=180, duration_seconds=3.012))
            with (
                patch("api.happywan_launch.UPLOAD_ROOT", root),
                patch("api.happywan_launch.local_upload_path_from_url", return_value=path),
                patch("api.happywan_launch.public_upload_url", return_value=url),
                patch("api.happywan_launch.probe_local_media", new=probe),
            ):
                self.assertEqual(await measure_owned_references(
                    {"reference_videos": [item, item]}, user_id=15,
                ), (3.012, 3.012))
                with self.assertRaisesRegex(ValueError, "не принадлежит"):
                    await measure_owned_references({"reference_videos": [item]}, user_id=16)
                with self.assertRaisesRegex(ValueError, "не принадлежит"):
                    await measure_owned_references(
                        {"reference_videos": [{"url": url + "?another_route=1"}]}, user_id=15,
                    )
            probe.assert_awaited_once()
