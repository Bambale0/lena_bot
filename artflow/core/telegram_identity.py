"""Telegram recipients are platform IDs, never canonical account IDs."""
from typing import Any


def positive_telegram_id(value: object) -> int | None:
    if type(value) is int and 0 < value <= 2**63 - 1:
        return value
    return None


def telegram_recipient_id(user: Any) -> int | None:
    """Return only a real positive Telegram ID; legacy negative web IDs are not chat IDs."""
    return positive_telegram_id(getattr(user, "tg_id", None))
