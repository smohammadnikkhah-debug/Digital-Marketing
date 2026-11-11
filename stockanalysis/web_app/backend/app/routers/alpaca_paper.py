"""Alpaca Paper Trading API (Stage D2.7 UI Phase 1) — read-only.

Provides account snapshot, BUY candidates, and trade-preview risk checks.
Never submits, cancels, or modifies broker orders.
Never fabricates account balances, positions, or quotes.
Approval / submission controls remain disabled while D2.7B-2 gate is closed.
"""
from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Header
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.config import STOCKANALYSIS_ADMIN_KEY, V40_STRATEGY_VERSION
from app.database import get_db
from app.services.alpaca_guarded_lifecycle import (
    ALPACA_SUBMISSION_GATE_DISABLED,
    submission_gates_status,
)
from app.services.alpaca_risk_snapshot import fetch_alpaca_risk_snapshot
from app.services.order_execution_service import (
    PaperOrderProposal,
    order_execution_service,
)
from app.services.paper_pilot_gate import size_whole_share_limit
from app.services.user_policy_eligibility import (
    POLICY_ALLOWED,
    assert_user_policy_order_permitted,
)

logger = logging.getLogger("stockanalysis.alpaca_paper_ui")

router = APIRouter(prefix="/api/portfolio/alpaca", tags=["Alpaca Paper Trading (Read-Only)"])

PIPELINE = "D2.7_ALPACA_PAPER_UI_PHASE1"


def verify_admin_authorization(
    authorization: Optional[str] = Header(None),
    x_admin_key: Optional[str] = Header(None, alias="X-Admin-Key"),
) -> bool:
    expected_secret = (os.environ.get("STOCKANALYSIS_ADMIN_KEY") or STOCKANALYSIS_ADMIN_KEY or "").strip()
    if not expected_secret:
        raise HTTPException(
            status_code=500,
            detail="Server administrator authentication key is not configured.",
        )
    token = ""
    if authorization and authorization.startswith("Bearer "):
        token = authorization[7:].strip()
    elif x_admin_key:
        token = x_admin_key.strip()
    if token and hmac.compare_digest(token, expected_secret):
        return True
    raise HTTPException(
        status_code=401,
        detail="Unauthorized: Valid administrator credentials required.",
    )


def _redact_account_id(account_id: Optional[str]) -> str:
    if not account_id:
        return ""
    s = str(account_id).strip()
    if len(s) <= 4:
        return "****"
    return f"{'*' * max(0, len(s) - 4)}{s[-4:]}"


def _controls_payload() -> Dict[str, Any]:
    gates = submission_gates_status()
    d27b2_complete_for_ui = bool(ALPACA_SUBMISSION_GATE_DISABLED) and not gates.get(
        "submission_permitted"
    )
    return {
        "pipeline": PIPELINE,
        "d27b2_status": {
            "lifecycle_implemented": True,
            "submission_gate_disabled": bool(ALPACA_SUBMISSION_GATE_DISABLED),
            "acceptance": (
                "D2.7B-2 guarded lifecycle accepted as mock-verified with "
                "ALPACA_SUBMISSION_GATE_DISABLED=True. Not authorization to trade."
            ),
            "approval_controls_enabled": False,
            "submission_controls_enabled": False,
        },
        "execution_controls": {
            "approve_enabled": False,
            "submit_enabled": False,
            "propose_persist_enabled": False,
            "reason": (
                "Phase 1 UI is read-only. D2.7B-2 keeps submission hard-disabled; "
                "readiness never authorizes execution."
            ),
        },
        "submission_gates": gates,
        "broker_submission_attempted": False,
        "ui_phase": 1,
        # Explicit: B-2 lifecycle code exists, but trading controls stay off.
        "d27b2_trading_authorized": False,
        "d27b2_complete_for_approval_ui": False,
        "note": (
            "Approval/submit buttons must remain disabled until a later stage "
            "explicitly opens gates after separate human authorization."
        ),
        "d27b2_complete_for_ui_read_only": d27b2_complete_for_ui,
    }


@router.get("/controls", dependencies=[Depends(verify_admin_authorization)])
def get_alpaca_paper_controls():
    """Return execution-control disablement and D2.7B-2 gate status (no secrets)."""
    return {"success": True, **_controls_payload()}


