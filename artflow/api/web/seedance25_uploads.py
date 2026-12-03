from __future__ import annotations

import asyncio
import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from api.public_files import save_public_file
from api.seedance25_adapter import (
    CONTROL_PREFIX,
    MODEL_KEY,
    OUTPUT_FORMATS,
    _control_payload,
    _list,
    validate_reference_video_metadata,
)
from api.seedance25_audio import AUDIO_MIME_TYPES, MAX_AUDIO_BYTES, store_audio
from api.web.deps import error_response, get_web_user_or_none, ok
from core.feed_remix_prompt import generation_prompt_is_protected
from db import repository as repo
from db.session import get_session

router = APIRouter(tags=["web"])

MAX_IMAGE_BYTES = 30 * 1024 * 1024
MAX_VIDEO_BYTES = 50 * 1024 * 1024

_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
_VIDEO_EXTENSIONS = {".mp4", ".mov"}
_AUDIO_EXTENSIONS = AUDIO_MIME_TYPES.keys()


def _kind_and_limit(file: UploadFile) -> tuple[str | None, int, str | None]:
    suffix = Path(str(file.filename or "")).suffix.lower()
    content_type = str(file.content_type or "").lower()

    if suffix in _AUDIO_EXTENSIONS or content_type.startswith("audio/"):
        if suffix not in _AUDIO_EXTENSIONS:
            return None, 0, "Seedance 2.5: audio must be MP3 or WAV"
        return "audio", MAX_AUDIO_BYTES, None
    if suffix in _IMAGE_EXTENSIONS or content_type.startswith("image/"):
        if suffix and suffix not in _IMAGE_EXTENSIONS:
            return None, 0, "Seedance 2.5: unsupported image format"
        return "image", MAX_IMAGE_BYTES, None
    if suffix in _VIDEO_EXTENSIONS or content_type.startswith("video/"):
        if suffix not in _VIDEO_EXTENSIONS:
            return None, 0, "Seedance 2.5: reference video must be MP4 or MOV"
        return "video", MAX_VIDEO_BYTES, None
    return None, 0, "Seedance 2.5: unsupported reference format"


@router.get("/seedance25/recipe/{generation_id}")
async def seedance25_owned_recipe(
    generation_id: int,
    session: AsyncSession = Depends(get_session),
    user=Depends(get_web_user_or_none),
):
    if user is None:
        return error_response(401, "Authentication required")
    generation = await repo.get_generation_by_id(session, generation_id)
    if generation is None or generation.user_id != user.id or generation.model != MODEL_KEY:
        return error_response(404, "Generation not found")
    if generation_prompt_is_protected(generation):
        return error_response(403, "Этот промпт защищён. Откройте повтор из ленты.")
    inputs = repo.parse_input_params(generation.input_params)
    audios, extra_videos, controls = _control_payload(_list(inputs.get("audio_ids")))
    if "output_format" in controls and controls["output_format"] not in OUTPUT_FORMATS:
        controls["output_format"] = "mp4"
    videos = list(dict.fromkeys([*_list(inputs.get("reference_video_url")), *extra_videos]))
    return ok({
        "prompt": generation.prompt or "",
        "image_urls": _list(inputs.get("image_url")),
        "video_urls": videos,
        "audio_ids": audios,
        "control_ids": [f"{CONTROL_PREFIX}{name}={str(value).lower()}" for name, value in controls.items()],
        "duration": inputs.get("duration"),
        "aspect_ratio": inputs.get("aspect_ratio"),
        "resolution": inputs.get("resolution"),
    })


def _ffprobe(path: str) -> dict[str, Any]:
    result = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            path,
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    payload = json.loads(result.stdout or "{}")
    return payload if isinstance(payload, dict) else {}


def _video_stream(payload: dict[str, Any]) -> dict[str, Any] | None:
    for stream in payload.get("streams") or []:
        if stream.get("codec_type") == "video":
            return stream
    return None


def _duration_from_probe(payload: dict[str, Any]) -> float:
    fmt = payload.get("format") or {}
    try:
        duration = float(fmt.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration > 0:
        return duration
    for stream in payload.get("streams") or []:
        try:
            duration = max(duration, float(stream.get("duration") or 0))
        except (TypeError, ValueError):
            continue
    return duration


def _validate_video_probe(payload: dict[str, Any]) -> str | None:
    stream = _video_stream(payload)
    if not stream:
        return "Seedance 2.5 reference video stream not found"
    return validate_reference_video_metadata(
        width=stream.get("width"),
        height=stream.get("height"),
        duration_seconds=_duration_from_probe(payload),
    )


async def _probe_video_bytes(data: bytes, suffix: str) -> dict[str, Any]:
    path = ""
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as handle:
            handle.write(data)
            path = handle.name
        return await asyncio.to_thread(_ffprobe, path)
    finally:
        if path:
            try:
                os.remove(path)
            except OSError:
                pass


@router.post("/seedance25/upload-reference")
async def upload_seedance25_reference(
    file: UploadFile = File(...),
    user=Depends(get_web_user_or_none),
):
    if user is None:
        return error_response(401, "Authentication required")

    kind, limit, error = _kind_and_limit(file)
    if error:
        return error_response(422, error)

    data = await file.read(limit + 1)
    if not data:
        return error_response(422, "Empty file")
    if len(data) > limit:
        return error_response(413, f"Seedance 2.5 {kind} reference is too large")

    if kind == "audio":
        filename = str(file.filename or "")
        try:
            audio_id, duration = await store_audio(data, filename, owner_id=user.tg_id)
        except ValueError as exc:
            return error_response(422, str(exc))
        return ok({
            "url": audio_id, "kind": "audio", "size": len(data),
            "content_type": AUDIO_MIME_TYPES[Path(filename).suffix.lower()],
            "duration_seconds": duration,
        })

    if kind == "video":
        try:
            probe = await _probe_video_bytes(
                data,
                Path(str(file.filename or "")).suffix.lower(),
            )
        except Exception:
            return error_response(422, "Could not inspect Seedance 2.5 reference video")
        probe_error = _validate_video_probe(probe)
        if probe_error:
            return error_response(422, probe_error)

    content_type = str(file.content_type or "application/octet-stream")
    url = save_public_file(data, content_type, subdir=f"seedance25/{kind}")
    return ok({"url": url, "kind": kind, "content_type": content_type, "size": len(data)})
