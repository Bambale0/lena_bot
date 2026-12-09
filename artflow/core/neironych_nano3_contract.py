"""Documented Nano Banana 3 request contract (Neironych Images API)."""
from __future__ import annotations

from urllib.parse import urlparse

MODEL = "nano-banana-3"
RATIOS = ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3",
          "5:4", "4:5", "21:9", "1:4", "4:1", "1:8", "8:1")
QUALITIES = ("1K", "2K", "4K")
COUNTS = (1, 2, 3, 4)
MAX_REFERENCES = 14
MAX_REFERENCE_BYTES = 48 * 1024 * 1024


def build_payload(
    *, prompt: str, image_urls: list[str] | None = None,
    aspect_ratio: str | None = None, quality: str | None = None, n: int = 1,
) -> dict:
    prompt = str(prompt or "").strip()
    if not prompt:
        raise ValueError("Image prompt is required")
    ratio = str(aspect_ratio or "1:1").strip()
    resolution = str(quality or "1K").strip().upper()
    if resolution == "BASIC":
        resolution = "1K"
    if ratio not in RATIOS:
        raise ValueError("Unsupported Nano Banana 3 aspect ratio")
    if resolution not in QUALITIES:
        raise ValueError("Unsupported Nano Banana 3 resolution")
    if type(n) is not int or n not in COUNTS:
        raise ValueError("Nano Banana 3 supports one to four outputs")
    refs = list(image_urls or [])
    if len(refs) > MAX_REFERENCES:
        raise ValueError("Nano Banana 3 supports at most fourteen reference images")
    for ref in refs:
        if not isinstance(ref, str):
            raise ValueError("Reference must be a public HTTPS URL")
        parsed = urlparse(ref)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Reference must be a public HTTPS URL")
    payload = {
        "model": MODEL, "prompt": prompt, "n": n, "aspect_ratio": ratio,
        "resolution": resolution.lower(), "response_format": "b64_json",
    }
    if refs:
        payload["images"] = [{"image_url": ref} for ref in refs]
    return payload