@router.get("/snapshot", dependencies=[Depends(verify_admin_authorization)])
def get_alpaca_paper_snapshot():
    """Read-only Alpaca PAPER account snapshot. Never fabricates balances."""
    snap = fetch_alpaca_risk_snapshot()
    ok = bool(snap.get("ok"))
    reason_codes = list(snap.get("reason_codes") or [])
    acct = snap.get("account_id") or ""

    # Historical broker orders are optional — never invent them.
    historical_orders: List[Dict[str, Any]] = []
    historical_error: Optional[str] = None
    try:
        from app.services.alpaca_readonly import try_load_readonly_client

        client, status = try_load_readonly_client()
        if client is None:
            historical_error = status
        else:
            adapter = client.adapter
            # closed/filled history when adapter supports it
            if hasattr(adapter, "get_orders"):
                raw_hist = adapter.get_orders(status="closed") or []
                historical_orders = [
                    {
                        "order_id": o.get("order_id") or o.get("id"),
                        "symbol": str(o.get("symbol") or "").upper(),
                        "side": str(o.get("side") or "").upper(),
                        "order_type": str(o.get("order_type") or o.get("type") or "").upper(),
                        "quantity": o.get("quantity") or o.get("qty"),
                        "filled_quantity": o.get("filled_quantity") or o.get("filled_qty"),
                        "limit_price": o.get("limit_price"),
                        "status": str(o.get("status") or "").upper(),
                        "submitted_at": o.get("submitted_at") or o.get("created_at"),
                        "filled_at": o.get("filled_at"),
                    }
                    for o in raw_hist
                    if isinstance(o, dict)
                ][:50]
    except Exception as exc:
        historical_error = type(exc).__name__
        logger.warning("historical orders unavailable: %s", type(exc).__name__)

    return {
        "success": True,
        "pipeline": PIPELINE,
        "broker": "alpaca",
        "env": snap.get("env") or "paper",
        "ok": ok,
        "reason_codes": reason_codes,
        "connection_status": (
            "CONNECTED"
            if ok
            else (
                "UNAVAILABLE"
                if any(
                    c in reason_codes
                    for c in (
                        "ALPACA_UNAVAILABLE",
                        "MISSING_ALPACA_CREDENTIALS",
                        "ACCOUNT_ID_MISSING",
                        "LIVE_ENDPOINT_FORBIDDEN",
                    )
                )
                else ("STALE" if snap.get("is_stale") else "UNAVAILABLE")
            )
        ),
        "account": {
            "account_id_redacted": _redact_account_id(str(acct) if acct else None),
            "account_id_present": bool(acct),
            "account_type": snap.get("account_type") or "PAPER",
            "status": snap.get("status"),
            "currency": snap.get("currency") or "USD",
            "trading_blocked": bool(snap.get("trading_blocked")),
            "account_blocked": bool(snap.get("account_blocked")),
            "transfers_blocked": bool(snap.get("transfers_blocked")),
        },
        "cash": snap.get("cash"),
        "equity": snap.get("equity"),
        "non_margin_buying_power": snap.get("non_margin_buying_power")
        or snap.get("buying_power_cash_only"),
        "buying_power_cash_only": snap.get("buying_power_cash_only"),
        "positions": snap.get("positions") if snap.get("positions") is not None else [],
        "positions_available": snap.get("positions") is not None
        and "POSITIONS_UNAVAILABLE" not in reason_codes,
        "open_orders": snap.get("open_orders") if snap.get("open_orders") is not None else [],
        "open_orders_available": snap.get("open_orders") is not None
        and "OPEN_ORDERS_UNAVAILABLE" not in reason_codes,
        "historical_orders": historical_orders,
        "historical_orders_error": historical_error,
        "retrieved_at": snap.get("retrieved_at"),
        "snapshot_age_seconds": snap.get("snapshot_age_seconds"),
        "is_stale": bool(snap.get("is_stale")),
        "snapshot_fresh": bool(snap.get("snapshot_fresh")),
        "source": snap.get("source"),
        "broker_submission_attempted": False,
        "fabricated": False,
        "error": None
        if ok
        else (
            "Alpaca paper snapshot unavailable or stale: "
            + (", ".join(reason_codes) if reason_codes else "UNKNOWN")
        ),
        "controls": _controls_payload(),
    }


