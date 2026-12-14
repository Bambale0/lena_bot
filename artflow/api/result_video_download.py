"""Scoped browser/native downloads for completed videos already on APIX storage.

No request URL is fetched and no generation or publication state changes here.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
import time
from html import escape
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import FileResponse, HTMLResponse

from api.public_files import UPLOAD_ROOT, local_upload_path_from_url
from core.config import settings
from db import repository as repo
from db.models import GenerationStatus, GenerationType
from db.session import get_session

DOWNLOAD_PREFIX = "/api/v1/result-video-download"
BOT_TICKET_SECONDS = 24 * 60 * 60
WEB_TICKET_SECONDS = 15 * 60
_VIDEO_TYPES = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm"}
router = APIRouter(prefix=DOWNLOAD_PREFIX, include_in_schema=False)


class HideVideoDownloadAccessLog(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        path = args[2] if isinstance(args, tuple) and len(args) > 2 else None
        return not (isinstance(path, str) and path.startswith(DOWNLOAD_PREFIX + "/"))


def local_video_result(result_url: str | None) -> Path | None:
    try:
        # Only absolute URLs recorded under an existing APIX media origin.
        parsed = urlsplit(result_url or "")
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            return None
        path = local_upload_path_from_url(result_url)
        if path is None or path.suffix.lower() not in _VIDEO_TYPES:
            return None
        path = path.resolve(strict=True)
        if (
            path.suffix.lower() not in _VIDEO_TYPES
            or not path.is_relative_to(UPLOAD_ROOT.resolve())
            or not path.is_file()
            or path.stat().st_size == 0
        ):
            return None
        return path
    except (OSError, RuntimeError, ValueError):
        return None


def _signature(generation_id: int, owner_id: int, expires: int, result_url: str) -> str:
    secret = str(settings.WEBHOOK_SECRET or settings.BOT_TOKEN or "").encode()
    if not secret:
        return ""
    payload = f"APIX:result-video-download:v1:{generation_id}:{owner_id}:{expires}:{result_url}"
    return hmac.new(secret, payload.encode(), hashlib.sha256).hexdigest()


def video_download_ticket(
    generation_id: int,
    owner_id: int,
    result_url: str | None,
    *,
    ttl: int = WEB_TICKET_SECONDS,
) -> dict[str, str] | None:
    path = local_video_result(result_url)
    origin = urlsplit(settings.WEB_PUBLIC_URL)
    if path is None or not result_url or not origin.hostname or origin.scheme != "https":
        return None
    if origin.username or origin.password or not 0 < ttl <= BOT_TICKET_SECONDS:
        return None
    expires = int(time.time()) + ttl
    signature = _signature(generation_id, owner_id, expires, result_url)
    if not signature:
        return None
    filename = f"apix-video-{generation_id}{path.suffix.lower()}"
    return {
        "url": f"{origin.scheme}://{origin.netloc}{DOWNLOAD_PREFIX}/{generation_id}?e={expires}&s={signature}",
        "filename": filename,
    }


def video_download_markup(
    reply_markup: InlineKeyboardMarkup | None,
    generation_id: int,
    owner_id: int,
    result_url: str,
) -> tuple[InlineKeyboardMarkup | None, bool]:
    ticket = video_download_ticket(generation_id, owner_id, result_url, ttl=BOT_TICKET_SECONDS)
    if ticket is None:
        return reply_markup, False
    rows = reply_markup.inline_keyboard if reply_markup is not None else []
    attachment_url, query = ticket["url"].split("?", 1)
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⬇️ Скачать видео", web_app=WebAppInfo(url=f"{attachment_url}/open?{query}"))],
            [InlineKeyboardButton(text="Открыть в браузере", url=ticket["url"])],
            *rows,
        ],
    ), True


async def _resolve_ticket(generation_id: int, e: int, s: str, session: AsyncSession) -> Path:
    missing = HTTPException(404, "Видео недоступно. Откройте работу в истории и попробуйте снова.")
    now = int(time.time())
    if not now < e <= now + BOT_TICKET_SECONDS:
        raise missing
    generation = await repo.get_generation_by_id(session, generation_id)
    if generation is None or generation.status != GenerationStatus.done or generation.gen_type != GenerationType.video:
        raise missing
    result_url = generation.result_url
    if not result_url:
        raise missing
    expected = _signature(generation_id, generation.user_id, e, result_url)
    if not expected or not hmac.compare_digest(s, expected):
        raise missing
    path = local_video_result(result_url)
    if path is None:
        raise missing
    return path


@router.api_route("/{generation_id}", methods=["GET", "HEAD"])
async def download_result_video(
    generation_id: int,
    e: Annotated[int, Query(gt=0)],
    s: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
    session: AsyncSession = Depends(get_session),
):
    path = await _resolve_ticket(generation_id, e, s, session)
    return FileResponse(
        path,
        media_type=_VIDEO_TYPES[path.suffix.lower()],
        filename=f"apix-video-{generation_id}{path.suffix.lower()}",
        headers={
            "Cache-Control": "private, no-store",
            "Access-Control-Allow-Origin": "https://web.telegram.org",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        },
    )

@router.get("/{generation_id}/open")
async def open_result_video_download(
    generation_id: int,
    e: Annotated[int, Query(gt=0)],
    s: Annotated[str, Query(pattern=r"^[a-f0-9]{64}$")],
    session: AsyncSession = Depends(get_session),
):
    """Opened by an explicit private bot Web App tap, never by the result push."""
    path = await _resolve_ticket(generation_id, e, s, session)
    nonce = secrets.token_urlsafe(16)
    filename = f"apix-video-{generation_id}{path.suffix.lower()}"
    link = escape(f"{DOWNLOAD_PREFIX}/{generation_id}?e={e}&s={s}", quote=True)
    return HTMLResponse(
        f'''<!doctype html>
<html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Скачать видео</title>
<style nonce="{nonce}">
:root{{color-scheme:light dark;font:17px system-ui}}body{{margin:24px;padding-top:env(safe-area-inset-top)}}
main{{max-width:28rem;margin:auto}}a{{display:block;border-radius:12px;padding:14px;text-align:center;background:#6152d9;color:white}}p{{line-height:1.45}}
</style>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<main><h1>Скачать видео</h1><p>Подтвердите скачивание в Telegram или сохраните оригинал через браузер.</p>
<a id="download" href="{link}" download="{filename}" rel="noreferrer">Скачать видео</a></main>
<script nonce="{nonce}">
const app = window.Telegram?.WebApp;
const link = document.getElementById('download');
function nativeDownload() {{
  if (!app?.initData || !app.isVersionAtLeast?.('8.0') || typeof app.downloadFile !== 'function') return false;
  try {{
    app.downloadFile({{url: link.href, file_name: link.download}});
    return true;
  }} catch {{ return false; }}
}}
app?.ready?.();
link.addEventListener('click', event => {{ if (nativeDownload()) event.preventDefault(); }});
nativeDownload();
</script></html>''',
        headers={
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}' https://telegram.org; "
                f"style-src 'nonce-{nonce}'; base-uri 'none'; frame-ancestors https://web.telegram.org"
            ),
        },
    )
