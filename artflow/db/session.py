# db/session.py
from sqlalchemy.ext.asyncio import AsyncSession

from core.request_identity import clear_current_user, reset_current_user
from db import repository as repo
from db.engine import AsyncSessionLocal as AsyncSessionLocal
from db.engine import engine as engine
from db.feed_engagement_guard import install_feed_engagement_guard

install_feed_engagement_guard(repo)


async def get_session() -> AsyncSession:
    identity_token = clear_current_user()
    try:
        async with AsyncSessionLocal() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise
    finally:
        reset_current_user(identity_token)
