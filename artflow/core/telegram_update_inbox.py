from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from core.config import settings
from db.models import TelegramUpdateInbox

logger = logging.getLogger(__name__)

Dispatch = Callable[[dict[str, Any]], Awaitable[tuple[str, str | None]]]
_DEFAULT_POLL_SECONDS = 0.25
_RECOVERY_INTERVAL_SECONDS = 30.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _error_code(value: str | None) -> str:
    candidate = str(value or "processing_error").strip().lower()
    return candidate if re.fullmatch(r"[a-z0-9_]{1,64}", candidate) else "processing_error"


def _inbox_session():
    # Resolve at call time to keep the repository/API import cycle out of inbox imports.
    from db.session import AsyncSessionLocal

    return AsyncSessionLocal()


async def enqueue_telegram_update(*, bot_name: str, update_id: int, payload: dict[str, Any]) -> bool:
    """Persist before ACK. The composite primary key makes Telegram retries idempotent."""
    clean_bot = str(bot_name or "").strip().lstrip("@")
    if not clean_bot or len(clean_bot) > 64 or type(update_id) is not int or update_id < 0:
        raise ValueError("Invalid Telegram update identity")
    values = {
        "bot_name": clean_bot,
        "update_id": update_id,
        "payload": dict(payload),
        "status": "pending",
        "attempts": 0,
    }
    async with _inbox_session() as session:
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            statement = pg_insert(TelegramUpdateInbox).values(**values).on_conflict_do_nothing(
                index_elements=["bot_name", "update_id"]
            )
        elif dialect == "sqlite":
            statement = sqlite_insert(TelegramUpdateInbox).values(**values).on_conflict_do_nothing(
                index_elements=["bot_name", "update_id"]
            )
        else:
            raise RuntimeError(f"Unsupported Telegram inbox database dialect: {dialect}")
        result = await session.execute(statement)
        await session.commit()
        return result.rowcount == 1


async def claim_pending_telegram_update(
    *, bot_name: str, update_id: int | None = None
) -> dict[str, Any] | None:
    """Atomically claim one pending row; never claim processing/unknown rows again."""
    async with _inbox_session() as session:
        candidate = (
            select(TelegramUpdateInbox.update_id)
            .where(
                TelegramUpdateInbox.bot_name == bot_name,
                TelegramUpdateInbox.status == "pending",
            )
            .order_by(TelegramUpdateInbox.received_at.asc(), TelegramUpdateInbox.update_id.asc())
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if update_id is not None:
            candidate = candidate.where(TelegramUpdateInbox.update_id == update_id)
        now = _now()
        result = await session.execute(
            update(TelegramUpdateInbox)
            .where(
                TelegramUpdateInbox.bot_name == bot_name,
                TelegramUpdateInbox.update_id == candidate.scalar_subquery(),
                TelegramUpdateInbox.status == "pending",
            )
            .values(
                status="processing",
                attempts=TelegramUpdateInbox.attempts + 1,
                started_at=now,
                lease_until=now + timedelta(seconds=settings.TELEGRAM_WEBHOOK_PROCESSING_LEASE_SECONDS),
                last_error_code=None,
            )
            .returning(
                TelegramUpdateInbox.bot_name,
                TelegramUpdateInbox.update_id,
                TelegramUpdateInbox.payload,
            )
        )
        claimed = result.mappings().one_or_none()
        await session.commit()
        return dict(claimed) if claimed is not None else None


async def _finish_telegram_update(
    *, bot_name: str, update_id: int, status: str, error_code: str | None = None
) -> bool:
    if status not in {"completed", "failed", "unknown"}:
        raise ValueError("Unsupported Telegram inbox terminal state")
    async with _inbox_session() as session:
        result = await session.execute(
            update(TelegramUpdateInbox)
            .where(
                TelegramUpdateInbox.bot_name == bot_name,
                TelegramUpdateInbox.update_id == update_id,
                TelegramUpdateInbox.status == "processing",
            )
            .values(
                status=status,
                payload={},
                finished_at=_now(),
                lease_until=None,
                last_error_code=_error_code(error_code) if error_code else None,
            )
        )
        await session.commit()
        return result.rowcount == 1


async def recover_interrupted_telegram_updates(*, bot_name: str) -> int:
    """Dead-letter expired in-flight work; replay could double-charge after a lost ACK."""
    now = _now()
    async with _inbox_session() as session:
        result = await session.execute(
            update(TelegramUpdateInbox)
            .where(
                TelegramUpdateInbox.bot_name == bot_name,
                TelegramUpdateInbox.status == "processing",
                TelegramUpdateInbox.lease_until <= now,
            )
            .values(
                status="unknown",
                payload={},
                finished_at=now,
                lease_until=None,
                last_error_code="worker_interrupted",
            )
        )
        await session.commit()
        count = int(result.rowcount or 0)
    if count:
        logger.error(
            "Telegram update inbox moved expired processing rows to unknown bot=%s count=%s",
            bot_name,
            count,
        )
    return count


async def _dispatch_claimed(row: dict[str, Any], dispatch: Dispatch) -> None:
    bot_name = str(row["bot_name"])
    update_id = int(row["update_id"])
    try:
        outcome, error_code = await dispatch(row["payload"])
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        persisted = await _finish_telegram_update(
            bot_name=bot_name,
            update_id=update_id,
            status="unknown",
            error_code=type(exc).__name__,
        )
        logger.exception(
            "Telegram update processing outcome unknown bot=%s update_id=%s journal_updated=%s",
            bot_name,
            update_id,
            persisted,
        )
        return

    if outcome == "failed":
        persisted = await _finish_telegram_update(
            bot_name=bot_name,
            update_id=update_id,
            status="failed",
            error_code=error_code or "terminal_telegram_error",
        )
    else:
        persisted = await _finish_telegram_update(
            bot_name=bot_name, update_id=update_id, status="completed"
        )
    if not persisted:
        logger.error(
            "Telegram update inbox terminal receipt not persisted bot=%s update_id=%s outcome=%s",
            bot_name,
            update_id,
            outcome,
        )


async def process_saved_telegram_update(
    *, bot_name: str, update_id: int, dispatch: Dispatch
) -> bool:
    """Single-update entry point used by focused recovery tests and operators."""
    row = await claim_pending_telegram_update(bot_name=bot_name, update_id=update_id)
    if row is None:
        return False
    await _dispatch_claimed(row, dispatch)
    return True


async def _wait_or_stop(stop_event: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=seconds)
    except TimeoutError:
        pass


async def run_telegram_update_worker(
    stop_event: asyncio.Event,
    *,
    bot_name: str,
    dispatch: Dispatch,
    poll_seconds: float = _DEFAULT_POLL_SECONDS,
) -> None:
    """Resume durable pending updates; never replay an expired in-flight side effect."""
    next_recovery = 0.0
    while not stop_event.is_set():
        try:
            if time.monotonic() >= next_recovery:
                await recover_interrupted_telegram_updates(bot_name=bot_name)
                next_recovery = time.monotonic() + _RECOVERY_INTERVAL_SECONDS
            row = await claim_pending_telegram_update(bot_name=bot_name)
            if row is None:
                await _wait_or_stop(stop_event, poll_seconds)
                continue
            await _dispatch_claimed(row, dispatch)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Telegram update inbox worker iteration failed bot=%s", bot_name)
            await _wait_or_stop(stop_event, poll_seconds)
