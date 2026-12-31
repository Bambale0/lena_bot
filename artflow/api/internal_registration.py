"""Owner-bound, disabled-by-default MAX-only registration foundation."""
import json

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.internal_identity import _error, authenticated_actor
from core.config import settings
from core.telegram_identity import telegram_recipient_id
from db import registration
from db.models import User
from db.session import get_session

router = APIRouter(prefix="/internal/v1/accounts/registration", include_in_schema=False)


def _gate(actor: int):
    if (not settings.APIX_INTERNAL_LINK_ENABLED or not settings.APIX_CANONICAL_REGISTRATION_ENABLED
            or actor not in settings.APIX_CANONICAL_REGISTRATION_MAX_SUBJECTS):
        raise _error(404, "not_found")


def _confirm_body(request: Request):
    try:
        # Exact one key and literal boolean True; duplicate keys rejected.
        def pairs(items):
            result = dict(items)
            if len(result) != len(items):
                raise ValueError
            return result
        data = json.loads(request.state.canonical_body, object_pairs_hook=pairs)
        if not isinstance(data, dict) or set(data) != {"confirm"} or data["confirm"] is not True:
            raise ValueError
    except (ValueError, AttributeError, RecursionError):
        raise _error(422, "invalid_body") from None


def _conflict(exc):
    if isinstance(exc, registration.RegistrationNotFound):
        return _error(404, "not_found")
    return _error(409, "registration_conflict")


@router.get("/account")
async def account(principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    """Identity eligibility only; not a claim that acquiring is available."""
    actor = principal[0]
    _gate(actor)
    mapping = await registration._mapping(session, actor)
    if mapping is None:
        return {"mode": "none", "payment_eligible": False}
    user = await session.get(User, mapping.user_id)
    if not user or user.is_banned:
        raise _error(403, "unavailable")
    if user.tg_id is None:
        return {"mode": "max_only", "payment_eligible": False}
    if telegram_recipient_id(user) is not None:
        return {"mode": "telegram_linked", "payment_eligible": True}
    # A legacy contact-only actor cannot be silently reclassified as MAX-only.
    raise _error(409, "registration_conflict")


@router.post("/challenges", status_code=201)
async def create(response: Response, principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    actor = principal[0]
    _gate(actor)
    try:
        async with session.begin():
            row, created = await registration.create_challenge(session, actor=actor)
            result = registration.view(row)
        if not created:
            response.status_code = 200
        return result
    except (registration.RegistrationConflict, registration.RegistrationNotFound, IntegrityError) as exc:
        raise _conflict(exc) from None


@router.get("/challenges/{challenge_id}")
async def status(challenge_id: str, principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    actor = principal[0]
    _gate(actor)
    try:
        return registration.view(await registration.get_challenge(session, actor=actor, challenge_id=challenge_id))
    except registration.RegistrationNotFound as exc:
        raise _conflict(exc) from None


@router.post("/challenges/{challenge_id}/cancel")
async def cancel(challenge_id: str, principal=Depends(authenticated_actor), session: AsyncSession = Depends(get_session)):
    actor = principal[0]
    _gate(actor)
    try:
        async with session.begin():
            row = await registration.cancel_challenge(session, actor=actor, challenge_id=challenge_id)
            result = registration.view(row)
        return result
    except (registration.RegistrationConflict, registration.RegistrationNotFound, IntegrityError) as exc:
        raise _conflict(exc) from None


@router.post("/challenges/{challenge_id}/confirm")
async def confirm(request: Request, challenge_id: str, principal=Depends(authenticated_actor),
                  session: AsyncSession = Depends(get_session)):
    actor = principal[0]
    _gate(actor)
    _confirm_body(request)
    try:
        async with session.begin():
            row = await registration.confirm_challenge(session, actor=actor, challenge_id=challenge_id)
            result = registration.view(row)
        return result
    except (registration.RegistrationConflict, registration.RegistrationNotFound, IntegrityError) as exc:
        # Unique subject or deferred DB integrity collision rolls back User and
        # identity together; never return a guessed/other account.
        raise _conflict(exc) from None
