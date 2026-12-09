"""Public Nano Banana 3 request contract, no network or credentials."""
import unittest

from core.neironych_nano3_contract import build_payload


class NanoBanana3ContractTests(unittest.TestCase):
    def test_text_defaults(self):
        self.assertEqual(build_payload(prompt="  cup  "), {
            "model": "nano-banana-3", "prompt": "cup", "n": 1,
            "aspect_ratio": "1:1", "resolution": "1k", "response_format": "b64_json",
        })

    def test_four_outputs_and_fourteen_references(self):
        refs = [f"https://example.test/{i}.jpg" for i in range(14)]
        payload = build_payload(prompt="edit", image_urls=refs, aspect_ratio="8:1",
                                quality="4K", n=4)
        self.assertEqual(payload["images"], [{"image_url": ref} for ref in refs])
        self.assertEqual((payload["n"], payload["resolution"], payload["aspect_ratio"]), (4, "4k", "8:1"))

    def test_invalid_requests(self):
        for kwargs in (
            {"prompt": " "}, {"n": 0}, {"n": 5}, {"n": True}, {"n": 1.5},
            {"quality": "8K"}, {"aspect_ratio": "auto"},
            {"image_urls": ["https://example.test/a"] * 15},
            {"image_urls": ["http://example.test/a"]},
            {"image_urls": ["https://u:p@example.test/a"]},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                build_payload(**({"prompt": "cup"} | kwargs))

    def test_all_documented_ratios_and_resolutions(self):
        for ratio in ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3",
                      "5:4", "4:5", "21:9", "1:4", "4:1", "1:8", "8:1"):
            for quality in ("1K", "2K", "4K"):
                payload = build_payload(prompt="cup", aspect_ratio=ratio, quality=quality)
                self.assertEqual(payload["aspect_ratio"], ratio)
                self.assertEqual(payload["resolution"], quality.lower())
