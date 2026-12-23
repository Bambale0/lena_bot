"""Shared documented durable multi-image contract (Neironych Images API)."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlparse

MODEL = "nano-banana-3"
RATIOS = ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3",
          "5:4", "4:5", "21:9", "1:4", "4:1", "1:8", "8:1")
QUALITIES = ("1K", "2K", "4K")
COUNTS = (1, 2, 3, 4)
MAX_REFERENCES = 14
MAX_REFERENCE_BYTES = 48 * 1024 * 1024
MUSE_MODEL = "muse-image-2"


@dataclass(frozen=True)
class MultiImageContract:
    ratios: tuple[str, ...]
    qualities: tuple[str, ...]
    max_references: int
    counts: tuple[int, ...] = COUNTS
    max_reference_bytes: int = MAX_REFERENCE_BYTES


CONTRACTS = {
    MODEL: MultiImageContract(RATIOS, QUALITIES, MAX_REFERENCES),
    MUSE_MODEL: MultiImageContract(
        ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9", "2:1", "1:2", "9:21"),
        ("1K", "2K"), 10,
    ),
}
MULTI_IMAGE_MODELS = frozenset(CONTRACTS)



def build_payload(
    *, prompt: str, image_urls: list[str] | None = None,
    aspect_ratio: str | None = None, quality: str | None = None, n: int = 1,
    model_key: str = MODEL,
) -> dict:
    contract = CONTRACTS.get(model_key)
    if contract is None:
        raise ValueError("Unsupported image model")
    prompt = str(prompt or "").strip()
    if not prompt:
        raise ValueError("Image prompt is required")
    ratio = str(aspect_ratio or "1:1").strip()
    resolution = str(quality or "1K").strip().upper()
    if resolution == "BASIC":
        resolution = "1K"
    if ratio not in contract.ratios:
        raise ValueError("Unsupported image aspect ratio")
    if resolution not in contract.qualities:
        raise ValueError("Unsupported image resolution")
    if type(n) is not int or n not in contract.counts:
        raise ValueError("Selected model supports one to four outputs")
    refs = list(image_urls or [])
    if len(refs) > contract.max_references:
        raise ValueError(f"Selected model supports at most {contract.max_references} reference images")
    for ref in refs:
        if not isinstance(ref, str):
            raise ValueError("Reference must be a public HTTPS URL")
        parsed = urlparse(ref)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Reference must be a public HTTPS URL")
    payload = {
        "model": model_key, "prompt": prompt, "n": n, "aspect_ratio": ratio,
        "resolution": resolution.lower(), "response_format": "b64_json",
    }
    if refs:
        payload["images"] = [{"image_url": ref} for ref in refs]
    return payload
