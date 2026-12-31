"""Transactional MAX-only enrollment; actor proof is provided by signed server API."""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from db.models import IdentityLinkChallenge, PlatformIdentity, User
from db.registration_models import AccountRegistrationChallenge

ACTIVE_LINK = ("pending_tg", "pending_max")


class RegistrationConflict(ValueError):
    pass


class RegistrationNotFound(ValueError):
    pass


def now():
    return datetime.now(timezone.utc)


def utc(value: datetime):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


async def lock_max_actor(session: AsyncSession, actor: int) -> None:
    if type(actor) is not int or not 0 < actor <= 2**63 - 1:
        raise RegistrationConflict("Invalid MAX actor")
    # Legacy SQLite-only route fixtures have no advisory locks. Registration is
    # PG-only; all production link and registration operations take this same
    # transaction lock BEFORE any challenge row lock.
    if session.get_bind().dialect.name == "postgresql":
        digest = hashlib.sha256(f"apix:max-actor:{actor}".encode()).digest()[:8]
        key = int.from_bytes(digest, "big", signed=True)
        await session.execute(select(func.pg_advisory_xact_lock(key)))


async def active_registration(session: AsyncSession, actor: int) -> bool:
    return bool(await session.scalar(select(AccountRegistrationChallenge.id).where(
        AccountRegistrationChallenge.max_subject == actor,
        AccountRegistrationChallenge.state == "pending",
        AccountRegistrationChallenge.expires_at > now(),
    ).with_for_update()))


async def _active_link(session: AsyncSession, actor: int) -> bool:
    return bool(await session.scalar(select(IdentityLinkChallenge.id).where(
        IdentityLinkChallenge.max_subject == actor, IdentityLinkChallenge.state.in_(ACTIVE_LINK),
        IdentityLinkChallenge.expires_at > now(),
    ).with_for_update()))


async def _mapping(session: AsyncSession, actor: int):
    return await session.scalar(select(PlatformIdentity).where(
        PlatformIdentity.platform == "max", PlatformIdentity.subject == actor,
    ))


def _require_pg(session: AsyncSession):
    if session.get_bind().dialect.name != "postgresql":
        raise RegistrationConflict("Registration requires PostgreSQL")


def view(row: AccountRegistrationChallenge) -> dict:
    state = "expired" if row.state == "pending" and utc(row.expires_at) <= now() else row.state
    result = {"challenge_id": row.id, "state": state, "expires_at": utc(row.expires_at).isoformat()}
    if state == "confirmed":
        result["account_id"] = row.identity_id
    return result


async def _owned(session: AsyncSession, actor: int, challenge_id: str, *, locked: bool = False):
    stmt = select(AccountRegistrationChallenge).where(
        AccountRegistrationChallenge.id == challenge_id, AccountRegistrationChallenge.max_subject == actor,
    )
    row = await session.scalar(stmt.with_for_update() if locked else stmt)
    if row is None:
        raise RegistrationNotFound("Challenge not found")
    return row


async def create_challenge(session: AsyncSession, *, actor: int) -> tuple[AccountRegistrationChallenge, bool]:
    """Caller owns transaction. Create no User, grant or account mapping."""
    _require_pg(session)
    await lock_max_actor(session, actor)
    if await _mapping(session, actor) or await _active_link(session, actor):
        raise RegistrationConflict("Registration conflict")
    await session.execute(update(AccountRegistrationChallenge).where(
        AccountRegistrationChallenge.max_subject == actor, AccountRegistrationChallenge.state == "pending",
        AccountRegistrationChallenge.expires_at <= now(),
    ).values(state="expired"))
    previous = await session.scalar(select(AccountRegistrationChallenge).where(
        AccountRegistrationChallenge.max_subject == actor, AccountRegistrationChallenge.state == "pending",
    ).with_for_update())
    if previous:
        return previous, False
    row = AccountRegistrationChallenge(id=str(uuid4()), max_subject=actor, state="pending",
                                       expires_at=now()+timedelta(minutes=10))
    session.add(row)
    await session.flush()
    return row, True


async def get_challenge(session: AsyncSession, *, actor: int, challenge_id: str) -> AccountRegistrationChallenge:
    return await _owned(session, actor, challenge_id)


async def cancel_challenge(session: AsyncSession, *, actor: int, challenge_id: str):
    _require_pg(session)
    await lock_max_actor(session, actor)
    row = await _owned(session, actor, challenge_id, locked=True)
    state = view(row)["state"]
    if state == "confirmed":
        raise RegistrationConflict("Registration conflict")
    if state == "pending":
        row.state = "cancelled"
    elif state == "expired":
        row.state = "expired"
    return row


async def confirm_challenge(session: AsyncSession, *, actor: int, challenge_id: str):
    """Atomic no-grant canonical provisioning after explicit authenticated consent."""
    _require_pg(session)
    await lock_max_actor(session, actor)
    row = await _owned(session, actor, challenge_id, locked=True)
    existing = await _mapping(session, actor)
    state = view(row)["state"]
    if state == "confirmed":
        if existing and existing.id == row.identity_id:
            return row
        raise RegistrationConflict("Registration conflict")
    if state != "pending" or existing or await _active_link(session, actor):
        raise RegistrationConflict("Registration conflict")
    user = User(tg_id=None, credits=0, referral_balance=0, referral_code=secrets.token_urlsafe(16),
                username=None, full_name=None, email=None, phone=None,
                referrer_id=None, referrer_l2_id=None, referrer_l3_id=None,
                is_banned=False, language="ru")
    session.add(user)
    await session.flush()
    identity = PlatformIdentity(id=str(uuid4()), platform="max", subject=actor, user_id=user.id)
    session.add(identity)
    await session.flush()
    row.state = "confirmed"
    row.identity_id = identity.id
    await session.flush()
    return row