@router.get("/buy-candidates", dependencies=[Depends(verify_admin_authorization)])
def get_alpaca_buy_candidates(db: Session = Depends(get_db)):
    """Eligible BUY CANDIDATES with USER_POLICY ALLOWED only (fail-closed)."""
    from app.services.investment_eligibility import attach_investment_eligibility
    from app.services.snapshot_service import snapshot_service
    from app.config import INVESTMENT_ELIGIBILITY_MODE

    try:
        active = snapshot_service.get_active_snapshot(db) or {}
    except Exception as exc:
        logger.warning("buy-candidates snapshot error: %s", type(exc).__name__)
        return {
            "success": True,
            "pipeline": PIPELINE,
            "candidates": [],
            "count": 0,
            "empty_reason": "SCANNER_SNAPSHOT_UNAVAILABLE",
            "error": type(exc).__name__,
            "broker_submission_attempted": False,
        }

    signals = list(active.get("signals") or [])
    trading_day = active.get("market_as_of_date") or active.get("trading_day") or active.get("as_of_date")
    mode = (INVESTMENT_ELIGIBILITY_MODE or "USER_POLICY").strip().upper()

    candidates: List[Dict[str, Any]] = []
    skipped: List[Dict[str, Any]] = []

    for sig in signals:
        if not isinstance(sig, dict):
            continue
        ticker = str(sig.get("ticker") or "").strip().upper()
        if not ticker:
            continue
        signal_label = str(sig.get("signal") or "").strip().upper()
        if signal_label != "BUY CANDIDATE":
            continue

        enriched = attach_investment_eligibility(dict(sig), eligibility_mode=mode)
        eligibility = enriched.get("investment_eligibility") or {}
        policy_status = str(
            eligibility.get("user_policy_status")
            or enriched.get("user_policy_status")
            or ""
        ).upper()

        # Independent fail-closed re-check
        gate = assert_user_policy_order_permitted(
            ticker,
            name=enriched.get("name") or enriched.get("company_name"),
            sector=enriched.get("sector"),
            industry=enriched.get("industry"),
        )
        permitted = bool(gate.get("permitted")) and gate.get("user_policy_status") == POLICY_ALLOWED

        freshness = str(enriched.get("data_freshness") or "").upper()
        market_as_of = enriched.get("market_as_of_date") or trading_day

        row = {
            "ticker": ticker,
            "company": enriched.get("name") or enriched.get("company_name") or ticker,
            "signal": signal_label,
            "signal_date": market_as_of,
            "market_as_of_date": market_as_of,
            "strategy_version": enriched.get("strategy_version") or V40_STRATEGY_VERSION,
            "entry_rule": enriched.get("entry_rule"),
            "exit_rule": enriched.get("exit_rule"),
            "user_policy_status": gate.get("user_policy_status"),
            "policy_reason_codes": gate.get("reason_codes") or [],
            "data_freshness": freshness or None,
            "research_close": enriched.get("close") or enriched.get("signal_close"),
            "research_price_note": (
                "Historical / scanner research close — not a live broker quote."
            ),
            "approved_for_trading": False,  # never auto-approve
            "eligible_for_preview": permitted,
            "sector": enriched.get("sector"),
            "industry": enriched.get("industry"),
        }

        if not permitted:
            skipped.append(
                {
                    "ticker": ticker,
                    "reason": gate.get("blocking_reason") or "USER_POLICY_BLOCKED",
                    "user_policy_status": gate.get("user_policy_status"),
                }
            )
            continue

        candidates.append(row)

    empty_reason = None
    if not candidates:
        if not signals:
            empty_reason = "NO_SIGNALS_IN_SNAPSHOT"
        elif not any(str(s.get("signal") or "").upper() == "BUY CANDIDATE" for s in signals if isinstance(s, dict)):
            empty_reason = "NO_BUY_CANDIDATES"
        else:
            empty_reason = "NO_USER_POLICY_ALLOWED_BUY_CANDIDATES"

    return {
        "success": True,
        "pipeline": PIPELINE,
        "trading_day": trading_day,
        "candidates": candidates,
        "skipped_policy": skipped[:50],
        "count": len(candidates),
        "empty_reason": empty_reason,
        "broker_submission_attempted": False,
        "note": (
            "Only USER_POLICY ALLOWED BUY CANDIDATES are listed. "
            "eligible_for_preview does not authorize trading or approval."
        ),
    }


class TradePreviewRequest(BaseModel):
    symbol: str = Field(..., description="US equity ticker")
    quantity: Optional[float] = Field(default=None, gt=0, description="Optional whole-share qty")
    limit_price: Optional[float] = Field(default=None, gt=0, description="Optional operator limit")
    action: str = Field(default="BUY")


