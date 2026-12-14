"""Database-backed seasonal Studio theme with serialized, audited admin writes."""
from fastapi import HTTPException
from sqlalchemy import select

from core.config import settings
from db.models import WinterThemeAudit, WinterThemePolicy


class WinterThemeConflict(Exception):
    pass


async def get_winter_theme(session) -> dict:
    row = await session.get(WinterThemePolicy, 1)
    return {"enabled": row.enabled is True, "revision": row.revision} if row else {"enabled": False, "revision": 0}


async def set_winter_theme(session, enabled: bool, expected_revision: int, *, admin_tg_id: int) -> dict:
    if admin_tg_id not in settings.ADMIN_IDS:
        raise HTTPException(status_code=403, detail="Administrator required")
    row = (await session.execute(select(WinterThemePolicy).where(WinterThemePolicy.id == 1).with_for_update())).scalar_one()
    if row.revision != expected_revision:
        raise WinterThemeConflict("Настройка изменилась. Обновите её и подтвердите заново.")
    if row.enabled != enabled:
        next_revision = row.revision + 1
        session.add(WinterThemeAudit(previous_enabled=row.enabled, new_enabled=enabled,
                                     revision=next_revision, changed_by_admin_tg_id=admin_tg_id))
        row.enabled = enabled
        row.revision = next_revision
        row.updated_by_admin_tg_id = admin_tg_id
    await session.commit()
    return {"enabled": row.enabled, "revision": row.revision}
