"""Default-off, MAX server-only identity bridge; no payment or generation writes."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import load_only

from api.public_files import UPLOAD_ROOT, local_upload_path_from_url, public_upload_url
from core.config import settings
from core.telegram_identity import telegram_recipient_id
from db import registration
from db import repository as repo
from db.models import (
    Generation,
    GenerationStatus,
    GenerationType,
    IdentityLinkChallenge,
    InternalRateBucket,
    InternalRequestNonce,
    PlatformIdentity,
    User,
)
from db.session import get_session

router = APIRouter(prefix="/internal/v1", include_in_schema=False)
SCOPES = {"link": ("/internal/v1/links/challenges",),
          "me:read": ("/internal/v1/me",),
          "feed:read": ("/internal/v1/feed",),
          "trends:read": ("/internal/v1/trends",),
          "generation:read": ("/internal/v1/generations",),
          "works:read": ("/internal/v1/works",),
          "catalog:read": ("/internal/v1/catalog",),
          "payment:pilot": ("/internal/v1/payments",),
          "media:pilot": ("/internal/v1/media",),
          "photo-edit:pilot": ("/internal/v1/generations/photo-edit",),
          "video-ref:pilot": ("/internal/v1/generations/video-ref",),
          "registration:pilot": ("/internal/v1/accounts/registration",)}
ACTIVE = ("pending_tg", "pending_max")


class HideInternalIdentityAccessLog(logging.Filter):
    def filter(self, record):
        args = record.args
        path = args[2] if isinstance(args, tuple) and len(args) > 2 else None
        return not (isinstance(path, str) and path.startswith("/internal/v1/"))


def _now():
    return datetime.now(timezone.utc)


def _utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _error(status: int, code: str):
    return HTTPException(status_code=status, detail={"code": code})


def _decimal(value):
    d = Decimal(str(value))
    if not d.is_finite():
        raise _error(503, "unavailable")
    return format(d, "f")


def _dto(row):
    state = "expired" if row.state in ACTIVE and _utc(row.expires_at) <= _now() else row.state
    return {"challenge_id": row.id, "state": state, "expires_at": _utc(row.expires_at).isoformat()}


def signing_bytes_digest(method, target, key_id, actor, timestamp, nonce, body_sha256):
    return "\n".join(("apix-internal-v1", method.upper(), target, key_id, actor, timestamp,
                      nonce, body_sha256)).encode("utf-8")


def signing_bytes(method, target, key_id, actor, timestamp, nonce, body):
    return signing_bytes_digest(method, target, key_id, actor, timestamp, nonce, hashlib.sha256(body).hexdigest())


async def _admit_request(session, key_id, actor, nonce, timestamp):
    now = _now()
    # Dedicated DB transaction. Consume nonce before business work, even if it fails.
    try:
        # Row-lock existing bucket; insert races abort safely rather than admit duplicates.
        window = int(now.timestamp()) // 60
        for scoped_actor, limit in ((0, 1000), (actor, 60)):
            bucket = await session.get(InternalRateBucket, (key_id, scoped_actor, window), with_for_update=True)
            if bucket is None:
                bucket = InternalRateBucket(key_id=key_id, actor=scoped_actor, window=window, count=0)
                session.add(bucket)
                await session.flush()
            if bucket.count >= limit:
                raise _error(429, "rate_limited")
            bucket.count += 1
        session.add(InternalRequestNonce(key_id=key_id, nonce=nonce, actor=actor,
                                        expires_at=datetime.fromtimestamp(timestamp + 121, timezone.utc)))
        await session.flush()
        # Bounded garbage collection, never discards replay window.
        stale = (await session.execute(select(InternalRequestNonce.key_id, InternalRequestNonce.nonce)
                                      .where(InternalRequestNonce.expires_at < now).limit(100))).all()
        for old_key, old_nonce in stale:
            await session.execute(delete(InternalRequestNonce).where(
                InternalRequestNonce.key_id == old_key, InternalRequestNonce.nonce == old_nonce))
        old_buckets = (await session.execute(select(InternalRateBucket.key_id, InternalRateBucket.actor, InternalRateBucket.window)
                                           .where(InternalRateBucket.window < window - 5).limit(100))).all()
        for key, old_actor, old_window in old_buckets:
            await session.execute(delete(InternalRateBucket).where(
                InternalRateBucket.key_id == key, InternalRateBucket.actor == old_actor,
                InternalRateBucket.window == old_window))
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise _error(409, "request_conflict") from None
    except Exception:
        await session.rollback()
        raise


def registration_scope_allowed(actor: int, *, mode_read: bool = False) -> bool:
    creation = settings.APIX_CANONICAL_REGISTRATION_ENABLED and actor in settings.APIX_CANONICAL_REGISTRATION_MAX_SUBJECTS
    return bool(settings.APIX_INTERNAL_LINK_ENABLED and (creation or (
        mode_read and settings.APIX_CANONICAL_ACCOUNT_MODE_ENABLED
        and actor in settings.APIX_CANONICAL_ACCOUNT_MODE_MAX_SUBJECTS
    )))


async def authenticated_actor(request: Request, session: AsyncSession = Depends(get_session)):
    if not settings.APIX_INTERNAL_LINK_ENABLED:
        raise _error(404, "not_found")
    names = ("x-apix-key-id", "x-apix-actor", "x-apix-timestamp", "x-apix-nonce", "x-apix-signature")
    values = []
    for name in names:
        found = request.headers.getlist(name)
        if len(found) != 1:
            raise _error(401, "unauthorized")
        values.append(found[0])
    key_id, actor, ts, nonce, sig = values
    if not (re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", key_id)
            and re.fullmatch(r"[1-9][0-9]{0,18}", actor)
            and int(actor) <= 2**63 - 1
            and re.fullmatch(r"[1-9][0-9]{0,10}", ts)
            and abs(time.time() - int(ts)) <= 60
            and re.fullmatch(r"[0-9a-f]{32}", nonce)
            and re.fullmatch(r"[0-9a-f]{64}", sig)):
        raise _error(401, "unauthorized")
    configured_key = settings.APIX_INTERNAL_MAX_KEYS.get(key_id)
    secret = configured_key.get_secret_value().encode() if configured_key else b""
    if len(secret) < 32 or len(settings.APIX_INTERNAL_MAX_KEYS) > 4:
        raise _error(401, "unauthorized")
    try:
        raw = request.scope["raw_path"].decode("ascii")
        query = request.scope.get("query_string", b"").decode("ascii")
    except (UnicodeError, KeyError):
        raise _error(401, "unauthorized") from None
    target = raw + ("?" + query if query else "")
    if not any(raw == prefix or raw.startswith(prefix + "/") for paths in SCOPES.values() for prefix in paths):
        raise _error(403, "unavailable")
    if any(c in target for c in "\r\n"):
        raise _error(401, "unauthorized")
    feed_write = request.method == "PUT" and re.fullmatch(
        r"/internal/v1/feed/[1-9][0-9]{0,9}/(?:publication|like)", raw
    ) is not None
    repeat_write = request.method == "POST" and re.fullmatch(
        r"/internal/v1/feed/[1-9][0-9]{0,9}/repeat/(?:quote|admit)", raw
    ) is not None
    repeat_read = request.method == "GET" and re.fullmatch(
        r"/internal/v1/feed/[1-9][0-9]{0,9}/repeat/availability", raw
    ) is not None
    canonical_write = request.method == "POST" and raw in (
        "/internal/v1/generations/quote", "/internal/v1/generations/admit"
    )
    edit_scope = raw.startswith("/internal/v1/generations/photo-edit/")
    edit_write = request.method == "POST" and raw in (
        "/internal/v1/generations/photo-edit/quote", "/internal/v1/generations/photo-edit/admit",
    )
    if edit_scope and not edit_write:
        raise _error(403, "unavailable")
    ref_prefix = "/internal/v1/generations/video-ref"
    ref_scope = raw == ref_prefix or raw.startswith(ref_prefix + "/")
    ref_write = request.method == "POST" and (
        raw in (ref_prefix+"/preparations", ref_prefix+"/quote", ref_prefix+"/admit")
        or re.fullmatch(ref_prefix+r"/preparations/[0-9a-f-]{36}/cancel", raw) is not None
    )
    ref_read = request.method == "GET" and re.fullmatch(
        ref_prefix+r"/preparations/(?:[0-9a-f-]{36}|by-request/[A-Za-z0-9_-]{16,128})", raw
    ) is not None
    if ref_scope and not (ref_write or ref_read):
        raise _error(403, "unavailable")
    media_scope = raw.startswith("/internal/v1/media/")
    media_write = request.method == "POST" and raw == "/internal/v1/media/uploads"
    if media_scope and not (
        media_write or request.method == "POST" and re.fullmatch(r"/internal/v1/media/uploads/[0-9a-f-]{36}/commit", raw)
        or request.method == "GET" and re.fullmatch(r"/internal/v1/media/(?:uploads/[0-9a-f-]{36}|[0-9a-f-]{36}(?:/download)?)", raw)
    ):
        raise _error(403, "unavailable")
    payment_scope = raw.startswith("/internal/v1/payments/")
    payment_write = request.method == "POST" and raw in (
        "/internal/v1/payments/quote", "/internal/v1/payments/admit"
    )
    if payment_scope and not (
        payment_write or request.method == "GET" and re.fullmatch(
            r"/internal/v1/payments/(?:plans|[0-9a-f-]{36}|by-request/[a-zA-Z0-9_-]{1,128})", raw
        )
    ):
        raise _error(403, "unavailable")
    reg_prefix = "/internal/v1/accounts/registration/challenges"
    reg_account = "/internal/v1/accounts/registration/account"
    registration_scope = raw == "/internal/v1/accounts/registration" or raw.startswith("/internal/v1/accounts/registration/")
    registration_confirm = request.method == "POST" and re.fullmatch(
        reg_prefix + r"/[0-9a-f-]{36}/confirm", raw
    ) is not None
    if registration_scope and not (
        registration_confirm or request.method == "POST" and (
            raw == reg_prefix or re.fullmatch(reg_prefix + r"/[0-9a-f-]{36}/cancel", raw)
        ) or request.method == "GET" and (raw == reg_account or re.fullmatch(reg_prefix + r"/[0-9a-f-]{36}", raw))
    ):
        raise _error(403, "unavailable")
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > (65536 if canonical_write or edit_write or (ref_write and raw == ref_prefix+"/quote") else 1024):
            raise _error(413, "body_too_large")
    expected = hmac.new(secret, signing_bytes(request.method, target, key_id, actor, ts, nonce, body), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise _error(401, "unauthorized")
    if raw.startswith("/internal/v1/generations/") and (
        not settings.APIX_CANONICAL_GENERATION_ENABLED
        or int(actor) not in settings.APIX_CANONICAL_GENERATION_MAX_SUBJECTS
    ):
        raise _error(404, "not_found")
    if edit_scope and (
        not settings.APIX_CANONICAL_PHOTO_EDIT_ENABLED
        or not settings.APIX_CANONICAL_PHOTO_EDIT_LIVE_RECEIPT_ENABLED
        or not settings.APIX_CANONICAL_PHOTO_EDIT_WORKER_ENABLED
        or not settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
        or not settings.APIX_CANONICAL_MEDIA_ENABLED
        or int(actor) not in settings.APIX_CANONICAL_PHOTO_EDIT_MAX_SUBJECTS
        or int(actor) not in settings.APIX_CANONICAL_MEDIA_MAX_SUBJECTS
        or "nano-banana-2" not in settings.APIX_CANONICAL_GENERATION_MODEL_KEYS
        or int(actor) not in settings.APIX_CANONICAL_GENERATION_MODEL_SUBJECTS.get("nano-banana-2", ())
    ):
        raise _error(404, "not_found")
    if ref_scope and (
        not settings.APIX_CANONICAL_VIDEO_REF_ENABLED
        or not settings.APIX_CANONICAL_VIDEO_REF_WORKER_ENABLED
        or not settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
        or not settings.APIX_CANONICAL_MEDIA_ENABLED
        or int(actor) not in settings.APIX_CANONICAL_VIDEO_REF_MAX_SUBJECTS
        or int(actor) not in settings.APIX_CANONICAL_MEDIA_MAX_SUBJECTS
    ):
        raise _error(404, "not_found")
    if (edit_scope or ref_scope) and query:
        raise _error(422, "invalid_body")
    if raw == "/internal/v1/catalog" and (
        not settings.APIX_CANONICAL_CATALOG_ENABLED
        or int(actor) not in settings.APIX_CANONICAL_CATALOG_MAX_SUBJECTS
    ):
        raise _error(404, "not_found")
    if (raw == "/internal/v1/works" or raw.startswith("/internal/v1/works/")) and (
        not settings.APIX_CANONICAL_WORKS_ENABLED
        or int(actor) not in settings.APIX_CANONICAL_WORKS_MAX_SUBJECTS
    ):
        raise _error(404, "not_found")
    if media_scope and (
        not settings.APIX_CANONICAL_MEDIA_ENABLED
        or int(actor) not in settings.APIX_CANONICAL_MEDIA_MAX_SUBJECTS
    ):
        raise _error(404, "not_found")
    if media_scope and query:
        raise _error(422, "invalid_body")
    if payment_scope and (
        not settings.APIX_CANONICAL_PAYMENT_ENABLED
        or int(actor) not in settings.APIX_CANONICAL_PAYMENT_MAX_SUBJECTS
    ):
        raise _error(404, "not_found")
    if payment_scope and query:
        raise _error(422, "invalid_body")
    if registration_scope and not registration_scope_allowed(int(actor), mode_read=(raw == reg_account and request.method == "GET")):
        raise _error(404, "not_found")
    if registration_scope and query:
        raise _error(422, "invalid_body")
    if (repeat_write or repeat_read) and (
        not settings.APIX_CANONICAL_REPEAT_ENABLED
        or not settings.APIX_CANONICAL_GENERATION_ENABLED
        or not settings.APIX_CANONICAL_GENERATION_WORKER_ENABLED
        or int(actor) not in settings.APIX_CANONICAL_GENERATION_MAX_SUBJECTS
        or "nano-banana-2" not in settings.APIX_CANONICAL_GENERATION_MODEL_KEYS
        or int(actor) not in settings.APIX_CANONICAL_GENERATION_MODEL_SUBJECTS.get("nano-banana-2", ())
    ):
        raise _error(404, "not_found")
    if feed_write and not settings.APIX_CANONICAL_FEED_WRITE_ENABLED:
        raise _error(404, "not_found")
    if not (canonical_write or feed_write or payment_write or repeat_write or media_write or edit_write or ref_write or registration_confirm) and body not in (b"", b"{}"):
        raise _error(422, "invalid_body")
    if request.method == "GET" and body:
        raise _error(422, "invalid_body")
    await _admit_request(session, key_id, int(actor), nonce, int(ts))
    if canonical_write or feed_write or payment_write or repeat_write or media_write or edit_write or ref_write or registration_confirm:
        request.state.canonical_body = body
    return int(actor), secret


async def _identity(session, actor):
    return await session.scalar(select(PlatformIdentity).where(
        PlatformIdentity.platform == "max", PlatformIdentity.subject == actor))


async def _owned_challenge(session, actor, challenge_id):
    row = await session.scalar(select(IdentityLinkChallenge).where(
        IdentityLinkChallenge.id == challenge_id, IdentityLinkChallenge.max_subject == actor).with_for_update())
    if not row:
        raise _error(404, "not_found")
    return row


@router.post("/links/challenges", status_code=201)
async def create_challenge(response: Response, principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    actor, _ = principal
    await registration.lock_max_actor(session, actor)
    if await _identity(session, actor) or (
        settings.APIX_CANONICAL_REGISTRATION_ENABLED and await registration.active_registration(session, actor)
    ):
        raise _error(409, "link_conflict")
    await session.execute(update(IdentityLinkChallenge).where(
        IdentityLinkChallenge.max_subject == actor, IdentityLinkChallenge.state.in_(ACTIVE),
        IdentityLinkChallenge.expires_at <= _now()).values(state="expired"))
    active_stmt = select(IdentityLinkChallenge).where(
        IdentityLinkChallenge.max_subject == actor, IdentityLinkChallenge.state.in_(ACTIVE),
        IdentityLinkChallenge.expires_at > _now()).with_for_update()
    active = await session.scalar(active_stmt)
    if active:
        response.status_code = 200
        return _dto(active)
    code = secrets.token_urlsafe(16)
    row = IdentityLinkChallenge(id=str(uuid4()), digest=hashlib.sha256(code.encode()).hexdigest(),
                                max_subject=actor, state="pending_tg", expires_at=_now()+timedelta(minutes=10))
    session.add(row)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        # A concurrent same-actor creation may have committed; never recover the code.
        active = await session.scalar(active_stmt)
        if active:
            response.status_code = 200
            return _dto(active)
        raise _error(409, "link_conflict") from None
    return {**_dto(row), "code": code}


@router.get("/links/challenges/{challenge_id}")
async def link_status(challenge_id: str, principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    return _dto(await _owned_challenge(session, principal[0], challenge_id))


@router.post("/links/challenges/{challenge_id}/cancel")
async def cancel_link(challenge_id: str, principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    await registration.lock_max_actor(session, principal[0])
    row = await _owned_challenge(session, principal[0], challenge_id)
    state = _dto(row)["state"]
    if state == "linked":
        raise _error(409, "link_conflict")
    if state in ACTIVE:
        row.state = "cancelled"
    elif state == "expired":
        row.state = "expired"
    await session.commit()
    return _dto(row)


async def claim_by_tg(session, user_id, code):
    if not settings.APIX_INTERNAL_LINK_ENABLED or not re.fullmatch(r"[A-Za-z0-9_-]{22}", code):
        return None
    row = await session.scalar(select(IdentityLinkChallenge).where(
        IdentityLinkChallenge.digest == hashlib.sha256(code.encode()).hexdigest()).with_for_update())
    if not row or _dto(row)["state"] != "pending_tg" or row.tg_user_id not in (None, user_id):
        return None
    user = await session.get(User, user_id)
    if not user or user.is_banned or telegram_recipient_id(user) is None:
        return None
    if await session.scalar(select(PlatformIdentity.id).where(PlatformIdentity.user_id == user_id)):
        return None
    row.tg_user_id = user_id
    await session.commit()
    return row.id


async def confirm_by_tg(session, user_id, challenge_id):
    if not settings.APIX_INTERNAL_LINK_ENABLED:
        return False
    row = await session.scalar(select(IdentityLinkChallenge).where(
        IdentityLinkChallenge.id == challenge_id,
        IdentityLinkChallenge.tg_user_id == user_id).with_for_update())
    if not row or _dto(row)["state"] not in ("pending_tg", "pending_max"):
        return False
    user = await session.get(User, user_id)
    if not user or user.is_banned or telegram_recipient_id(user) is None:
        return False
    row.state = "pending_max"
    await session.commit()
    return True


@router.post("/links/challenges/{challenge_id}/confirm")
async def confirm_link(challenge_id: str, principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    actor = principal[0]
    await registration.lock_max_actor(session, actor)
    row = await _owned_challenge(session, actor, challenge_id)
    if row.state == "linked":
        return _dto(row)
    if settings.APIX_CANONICAL_REGISTRATION_ENABLED and await registration.active_registration(session, actor):
        raise _error(409, "link_conflict")
    if _dto(row)["state"] != "pending_max" or row.tg_user_id is None:
        raise _error(409, "link_conflict")
    user = await session.get(User, row.tg_user_id, with_for_update=True)
    if not user or user.is_banned or telegram_recipient_id(user) is None or await _identity(session, actor):
        raise _error(409, "link_conflict")
    if await session.scalar(select(PlatformIdentity.id).where(PlatformIdentity.user_id == user.id)):
        raise _error(409, "link_conflict")
    session.add(PlatformIdentity(id=str(uuid4()), platform="max", subject=actor, user_id=user.id))
    row.state = "linked"
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise _error(409, "link_conflict") from None
    return _dto(row)


@router.get("/me")
async def me(principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    identity = await _identity(session, principal[0])
    if not identity:
        return {"linked": False}
    user = await session.get(User, identity.user_id)
    if not user or user.is_banned:
        raise _error(403, "unavailable")
    return {"linked": True, "account_id": identity.id, "credits": _decimal(user.credits),
            "referral_balance_rub": _decimal(user.referral_balance)}


def _cursor(secret, dt, gen_id):
    payload = base64.urlsafe_b64encode(json.dumps([_utc(dt).isoformat(), gen_id], separators=(",", ":")).encode()).decode().rstrip("=")
    return payload + "." + hmac.new(secret, ("cursor-v1:" + payload).encode(), hashlib.sha256).hexdigest()


def _decode_cursor(secret, cursor):
    try:
        payload, digest = cursor.split(".")
        expected = hmac.new(secret, ("cursor-v1:" + payload).encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, digest):
            raise ValueError
        dt, gid = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        dt = datetime.fromisoformat(dt)
        if dt.tzinfo is None or type(gid) is not int or gid <= 0:
            raise ValueError
        return dt, gid
    except Exception:
        raise _error(422, "invalid_cursor") from None


def _media_path(value, kind):
    if not isinstance(value, str) or len(value) > 2048:
        return None
    try:
        parsed = urlsplit(value)
        public_origin = urlsplit(settings.WEB_PUBLIC_URL)
        if (parsed.scheme != "https" or public_origin.scheme != "https" or parsed.netloc != public_origin.netloc
                or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment):
            return None
        path = local_upload_path_from_url(value)
        if path is None or not path.is_file():
            return None
        rel = path.resolve().relative_to(UPLOAD_ROOT.resolve())
        unresolved = path.absolute()
        if unresolved.resolve() != unresolved or path.is_symlink():
            return None
        allowed = {".mp4", ".mov", ".webm"} if kind == "video" else {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
        if rel.suffix.lower() not in allowed:
            return None
        normalized = public_upload_url(str(rel))
        target = urlsplit(normalized)
        if target.scheme != "https" or target.netloc != public_origin.netloc or target.query or target.fragment or target.username or target.password:
            return None
        mime = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
                ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
                ".gif": "image/gif", ".bmp": "image/bmp"}[rel.suffix.lower()]
        with path.open("rb") as stream:
            prefix = stream.read(16)
        checks = {"image/jpeg": prefix.startswith(b"\xff\xd8\xff"),
                  "image/png": prefix.startswith(b"\x89PNG\r\n\x1a\n"),
                  "image/webp": prefix[:4] == b"RIFF" and prefix[8:12] == b"WEBP",
                  "image/gif": prefix[:6] in (b"GIF87a", b"GIF89a"), "image/bmp": prefix.startswith(b"BM"),
                  "video/mp4": prefix[4:8] == b"ftyp", "video/quicktime": prefix[4:8] == b"ftyp",
                  "video/webm": prefix.startswith(b"\x1a\x45\xdf\xa3")}
        return (path, mime) if checks[mime] else None
    except (ValueError, OSError):
        return None


def _public_media(gen):
    try:
        values = json.loads(gen.result_urls or "[]")
    except (ValueError, TypeError):
        values = []
    values = values if isinstance(values, list) else []
    seen = []
    for value in [gen.result_url, *values[:16]]:
        if isinstance(value, str) and value not in seen:
            seen.append(value)
        if len(seen) == 6:
            break
    return {i: path for i, value in enumerate(seen) if (path := _media_path(value, gen.gen_type.value))}


@router.get("/feed/{generation_id}/media/{index}")
async def feed_media(generation_id: int, index: int, principal=Depends(authenticated_actor),
                     session: AsyncSession = Depends(get_session)):
    if not 0 <= index < 6:
        raise _error(404, "not_found")
    identity = await _identity(session, principal[0])
    if identity:
        user = await session.get(User, identity.user_id)
        if not user or user.is_banned:
            raise _error(403, "unavailable")
    gen = await repo.get_public_feed_generation(session, generation_id)
    if not gen or gen.gen_type not in (GenerationType.image, GenerationType.video):
        raise _error(404, "not_found")
    media = _public_media(gen)
    if index not in media:
        raise _error(404, "not_found")
    path, mime = media[index]
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"})


@router.get("/feed")
async def feed(limit: int = Query(20, ge=1, le=50), cursor: str | None = Query(None, max_length=400),
               principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    actor, secret = principal
    identity = await _identity(session, actor)
    if identity:
        user = await session.get(User, identity.user_id)
        if not user or user.is_banned:
            raise _error(403, "unavailable")
    stmt = select(Generation).options(load_only(
        Generation.id, Generation.created_at, Generation.gen_type, Generation.model,
        Generation.result_url, Generation.result_urls, Generation.likes_count,
        Generation.shares_count, Generation.is_public_feed)).where(
        Generation.is_public_feed.is_(True), Generation.status == GenerationStatus.done,
        Generation.gen_type.in_((GenerationType.image, GenerationType.video)),
        Generation.result_url.is_not(None))
    if cursor:
        dt, gid = _decode_cursor(secret, cursor)
        stmt = stmt.where(or_(Generation.created_at < dt,
                              and_(Generation.created_at == dt, Generation.id < gid)))
    batch = (await session.scalars(stmt.order_by(Generation.created_at.desc(), Generation.id.desc())
                                   .limit(limit * 3 + 1))).all()
    items = []
    examined = []
    selected = []
    for gen in batch[:limit * 3]:
        examined.append(gen)
        kind = gen.gen_type.value
        media = _public_media(gen)
        if not media:
            continue
        origin = settings.WEB_PUBLIC_URL.rstrip("/")
        urls = [f"{origin}/internal/v1/feed/{gen.id}/media/{i}" for i in media]
        selected.append(gen)
        items.append({"id": str(gen.id), "kind": kind, "model": gen.model,
                      "created_at": _utc(gen.created_at).isoformat(), "media": [{"url": url, "type": kind} for url in urls],
                      "likes": gen.likes_count, "shares": gen.shares_count,
                      "can_repeat": False})
        if len(items) == limit:
            break
    counts = await repo.get_public_generation_remix_counts(session, selected) if selected else {}
    for item in items:
        item["repeat_count"] = counts.get(int(item["id"]), 0)
    next_cursor = _cursor(secret, examined[-1].created_at, examined[-1].id) if examined and len(examined) < len(batch) else None
    return {"items": items, "next_cursor": next_cursor}
