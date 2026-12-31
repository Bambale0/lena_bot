"""Finite exact NB2 text-only feed repeat; private server-side recipe."""
from __future__ import annotations

import hashlib
import json
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from sqlalchemy import select

from api.image_prompt_limits import validate_image_prompt
from api.neironych_image_adapter import decode_task_id
from api.neironych_nano2 import MODEL, SNAPSHOT_KEY, build_payload
from core.config import settings
from db.canonical_feed import (
    FeedForbidden,
    FeedNotFound,
    _lock_generation,
    _require_public_ready,
    _require_publishable,
    _revision,
)
from db.canonical_generation import (
    MAX_PROMPT_BYTES,
    REVISION,
    AdmissionError,
    _gate,
    _hash,
    _linked_owner,
    _price,
    quote_in,
)
from db.canonical_generation_models import (
    CanonicalAdmission,
    CanonicalQuote,
    CanonicalSubmissionOutbox,
)
from db.models import GenerationType


def _reward_snapshot():
    """Match legacy configured payout policy, freeze exact currency amount."""
    try:
        reward = Decimal(str(settings.FEED_REMIX_REWARD_RUB or 0))
        if not reward.is_finite() or reward < 0 or reward >= Decimal("1000000000000"):
            raise ValueError
        return str(reward.quantize(Decimal(".01"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, ValueError, TypeError):
        raise AdmissionError("Source unavailable") from None


def _params(source):
    try:
        params = json.loads(source.input_params or "{}")
    except (ValueError, TypeError):
        raise AdmissionError("Source unavailable") from None
    if not isinstance(params, dict):
        raise AdmissionError("Source unavailable")
    return params


async def _locked_recipe(session, *, source_id, expected_revision):
    from api.internal_identity import _public_media

    if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
        raise AdmissionError("Source unavailable")
    try:
        source = await _lock_generation(session, source_id)
        _require_public_ready(source)
        _require_publishable(source)
    except (FeedForbidden, FeedNotFound):
        raise AdmissionError("Source unavailable") from None
    current = await _revision(session, source.id)
    if expected_revision is not None and current != expected_revision:
        raise AdmissionError("Source revision changed")
    if (source.model != MODEL or source.gen_type != GenerationType.image
            or source.parent_generation_id is not None or not _public_media(source)):
        raise AdmissionError("Source unavailable")
    params = _params(source)
    try:
        if not isinstance(source.prompt, str) or len(source.prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
            raise ValueError
        validate_image_prompt(MODEL, source.prompt.strip())
        payload = build_payload(prompt=source.prompt, image_urls=[], aspect_ratio="1:1", quality="1K")
    except (ValueError, TypeError, UnicodeError):
        raise AdmissionError("Source unavailable") from None
    frozen = {"revision": REVISION, "provider": "neironych", "refs": [], "payload": payload}
    if params.get("canonical_surface") == "max":
        # Immutable original canonical receipt/outbox, never a derived work.
        result = (await session.execute(
            select(CanonicalQuote, CanonicalSubmissionOutbox)
            .join(CanonicalAdmission, CanonicalAdmission.quote_id == CanonicalQuote.id)
            .join(CanonicalSubmissionOutbox, CanonicalSubmissionOutbox.admission_id == CanonicalAdmission.id)
            .where(CanonicalAdmission.generation_id == source.id,
                   CanonicalAdmission.user_id == source.user_id,
                   CanonicalQuote.user_id == source.user_id)
        )).one_or_none()
        if not result:
            raise AdmissionError("Source unavailable")
        quote, out = result
        if (out.state != "done" or quote.payload != frozen or out.payload != frozen
                or quote.payload_hash != _hash(frozen) or out.payload_hash != _hash(frozen)):
            raise AdmissionError("Source unavailable")
    else:
        # Legacy Telegram snapshot: persisted before provider POST; reject
        # uncertain old sessions, fallback, references and changed body.
        saved = params.get(SNAPSHOT_KEY)
        if (not isinstance(saved, dict) or saved.get("version") != 1
                or saved.get("model_key") != MODEL or saved.get("endpoint") != "generations"
                or not decode_task_id(source.task_id)
                or saved.get("request_id") != decode_task_id(source.task_id)
                or params.get("nexus_submission") or params.get("reference_images") != []):
            raise AdmissionError("Source unavailable")
        body = saved.get("body_json")
        try:
            if (not isinstance(body, str) or len(body) > 65536
                    or hashlib.sha256(body.encode()).hexdigest() != saved.get("body_sha256")
                    or json.loads(body) != payload):
                raise ValueError
        except (ValueError, TypeError, UnicodeError):
            raise AdmissionError("Source unavailable") from None
    return source, frozen, current


async def quote_repeat_in(session, *, subject, source_id, expected_revision, enabled=False):
    _gate(session, enabled)
    await _linked_owner(session, subject)
    if type(expected_revision) is not int or expected_revision < 0:
        raise AdmissionError("Source unavailable")
    source, frozen, _ = await _locked_recipe(session, source_id=source_id, expected_revision=expected_revision)
    quote = await quote_in(session, subject=subject, prompt=frozen["payload"]["prompt"], enabled=enabled)
    if quote.payload != frozen:
        raise AdmissionError("Source unavailable")
    quote.payload = {
        **frozen,
        "repeat": {"source_id": source.id, "source_revision": expected_revision,
                   "source_owner_id": source.user_id, "recipe_hash": _hash(frozen),
                   "reward_rub": _reward_snapshot()},
    }
    quote.payload_hash = _hash(quote.payload)
    await session.flush()
    return quote


async def validate_repeat_quote(session, quote, binding):
    """Called under locked actor+quote before pricing, debit and outbox."""
    revision = binding.get("source_revision")
    if type(revision) is not int or revision < 0:
        raise AdmissionError("Source unavailable")
    source, frozen, _ = await _locked_recipe(
        session, source_id=binding.get("source_id"), expected_revision=revision,
    )
    if binding.get("reward_rub") != _reward_snapshot():
        raise AdmissionError("Tariff changed; requote")
    if (source.user_id != binding.get("source_owner_id") or binding.get("recipe_hash") != _hash(frozen)
            or quote.payload != {**frozen, "repeat": binding}):
        raise AdmissionError("Source revision changed")


async def repeat_availability_in(session, *, subject, source_id, enabled=False):
    """No quote, debit, provider or private response; fresh detail-only check."""
    _gate(session, enabled)
    _, user = await _linked_owner(session, subject)
    try:
        _, _, revision = await _locked_recipe(session, source_id=source_id, expected_revision=None)
        await _price(session, user.id, lock=False)
        _reward_snapshot()
    except (AdmissionError, ValueError):
        return {"can_repeat": False, "source_revision": None}
    return {"can_repeat": True, "source_revision": revision}
