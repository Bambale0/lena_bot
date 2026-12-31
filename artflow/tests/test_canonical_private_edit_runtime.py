"""Synthetic provider receipt byte proof, no live traffic."""
import hashlib
import io
from uuid import uuid4

import httpx
import pytest
from PIL import Image

from api.canonical_private_edit_adapter import PrivateEditProvider
from core.canonical_private_edit import exact_multipart_snapshot, ordered_descriptors
from db.canonical_generation_worker import Claim


@pytest.mark.asyncio
async def test_exact_private_receipt_no_second_post(monkeypatch, tmp_path):
    rid, gid, mid = (str(uuid4()) for _ in range(3))
    image = io.BytesIO()
    Image.new('RGB', (32, 32), 'red').save(image, 'PNG')
    data = image.getvalue()
    sha = hashlib.sha256(data).hexdigest()
    refs = ordered_descriptors([dict(media_id=mid, sha256=sha, size_bytes=len(data), mime='image/png', kind='image')]*2)
    payload = dict(model='nano-banana-2', prompt='synthetic', n=1, aspect_ratio='1:1', resolution='1k', response_format='b64_json')
    provider = PrivateEditProvider('https://fixture.invalid', 'synthetic-key', 10, 100000, 100000)
    snapshot = exact_multipart_snapshot(payload, refs, rid)
    snapshot['credential_scope'] = provider.credential_scope
    claim = Claim(str(uuid4()), rid, payload, snapshot)
    path = '/api/v1/media/'+mid+'/content'
    receipt = dict(generation_id=gid, client_request_id=rid, idempotency_key=rid, protocol='images/edits', model='nano-banana-2', request_fingerprint=snapshot['request_hash'], status='completed', result=dict(content_path=path, sha256=sha, size_bytes=len(data), mime='image/png'))
    posts, reads = [], []
    mode = 'missing'
    async def handler(request):
        assert request.url.host == 'fixture.invalid'
        assert request.headers['Authorization'] == 'Bearer synthetic-key'
        if request.method == 'POST':
            posts.append(request.url.path)
            assert request.headers['X-Private-Edit-Receipt'] == 'v1'
            assert request.headers['Idempotency-Key'] == request.headers['X-Client-Request-Id'] == rid
            body = await request.aread()
            assert body.count(b'name="image[]"') == 2 and body.count(data) == 2
            raise httpx.ReadTimeout('synthetic')
        reads.append(request.url.path)
        if request.url.path == path:
            return httpx.Response(200, content=(b'bad' if mode=='bad-digest' else data), headers={'Content-Type':'image/png'})
        assert request.url.path.endswith('/'+rid+'/private-edit-receipt')
        if mode == 'missing':
            return httpx.Response(404)
        result = receipt if mode != 'bad-path' else {**receipt,'result':{**receipt['result'],'content_path':'https://foreign.invalid/image'}}
        return httpx.Response(200,json=result)
    monkeypatch.setattr(provider, '_client', lambda: httpx.AsyncClient(base_url=provider.base_url, headers={'Authorization':'Bearer synthetic-key'}, transport=httpx.MockTransport(handler)))
    files = [(ref['field'],(ref['filename'],io.BytesIO(data),ref['mime'])) for ref in refs]
    assert (await provider.submit(claim, files)).status == 'unknown'
    for value in ('bad-path','bad-digest'):
        mode = value
        assert (await provider.observe(claim)).status == 'unknown'
    mode = 'good'
    outcome = await provider.observe(claim)
    assert outcome.status == 'done' and outcome.content == data and outcome.provider_generation_id == gid
    assert posts == ['/v1/images/edits']
    assert reads.count(path) == 2


@pytest.mark.asyncio
async def test_runtime_scope_config_and_actual_lifespan_task_seam(monkeypatch, tmp_path):
    import asyncio

    from test_canonical_media_runtime import configure

    from api.canonical_photo_edit_runtime import build_edit_runtime, start_edit_scheduler
    from core.config import settings
    from db import canonical_photo_edit_worker

    stop = asyncio.Event()
    assert build_edit_runtime() is None and start_edit_scheduler(stop) is None
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    configure(monkeypatch, root)
    for flag in ('APIX_CANONICAL_PHOTO_EDIT_ENABLED', 'APIX_CANONICAL_PHOTO_EDIT_WORKER_ENABLED',
                 'APIX_CANONICAL_GENERATION_ENABLED', 'APIX_CANONICAL_GENERATION_WORKER_ENABLED',
                 'APIX_CANONICAL_PHOTO_EDIT_LIVE_RECEIPT_ENABLED'):
        monkeypatch.setattr(settings, flag, True)
    monkeypatch.setattr(settings, 'APIX_CANONICAL_GENERATION_MAX_SUBJECTS', [101])
    monkeypatch.setattr(settings, 'APIX_CANONICAL_PHOTO_EDIT_MAX_SUBJECTS', [101])
    monkeypatch.setattr(settings, 'APIX_CANONICAL_GENERATION_MODEL_KEYS', ['nano-banana-2'])
    monkeypatch.setattr(settings, 'APIX_CANONICAL_GENERATION_MODEL_SUBJECTS', {'nano-banana-2':[101]})
    monkeypatch.setattr(settings, 'APIX_CANONICAL_PHOTO_EDIT_RECEIPT_VERSION', 'v1')
    monkeypatch.setattr(settings, 'NEIRONYCH_API_BASE_URL', 'https://fixture.invalid')
    monkeypatch.setattr(settings, 'NEIRONYCH_API_KEY', 'synthetic-key')
    for budget in ('', '0', 'true', '50001', ' 12000', '１０００'):
        monkeypatch.setattr(settings, 'APIX_CANONICAL_PHOTO_EDIT_MAX_TOTAL_REF_BYTES', budget)
        assert build_edit_runtime() is None and start_edit_scheduler(stop) is None
    monkeypatch.setattr(settings, 'APIX_CANONICAL_PHOTO_EDIT_MAX_TOTAL_REF_BYTES', '12000')
    assert build_edit_runtime().live_contract
    called = asyncio.Event()
    async def scheduler(event):
        called.set()
        await event.wait()
    monkeypatch.setattr(canonical_photo_edit_worker, 'run_edit_scheduler', scheduler)
    task = start_edit_scheduler(stop)
    await asyncio.wait_for(called.wait(), timeout=1)
    stop.set()
    await task
    monkeypatch.setattr(settings, 'APIX_CANONICAL_PHOTO_EDIT_MAX_SUBJECTS', [102])
    assert build_edit_runtime() is None and start_edit_scheduler(stop) is None
