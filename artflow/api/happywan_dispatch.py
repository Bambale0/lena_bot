"""HappyWan ready queue worker; paid POST is guarded by the shared journal."""
from __future__ import annotations

import logging
from uuid import uuid4

from api.happywan_contract import HAPPYWAN_MODEL, build_happywan_payload
from api.happywan_launch import measure_owned_references
from api.happywan_neironych import submit_happywan
from api.neironych_seedance import (
    NeironychPreSubmitFailure,
    NeironychSeedanceError,
    NeironychSubmissionUnknown,
)
from api.neironych_seedance_runtime import SubmissionContext, encode_task_id
from core.happywan_canary import active_canary
from core.seedance_reconciliation import handle_submission_unknown, persist_submission_result
from db import repository as repo
from db.happywan_repository import READY_PREFIX

logger = logging.getLogger(__name__)


async def dispatch_ready_happywan(session, gen) -> bool:
    expected = str(gen.task_id or "")
    if gen.model != HAPPYWAN_MODEL or not expected.removeprefix("web:").startswith(READY_PREFIX):
        return False
    gen_id = gen.id
    user_id = gen.user_id
    surface = "web" if expected.startswith("web:") else "telegram"
    params = repo.parse_input_params(gen.input_params)
    recipe = params.get("happywan_recipe")
    curated = params.get("happywan_curated")
    request_id = str(uuid4())
    await session.commit()

    async def before_submit(key: str, digest: str) -> None:
        if context.started or not await repo.begin_seedance_submission(
            session, gen_id, request_id, key, digest, product_model=HAPPYWAN_MODEL,
            surface=surface, expected_ready_task=expected,
        ):
            raise NeironychSubmissionUnknown(request_id, key)
        context.started = True

    context = SubmissionContext(client_request_id=request_id, before_submit=before_submit)
    marker = ("web:" if surface == "web" else "") + "neironych-submit:" + request_id
    try:
        if not isinstance(recipe, dict):
            raise ValueError("HappyWan queue missing verified recipe")
        if curated is None:
            await measure_owned_references(build_happywan_payload(recipe), user_id=user_id)
        elif isinstance(curated, dict):
            from api.happywan_curated_dispatch import prepare_curated_dispatch

            recipe = await prepare_curated_dispatch(
                session, generation_id=gen_id, user_id=user_id, recipe=recipe, receipt=curated,
            )
            await session.commit()
        else:
            raise ValueError("HappyWan queue has invalid curated provenance")
        trial = curated.get("canary_trial_id") if isinstance(curated, dict) else None
        scope = active_canary() if trial is not None else None
        if trial is not None and (scope is None or str(scope.trial_id) != trial):
            raise ValueError("HappyWan synthetic run is no longer authorized")
        task_id = await submit_happywan(
            recipe, idempotency_key=f"apix-happywan-{gen_id}", submission_context=context,
            **({"canary": scope} if scope is not None else {}),
        )
    except NeironychSubmissionUnknown:
        await handle_submission_unknown(session, gen_id, context)
        return False
    except NeironychPreSubmitFailure:
        # A lost journal COMMIT ack is not proof of no journal. The CAS below
        # can only refund a still-ready row, never a submitting or bound task.
        await session.rollback()
        failed, _ = await repo.fail_generation_and_refund(
            session, gen_id, "HappyWan не был отправлен", expected_task_id=expected,
            refund_note="happywan_pre_submit", video_notice_kind="failed" if surface != "web" else None,
        )
        return failed
    except (ValueError, NeironychSeedanceError) as exc:
        # Transport only preserves confirmed provider rejection after journal.
        # Before journal a catalog HTTP failure may be transient; leave ready.
        if not context.started and not isinstance(exc, ValueError):
            return False
        await session.rollback()
        failed, _ = await repo.fail_generation_and_refund(
            session, gen_id, "HappyWan не принял запрос", expected_task_id=marker if context.started else expected,
            refund_note="happywan_rejected", video_notice_kind="failed" if surface != "web" else None,
        )
        return failed
    try:
        return await persist_submission_result(session, gen_id, context, encode_task_id(task_id), surface=surface)
    except Exception as exc:
        logger.warning("HappyWan binding deferred gen=%s error_type=%s", gen_id, type(exc).__name__)
        await handle_submission_unknown(session, gen_id, context)
        return False
