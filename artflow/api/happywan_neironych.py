"""HappyWan submission over the existing durable Neironych video transport."""
from __future__ import annotations

from typing import Any

import httpx

from api.happywan_contract import HAPPYWAN_MODEL, build_happywan_payload
from api.neironych_seedance import NeironychSeedanceClient
from api.neironych_seedance_runtime import SubmissionContext
from api.wan30_neironych_transport import post_wan30_neironych
from core.config import settings
from core.happywan_canary import CanaryScope


async def submit_happywan(
    recipe: dict[str, Any], *, idempotency_key: str, submission_context: SubmissionContext,
    canary: CanaryScope | None = None,
) -> str:
    """Submit an admitted job; callers must resolve and authorize each media URL first."""
    if not settings.NEIRONYCH_API_KEY.strip():
        raise ValueError("Neironych key is not configured")
    if not callable(submission_context.before_submit):
        raise ValueError("HappyWan requires a durable submission journal")
    payload = build_happywan_payload(recipe)
    async with httpx.AsyncClient(
        base_url=settings.NEIRONYCH_API_BASE_URL,
        timeout=httpx.Timeout(settings.NEIRONYCH_HTTP_TIMEOUT_SECONDS, connect=15.0),
        follow_redirects=False,
    ) as client:
        neironych = NeironychSeedanceClient(
            settings.NEIRONYCH_API_KEY, settings.NEIRONYCH_API_BASE_URL, client=client,
        )
        if HAPPYWAN_MODEL not in await neironych.list_models():
            raise ValueError("HappyWan is unavailable in Neironych")
        if canary is not None:
            from api.happywan_canary_provider import require_current_canary_rate

            await require_current_canary_rate(client, settings.NEIRONYCH_API_KEY, canary.max_provider_rate_rub)
        return await post_wan30_neironych(
            client=client,
            api_key=settings.NEIRONYCH_API_KEY,
            payload=payload,
            idempotency_key=idempotency_key,
            client_request_id=submission_context.client_request_id,
            before_submit=submission_context.before_submit,
        )
