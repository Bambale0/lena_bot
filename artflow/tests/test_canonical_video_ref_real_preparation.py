"""Exact Neironych ticket contract, pinned mock network and synthetic signed PG."""

import hashlib
import importlib
import json
import stat
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from pydantic import SecretStr
from sqlalchemy import func, select
from test_canonical_nb2_admission import pg  # noqa:F401
from test_canonical_private_media import chunk_headers, manifest, photo
from test_internal_identity import SECRET, headers

from api import (
    internal_generation_read,
    internal_identity,
    internal_media,
    internal_video_ref,
    public_files,
)
from core.canonical_media_storage import PrivatePhotoStorage
from core.neironych_video_ref_prepare import (
    PROVIDER_HOST,
    PROVIDER_ORIGIN,
    NeironychImagePreparation,
    PinnedHTTPS,
    PreparationRejected,
    PreparationUnknown,
    TicketVault,
    now,
)
from db import canonical_video_ref_real_runtime
from db.canonical_generation_models import CanonicalQuote
from db.canonical_media import MediaRuntime
from db.canonical_video_adapter import SEEDANCE_MODEL, SETTINGS
from db.canonical_video_ref import VideoRefStorage, run_preparation_once
from db.canonical_video_ref_models import VideoRefPreparation
from db.canonical_video_ref_worker import VideoRefRuntime, run_video_ref_once
from db.models import CreditLedgerEntry, Generation
from db.session import get_session

PUT_HOST = "put.storage.example.test"
GET_HOST = "read.storage.example.test"
HOSTS = [PUT_HOST, GET_HOST]
PUT_URL = "https://" + PUT_HOST + "/object%2Fref?X-Amz-Signature=synthetic-write%2Fopaque&x=1"
GET_URL = "https://" + GET_HOST + "/object%2Fref?X-Amz-Signature=synthetic-read%2Fopaque&x=2"
SYNTHETIC_KEY = "synthetic-preparation-key"


class Bytes(httpx.AsyncByteStream):
    def __init__(self, value):
        self.value = value

    async def __aiter__(self):
        for i in range(0, len(self.value), 17):
            yield self.value[i : i + 17]


async def resolve(host):
    assert host in {PROVIDER_HOST, *HOSTS}
    return ["93.184.216.34"]


class Wire:
    def __init__(self, value, model="happywan"):
        self.original = value
        self.model = model
        self.calls = []
        self.remote = None
        self.mode = "ok"

    def ticket(self):
        return {
            "upload_url": PUT_URL,
            "media_url": GET_URL,
            "upload_expires_at": (now() + timedelta(minutes=15)).isoformat(),
            "expires_at": (now() + timedelta(hours=4)).isoformat(),
        }

    async def __call__(self, request):
        host = request.headers["host"]
        assert request.url.host == "93.184.216.34" and request.extensions["sni_hostname"] == host
        assert "cookie" not in request.headers and "proxy-authorization" not in request.headers
        self.calls.append((request.method, host))
        if host == PROVIDER_HOST:
            assert request.method == "POST" and request.url.path == "/v1/media/uploads"
            assert request.headers["authorization"] == "Bearer " + SYNTHETIC_KEY
            assert json.loads(request.content) == {
                "model": "seedance-2.5" if self.model == SEEDANCE_MODEL else self.model,
                "type": "image",
                "content_type": "image/png",
                "size_bytes": len(self.original),
            }
            if self.mode == "unknown_ticket":
                raise httpx.ReadTimeout("synthetic lost ticket")
            ticket = self.ticket()
            if self.mode == "foreign_url":
                ticket["upload_url"] = "https://evil.example.test/steal"
            if self.mode == "private_url":
                ticket["media_url"] = "https://127.0.0.1/steal"
            if self.mode == "expired":
                ticket["upload_expires_at"] = (now() - timedelta(seconds=1)).isoformat()
            raw = json.dumps(ticket).encode()
            return httpx.Response(
                201,
                headers={"content-type": "application/json", "content-length": str(len(raw))},
                stream=Bytes(raw),
            )
        assert "authorization" not in request.headers
        assert request.headers["accept-encoding"] == "identity"
        assert "transfer-encoding" not in request.headers
        if host == PUT_HOST:
            assert request.method == "PUT" and request.url.raw_path == httpx.URL(PUT_URL).raw_path
            assert request.headers["content-type"] == "image/png"
            assert request.headers["content-length"] == str(len(self.original))
            assert request.content == self.original
            if self.mode == "redirect":
                return httpx.Response(
                    307, headers={"location": "https://evil.example.test/redirect"}
                )
            self.remote = request.content
            if self.mode == "unknown_put":
                raise httpx.ReadTimeout("synthetic lost write")
            return httpx.Response(204)
        assert (
            host == GET_HOST
            and request.method == "GET"
            and request.url.raw_path == httpx.URL(GET_URL).raw_path
        )
        if self.remote is None:
            return httpx.Response(404)
        value = self.remote
        if self.mode == "wrong_digest":
            value = b"x" + value[1:]
        mime = "image/jpeg" if self.mode == "wrong_mime" else "image/png"
        length = str(len(value) + 1 if self.mode == "wrong_length" else len(value))
        return httpx.Response(
            200, headers={"content-type": mime, "content-length": length}, stream=Bytes(value)
        )


