"""Private Seedance 2.5 audio inputs and shared provider limits."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import secrets
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from api.public_files import local_upload_path_from_url

logger = logging.getLogger(__name__)
MAX_AUDIO_BYTES = 15_000_000
MAX_AUDIO_REFERENCES = 10
MAX_AUDIO_SECONDS = 30
MIN_AUDIO_SECONDS = 2
AUDIO_MIME_TYPES = {".mp3": "audio/mpeg", ".wav": "audio/wav"}
AUDIO_HELP = "Аудио: MP3 или WAV, до 15 МБ, 2–30 сек на файл и до 30 сек суммарно."
PRIVATE_AUDIO_REPEAT_ERROR = "Точный повтор из ленты недоступен: аудиодорожки автора хранятся в его истории."
PRIVATE_AUDIO_ROOT = Path("data/seedance25-audio")
_AUDIO_ID = re.compile(r"seedance-audio:([0-9a-f]{48}\.(?:mp3|wav))")


def _inspect_audio(path: Path) -> float:
    if path.suffix not in AUDIO_MIME_TYPES:
        raise ValueError(AUDIO_HELP)
    if not path.is_file():
        raise ValueError("Аудиофайл недоступен. Загрузите его заново.")
    if not 0 < path.stat().st_size <= MAX_AUDIO_BYTES:
        raise ValueError(AUDIO_HELP)
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-protocol_whitelist", "file",
                "-f", path.suffix[1:], "-show_entries",
                "stream=codec_type,codec_name,duration:format=duration",
                "-of", "json", str(path.resolve()),
            ],
            capture_output=True, text=True, timeout=20, check=True,
        )
        probe = json.loads(result.stdout)
        streams = probe.get("streams", [])
        audio = [stream for stream in streams if stream.get("codec_type") == "audio"]
        if len(audio) != 1 or (path.suffix == ".mp3" and audio[0].get("codec_name") != "mp3"):
            raise ValueError("Audio stream missing or invalid")
        # MP3 cover art is permitted. WAV and the forced MP3 demuxer cannot carry video.
        length = float(probe.get("format", {}).get("duration") or audio[0].get("duration") or 0)
    except (subprocess.SubprocessError, ValueError, TypeError) as exc:
        raise ValueError("Could not read the Seedance audio track. " + AUDIO_HELP) from exc
    if not math.isfinite(length) or not MIN_AUDIO_SECONDS <= length <= MAX_AUDIO_SECONDS:
        raise ValueError(AUDIO_HELP)
    return length


async def store_audio(data: bytes, filename: str, *, owner_id: int) -> tuple[str, float]:
    suffix = Path(filename).suffix.lower()
    if suffix not in AUDIO_MIME_TYPES or not 0 < len(data) <= MAX_AUDIO_BYTES:
        raise ValueError(AUDIO_HELP)
    if suffix == ".wav":
        valid_header = data.startswith(b"RIFF") and data[8:12] == b"WAVE"
    else:
        valid_header = data.startswith(b"ID3") or (len(data) > 1 and data[0] == 255 and data[1] & 224 == 224)
    if not valid_header:
        raise ValueError("Invalid Seedance audio file. " + AUDIO_HELP)

    def store() -> tuple[str, float]:
        directory = PRIVATE_AUDIO_ROOT / str(int(owner_id))
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        filename = secrets.token_hex(24) + suffix
        with tempfile.TemporaryDirectory(dir=directory) as temp:
            path = Path(temp) / filename
            path.write_bytes(data)
            length = _inspect_audio(path)
            path.replace(directory / filename)
        return "seedance-audio:" + filename, length

    return await asyncio.to_thread(store)


async def validate_audio_references(refs: list[str], *, owner_id: int | None) -> dict[str, Path]:
    """Resolve local inputs by owner; historical HTTPS links remain provider-validated."""
    if len(refs) > MAX_AUDIO_REFERENCES:
        raise ValueError(f"Seedance 2.5 принимает до {MAX_AUDIO_REFERENCES} аудиодорожек.")
    local: dict[str, Path] = {}
    duration = 0.0
    for ref in refs:
        match = _AUDIO_ID.fullmatch(ref)
        if match and owner_id is not None:
            path = PRIVATE_AUDIO_ROOT / str(int(owner_id)) / match[1]
        else:
            parsed = urlsplit(ref)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("Аудиофайл недоступен. Загрузите его заново.")
            path = local_upload_path_from_url(ref)
        if path is not None:
            duration += await asyncio.to_thread(_inspect_audio, path)
            local[ref] = path
    if duration > MAX_AUDIO_SECONDS:
        raise ValueError(AUDIO_HELP)
    return local


def require_delivered_audio(reference: str | None, *, provider: str) -> str:
    parsed = urlsplit(reference or "")
    if parsed.scheme != "https" or not parsed.hostname:
        logger.warning("seedance25_audio_delivery_failed provider=%s reason=missing_media_url", provider)
        raise ValueError("Не удалось передать аудио провайдеру. Попробуйте ещё раз.")
    return str(reference)


async def upload_audio_to_kie(video_service, refs: list[str], local: dict[str, Path]) -> list[str]:
    delivered = []
    for ref in refs:
        path = local.get(ref)
        try:
            if path is not None:
                url = await video_service.kieai_client.upload_file_stream(
                    await asyncio.to_thread(path.read_bytes),
                    filename="reference" + path.suffix,
                    content_type=AUDIO_MIME_TYPES[path.suffix],
                    upload_path="audio/apix-video-refs",
                )
            else:
                url = await video_service._upload_local_media(ref, upload_path="audio/apix-video-refs")
        except Exception as exc:
            logger.warning("seedance25_audio_delivery_failed provider=kieai reason=%s", type(exc).__name__)
            raise ValueError("Не удалось передать аудио в KIE. Попробуйте ещё раз.") from None
        delivered.append(require_delivered_audio(url, provider="kieai"))
    return delivered
