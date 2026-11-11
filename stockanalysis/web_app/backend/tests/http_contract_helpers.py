"""Helpers for Stage D2.1/D2.7 HTTP propose contract (structured detail bodies)."""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple


def detail_text(resp) -> str:
    """Flatten FastAPI detail (str or structured dict) for substring assertions."""
    payload = resp.json() if hasattr(resp, "json") else resp
    detail = payload.get("detail") if isinstance(payload, dict) else None
    if isinstance(detail, dict):
        parts = [
            str(detail.get("error_code") or ""),
            str(detail.get("message") or ""),
            " ".join(str(x) for x in (detail.get("failed_reasons") or [])),
            " ".join(str(x) for x in (detail.get("reason_codes") or [])),
        ]
        return " ".join(p for p in parts if p).lower()
    return str(detail or "").lower()


def propose_order_from_response(resp) -> Tuple[int, Optional[Dict[str, Any]], Dict[str, Any]]:
    """Extract order from 200 success or 422 USER_POLICY / risk structured body.

    Returns (status_code, order_or_none, raw_body).
    """
    body = resp.json()
    code = resp.status_code
    if code == 200 and isinstance(body.get("order"), dict):
        return code, body["order"], body
    detail = body.get("detail")
    if isinstance(detail, dict) and isinstance(detail.get("order"), dict):
        return code, detail["order"], body
    return code, None, body
