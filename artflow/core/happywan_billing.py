"""Local HappyWan retail reserve. Upstream RUB never sets the APIX price."""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation

# The native supplier's documented upper bound and precision. These are not tariffs.
OUTPUT_LIMIT = 45
VIDEO_REFERENCE_LIMIT = 10
TOTAL_VIDEO_REFERENCE_SECONDS = 45
_SECONDS = Decimal("0.01")
_CREDITS = Decimal("0.000001")


class HappyWanBillingError(ValueError):
    """The quote or usage cannot be trusted; do not charge an estimate."""


@dataclass(frozen=True, slots=True)
class HappyWanReserve:
    rate: Decimal
    billed_seconds: Decimal
    credits: Decimal


@dataclass(frozen=True, slots=True)
class HappyWanSettlement:
    billed_seconds: Decimal
    final_credits: Decimal
    refund_credits: Decimal


def _positive_number(raw: object, field: str) -> Decimal:
    if isinstance(raw, bool) or not isinstance(raw, (str, int, float, Decimal)):
        raise HappyWanBillingError(f"Invalid HappyWan {field}")
    try:
        value = Decimal(str(raw))
    except InvalidOperation as exc:
        raise HappyWanBillingError(f"Invalid HappyWan {field}") from exc
    if not value.is_finite() or value <= 0:
        raise HappyWanBillingError(f"Invalid HappyWan {field}")
    return value


def _retail_rate(value: object) -> Decimal:
    rate = _positive_number(value, "APIX credit rate")
    try:
        if rate != rate.quantize(_CREDITS):
            raise HappyWanBillingError("HappyWan credit rate exceeds wallet precision")
    except InvalidOperation as exc:
        raise HappyWanBillingError("Invalid HappyWan APIX credit rate") from exc
    return rate


def _credits_for(seconds: Decimal, rate: Decimal) -> Decimal:
    try:
        return (seconds * rate).quantize(_CREDITS, rounding=ROUND_CEILING)
    except InvalidOperation as exc:
        raise HappyWanBillingError("HappyWan credit amount out of range") from exc


def calculate_reserve(
    *, rate: object, output_seconds: int | None, input_video_seconds: Sequence[object] = (),
) -> HappyWanReserve:
    """Reserve selected duration + measured video; edit uses the supplier output cap.

    Only server-owned media probes should provide input_video_seconds.
    Photos and audio are not passed to this function and cannot affect the quote.
    """
    rate = _retail_rate(rate)
    if len(input_video_seconds) > VIDEO_REFERENCE_LIMIT:
        raise HappyWanBillingError("Too many HappyWan video references")
    durations = tuple(_positive_number(value, "video duration") for value in input_video_seconds)
    if any(value > TOTAL_VIDEO_REFERENCE_SECONDS for value in durations):
        raise HappyWanBillingError("HappyWan reference duration exceeds supplier limit")
    input_seconds = sum(durations, Decimal(0))
    if input_seconds > TOTAL_VIDEO_REFERENCE_SECONDS:
        raise HappyWanBillingError("HappyWan total video reference duration exceeds supplier limit")
    if output_seconds is None:
        if not durations:
            raise HappyWanBillingError("HappyWan edit requires a source video")
        output_seconds = OUTPUT_LIMIT
    if type(output_seconds) is not int or not 2 <= output_seconds <= OUTPUT_LIMIT:
        raise HappyWanBillingError("Invalid HappyWan output duration")
    seconds = (input_seconds + output_seconds).quantize(_SECONDS, rounding=ROUND_CEILING)
    return HappyWanReserve(rate, seconds, _credits_for(seconds, rate))


def settle_reserve(
    reserve: HappyWanReserve, *, provider_billed_seconds: object,
) -> HappyWanSettlement:
    """Compute an unused-credit refund from verified exact provider usage.

    Missing, imprecise, inconsistent or excessive usage requires reconciliation;
    it is never resolved by another paid POST or an extra customer debit.
    """
    actual = _positive_number(provider_billed_seconds, "provider billed seconds")
    if actual > reserve.billed_seconds or actual != actual.quantize(_SECONDS):
        raise HappyWanBillingError("HappyWan usage exceeds or does not match the admitted precision")
    final = _credits_for(actual, reserve.rate)
    if final > reserve.credits:
        raise HappyWanBillingError("HappyWan usage exceeds the wallet reserve")
    return HappyWanSettlement(actual, final, reserve.credits - final)