def descriptor(value):
    return {
        "media_id": str(uuid4()),
        "owner_binding": "a" * 64,
        "kind": "image",
        "mime": "image/png",
        "size_bytes": len(value),
        "sha256": hashlib.sha256(value).hexdigest(),
    }


def adapter(tmp_path, wire, resolver=resolve):
    root = tmp_path / "tickets"
    root.mkdir(mode=0o700)
    vault = TicketVault(root, other_roots=())
    return NeironychImagePreparation(
        origin=PROVIDER_ORIGIN,
        api_key=SYNTHETIC_KEY,
        storage_hosts=HOSTS,
        vault=vault,
        max_bytes=16384,
        transport=PinnedHTTPS(
            resolver=resolver, transport_factory=lambda: httpx.MockTransport(wire)
        ),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("model", ["happywan", SEEDANCE_MODEL])
async def test_real_contract_single_put_get_recovery(tmp_path, model, caplog):
    import io

    caplog.set_level("DEBUG")
    value = photo()
    wire = Wire(value, model)
    wire.mode = "unknown_put"
    service = adapter(tmp_path, wire)
    pid = str(uuid4())
    desc = descriptor(value)
    with pytest.raises(PreparationUnknown):
        await service.prepare(pid, desc, model, io.BytesIO(value))
    assert wire.calls == [("POST", PROVIDER_HOST), ("PUT", PUT_HOST)]
    assert not any(PUT_URL in path.read_text() for path in service.vault.root.glob("*.json"))
    path = service.vault.root / (pid + ".json")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and GET_URL in path.read_text()
    with pytest.raises(PreparationUnknown):
        await service.prepare(pid, desc, model, io.BytesIO(value))
    assert wire.calls == [("POST", PROVIDER_HOST), ("PUT", PUT_HOST)]
    proof = await service.observe(pid, desc, model)
    assert proof["sha256"] == desc["sha256"] and proof["size_bytes"] == len(value)
    assert GET_URL not in json.dumps(proof) and SYNTHETIC_KEY not in json.dumps(proof)
    assert service.verify_receipt(pid, desc, model, proof, now() - timedelta(minutes=10)) == proof
    assert wire.calls == [("POST", PROVIDER_HOST), ("PUT", PUT_HOST), ("GET", GET_HOST)]
    assert (
        GET_URL not in caplog.text
        and PUT_URL not in caplog.text
        and SYNTHETIC_KEY not in caplog.text
    )
    # Owner binding is immutable even if exact same original bytes are found.
    with pytest.raises(PreparationRejected):
        await service.observe(pid, {**desc, "owner_binding": "b" * 64}, model)
    path.chmod(0o644)
    with pytest.raises(PreparationRejected):
        service.verify_receipt(pid, desc, model, proof, now() - timedelta(minutes=10))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode,expected_calls",
    [
        ("foreign_url", 1),
        ("private_url", 1),
        ("expired", 1),
        ("redirect", 2),
        ("wrong_digest", 3),
        ("wrong_mime", 3),
        ("wrong_length", 3),
    ],
)
async def test_bad_ticket_or_copy_never_prepared(tmp_path, mode, expected_calls):
    import io

    original = photo()
    wire = Wire(original)
    wire.mode = mode
    service = adapter(tmp_path, wire)
    with pytest.raises(PreparationRejected):
        await service.prepare(str(uuid4()), descriptor(original), "happywan", io.BytesIO(original))
    assert len(wire.calls) == expected_calls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answers",
    [
        ["127.0.0.1"],
        ["93.184.216.34", "10.0.0.1"],
        ["::ffff:93.184.216.34"],
        ["64:ff9b::5db8:d822"],
    ],
)
async def test_mixed_dns_private_translation_never_connect(tmp_path, answers):
    import io

    value = photo()
    wire = Wire(value)

    async def dirty(host):
        return answers

    service = adapter(tmp_path, wire, dirty)
    with pytest.raises(PreparationRejected):
        await service.prepare(str(uuid4()), descriptor(value), "happywan", io.BytesIO(value))
    assert wire.calls == []


