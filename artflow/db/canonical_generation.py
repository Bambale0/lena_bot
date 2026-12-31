"""Transaction-only, deliberately unexposed canonical NB2 admission pilot.

The authenticated MAX service must pass a verified platform subject (never a
client-supplied User.id). No provider calls, scheduling, or active spending
endpoint exists yet. The caller owns a single transaction and rollback.
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert

from api.image_prompt_limits import validate_image_prompt
from api.neironych_nano2 import MODEL
from core.config import settings
from core.model_pricing import image_pricing_keys
from db.canonical_generation_models import (
    CanonicalAdmission,
    CanonicalQuote,
    CanonicalSubmissionOutbox,
)
from db.canonical_photo_registry import CONTRACTS
from db.canonical_photo_registry import MAX_PROMPT_BYTES as MAX_PROMPT_BYTES
from db.canonical_video_adapter import SEEDANCE_MODEL, VIDEO_ADAPTERS
from db.models import (
    CreditLedgerEntry,
    FeedRemixPayout,
    Generation,
    GenerationStatus,
    GenerationType,
    ImageGenerationAction,
    ImageSession,
    ModelCost,
    PlatformIdentity,
    User,
)
from db.repository import has_unlimited_image_model

REVISION = CONTRACTS[MODEL].revision
QUOTE_TTL = timedelta(minutes=5)


class AdmissionError(RuntimeError):
    pass


def _hash(value: dict) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _money(value) -> Decimal:
    try:
        n = Decimal(str(value))
        if (
            not n.is_finite()
            or n <= 0
            or n >= Decimal("1000000000000")
            or n != n.quantize(Decimal(".001"))
        ):
            raise ValueError
        return n.quantize(Decimal(".001"))
    except (ValueError, InvalidOperation, TypeError):
        raise AdmissionError("Invalid canonical tariff") from None


def _receipt_credits(amount, model):
    # Widening SQL scale must not change existing photo idempotency fingerprints.
    return format(amount, ".6f" if model in VIDEO_ADAPTERS else ".3f")


def _video_billing(cost_id, credits, model):
    if model == SEEDANCE_MODEL:
        return {"cost_id": cost_id, "rate": str(credits / 4), "reserved_seconds": "4", "reserved_credits": format(credits, ".6f"), "settled": False, "policy": "fixed-output-v1"}
    from core.happywan_billing import calculate_reserve
    reserve = calculate_reserve(rate=credits / 4, output_seconds=4)
    if reserve.credits != credits:
        raise AdmissionError("Video reserve mismatch")
    return {"cost_id": cost_id, "rate": str(reserve.rate), "reserved_seconds": str(reserve.billed_seconds), "reserved_credits": str(reserve.credits), "settled": False}


def _gate(session, enabled):
    if not enabled or session.get_bind().dialect.name != "postgresql":
        raise AdmissionError("Canonical admission disabled")


async def adjust_balance_in(
    session, *, user_id: int, column, delta: Decimal, require_nonnegative=False
):
    """Decimal arithmetic under row lock; only convert at legacy Float boundary.

    Preserve the existing stored precision, reject non-representable results
    rather than silently round or lose money.
    """
    if not (column is User.credits or column is User.referral_balance) or not delta.is_finite():
        raise AdmissionError("Invalid balance adjustment")
    current = await session.scalar(select(column).where(User.id == user_id).with_for_update())
    if current is None:
        raise AdmissionError("Canonical wallet missing")
    original = Decimal(str(current))
    if not original.is_finite():
        raise AdmissionError("Invalid canonical balance")
    with localcontext() as context:
        context.prec = 400  # cover IEEE-754 finite magnitudes plus currency scale
        result = original + delta
    if require_nonnegative and result < 0:
        raise AdmissionError("Insufficient funds")
    converted = float(result)
    if not result.is_finite() or Decimal(str(converted)) != result:
        raise AdmissionError("Balance precision unavailable")
    updated = await session.scalar(
        update(User)
        .where(User.id == user_id, column == current)
        .values({column.key: converted})
        .returning(column)
    )
    if updated is None:
        raise AdmissionError("Canonical balance changed")
    return result


async def _linked_owner(session, subject):
    if type(subject) is not int or not 0 < subject < 2**63:
        raise AdmissionError("Invalid MAX identity")
    # Phase-one table is deployed first. Holding the identity row serializes
    # unlink/relink with spending and actor locks across simultaneous requests.
    row = await session.scalar(
        select(PlatformIdentity)
        .where(
            PlatformIdentity.platform == "max",
            PlatformIdentity.subject == subject,
        )
        .with_for_update()
    )
    if row is None:
        raise AdmissionError("MAX account must be linked")
    user = await session.scalar(select(User).where(User.id == row.user_id).with_for_update())
    if not user or user.is_banned:
        raise AdmissionError("Canonical account unavailable")
    return str(row.id), user


async def _price(session, user_id, *, model=MODEL, lock=True):
    contract = CONTRACTS.get(model)
    if contract is None:
        raise AdmissionError("Unsupported model contract")
    if model == SEEDANCE_MODEL:
        from core.model_pricing import video_pricing_keys
        keys = video_pricing_keys(model, duration=4, resolution="480p")
        stmt = select(ModelCost).where(ModelCost.model_key.in_(keys), ModelCost.is_active.is_(True), ModelCost.gen_type == GenerationType.video).order_by(ModelCost.model_key)
        if lock:
            stmt = stmt.with_for_update()
        rows = {row.model_key: row for row in await session.scalars(stmt)}
        row = next((rows[k] for k in keys if k in rows), None)
        if row is None or not settings.NEIRONYCH_API_KEY.strip() or (await contract.route(session)).primary_provider != "neironych":
            raise AdmissionError("Canonical Neironych model unavailable")
        rate = Decimal(str(row.credits))
        if not rate.is_finite() or not 0 < rate < Decimal("250000000000") or rate != rate.quantize(Decimal(".000001")):
            raise AdmissionError("Invalid canonical tariff")
        total = (rate * 4).quantize(Decimal(".000001"))
        if Decimal(str(float(total))) != total:
            raise AdmissionError("Invalid canonical tariff")
        return row.id, total
    if contract.kind == "video":
        from api.happywan_launch import HAPPYWAN_TARIFF_KEYS, validate_happywan_tariffs
        from core.happywan_billing import calculate_reserve
        from core.model_pricing import pricing_variant_key
        stmt = select(ModelCost).where(ModelCost.model_key.in_(HAPPYWAN_TARIFF_KEYS)).order_by(ModelCost.model_key)
        if lock:
            stmt = stmt.with_for_update()
        try:
            rows = validate_happywan_tariffs(list(await session.scalars(stmt)))
            if not settings.NEIRONYCH_API_KEY.strip() or (await contract.route(session)).primary_provider != "neironych":
                raise ValueError("Direct video unavailable")
            row = rows[pricing_variant_key(model, resolution="480p")]
            reserve = calculate_reserve(rate=row.credits, output_seconds=4)
            if reserve.credits >= Decimal("1000000000000") or Decimal(str(float(reserve.credits))) != reserve.credits:
                raise ValueError("Video tariff too large")
        except ValueError as exc:
            raise AdmissionError("Canonical Neironych model unavailable") from exc
        return row.id, reserve.credits
    keys = image_pricing_keys(model, contract.quality)
    if not keys:
        raise AdmissionError("Unsupported tariff contract")
    # Same ordered active variant→base semantics as TG resolve_image_model_cost.
    stmt = (
        select(ModelCost)
        .where(
            ModelCost.model_key.in_(keys),
            ModelCost.is_active.is_(True),
            ModelCost.gen_type == GenerationType.image,
        )
        .order_by(ModelCost.id)
    )
    if lock:
        stmt = stmt.with_for_update()
    rows = (await session.scalars(stmt)).all()
    by_key = {row.model_key: row for row in rows}
    cost = next((by_key[key] for key in keys if key in by_key), None)
    if cost is None or (await contract.route(session)).primary_provider != "neironych":
        raise AdmissionError("Canonical Neironych model unavailable")
    # Pilot is paid only. Never charge someone entitled to free/unlimited use.
    if await has_unlimited_image_model(session, user_id, model):
        raise AdmissionError("Unlimited image entitlement not supported by pilot")
    return cost.id, _money(cost.credits)


async def quote_in(session, *, subject: int, prompt: str, model=MODEL, enabled: bool = False):
    _gate(session, enabled)
    identity, user = await _linked_owner(session, subject)
    if not isinstance(prompt, str):
        raise AdmissionError("Invalid prompt")
    contract = CONTRACTS.get(model)
    if contract is None:
        raise AdmissionError("Unsupported model contract")
    try:
        if len(prompt.encode("utf-8")) > contract.max_prompt_bytes or (contract.max_prompt_chars is not None and len(prompt) > contract.max_prompt_chars):
            raise AdmissionError("Canonical prompt too long")
    except UnicodeError:
        raise AdmissionError("Invalid prompt encoding") from None
    prompt = prompt.strip()
    if contract.kind == "image":
        validate_image_prompt(model, prompt)
    payload = contract.payload(prompt)
    frozen = {
        "revision": contract.revision,
        "provider": "neironych",
        "refs": [],
        "payload": payload,
    }
    cost_id, credits = await _price(session, user.id, model=model)
    if contract.kind == "video":
        frozen["billing"] = _video_billing(cost_id, credits, model)
    quote = CanonicalQuote(
        id=str(uuid.uuid4()),
        user_id=user.id,
        identity_id=identity,
        payload=frozen,
        payload_hash=_hash(frozen),
        cost_id=cost_id,
        credits=credits,
        expires_at=datetime.now(timezone.utc) + QUOTE_TTL,
    )
    session.add(quote)
    await session.flush()
    return quote


async def admit_in(
    session,
    *,
    subject: int,
    quote_id: str,
    request_key: str,
    permitted_models=None,
    enabled: bool = False,
    repeat_source_id: int | None = None,
    edit_storage=None,
    video_ref_runtime=None,
):
    _gate(session, enabled)
    if video_ref_runtime is not None and video_ref_runtime.real:
        raise AdmissionError("Preparation unavailable")
    identity, user = await _linked_owner(session, subject)
    if not isinstance(request_key, str) or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", request_key):
        raise AdmissionError("Invalid idempotency key")
    if not isinstance(quote_id, str) or len(quote_id) != 36:
        raise AdmissionError("Invalid quote")
    quote = await session.scalar(
        select(CanonicalQuote)
        .where(
            CanonicalQuote.id == quote_id,
            CanonicalQuote.user_id == user.id,
            CanonicalQuote.identity_id == identity,
        )
        .with_for_update()
    )
    if quote is None or quote.payload_hash != _hash(quote.payload):
        raise AdmissionError("Quote unavailable")
    from db.canonical_video_ref import MARKER
    from db.canonical_video_ref import REVISION as VIDEO_REF_REVISION

    private_video_ref = MARKER in quote.payload
    if private_video_ref != (video_ref_runtime is not None) or (private_video_ref and (edit_storage is not None or repeat_source_id is not None or "repeat" in quote.payload)):
        raise AdmissionError("Quote unavailable")
    private_edit = "private_edit" in quote.payload
    if private_edit != (edit_storage is not None) or (
        private_edit and ("repeat" in quote.payload or repeat_source_id is not None
                          or quote.payload.get("payload", {}).get("model") != MODEL)
    ):
        raise AdmissionError("Quote unavailable")
    repeat = quote.payload.get("repeat")
    if "repeat" in quote.payload:
        if (not isinstance(repeat, dict) or type(repeat_source_id) is not int
                or repeat.get("source_id") != repeat_source_id
                or quote.payload.get("payload", {}).get("model") != MODEL):
            raise AdmissionError("Quote unavailable")
    elif repeat_source_id is not None:
        raise AdmissionError("Quote unavailable")
    fingerprint = _hash(
        {
            "quote_id": quote.id,
            "payload_hash": quote.payload_hash,
            "credits": _receipt_credits(quote.credits, quote.payload["payload"]["model"]),
            "identity": identity,
        }
    )
    prior = await session.scalar(
        select(CanonicalAdmission).where(
            CanonicalAdmission.user_id == user.id,
            CanonicalAdmission.request_key == request_key,
        )
    )
    if prior:
        if prior.request_hash != fingerprint:
            raise AdmissionError("Idempotency key conflicts")
        return prior
    if await session.scalar(
        select(CanonicalAdmission.id).where(CanonicalAdmission.quote_id == quote.id)
    ):
        raise AdmissionError("Quote already admitted")
    model = quote.payload["payload"]["model"]
    contract = CONTRACTS.get(model)
    if contract is None or (permitted_models is not None and model not in permitted_models):
        raise AdmissionError("Model not allowed")
    from core.canonical_private_edit import EDIT_REVISION, PRIVATE_REFS_MARKER

    expected_revision = VIDEO_REF_REVISION if private_video_ref else EDIT_REVISION if private_edit else contract.revision
    if (
        quote.expires_at <= datetime.now(timezone.utc)
        or quote.payload.get("revision") != expected_revision
    ):
        raise AdmissionError("Quote expired")
    if not private_video_ref and (
        quote.payload["payload"] != contract.payload(quote.payload["payload"]["prompt"])
        or (not private_edit and quote.payload.get("refs") != [])
    ):
        raise AdmissionError("Quote contract changed")
    if private_edit:
        from db.canonical_photo_edit import validate_edit_quote

        await validate_edit_quote(session, edit_storage, quote, subject=subject, user_id=user.id)
    if private_video_ref:
        if contract.kind != "video":
            raise AdmissionError("Quote unavailable")
        from db.canonical_video_ref import validate_ref_quote

        preparation, _ = await validate_ref_quote(session, video_ref_runtime, quote, subject=subject, user_id=user.id)
        preparation.used_quote_id = quote.id
    if repeat is not None:
        from db.canonical_repeat import validate_repeat_quote

        await validate_repeat_quote(session, quote, repeat)
    cost_id, cost = await _price(session, user.id, model=model)
    if contract.kind == "video" and (repeat is not None or quote.payload.get("billing") != _video_billing(cost_id, cost, model)):
        raise AdmissionError("Tariff changed; requote")
    if cost_id != quote.cost_id or cost != quote.credits:
        raise AdmissionError("Tariff changed; requote")
    balance = await adjust_balance_in(
        session, user_id=user.id, column=User.credits, delta=-cost, require_nonnegative=True
    )
    prompt = quote.payload["payload"]["prompt"]
    image = None
    if contract.kind == "image":
        image = ImageSession(
            user_id=user.id,
            model=model,
            mode="image" if private_edit else "text",
            aspect_ratio="1:1",
            quality=contract.quality,
            count=1,
            base_prompt=prompt if repeat is None else None,
            prompt_provenance=PRIVATE_REFS_MARKER if private_edit else "user_supplied" if repeat is None else None,
        )
        session.add(image)
        await session.flush()
    # Dedicated marker prevents any accidental legacy provider dispatch. A
    # separate future worker owns this marker; no endpoint calls admission yet.
    gen = Generation(
        user_id=user.id,
        model=model,
        gen_type=GenerationType.video if contract.kind == "video" else GenerationType.image,
        prompt=prompt,
        credits_spent=float(cost),
        status=GenerationStatus.pending,
        image_session_id=image.id if image else None,
        action_type=ImageGenerationAction.initial if image else None,
        source_feed_gen_id=repeat["source_id"] if repeat is not None else None,
        input_params=json.dumps({
            "canonical_surface": "max", "revision": expected_revision,
            **({PRIVATE_REFS_MARKER: [{"media_id": ref["media_id"], "sha256": ref["sha256"]}
                                      for ref in quote.payload["refs"]]} if private_edit or private_video_ref else {}),
            **({"hidden_prompt": True, "canonical_private_video_ref": True} if private_video_ref else {}),
            **({"happywan_billing": quote.payload["billing"], "happywan_recipe": {"model": model, "scenario": "reference" if private_video_ref else "text", "prompt": prompt, "resolution": "480p", "duration": 4, "aspect_ratio": "9:16", "generate_audio": False, "n": 1}} if model == "happywan" else {}),
            **({"canonical_seedance_billing": quote.payload["billing"], "seedance_recipe": quote.payload["payload"]} if model == SEEDANCE_MODEL else {}),
            **({"hidden_prompt": True, "canonical_repeat": True} if repeat is not None else {}),
        }),
    )
    session.add(gen)
    await session.flush()
    from api.neironych_image_adapter import client_request_id_for_generation

    rid = client_request_id_for_generation(gen.id)
    gen.task_id = "web:canonical-held:" + rid
    receipt = CanonicalAdmission(
        id=str(uuid.uuid4()),
        user_id=user.id,
        quote_id=quote.id,
        request_key=request_key,
        request_hash=fingerprint,
        credits=cost,
        generation_id=gen.id,
        provider_request_id=rid,
    )
    session.add(receipt)
    await session.flush()
    session.add(
        CanonicalSubmissionOutbox(
            admission_id=receipt.id,
            state="held",
            payload=quote.payload,
            payload_hash=quote.payload_hash,
        )
    )
    session.add(
        CreditLedgerEntry(
            user_id=user.id,
            delta=-float(cost),
            balance_after=float(balance),
            entry_type="generation_reserve",
            source_type="generation",
            source_id=str(gen.id),
        )
    )
    await session.flush()
    return receipt


async def settle_feed_payout_in(session, *, generation_id: int) -> Decimal:
    """Caller owns terminal transaction. Direct source owner, existing rate;
    conflict-safe journal insert and referral credit share that transaction."""
    gen = await session.scalar(
        select(Generation).where(Generation.id == generation_id).with_for_update()
    )
    if (
        not gen
        or gen.status != GenerationStatus.done
        or not gen.source_feed_gen_id
        or not gen.result_url
    ):
        return Decimal("0")
    if not Decimal(str(gen.credits_spent or 0)).is_finite() or gen.credits_spent <= 0:
        return Decimal("0")
    source = await session.get(Generation, gen.source_feed_gen_id)
    if not source:
        return Decimal("0")
    canonical = await session.scalar(
        select(CanonicalQuote)
        .join(CanonicalAdmission, CanonicalAdmission.quote_id == CanonicalQuote.id)
        .where(CanonicalAdmission.generation_id == gen.id)
    )
    if canonical is not None:
        repeat = canonical.payload.get("repeat")
        if (canonical.payload_hash != _hash(canonical.payload) or not isinstance(repeat, dict)
                or repeat.get("source_id") != source.id
                or type(repeat.get("source_owner_id")) is not int or repeat["source_owner_id"] <= 0):
            raise AdmissionError("Canonical repeat attribution changed")
        source_owner_id = repeat["source_owner_id"]
        try:
            reward = Decimal(repeat["reward_rub"])
            if (not reward.is_finite() or reward < 0 or reward >= Decimal("1000000000000")
                    or reward != reward.quantize(Decimal(".01"))):
                raise ValueError
        except (KeyError, InvalidOperation, ValueError, TypeError):
            raise AdmissionError("Canonical repeat reward changed") from None
    else:
        source_owner_id = source.user_id
        reward = Decimal(str(settings.FEED_REMIX_REWARD_RUB or 0))
    if source_owner_id == gen.user_id:
        return Decimal("0")
    if not reward.is_finite() or reward <= 0:
        return Decimal("0")
    from decimal import ROUND_HALF_UP

    reward = reward.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
    if not reward:
        return Decimal("0")
    winner = await session.scalar(
        insert(FeedRemixPayout)
        .values(
            generation_id=gen.id,
            source_generation_id=source.id,
            source_user_id=source_owner_id,
            remixer_user_id=gen.user_id,
            credits_spent=gen.credits_spent,
            amount_rub=float(reward),
        )
        .on_conflict_do_nothing(index_elements=[FeedRemixPayout.generation_id])
        .returning(FeedRemixPayout.id)
    )
    if winner is None:
        return Decimal("0")
    await adjust_balance_in(
        session, user_id=source_owner_id, column=User.referral_balance, delta=reward
    )
    await session.flush()
    return reward
