"""Strict response parser for trusted adapter transport.

The audited MAX contract and official endpoint docs identify the expected fields.
The bank fiscal/merchant response contract still requires release verification.
"""
from db.canonical_payments import (
    BankRead,
    InitResult,
    Order,
    PaymentConflict,
    _digest,
    _external,
    safe_checkout,
)


def _rub(value: object) -> bool:
    return type(value) is str and value in ("RUB", "643") or type(value) is int and value == 643


def parse_read(order: Order, data: object) -> BankRead:
    if (not isinstance(data, dict) or data.get("Success") is not True
            or str(data.get("ErrorCode")) != "0" or not isinstance(data.get("TerminalKey"), str)
            or _digest(data["TerminalKey"]) != order.merchant.terminal_hash
            or data.get("OrderId") != order.order_id
            or not _rub(data.get("Currency", "RUB"))
            or type(data.get("Amount")) is not int or not isinstance(data.get("Status"), str)):
        raise PaymentConflict("Unverified bank response")
    payment = data.get("PaymentId")
    if type(payment) is int:
        payment = str(payment)
    external = _external(payment)
    if order.external_id and order.external_id != external:
        raise PaymentConflict("Unverified bank response")
    return BankRead(order.merchant.alias, order.merchant.terminal_hash, order.order_id, external, "RUB",
                    data["Amount"], data["Status"])


def parse_init(order: Order, data: object, *, checkout_hosts: frozenset[str]) -> InitResult:
    proof = parse_read(order, data)
    url = safe_checkout(data.get("PaymentURL"), checkout_hosts)
    if not url or proof.amount_minor != order.price_minor or proof.status not in ("NEW", "FORM_SHOWED"):
        raise PaymentConflict("Unverified bank Init")
    return InitResult(proof, url)


def parse_recovery(order: Order, data: object) -> BankRead:
    """Only one unambiguous exact response; never pick a payment heuristically."""
    if (not isinstance(data, dict) or data.get("Success") is not True
            or str(data.get("ErrorCode")) != "0" or not isinstance(data.get("TerminalKey"), str)
            or _digest(data["TerminalKey"]) != order.merchant.terminal_hash
            or data.get("OrderId") != order.order_id or not _rub(data.get("Currency", "RUB"))):
        raise PaymentConflict("Unverified bank order")
    payments = data.get("Payments")
    if not isinstance(payments, list) or len(payments) != 1 or not isinstance(payments[0], dict):
        raise PaymentConflict("Ambiguous bank order")
    payment = payments[0]
    # The envelope owns terminal/order identity. Conflicting item metadata is rejected.
    for field in ("TerminalKey", "OrderId", "Success", "ErrorCode"):
        if field in payment and payment[field] != data[field]:
            raise PaymentConflict("Unverified bank order")
    return parse_read(order, {**payment, **{key: data[key] for key in ("TerminalKey", "OrderId", "Success", "ErrorCode")}})
