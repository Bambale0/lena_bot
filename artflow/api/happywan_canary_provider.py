"""Read-only authenticated rate check immediately before a single canary POST."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

import httpx

API_ORIGIN = "https://api.xn--e1aikcel5c5a.online"


def verify_480p_partner_rate(payload: object, max_rate: Decimal) -> Decimal:
    if not isinstance(payload, list):
        raise ValueError("Synthetic run: negotiated price not available")
    rows = [item for item in payload if isinstance(item, dict)
            and item.get("model_slug") == "happywan" and item.get("resolution") == "480p"
            and item.get("mode") == "default" and item.get("billing_unit") == "second"]
    if len(rows) != 1 or isinstance(rows[0].get("price_rub"), bool):
        raise ValueError("Synthetic run: negotiated price not available")
    try:
        rate = Decimal(str(rows[0].get("price_rub")))
    except InvalidOperation as exc:
        raise ValueError("Synthetic run: negotiated price not available") from exc
    if not rate.is_finite() or not 0 < rate <= max_rate:
        raise ValueError("Synthetic run: partner rate exceeds approved cap")
    return rate


async def require_current_canary_rate(client: httpx.AsyncClient, api_key: str, max_rate: Decimal) -> Decimal:
    if str(client.base_url).rstrip("/") != API_ORIGIN:
        raise ValueError("Synthetic run: upstream origin not verified")
    try:
        response = await client.get(API_ORIGIN + "/api/v1/catalog/pricing/me",
                                    headers={"Authorization": "Bearer " + api_key}, follow_redirects=False)
        response.raise_for_status()
        return verify_480p_partner_rate(response.json(), max_rate)
    except httpx.HTTPError as exc:
        raise ValueError("Synthetic run: could not verify current partner rate") from exc
