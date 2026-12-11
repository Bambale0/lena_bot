"""Cookie-authenticated access to the same curated HappyWan checkout."""
from __future__ import annotations

from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from sqlalchemy.ext.asyncio import AsyncSession

from api.happywan_trend_public import (
    CheckoutBody,
    ConfirmBody,
    admit_happywan_trend,
    prepare_happywan_trend,
    quote_happywan_trend,
    upload_happywan_reader_asset,
)
from api.web.deps import get_web_user_or_none
from db.session import get_session

router = APIRouter(prefix="/trends", tags=["curated-happywan-web"])


def _require_account(user):
    if user is None:
        raise HTTPException(401, "Сначала войдите на сайте.")
    return user


@router.get("/{trend_id}/happywan/prepare")
async def web_happywan_trend(
    trend_id: int, session: AsyncSession = Depends(get_session), user=Depends(get_web_user_or_none),
    from_generation: Annotated[int | None, Query(gt=0)] = None, response: Response = None,
):
    return await prepare_happywan_trend(
        trend_id, session=session, user=_require_account(user), from_generation=from_generation, response=response,
    )


@router.post("/{trend_id}/happywan/assets", status_code=201)
async def web_happywan_trend_upload(
    trend_id: int, owner_id: int = Form(...), revision: int = Form(...), slot_id: str = Form(...),
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_session), user=Depends(get_web_user_or_none),
):
    return await upload_happywan_reader_asset(
        trend_id, owner_id, revision, slot_id, file, session=session, user=_require_account(user),
    )


@router.post("/{trend_id}/happywan/quote")
async def web_happywan_trend_quote(
    trend_id: int, body: CheckoutBody,
    session: AsyncSession = Depends(get_session), user=Depends(get_web_user_or_none),
):
    return await quote_happywan_trend(trend_id, body, session=session, user=_require_account(user))


@router.post("/{trend_id}/happywan/run", status_code=202)
async def web_happywan_trend_run(
    trend_id: int, body: ConfirmBody,
    session: AsyncSession = Depends(get_session), user=Depends(get_web_user_or_none),
):
    return await admit_happywan_trend(trend_id, body, session, _require_account(user), surface="web")


@router.get("/feed/{generation_id}/permissions")
async def read_permissions(generation_id: int, response: Response, session: AsyncSession = Depends(get_session),
                           user=Depends(get_web_user_or_none)):
    from api.happywan_feed import permissions

    response.headers["Cache-Control"] = "private, no-store"
    return await permissions(session, generation_id, _require_account(user))


@router.post("/feed/{generation_id}/permissions")
async def change_permissions(generation_id: int, request: Request, revision: int = Form(...),
                             owner_id: int = Form(...), consent: str = Form(...),
                             session: AsyncSession = Depends(get_session), user=Depends(get_web_user_or_none)):
    from api.happywan_feed import permissions

    actor = _require_account(user)
    if actor.id != owner_id or consent not in ("grant", "revoke"):
        raise HTTPException(409, "Проверь аккаунт и разрешение.")
    form = await request.form()
    fixed = [(key, value) for key, value in form.multi_items() if key not in ("revision", "owner_id", "consent")]
    return await permissions(session, generation_id, actor, revision=revision, consent=consent == "grant", fixed=fixed)
