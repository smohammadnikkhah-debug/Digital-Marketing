"""Alpaca paper risk account snapshot (Stage D2.7B-1).

Builds a fail-closed, broker-sourced account snapshot for order risk evaluation.
Never fabricates cash, positions, or open orders when broker data is unavailable.
Does not submit, cancel, or modify orders.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("stockanalysis.alpaca_risk_snapshot")

# Pilot-aligned account snapshot freshness (distinct from IBKR 300s gateway cache).
ALPACA_SNAPSHOT_MAX_AGE_SECONDS = 30.0
ALPACA_PAPER_TRADING_HOST = "paper-api.alpaca.markets"


def _parse_aware_utc(raw: Any) -> Optional[datetime]:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return None
        return raw.astimezone(timezone.utc)
    text = str(raw).strip().replace(" ", "T")
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.astimezone(timezone.utc)


def _normalize_position(raw: Dict[str, Any]) -> Dict[str, Any]:
    symbol = str(raw.get("symbol") or raw.get("ticker") or "").strip().upper()
    qty = float(raw.get("quantity") or raw.get("qty") or raw.get("position") or 0.0)
    return {
        "symbol": symbol,
        "quantity": qty,
        "position": qty,  # IBKR-compatible alias used by evaluate_order_risk
        "side": str(raw.get("side") or ("LONG" if qty > 0 else "FLAT")).upper(),
        "avg_entry_price": raw.get("avg_entry_price"),
        "market_value": raw.get("market_value"),
        "current_price": raw.get("current_price") or raw.get("market_price"),
        "market_price": raw.get("current_price") or raw.get("market_price"),
    }


def _normalize_order(raw: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "order_id": raw.get("order_id") or raw.get("id"),
        "client_order_id": raw.get("client_order_id"),
        "symbol": str(raw.get("symbol") or "").strip().upper(),
        "side": str(raw.get("side") or "").upper(),
        "order_type": str(raw.get("order_type") or raw.get("type") or "").upper(),
        "quantity": float(raw.get("quantity") or raw.get("qty") or 0.0),
        "filled_quantity": float(raw.get("filled_quantity") or raw.get("filled_qty") or 0.0),
        "limit_price": raw.get("limit_price"),
        "status": str(raw.get("status") or "").upper(),
    }


def build_alpaca_risk_snapshot_from_payload(
    *,
    summary: Dict[str, Any],
    account_id: str,
    positions: List[Dict[str, Any]],
    open_orders: List[Dict[str, Any]],
    trading_url: Optional[str] = None,
    env: Optional[str] = None,
    retrieved_at: Optional[datetime] = None,
    now_utc: Optional[datetime] = None,
    max_age_seconds: float = ALPACA_SNAPSHOT_MAX_AGE_SECONDS,
    source: str = "ALPACA_PAPER_ADAPTER",
) -> Dict[str, Any]:
    """Normalize broker-sourced fields into the risk-evaluation paper_status shape.

    Callers must supply real broker payloads. Missing required fields → ok=False.
    """
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    reason_codes: List[str] = []
    retrieved = retrieved_at or _parse_aware_utc(summary.get("retrieved_at")) or now
    if retrieved.tzinfo is None:
        reason_codes.append("SNAPSHOT_TIMESTAMP_INVALID")
        retrieved_aware = None
        age_seconds = None
    else:
        retrieved_aware = retrieved.astimezone(timezone.utc)
        age_seconds = (now - retrieved_aware).total_seconds()
        if age_seconds < -2.0:
            reason_codes.append("SNAPSHOT_TIMESTAMP_FUTURE")
        elif age_seconds > max_age_seconds:
            reason_codes.append("SNAPSHOT_STALE")

    env_clean = str(env or summary.get("account_type") or "").strip().lower()
    url = str(trading_url or "").strip().rstrip("/").lower()
    is_paper_env = env_clean in ("paper", "paper_trading") or str(
        summary.get("account_type") or ""
    ).upper() == "PAPER"
    is_paper_url = (not url) or ("paper" in url and ALPACA_PAPER_TRADING_HOST in url)
    if url and ("api.alpaca.markets" in url and "paper-api" not in url):
        reason_codes.append("LIVE_ENDPOINT_FORBIDDEN")
        is_paper_url = False
    if not is_paper_env:
        reason_codes.append("ALPACA_ENV_NOT_PAPER")
    if trading_url is not None and not is_paper_url:
        reason_codes.append("ALPACA_ENDPOINT_NOT_PAPER")

    acct = str(account_id or "").strip().upper()
    if not acct:
        reason_codes.append("ACCOUNT_ID_MISSING")

    try:
        cash = float(summary["cash"]) if summary.get("cash") is not None else None
    except (TypeError, ValueError):
        cash = None
    if cash is None:
        reason_codes.append("CASH_UNAVAILABLE")

    try:
        non_margin_bp = summary.get("non_margin_buying_power")
        cash_for_risk = summary.get("cash_available_for_risk")
        buying_power = float(
            cash_for_risk
            if cash_for_risk is not None
            else (non_margin_bp if non_margin_bp is not None else (cash if cash is not None else None))
        )
    except (TypeError, ValueError):
        buying_power = None
    if buying_power is None:
        reason_codes.append("BUYING_POWER_UNAVAILABLE")

    trading_blocked = bool(summary.get("trading_blocked"))
    account_blocked = bool(summary.get("account_blocked"))
    transfers_blocked = bool(summary.get("transfers_blocked"))
    if trading_blocked or account_blocked:
        reason_codes.append("ACCOUNT_TRADING_RESTRICTED")

    if positions is None:
        reason_codes.append("POSITIONS_UNAVAILABLE")
        norm_positions: List[Dict[str, Any]] = []
    else:
        norm_positions = [_normalize_position(p) for p in positions if isinstance(p, dict)]

    if open_orders is None:
        reason_codes.append("OPEN_ORDERS_UNAVAILABLE")
        norm_orders: List[Dict[str, Any]] = []
    else:
        norm_orders = [_normalize_order(o) for o in open_orders if isinstance(o, dict)]

    # Deduplicate reason codes preserving order
    seen = set()
    uniq: List[str] = []
    for code in reason_codes:
        if code not in seen:
            seen.add(code)
            uniq.append(code)

    ok = len(uniq) == 0
    is_stale = ("SNAPSHOT_STALE" in uniq) or ("SNAPSHOT_TIMESTAMP_INVALID" in uniq) or (
        "SNAPSHOT_TIMESTAMP_FUTURE" in uniq
    )
    connection_ok = ok or (
        "ACCOUNT_ID_MISSING" not in uniq
        and "CASH_UNAVAILABLE" not in uniq
        and "POSITIONS_UNAVAILABLE" not in uniq
        and "OPEN_ORDERS_UNAVAILABLE" not in uniq
        and "LIVE_ENDPOINT_FORBIDDEN" not in uniq
    )

    return {
        "ok": ok,
        "reason_codes": uniq,
        "broker": "alpaca",
        "env": "paper" if is_paper_env else env_clean,
        "trading_url": trading_url,
        "account_id": acct,
        "account_type": "PAPER" if is_paper_env else str(summary.get("account_type") or ""),
        "currency": summary.get("currency") or "USD",
        "status": summary.get("status"),
        "cash": cash,
        "equity": summary.get("equity"),
        "buying_power_cash_only": buying_power,
        "non_margin_buying_power": summary.get("non_margin_buying_power"),
        "buying_power_leveraged": summary.get("buying_power_leveraged"),
        "trading_blocked": trading_blocked,
        "account_blocked": account_blocked,
        "transfers_blocked": transfers_blocked,
        "positions": norm_positions,
        "open_orders": norm_orders,
        "positions_count": len(norm_positions),
        "open_orders_count": len(norm_orders),
        "retrieved_at": retrieved_aware.isoformat() if retrieved_aware else None,
        "snapshot_age_seconds": None if age_seconds is None else round(age_seconds, 3),
        "max_age_seconds": max_age_seconds,
        "is_stale": is_stale or (not ok and "SNAPSHOT_STALE" in uniq),
        "connection_state": "CONNECTED" if connection_ok and not is_stale else "DISCONNECTED",
        "gateway_connection": "OK" if connection_ok and not is_stale else "DISCONNECTED",
        "snapshot_fresh": ok and not is_stale,
        "source": source,
        # Shape expected by evaluate_order_risk cash / freshness paths
        "total_cash_value": cash if cash is not None else None,
        "summary": {
            "total_cash_value": cash if cash is not None else None,
            "buying_power": buying_power,
            "cash_available_for_risk": buying_power,
        },
        "evaluated_at_utc": now.isoformat(),
    }


def fetch_alpaca_risk_snapshot(
    *,
    client: Any = None,
    now_utc: Optional[datetime] = None,
    max_age_seconds: float = ALPACA_SNAPSHOT_MAX_AGE_SECONDS,
    adapter_factory: Optional[Callable[[], Any]] = None,
) -> Dict[str, Any]:
    """Fetch a live read-only Alpaca paper snapshot. Fail closed on any broker error."""
    now = now_utc or datetime.now(timezone.utc)
    try:
        if client is None:
            if adapter_factory is not None:
                adapter = adapter_factory()
                summary = adapter.get_account_summary()
                account_id = adapter.get_authenticated_account_id()
                positions = adapter.get_positions()
                open_orders = adapter.get_orders(status="open")
                trading_url = getattr(adapter, "trading_url", None)
                env = getattr(adapter, "env", None)
            else:
                from app.services.alpaca_readonly import try_load_readonly_client

                loaded, status = try_load_readonly_client()
                if loaded is None:
                    return {
                        "ok": False,
                        "reason_codes": ["ALPACA_UNAVAILABLE", status],
                        "broker": "alpaca",
                        "account_id": "",
                        "positions": None,
                        "open_orders": None,
                        "cash": None,
                        "total_cash_value": None,
                        "summary": {},
                        "is_stale": True,
                        "connection_state": "DISCONNECTED",
                        "gateway_connection": "DISCONNECTED",
                        "snapshot_fresh": False,
                        "evaluated_at_utc": now.astimezone(timezone.utc).isoformat()
                        if now.tzinfo
                        else now.replace(tzinfo=timezone.utc).isoformat(),
                    }
                client = loaded

        adapter = getattr(client, "adapter", client)
        retrieved_at = datetime.now(timezone.utc)
        summary = adapter.get_account_summary()
        # Stamp retrieval time if adapter did not
        if not summary.get("retrieved_at"):
            summary = {**summary, "retrieved_at": retrieved_at.isoformat()}
        account_id = adapter.get_authenticated_account_id()
        positions = adapter.get_positions()
        open_orders = adapter.get_orders(status="open")
        if positions is None or open_orders is None or summary is None:
            return {
                "ok": False,
                "reason_codes": ["BROKER_DATA_INCOMPLETE"],
                "broker": "alpaca",
                "account_id": str(account_id or "").upper(),
                "positions": positions,
                "open_orders": open_orders,
                "cash": None,
                "total_cash_value": None,
                "summary": {},
                "is_stale": True,
                "connection_state": "DISCONNECTED",
                "gateway_connection": "DISCONNECTED",
                "snapshot_fresh": False,
                "evaluated_at_utc": retrieved_at.isoformat(),
            }

        return build_alpaca_risk_snapshot_from_payload(
            summary=summary,
            account_id=str(account_id or ""),
            positions=list(positions),
            open_orders=list(open_orders),
            trading_url=getattr(adapter, "trading_url", None),
            env=getattr(adapter, "env", None),
            retrieved_at=_parse_aware_utc(summary.get("retrieved_at")) or retrieved_at,
            now_utc=now,
            max_age_seconds=max_age_seconds,
            source="ALPACA_LIVE_READONLY",
        )
    except Exception as exc:
        logger.warning("Alpaca risk snapshot failed closed: %s", exc)
        return {
            "ok": False,
            "reason_codes": [f"BROKER_API_FAILURE:{type(exc).__name__}"],
            "broker": "alpaca",
            "account_id": "",
            "positions": None,
            "open_orders": None,
            "cash": None,
            "total_cash_value": None,
            "summary": {},
            "is_stale": True,
            "connection_state": "DISCONNECTED",
            "gateway_connection": "DISCONNECTED",
            "snapshot_fresh": False,
            "error": f"{type(exc).__name__}: {str(exc)[:240]}",
            "evaluated_at_utc": (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(),
        }