@pytest.mark.asyncio
async def test_unknown_ticket_without_record_has_no_get_or_second_put(tmp_path):
    import io

    value = photo()
    wire = Wire(value)
    wire.mode = "unknown_ticket"
    service = adapter(tmp_path, wire)
    pid = str(uuid4())
    desc = descriptor(value)
    with pytest.raises(PreparationUnknown):
        await service.prepare(pid, desc, "happywan", io.BytesIO(value))
    assert await service.observe(pid, desc, "happywan") is None
    assert wire.calls == [("POST", PROVIDER_HOST)]
    assert [p.name for p in service.vault.root.iterdir()] == [pid + ".attempt"]
    with pytest.raises(PreparationUnknown):
        await service.prepare(pid, desc, "happywan", io.BytesIO(value))
    assert wire.calls == [("POST", PROVIDER_HOST)]


@pytest.mark.asyncio
async def test_signed_real_preparation_only_has_no_paid_path(pg, monkeypatch, tmp_path):  # noqa:F811
    cfg = internal_identity.settings
    for flag in (
        "APIX_INTERNAL_LINK_ENABLED",
        "APIX_CANONICAL_MEDIA_ENABLED",
        "APIX_CANONICAL_GENERATION_ENABLED",
        "APIX_CANONICAL_GENERATION_WORKER_ENABLED",
        "APIX_CANONICAL_VIDEO_REF_ENABLED",
        "APIX_CANONICAL_VIDEO_REF_WORKER_ENABLED",
        "APIX_CANONICAL_VIDEO_REF_REAL_PREP_ENABLED",
    ):
        monkeypatch.setattr(cfg, flag, True)
    for key in (
        "APIX_CANONICAL_MEDIA_MAX_SUBJECTS",
        "APIX_CANONICAL_GENERATION_MAX_SUBJECTS",
        "APIX_CANONICAL_VIDEO_REF_MAX_SUBJECTS",
    ):
        monkeypatch.setattr(cfg, key, [101, 102])
    monkeypatch.setattr(cfg, "APIX_CANONICAL_VIDEO_REF_REAL_PREP_MAX_SUBJECTS", [101])
    monkeypatch.setattr(cfg, "APIX_CANONICAL_GENERATION_MODEL_KEYS", ["happywan"])
    monkeypatch.setattr(cfg, "APIX_CANONICAL_GENERATION_MODEL_SUBJECTS", {"happywan": [101, 102]})
    monkeypatch.setattr(cfg, "APIX_INTERNAL_MAX_KEYS", {"sandbox": SecretStr(SECRET.decode())})
    monkeypatch.setattr(cfg, "NEIRONYCH_API_BASE_URL", PROVIDER_ORIGIN)
    monkeypatch.setattr(cfg, "NEIRONYCH_API_KEY", SYNTHETIC_KEY)
    monkeypatch.setattr(cfg, "APIX_CANONICAL_VIDEO_REF_STORAGE_HOSTS", HOSTS)
    monkeypatch.setattr(cfg, "APIX_CANONICAL_VIDEO_REF_MAX_BYTES", 16384)
    async with pg.begin() as s:
        conn = await s.connection()

        def install(c):
            with Operations.context(MigrationContext.configure(c)):
                importlib.import_module("db.migrations.versions.074_canonical_video_ref").upgrade()

        await conn.run_sync(install)
    private = tmp_path / "originals"
    private.mkdir(mode=0o700)
    public = tmp_path / "public"
    public.mkdir()
    tickets = tmp_path / "tickets"
    tickets.mkdir(mode=0o700)
    monkeypatch.setattr(cfg, "APIX_CANONICAL_VIDEO_REF_TICKET_DIR", str(tickets))
    for module in (internal_video_ref, public_files, canonical_video_ref_real_runtime):
        monkeypatch.setattr(module, "UPLOAD_ROOT", public)
    media = MediaRuntime(
        PrivatePhotoStorage(private, max_pixels=1000000, min_free_bytes=0),
        chunk_bytes=1024,
        max_object_bytes=16384,
        max_active_owner=10,
        max_active_global=20,
        max_reserved_bytes=100000,
        max_owner_bytes=50000,
        ttl_seconds=900,
        chunk_timeout_seconds=30,
    )
    value = photo()
    wire = Wire(value)
    wire.mode = "unknown_put"
    runtime = canonical_video_ref_real_runtime.make_real_preparation_runtime(
        media,
        transport=PinnedHTTPS(
            resolver=resolve, transport_factory=lambda: httpx.MockTransport(wire)
        ),
    )
    assert runtime is not None and runtime.provider is None and runtime.storage.real
    assert internal_video_ref.get_video_ref_runtime() is None
    assert await run_video_ref_once(pg, runtime, enabled=True) == "disabled"
    app = FastAPI()
    for router in (
        internal_media.router,
        internal_video_ref.router,
        internal_generation_read.router,
    ):
        app.include_router(router)

    async def session():
        async with pg() as s:
            yield s

    app.dependency_overrides[get_session] = session
    app.dependency_overrides[internal_media.get_media_runtime] = lambda: media
    app.dependency_overrides[internal_video_ref.get_video_ref_runtime] = lambda: runtime
    base = "/internal/v1/generations/video-ref"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://fixture.invalid"
    ) as client:

        async def req(method, path, body=None, actor=101):
            data = json.dumps(body).encode() if body is not None else b""
            return await client.request(
                method, path, content=data, headers=headers(method, path, actor=actor, body=data)
            )

        transfer = await req("POST", "/internal/v1/media/uploads", manifest(value))
        root = "/internal/v1/media/uploads/" + transfer.json()["upload_id"]
        for index in range((len(value) + 1023) // 1024):
            chunk = value[index * 1024 : (index + 1) * 1024]
            path = root + "/chunks/" + str(index)
            response = await client.put(path, content=chunk, headers=chunk_headers(path, chunk))
            assert response.status_code == 200, response.text
        committed = await req("POST", root + "/commit")
        assert committed.status_code == 200, committed.text
        mid = committed.json()["media"]["media_id"]
        body = {"model": "happywan", "media_id": mid, "request_key": uuid4().hex}
        assert (await req("POST", base + "/preparations", body, actor=102)).status_code == 404
        pending = await req("POST", base + "/preparations", body)
        assert pending.status_code == 202, pending.text
        pid = pending.json()["preparation_id"]
        path = base + "/preparations/" + pid
        assert await run_preparation_once(pg, runtime.storage, enabled=True) == "held"
        assert await run_preparation_once(pg, runtime.storage, enabled=True) == "idle"
        assert (
            await req("POST", base + "/preparations", {**body, "request_key": uuid4().hex})
        ).status_code == 409
        assert (await req("GET", path, actor=102)).status_code == 404
        monkeypatch.setattr(cfg, "APIX_CANONICAL_VIDEO_REF_REAL_PREP_ENABLED", False)
        assert (
            await run_preparation_once(pg, runtime.storage, enabled=True, reconcile=True) == "idle"
        )
        assert (await req("GET", path)).status_code == 404
        monkeypatch.setattr(cfg, "APIX_CANONICAL_VIDEO_REF_REAL_PREP_ENABLED", True)
        assert (
            await run_preparation_once(pg, runtime.storage, enabled=True, reconcile=True)
            == "prepared"
        )
        prepared = await req("GET", path)
        assert prepared.json()["state"] == "prepared"
        assert (
            GET_URL not in prepared.text
            and PUT_URL not in prepared.text
            and SYNTHETIC_KEY not in prepared.text
        )
        quote = {
            "model": "happywan",
            "media_id": mid,
            "preparation_id": pid,
            "prompt": "Move @Image 1",
            **SETTINGS,
        }
        assert (await req("POST", base + "/quote", quote)).status_code == 503
        assert (
            await req(
                "POST", base + "/admit", {"quote_id": str(uuid4()), "request_key": uuid4().hex}
            )
        ).status_code == 503
        # The old fake runtime cannot see, claim or quote a real preparation.
        fake = VideoRefRuntime(
            VideoRefStorage(runtime.storage.storage, object(), runtime.storage.ttl), object()
        )
        app.dependency_overrides[internal_video_ref.get_video_ref_runtime] = lambda: fake
        assert (await req("GET", path)).status_code == 404
        assert (await req("POST", base + "/quote", quote)).status_code == 404
        assert await run_preparation_once(pg, fake.storage, enabled=True, reconcile=True) == "idle"
        app.dependency_overrides[internal_video_ref.get_video_ref_runtime] = lambda: runtime
        async with pg() as s:
            row = await s.get(VideoRefPreparation, pid)
            saved = json.dumps({"descriptor": row.descriptor, "proof": row.proof})
            assert GET_URL not in saved and PUT_URL not in saved and SYNTHETIC_KEY not in saved
            assert (
                row.proof["ticket_hash"]
                and row.proof["owner_binding"] == row.descriptor["_owner_binding"]
            )
            for table in (CanonicalQuote, Generation, CreditLedgerEntry):
                assert await s.scalar(select(func.count()).select_from(table)) == 0
        assert wire.calls == [("POST", PROVIDER_HOST), ("PUT", PUT_HOST), ("GET", GET_HOST)]
        assert (await req("POST", path + "/cancel", {})).json()["state"] == "cancelled"
        assert (await req("GET", "/internal/v1/media/" + mid)).status_code == 200


@pytest.mark.asyncio
async def test_supplier_object_reuse_is_rejected_before_second_put(tmp_path):
    import io

    value = photo()
    wire = Wire(value)
    service = adapter(tmp_path, wire)
    first, second = str(uuid4()), str(uuid4())
    desc = descriptor(value)
    prepared = await service.prepare(first, desc, "happywan", io.BytesIO(value))
    assert prepared["sha256"] == desc["sha256"]
    # Supplier returns same path/query to another ID, cannot overwrite old object.
    with pytest.raises(PreparationRejected, match="storage_object_reuse"):
        await service.prepare(
            second,
            {**desc, "media_id": str(uuid4()), "owner_binding": "b" * 64},
            "happywan",
            io.BytesIO(value),
        )
    assert wire.calls == [
        ("POST", PROVIDER_HOST),
        ("PUT", PUT_HOST),
        ("GET", GET_HOST),
        ("POST", PROVIDER_HOST),
    ]


@pytest.mark.asyncio
async def test_storage_dns_rebinding_between_put_and_verified_get_never_connect(tmp_path):
    import io

    value = photo()
    wire = Wire(value)
    wire.mode = "unknown_put"

    async def rebinding(host):
        if host == GET_HOST:
            return ["93.184.216.34", "169.254.169.254"]
        return ["93.184.216.34"]

    service = adapter(tmp_path, wire, rebinding)
    pid = str(uuid4())
    desc = descriptor(value)
    with pytest.raises(PreparationUnknown):
        await service.prepare(pid, desc, "happywan", io.BytesIO(value))
    with pytest.raises(PreparationRejected, match="non_public_dns"):
        await service.observe(pid, desc, "happywan")
    assert wire.calls == [("POST", PROVIDER_HOST), ("PUT", PUT_HOST)]


@pytest.mark.asyncio
async def test_missing_opaque_object_index_or_modified_receipt_denies_ready(tmp_path):
    import io

    value = photo()
    wire = Wire(value)
    service = adapter(tmp_path, wire)
    pid = str(uuid4())
    desc = descriptor(value)
    proof = await service.prepare(pid, desc, "happywan", io.BytesIO(value))
    with pytest.raises(PreparationRejected):
        service.verify_receipt(
            pid, desc, "happywan", {**proof, "ticket_hash": "0" * 64}, now() - timedelta(seconds=30)
        )
    index = next(service.vault.root.glob("object-*"))
    index.write_text("{}")
    with pytest.raises(PreparationRejected, match="storage_object_proof_invalid"):
        service.verify_receipt(pid, desc, "happywan", proof, now() - timedelta(seconds=30))
    assert wire.calls == [("POST", PROVIDER_HOST), ("PUT", PUT_HOST), ("GET", GET_HOST)]


def test_storage_host_alias_and_percent_encoding_have_same_opaque_identity():
    assert TicketVault._object_pointer(
        "https://a.example.test/object%2Fref?sig=x"
    ) == TicketVault._object_pointer("https://b.example.test/object/ref?sig=y")
    with pytest.raises(PreparationRejected):
        TicketVault._object_pointer("https://a.example.test/object/%2E%2E/ref?sig=x")