@router.post("/trade-preview", dependencies=[Depends(verify_admin_authorization)])
def post_alpaca_trade_preview(
    body: TradePreviewRequest,
    db: Session = Depends(get_db),
):
    """Read-only trade preview using Alpaca IEX quote + risk evaluation. No persist / submit."""
    sym = body.symbol.strip().upper()
    if not sym or len(sym) > 5 or not sym.isalpha():
        raise HTTPException(
            status_code=400,
            detail={
                "error_code": "INVALID_SYMBOL",
                "message": f"Invalid symbol '{body.symbol}'.",
            },
        )

    now = datetime.now(timezone.utc)
    go_no_go = "NO-GO"
    reason_codes: List[str] = []

    # 1) USER_POLICY fail-closed
    policy_gate = assert_user_policy_order_permitted(sym)
    policy_ok = bool(policy_gate.get("permitted"))
    if not policy_ok:
        reason_codes.append("USER_POLICY_REJECTED")
        reason_codes.extend(list(policy_gate.get("reason_codes") or []))

    # 2) Account snapshot (never fabricate)
    snap = fetch_alpaca_risk_snapshot(now_utc=now)
    snap_ok = bool(snap.get("ok"))
    if not snap_ok:
        reason_codes.append("ALPACA_SNAPSHOT_NO_GO")
        reason_codes.extend(list(snap.get("reason_codes") or []))

    # 3) Live quote (Alpaca IEX) — never substitute Yahoo
    quote: Optional[Dict[str, Any]] = None
    quote_available = False
    quote_error: Optional[str] = None
    try:
        from app.services.alpaca_readonly import try_load_readonly_client

        client, status = try_load_readonly_client()
        if client is None:
            quote_error = status
            reason_codes.append("QUOTE_UNAVAILABLE")
        else:
            raw = client.get_quotes([sym]) or {}
            quote = raw.get(sym) or raw.get(sym.upper())
            if not quote:
                quote_error = "NO_QUOTE_RETURNED"
                reason_codes.append("QUOTE_MISSING")
            else:
                bid = float(quote.get("bid") or 0)
                ask = float(quote.get("ask") or 0)
                quote_available = bid > 0 and ask >= bid
                if not quote_available:
                    quote_error = "INVALID_BID_ASK"
                    reason_codes.append("QUOTE_INVALID")
                age = quote.get("quote_age_seconds")
                fresh = bool(quote.get("meets_30s_freshness")) if "meets_30s_freshness" in quote else (
                    age is not None and float(age) <= 30.0
                )
                if not fresh:
                    reason_codes.append("QUOTE_STALE")
    except Exception as exc:
        quote_error = type(exc).__name__
        reason_codes.append("QUOTE_FETCH_ERROR")
        logger.warning("trade-preview quote error for %s: %s", sym, type(exc).__name__)

    ask = float((quote or {}).get("ask") or 0) if quote else 0.0
    bid = float((quote or {}).get("bid") or 0) if quote else 0.0
    cash = snap.get("cash")
    try:
        cash_f = float(cash) if cash is not None else None
    except (TypeError, ValueError):
        cash_f = None

    # 4) Sizing — prefer operator inputs; else whole-share from live ask
    sizing: Dict[str, Any]
    if body.quantity is not None and body.limit_price is not None:
        qty = float(body.quantity)
        limit_price = float(body.limit_price)
        notional = round(qty * limit_price, 2)
        sizing = {
            "ok": qty >= 1 and limit_price > 0,
            "qty": int(qty) if qty == int(qty) else qty,
            "limit_price": limit_price,
            "notional": notional,
            "source": "OPERATOR_INPUT",
            "reason_codes": [] if qty >= 1 and limit_price > 0 else ["INVALID_OPERATOR_SIZE"],
        }
        if qty != int(qty):
            sizing["ok"] = False
            sizing["reason_codes"] = ["FRACTIONAL_SHARES_FORBIDDEN"]
            reason_codes.append("FRACTIONAL_SHARES_FORBIDDEN")
    elif quote_available and cash_f is not None and ask > 0:
        sizing = size_whole_share_limit(ask=ask, cash=cash_f)
        sizing["source"] = "LIVE_ASK_WHOLE_SHARE"
        if not sizing.get("ok"):
            reason_codes.extend(list(sizing.get("reason_codes") or []))
    else:
        sizing = {
            "ok": False,
            "qty": 0,
            "limit_price": None,
            "notional": 0.0,
            "source": "UNAVAILABLE",
            "reason_codes": ["SIZING_REQUIRES_LIVE_ASK_AND_CASH"],
        }
        reason_codes.append("SIZING_UNAVAILABLE")

    risk_report: Optional[Dict[str, Any]] = None
    if (
        sizing.get("ok")
        and sizing.get("qty")
        and sizing.get("limit_price")
        and policy_ok
    ):
        proposal = PaperOrderProposal(
            symbol=sym,
            action=(body.action or "BUY").upper(),
            order_type="LIMIT",
            quantity=float(sizing["qty"]),
            limit_price=float(sizing["limit_price"]),
            currency="USD",
            broker="alpaca",
            account_id=snap.get("account_id") or None,
            market_quote=quote,
            market_as_of_date=None,
            data_freshness=None,
            notes="D2.7 Phase-1 read-only trade preview (not persisted)",
        )
        # Inject snapshot so risk path does not re-hit network unpredictably in tests
        prior = order_execution_service._alpaca_snapshot_provider
        try:
            order_execution_service.set_alpaca_snapshot_provider(
                lambda **_kwargs: snap
            )
            settings = order_execution_service.get_execution_settings(db)
            risk_report = order_execution_service.evaluate_order_risk(
                db, proposal, settings, now_utc=now
            )
        finally:
            order_execution_service.set_alpaca_snapshot_provider(prior)

        if risk_report and not risk_report.get("passed"):
            reason_codes.extend(
                list(risk_report.get("failed_reasons") or risk_report.get("failure_reasons") or [])
            )
            reason_codes.append("RISK_CHECK_FAILED")
    else:
        reason_codes.append("RISK_CHECK_SKIPPED")

    # Deduplicate reason codes
    seen = set()
    uniq_reasons: List[str] = []
    for c in reason_codes:
        key = str(c)
        if key not in seen:
            seen.add(key)
            uniq_reasons.append(key)

    risk_passed = bool(risk_report and risk_report.get("passed"))
    preview_ready = (
        policy_ok
        and snap_ok
        and quote_available
        and bool(sizing.get("ok"))
        and risk_passed
    )
    # Hard rule: readiness never authorizes execution in Phase 1
    if preview_ready and not uniq_reasons:
        go_no_go = "GO_PREVIEW_ONLY"
    else:
        go_no_go = "NO-GO"

    controls = _controls_payload()

    return {
        "success": True,
        "pipeline": PIPELINE,
        "symbol": sym,
        "go_no_go": go_no_go,
        "preview_ready": preview_ready,
        "reason_codes": uniq_reasons,
        "user_policy": {
            "permitted": policy_ok,
            "status": policy_gate.get("user_policy_status"),
            "reason_codes": policy_gate.get("reason_codes") or [],
            "blocking_reason": policy_gate.get("blocking_reason"),
        },
        "account_snapshot": {
            "ok": snap_ok,
            "is_stale": bool(snap.get("is_stale")),
            "cash": snap.get("cash"),
            "non_margin_buying_power": snap.get("buying_power_cash_only"),
            "reason_codes": snap.get("reason_codes") or [],
            "retrieved_at": snap.get("retrieved_at"),
            "account_id_redacted": _redact_account_id(snap.get("account_id")),
        },
        "live_quote": {
            "available": quote_available,
            "error": quote_error,
            "source": (quote or {}).get("source") if quote else None,
            "bid": bid if bid > 0 else None,
            "ask": ask if ask > 0 else None,
            "midpoint": (quote or {}).get("midpoint") if quote else None,
            "spread_pct": (quote or {}).get("spread_pct") if quote else None,
            "quote_timestamp": (quote or {}).get("quote_timestamp")
            or (quote or {}).get("timestamp")
            if quote
            else None,
            "quote_age_seconds": (quote or {}).get("quote_age_seconds") if quote else None,
            "fresh": bool((quote or {}).get("meets_30s_freshness")) if quote else False,
            "note": "Alpaca IEX live quote — distinct from scanner research close.",
        },
        "proposed_order": {
            "action": (body.action or "BUY").upper(),
            "order_type": "LIMIT",
            "quantity": sizing.get("qty"),
            "limit_price": sizing.get("limit_price"),
            "estimated_notional": sizing.get("notional"),
            "sizing_source": sizing.get("source"),
            "sizing_ok": bool(sizing.get("ok")),
            "sizing_reason_codes": sizing.get("reason_codes") or [],
        },
        "risk_check": risk_report,
        "research_vs_broker": {
            "research_prices_are_historical": True,
            "broker_quote_is_executable_candidate_only": True,
            "yahoo_eod_forbidden_as_executable": True,
        },
        "execution_controls": controls["execution_controls"],
        "approval_enabled": False,
        "submission_enabled": False,
        "proposal_persisted": False,
        "broker_submission_attempted": False,
        "evaluated_at_utc": now.isoformat(),
    }
