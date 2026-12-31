"""Explicit private media runtime construction; no real service or provider."""

import json
import os

import pytest
from test_canonical_nb2_admission import pg  # noqa:F401

from api import internal_media, public_files
from core.config import settings

LIMITS = {
    "max_pixels": 1000000,
    "min_free_bytes": 1,
    "chunk_bytes": 1024,
    "max_object_bytes": 32768,
    "max_active_owner": 3,
    "max_active_global": 5,
    "max_reserved_bytes": 100000,
    "max_owner_bytes": 50000,
    "ttl_seconds": 900,
    "chunk_timeout_seconds": 30,
}
AV_LIMITS = {"av_max_pixels": 1000000, "av_max_duration_ms": 10000, "av_timeout_seconds": 5}


def configure(monkeypatch, root):
    monkeypatch.setattr(settings, "APIX_INTERNAL_LINK_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_ENABLED", True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_MAX_SUBJECTS", [101])
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_PRIVATE_ROOT", str(root))
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_LIMITS", json.dumps(LIMITS))


def test_runtime_explicit_root_permissions_config_and_no_creation(monkeypatch, tmp_path):
    assert internal_media.get_media_runtime() is None
    root = tmp_path / "private"
    configure(monkeypatch, root)
    assert internal_media.get_media_runtime() is None and not root.exists()
    root.mkdir(mode=0o700)
    assert internal_media.get_media_runtime().storage.root == root
    for limits in (
        "",
        "not json",
        json.dumps({**LIMITS, "unexpected": 1}),
        json.dumps({**LIMITS, "chunk_bytes": True}),
        json.dumps({**LIMITS, "max_reserved_bytes": 0}),
        json.dumps({**LIMITS, "max_object_bytes": 2**63}),
        '{"max_pixels":1,"max_pixels":2}',
    ):
        monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_LIMITS", limits)
        assert internal_media.get_media_runtime() is None
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_LIMITS", json.dumps(LIMITS))
    for value in ("relative", "", str(root) + " "):
        monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_PRIVATE_ROOT", value)
        assert internal_media.get_media_runtime() is None
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_PRIVATE_ROOT", str(root))
    root.chmod(0o755)
    assert internal_media.get_media_runtime() is None
    root.chmod(0o700)
    symlink = tmp_path / "alias"
    symlink.symlink_to(root, target_is_directory=True)
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_PRIVATE_ROOT", str(symlink))
    assert internal_media.get_media_runtime() is None
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_PRIVATE_ROOT", str(root))
    monkeypatch.setattr(public_files, "UPLOAD_ROOT", root)
    assert internal_media.get_media_runtime() is None


def test_runtime_kind_capability_and_separate_gpt_root(monkeypatch, tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    configure(monkeypatch, root)
    assert internal_media.get_media_runtime().storage.av_probe is None
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_AUDIO_ENABLED", True)
    assert internal_media.get_media_runtime() is None
    monkeypatch.setattr(
        settings, "APIX_CANONICAL_MEDIA_LIMITS", json.dumps({**LIMITS, **AV_LIMITS})
    )
    runtime = internal_media.get_media_runtime()
    assert runtime.storage.av_probe is not None
    monkeypatch.setattr(settings, "APIX_CANONICAL_GPT_CANDIDATE_DIR", str(root))
    assert internal_media.get_media_runtime() is None


def test_runtime_owner_overlap_and_inode_change_fail_closed(monkeypatch, tmp_path):
    from api import canonical_media_runtime
    from core.canonical_media_storage import MediaError

    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    configure(monkeypatch, root)
    runtime = internal_media.get_media_runtime()
    assert runtime is not None
    uid = os.geteuid()
    with monkeypatch.context() as m:
        m.setattr(canonical_media_runtime.os, "geteuid", lambda: uid + 1)
        assert internal_media.get_media_runtime() is None
    parent = tmp_path / "webapp" / "dist"
    parent.mkdir(parents=True)
    public_child = parent / "hidden"
    public_child.mkdir(mode=0o700)
    with monkeypatch.context() as m:
        m.setattr(canonical_media_runtime, "APP_DIR", tmp_path)
        m.setattr(settings, "APIX_CANONICAL_MEDIA_PRIVATE_ROOT", str(public_child))
        assert internal_media.get_media_runtime() is None
    root.rename(tmp_path / "old")
    root.mkdir(mode=0o700)
    with pytest.raises(MediaError, match="storage_unavailable"):
        runtime.storage.check_space(0)
    assert not list(root.iterdir())
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_VIDEO_ENABLED", True)
    monkeypatch.setattr(
        settings, "APIX_CANONICAL_MEDIA_LIMITS", json.dumps({**LIMITS, **AV_LIMITS})
    )
    monkeypatch.setattr(canonical_media_runtime, "av_capabilities_available", lambda: False)
    assert internal_media.get_media_runtime() is None
    monkeypatch.setattr(settings, "APIX_CANONICAL_MEDIA_VIDEO_ENABLED", False)
    assert internal_media.get_media_runtime() is not None


@pytest.mark.asyncio
async def test_actual_startup_real_media_constructor_signed_roundtrip(pg, tmp_path):  # noqa:F811
    """Fresh actual app, only its DB session overridden; no runtime override."""
    import asyncio
    import subprocess
    import sys
    from pathlib import Path
    from urllib.parse import urlsplit

    from sqlalchemy import func, select, text

    from db.canonical_media_models import CanonicalMediaObject

    dsn = os.environ.get("TEST_RECONCILIATION_POSTGRES_DSN")
    parsed = urlsplit(dsn or "")
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"} or parsed.path not in {
        "/fixture",
        "/apix_session_migration_test",
    }:
        pytest.fail("Runtime startup test requires dedicated local PostgreSQL")
    async with pg() as s:
        schema = await s.scalar(text("SELECT current_schema()"))
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    code = """
import asyncio, json, os, sys
from pathlib import Path
import httpx
sys.path.insert(0,"tests")
from pydantic import SecretStr
from test_internal_identity import SECRET, headers
from test_canonical_private_media import chunk_headers, photo, sha
from test_canonical_av_probe import silent_wav
from core.config import settings
settings.APIX_INTERNAL_LINK_ENABLED=True
settings.APIX_INTERNAL_MAX_KEYS={"sandbox":SecretStr(SECRET.decode())}
settings.APIX_CANONICAL_MEDIA_ENABLED=True
settings.APIX_CANONICAL_MEDIA_MAX_SUBJECTS=[101,102]
settings.APIX_CANONICAL_MEDIA_AUDIO_ENABLED=True
settings.APIX_CANONICAL_MEDIA_VIDEO_ENABLED=False
settings.APIX_CANONICAL_MEDIA_PRIVATE_ROOT=os.environ["FIXTURE_MEDIA_ROOT"]
settings.APIX_CANONICAL_MEDIA_LIMITS="malformed-json"
# All video-ref gates scoped to test owner, but real runtime remains absent;
# actual app import only, never lifespan/provider scheduler.
settings.APIX_CANONICAL_GENERATION_ENABLED=True
settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED=True
settings.APIX_CANONICAL_GENERATION_MAX_SUBJECTS=[101]
settings.APIX_CANONICAL_GENERATION_MODEL_KEYS=["happywan"]
settings.APIX_CANONICAL_GENERATION_MODEL_SUBJECTS={"happywan":[101]}
settings.APIX_CANONICAL_VIDEO_REF_ENABLED=True
settings.APIX_CANONICAL_VIDEO_REF_WORKER_ENABLED=True
settings.APIX_CANONICAL_VIDEO_REF_MAX_SUBJECTS=[101]
# Exact reviewed DEMO in same actual app startup, mock transport only,
# no enabled admission or synthetic worker import. Dedicated CA fixture sibling.
from api import internal_payment
from test_canonical_tbank_demo_runtime import fixture_config
bank_fixture=Path(os.environ["FIXTURE_MEDIA_ROOT"]).parent/"bank-fixture"
bank_fixture.mkdir(mode=0o700)
bank_cfg=fixture_config(bank_fixture)
for name in type(bank_cfg).model_fields:
    if name.startswith("APIX_CANONICAL_PAYMENT_"):
        setattr(settings,name,getattr(bank_cfg,name))
real_bank_constructor=internal_payment.build_demo_runtime
def no_bank_http(request):
    raise AssertionError("Unexpected bank HTTP")
internal_payment.build_demo_runtime=lambda cfg:real_bank_constructor(cfg,transport=httpx.MockTransport(no_bank_http))
from main import app
assert "payments.canonical_tbank_synthetic_worker" not in sys.modules
runtime=internal_payment.get_payment_runtime()
assert runtime is not None and not runtime.allow_admission
assert any(r.path=="/webhook/canonical-tbank" for r in app.routes)
from db.session import get_session
from api.internal_media import get_media_runtime
from api.internal_photo_edit import get_edit_runtime
from api.internal_video_ref import get_video_ref_runtime
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from uuid import uuid4
async def run():
    dsn=os.environ["TEST_RECONCILIATION_POSTGRES_DSN"].replace("postgresql://","postgresql+asyncpg://",1)
    engine=create_async_engine(dsn,connect_args={"server_settings":{"search_path":os.environ["FIXTURE_MEDIA_SCHEMA"]}})
    factory=async_sessionmaker(engine,expire_on_commit=False)
    async def session():
        async with factory() as s:
            yield s
    app.dependency_overrides[get_session]=session
    assert get_media_runtime() is None and get_edit_runtime() is None and get_video_ref_runtime() is None
    try:
        async with AsyncClient(transport=ASGITransport(app=app),base_url="https://fixture.invalid") as client:
            async def send(method,path,actor=101,data=None):
                body=json.dumps(data).encode() if data is not None else b""
                return await client.request(method,path,content=body,headers=headers(method,path,actor=actor,body=body))
            # Signed owner requests are rejected before finance DB/provider
            # while actual media runtime can simultaneously be configured.
            assert (await send("GET","/internal/v1/payments/plans")).status_code==503
            assert (await send("POST","/internal/v1/payments/quote",data={"plan_key":"fixture"})).status_code==503
            assert (await send("POST","/internal/v1/payments/admit",data={"request_key":"fixture"})).status_code==503
            prefix="/internal/v1/media"
            def manifest(value,kind,mime):
                return {"request_key":uuid4().hex,"size_bytes":len(value),"sha256":sha(value),"kind":kind,"mime":mime}
            data=photo()
            assert (await send("POST",prefix+"/uploads",data=manifest(data,"image","image/png"))).status_code==503
            settings.APIX_CANONICAL_MEDIA_LIMITS=os.environ["FIXTURE_MEDIA_LIMITS"]
            assert get_media_runtime() is not None
            for value,kind,mime in ((data,"image","image/png"),(silent_wav(),"audio","audio/wav")):
                r=await send("POST",prefix+"/uploads",data=manifest(value,kind,mime))
                assert r.status_code==201,r.text
                u=prefix+"/uploads/"+r.json()["upload_id"]
                for i in range((len(value)+1023)//1024):
                    part=value[i*1024:(i+1)*1024];path=u+"/chunks/"+str(i)
                    r=await client.put(path,content=part,headers=chunk_headers(path,part))
                    assert r.status_code==200,r.text
                r=await send("POST",u+"/commit")
                assert r.status_code==200,r.text
                m=r.json()["media"]
                assert m["sha256"]==sha(value) and m["kind"]==kind
                target=prefix+"/"+m["media_id"]+"/download"
                assert (await send("GET",target)).content==value
                assert (await send("GET",target,actor=102)).status_code==404
            assert get_edit_runtime() is None and get_video_ref_runtime() is None
            assert (await send("POST","/internal/v1/generations/video-ref/preparations",data={
                "model":"happywan","media_id":m["media_id"],"request_key":"fixture-ref-request"})).status_code==503
            assert not internal_payment.get_payment_runtime().allow_admission
    finally:
        await engine.dispose()
asyncio.run(run())
"""
    result = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-B", "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        env={
            **os.environ,
            "FIXTURE_MEDIA_ROOT": str(root),
            "FIXTURE_MEDIA_SCHEMA": schema,
            "FIXTURE_MEDIA_LIMITS": json.dumps({**LIMITS, **AV_LIMITS}),
        },
        capture_output=True,
        timeout=60,
    )
    assert result.returncode == 0, "Actual signed media constructor startup regression"
    async with pg() as s:
        assert await s.scalar(select(func.count()).select_from(CanonicalMediaObject)) == 2
