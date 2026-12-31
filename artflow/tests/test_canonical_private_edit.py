"""Synthetic signed private edit, actual PostgreSQL; no provider transport."""
import asyncio
import hashlib
import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, MockTransport, ReadTimeout, Response
from pydantic import SecretStr
from sqlalchemy import func, select, update
from test_canonical_media_runtime import LIMITS
from test_canonical_nb2_admission import pg  # noqa:F401
from test_canonical_private_media import (  # noqa:F401
    chunk_headers,
    manifest,
    photo,
    require_ephemeral_db,
)
from test_internal_identity import SECRET, headers

from api import (
    internal_generation_read,
    internal_identity,
    internal_media,
    internal_photo_edit,
    public_files,
)
from api.canonical_private_edit_adapter import PrivateEditProvider
from core.canonical_media_storage import PrivatePhotoStorage
from db.canonical_generation_models import CanonicalSubmissionOutbox
from db.canonical_generation_worker import Outcome, run_once
from db.canonical_media import MediaRuntime
from db.canonical_photo_edit import EditStorage
from db.canonical_photo_edit_worker import EditRuntime, run_edit_once
from db.models import CreditLedgerEntry, Generation, User
from db.session import get_session


@pytest.mark.asyncio
@pytest.mark.parametrize("live_contract", [False, True])
async def test_private_edit_signed_duplicate_slots_and_ambiguous_recovery(pg, monkeypatch, tmp_path, live_contract):  # noqa:F811
    cfg = internal_identity.settings
    for flag in ('APIX_INTERNAL_LINK_ENABLED', 'APIX_CANONICAL_MEDIA_ENABLED', 'APIX_CANONICAL_GENERATION_ENABLED', 'APIX_CANONICAL_GENERATION_WORKER_ENABLED', 'APIX_CANONICAL_PHOTO_EDIT_ENABLED', 'APIX_CANONICAL_PHOTO_EDIT_WORKER_ENABLED', 'APIX_CANONICAL_PHOTO_EDIT_LIVE_RECEIPT_ENABLED'):
        monkeypatch.setattr(cfg, flag, True)
    for key in ('APIX_CANONICAL_MEDIA_MAX_SUBJECTS', 'APIX_CANONICAL_GENERATION_MAX_SUBJECTS', 'APIX_CANONICAL_PHOTO_EDIT_MAX_SUBJECTS'):
        monkeypatch.setattr(cfg, key, [101,102])
    monkeypatch.setattr(cfg, 'APIX_CANONICAL_GENERATION_MODEL_KEYS', ['nano-banana-2'])
    monkeypatch.setattr(cfg, 'APIX_CANONICAL_GENERATION_MODEL_SUBJECTS', {'nano-banana-2':[101,102]})
    monkeypatch.setattr(cfg, 'APIX_INTERNAL_MAX_KEYS', {'sandbox':SecretStr(SECRET.decode())})
    private = tmp_path/'private'
    private.mkdir(mode=0o700)
    public = tmp_path/'public'
    public.mkdir()
    monkeypatch.setattr(internal_photo_edit, 'UPLOAD_ROOT', public)
    monkeypatch.setattr(public_files, 'UPLOAD_ROOT', public)
    media = MediaRuntime(PrivatePhotoStorage(private,max_pixels=1000000,min_free_bytes=0), chunk_bytes=1024,max_object_bytes=16384,max_active_owner=10,max_active_global=20,max_reserved_bytes=100000,max_owner_bytes=50000,ttl_seconds=900,chunk_timeout_seconds=30)
    a,b=photo(),photo(color='blue')
    class Fake:
        submitted=0
        observed=0
        async def submit(self, claim, files):
            self.submitted+=1
            self.claim=claim
            assert [x[0] for x in files]==['image[]']*3
            assert [x[1][1].read() for x in files]==[a,b,a]
            raise TimeoutError('synthetic ambiguity')
        async def observe(self, claim):
            self.observed+=1
            assert claim==self.claim
            return Outcome('done','https://fixture.invalid/result.png')
    fake=Fake()
    runtime=EditRuntime(EditStorage(media,max_total_ref_bytes=12000),fake)
    observed_mode='missing'
    receipt_id=str(uuid4())
    media_id=str(uuid4())
    posts=[]
    upstream_reads=[]
    async def upstream(request):
        assert request.url.host=='fixture.invalid'
        assert request.headers['Authorization']=='Bearer synthetic-key'
        if request.method=='POST':
            posts.append(request.headers['Idempotency-Key'])
            assert request.headers['X-Private-Edit-Receipt']=='v1'
            wire=await request.aread()
            assert wire.count(a)==2 and wire.count(b)==1
            raise ReadTimeout('synthetic ambiguity')
        upstream_reads.append(request.url.path)
        if request.url.path.endswith('/content'):
            return Response(200,content=b,headers={'Content-Type':'image/png'})
        if observed_mode=='missing':
            return Response(404)
        assert request.url.path==f'/api/v1/generations/by-client-request-id/{posts[0]}/private-edit-receipt'
        async with pg() as s:
            snap=(await s.scalar(select(CanonicalSubmissionOutbox))).provider_snapshot
        fingerprint=snap['request_hash'] if observed_mode!='bad-proof' else '0'*64
        return Response(200,json=dict(generation_id=receipt_id,client_request_id=posts[0],idempotency_key=posts[0],protocol='images/edits',model='nano-banana-2',request_fingerprint=fingerprint,status='completed',result=dict(content_path=f'/api/v1/media/{media_id}/content',sha256=hashlib.sha256(b).hexdigest(),size_bytes=len(b),mime='image/png')))
    if live_contract:
        monkeypatch.setattr(cfg,'APIX_CANONICAL_MEDIA_PRIVATE_ROOT',str(private))
        monkeypatch.setattr(cfg,'APIX_CANONICAL_MEDIA_LIMITS',json.dumps(LIMITS))
        monkeypatch.setattr(cfg,'NEIRONYCH_API_BASE_URL','https://fixture.invalid')
        monkeypatch.setattr(cfg,'NEIRONYCH_API_KEY','synthetic-key')
        monkeypatch.setattr(cfg,'APIX_CANONICAL_PHOTO_EDIT_MAX_TOTAL_REF_BYTES','12000')
        monkeypatch.setattr(PrivateEditProvider,'_client',lambda self: AsyncClient(base_url=self.base_url,headers={'Authorization':'Bearer synthetic-key'},transport=MockTransport(upstream)))
    app=FastAPI()
    for router in (internal_media.router,internal_photo_edit.router,internal_generation_read.router):
        app.include_router(router)
    async def session():
        async with pg() as s:
            yield s
    app.dependency_overrides[get_session]=session
    app.dependency_overrides[internal_media.get_media_runtime]=lambda:media
    base='/internal/v1/generations/photo-edit'
    async with AsyncClient(transport=ASGITransport(app=app),base_url='https://fixture.invalid') as c:
        async def req(method,path,body=None,actor=101):
            data=json.dumps(body).encode() if body is not None else b''
            for _ in range(3):
                r=await c.request(method,path,content=data,headers=headers(method,path,actor=actor,body=data))
                if r.status_code!=409 or r.json().get('detail',{}).get('code')!='request_conflict':
                    break
            return r
        async def transfer(value):
            r=await req('POST','/internal/v1/media/uploads',manifest(value))
            assert r.status_code==201,r.text
            root='/internal/v1/media/uploads/'+r.json()['upload_id']
            for i in range((len(value)+1023)//1024):
                part=value[i*1024:(i+1)*1024]
                path=f'{root}/chunks/{i}'
                r=await c.put(path,content=part,headers=chunk_headers(path,part))
                assert r.status_code==200,r.text
            r=await req('POST',root+'/commit')
            assert r.status_code==200,r.text
            return r.json()['media']['media_id']
        i,j=await transfer(a),await transfer(b)
        body={'model':'nano-banana-2','mode':'image','prompt':'Synthetic edit','quality':'1K','aspect_ratio':'1:1','count':1,'media_ids':[i,j,i]}
        assert (await req('POST',base+'/quote',body)).status_code==503
        if live_contract:
            monkeypatch.setattr(cfg,'APIX_CANONICAL_PHOTO_EDIT_RECEIPT_VERSION','v1')
            runtime=internal_photo_edit.get_edit_runtime()
            assert runtime and runtime.live_contract
        else:
            app.dependency_overrides[internal_photo_edit.get_edit_runtime]=lambda:runtime
        assert (await req('POST',base+'/quote',body,actor=102)).status_code==404
        assert (await req('POST',base+'/quote',{**body,'url':'https://fixture.invalid'})).status_code==422
        quote=await req('POST',base+'/quote',body)
        assert quote.status_code==201,quote.text
        admit={'quote_id':quote.json()['quote_id'],'request_key':uuid4().hex}
        assert (await req('POST','/internal/v1/generations/admit',admit)).status_code in (404,409,422)
        replies=await asyncio.gather(*[req('POST',base+'/admit',admit) for _ in range(3)])
        assert all(r.status_code==202 for r in replies),[r.text for r in replies]
        assert len({r.json()['job_id'] for r in replies})==1
        async with pg() as s:
            assert await s.scalar(select(func.count()).select_from(CreditLedgerEntry))==1
            assert await s.scalar(select(User.credits).where(User.tg_id==1))==1
            gen=await s.scalar(select(Generation))
            assert [x['media_id'] for x in json.loads(gen.input_params)['canonical_private_refs']]==[i,j,i]
        assert await run_once(pg,None,enabled=True)=='idle'
        assert await run_edit_once(pg,runtime,enabled=True)=='unknown'
        assert await run_edit_once(pg,runtime,enabled=True)=='idle'
        async with pg.begin() as s:
            await s.execute(update(CanonicalSubmissionOutbox).values(next_reconcile_at=datetime.now(timezone.utc)))
        if live_contract:
            monkeypatch.setattr(cfg,'NEIRONYCH_API_KEY','rotated-synthetic-key')
            rotated=internal_photo_edit.get_edit_runtime()
            count=len(upstream_reads)
            assert await run_edit_once(pg,rotated,enabled=True,reconcile=True)=='unknown'
            assert len(upstream_reads)==count
            monkeypatch.setattr(cfg,'NEIRONYCH_API_KEY','synthetic-key')
            async with pg.begin() as s:
                await s.execute(update(CanonicalSubmissionOutbox).values(next_reconcile_at=datetime.now(timezone.utc)))
            observed_mode='bad-proof'
            assert await run_edit_once(pg,runtime,enabled=True,reconcile=True)=='unknown'
            assert not list(public.rglob('*.png'))
            async with pg.begin() as s:
                await s.execute(update(CanonicalSubmissionOutbox).values(next_reconcile_at=datetime.now(timezone.utc)))
            observed_mode='good'
        assert await run_edit_once(pg,runtime,enabled=True,reconcile=True)=='done'
        if live_contract:
            assert len(posts)==1
            assert upstream_reads.count(f'/api/v1/media/{media_id}/content')==1
            result_files=list(public.rglob('*.png'))
            assert len(result_files)==1 and result_files[0].read_bytes()==b
            async with pg() as s:
                snap=(await s.scalar(select(CanonicalSubmissionOutbox))).provider_snapshot
                assert snap['provider_generation_id']==receipt_id
                assert snap['receipt_proof']['result']['sha256']==hashlib.sha256(b).hexdigest()
        else:
            assert fake.submitted==fake.observed==1
        assert (await req('POST',base+'/admit',admit)).status_code==202
        async with pg() as s:
            assert await s.scalar(select(func.count()).select_from(CreditLedgerEntry))==1
            assert await s.scalar(select(User.credits).where(User.tg_id==1))==1
