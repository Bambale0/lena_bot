from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import pytest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api import public_files
from api import result_video_download as download
from api.web import generations
from db.models import GenerationStatus, GenerationType
from db.session import get_session


@pytest.fixture
def download_fixture(monkeypatch, tmp_path):
    media = tmp_path / "asset.mp4"
    media.write_bytes(b"synthetic-video-fixture")
    url = "https://apix.example/static/upload/asset.mp4"
    row = SimpleNamespace(
        id=11, user_id=22, result_url=url,
        status=GenerationStatus.done, gen_type=GenerationType.video,
    )
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(download, "UPLOAD_ROOT", tmp_path)
    monkeypatch.setattr(download.settings, "WEB_PUBLIC_URL", "https://apix.example")
    monkeypatch.setattr(download.settings, "WEBHOOK_SECRET", "synthetic-webhook-test-only")
    monkeypatch.setattr(download.repo, "get_generation_by_id", AsyncMock(return_value=row))
    app = FastAPI()
    app.include_router(download.router)
    app.include_router(generations.router, prefix="/api/web")
    app.dependency_overrides[get_session] = lambda: None
    return TestClient(app), row, media


def test_native_head_and_get_use_attachment_and_existing_file(download_fixture):
    client, row, media = download_fixture
    ticket = download.video_download_ticket(row.id, row.user_id, row.result_url)
    assert ticket and ticket["filename"] == "apix-video-11.mp4"
    head = client.head(ticket["url"], headers={"Origin": "https://web.telegram.org"})
    assert head.status_code == 200 and not head.content
    assert head.headers["content-disposition"] == 'attachment; filename="apix-video-11.mp4"'
    assert head.headers["content-length"] == str(media.stat().st_size)
    assert head.headers["access-control-allow-origin"] == "https://web.telegram.org"
    assert head.headers["cache-control"] == "private, no-store"
    result = client.get(ticket["url"])
    assert result.content == media.read_bytes()
    media.unlink()
    assert client.get(ticket["url"]).status_code == 404


def test_token_cannot_be_reused_for_another_owner_job_or_result(download_fixture):
    client, row, media = download_fixture
    ticket = download.video_download_ticket(row.id, row.user_id, row.result_url)
    url = ticket["url"]
    row.user_id = 23
    assert client.get(url).status_code == 404
    row.user_id = 22
    assert client.get(url.replace("/11?", "/12?")).status_code == 404
    media.rename(media.with_name("new.mp4"))
    row.result_url = row.result_url.replace("asset.mp4", "new.mp4")
    assert client.get(url).status_code == 404


def test_expired_ticket_fails_before_database_lookup(download_fixture, monkeypatch):
    client, row, _ = download_fixture
    monkeypatch.setattr(download.time, "time", lambda: 10_000)
    ticket = download.video_download_ticket(row.id, row.user_id, row.result_url, ttl=30)
    monkeypatch.setattr(download.time, "time", lambda: 10_031)
    assert client.get(ticket["url"]).status_code == 404
    download.repo.get_generation_by_id.assert_not_awaited()


def test_remote_and_non_video_paths_never_become_capabilities(download_fixture):
    _, row, _ = download_fixture
    for url in (
        "https://provider.example/static/upload/asset.mp4",
        "https://apix.example/static/upload/%2e%2e/asset.mp4",
        "https://apix.example/static/upload/asset.png",
    ):
        assert download.video_download_ticket(row.id, row.user_id, url) is None


def test_bot_download_row_preserves_other_actions(download_fixture):
    _, row, _ = download_fixture
    original = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Повторить", callback_data="repeat")]])
    markup, offered = download.video_download_markup(original, row.id, row.user_id, row.result_url)
    assert offered and len(original.inline_keyboard) == 1
    assert markup.inline_keyboard[0][0].text == "⬇️ Скачать видео"
    web_app = markup.inline_keyboard[0][0].web_app
    assert web_app and urlsplit(web_app.url).hostname == "apix.example"
    assert urlsplit(web_app.url).path.endswith("/open")
    assert urlsplit(markup.inline_keyboard[1][0].url).path == "/api/v1/result-video-download/11"
    assert markup.inline_keyboard[2] == original.inline_keyboard[0]
    client = download_fixture[0]
    launch = client.get(web_app.url)
    assert launch.status_code == 200 and "app.downloadFile(" in launch.text
    assert launch.headers["cache-control"] == "private, no-store"
    assert launch.headers["referrer-policy"] == "no-referrer"


def test_ticket_minting_only_for_owner_with_ready_video(download_fixture):
    client, row, _ = download_fixture
    endpoint = "/api/web/generations/11/video-download-ticket"
    client.app.dependency_overrides[generations.get_web_user_or_none] = lambda: None
    assert client.get(endpoint).status_code == 401
    client.app.dependency_overrides[generations.get_web_user_or_none] = lambda: SimpleNamespace(id=23)
    assert client.get(endpoint).status_code == 404
    client.app.dependency_overrides[generations.get_web_user_or_none] = lambda: SimpleNamespace(id=22)
    row.status = GenerationStatus.processing
    assert client.get(endpoint).status_code == 409
    row.status = GenerationStatus.done
    response = client.get(endpoint)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["data"]["filename"] == "apix-video-11.mp4"
