"""D2.7B-2 — Guarded Alpaca PAPER order lifecycle (implementation + mock-test only).

Architecture:
  Poll → Claim → Revalidate → Approval Check → Submission Gate → Report → Reconcile

The submission gate is HARD-DISABLED in this stage. No broker order is placed,
cancelled, or modified. Reconciliation is read-only.

Reuse: OrderExecutionService propose/approve/claim/report/reconcile + Alpaca
risk snapshots from D2.7B-1.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from sqlalchemy.orm import Session

from app.config import (
    ALPACA_EXECUTION_ENABLED,
    IBKR_EMERGENCY_STOP,
    LIVE_TRADING_ENABLED,
    TRADING_EXECUTION_ENABLED,
)
from app.models import PaperExecutionClaim, PaperOrder, PaperOrderEvent
from app.services.alpaca_risk_snapshot import fetch_alpaca_risk_snapshot
from app.services.order_execution_service import (
    DEFAULT_MAX_OPEN_ORDERS,
    DEFAULT_MAX_ORDER_NOTIONAL_USD,
    OPEN_ORDER_STATUSES,
    order_execution_service,
)
from app.services.order_proposal_engine import STAGE_APPROVAL_ENABLED, STAGE_SUBMISSION_ENABLED
from app.services.paper_pilot_safety import (
    validate_quote_for_pilot,
    validate_signal_for_pilot,
    validate_us_regular_session,
)
from app.services.user_policy_eligibility import assert_user_policy_order_permitted

logger = logging.getLogger("stockanalysis.alpaca_guarded_lifecycle")

# ---------------------------------------------------------------------------
# Status vocabulary (D2.7B-2)
# ---------------------------------------------------------------------------
STATUS_PROPOSED = "PROPOSED"  # conceptual alias for AWAITING_APPROVAL entry
STATUS_AWAITING_APPROVAL = "AWAITING_APPROVAL"
STATUS_APPROVED = "APPROVED"
STATUS_CLAIMED = "CLAIMED"
STATUS_SUBMITTING = "SUBMITTING"
STATUS_SUBMITTED = "SUBMITTED"
STATUS_PARTIALLY_FILLED = "PARTIALLY_FILLED"
STATUS_FILLED = "FILLED"
STATUS_REJECTED = "REJECTED"
STATUS_CANCELLED = "CANCELLED"
STATUS_EXPIRED = "EXPIRED"
STATUS_UNKNOWN = "UNKNOWN"
STATUS_SUBMISSION_UNKNOWN = "SUBMISSION_UNKNOWN"
STATUS_RECONCILIATION_REQUIRED = "RECONCILIATION_REQUIRED"

QUARANTINE_STATUSES = {
    STATUS_UNKNOWN,
    STATUS_SUBMISSION_UNKNOWN,
    STATUS_RECONCILIATION_REQUIRED,
}

# Canonical legal transitions for the Alpaca guarded lifecycle.
# Keys are from_status; values are allowed to_status sets.
LEGAL_TRANSITIONS: Dict[str, Set[str]] = {
    "DRAFT": {STATUS_AWAITING_APPROVAL, STATUS_REJECTED, STATUS_CANCELLED},
    STATUS_AWAITING_APPROVAL: {
        STATUS_APPROVED,
        STATUS_REJECTED,
        STATUS_CANCELLED,
        STATUS_EXPIRED,
    },
    STATUS_APPROVED: {
        STATUS_CLAIMED,
        STATUS_CANCELLED,
        STATUS_EXPIRED,
        STATUS_REJECTED,
    },
    STATUS_CLAIMED: {
        STATUS_SUBMITTING,
        STATUS_SUBMITTED,  # broker ack may skip explicit SUBMITTING report
        STATUS_SUBMISSION_UNKNOWN,
        STATUS_RECONCILIATION_REQUIRED,
        STATUS_UNKNOWN,
        STATUS_REJECTED,
        STATUS_CANCELLED,
        STATUS_EXPIRED,
    },
    STATUS_SUBMITTING: {
        STATUS_SUBMITTED,
        STATUS_PARTIALLY_FILLED,  # restart/reconcile may observe fill before SUBMITTED ack
        STATUS_FILLED,
        STATUS_SUBMISSION_UNKNOWN,
        STATUS_RECONCILIATION_REQUIRED,
        STATUS_UNKNOWN,
        STATUS_REJECTED,
        STATUS_CANCELLED,
        STATUS_EXPIRED,
    },
    STATUS_SUBMITTED: {
        STATUS_PARTIALLY_FILLED,
        STATUS_FILLED,
        STATUS_CANCELLED,
        STATUS_EXPIRED,
        STATUS_REJECTED,
        STATUS_SUBMISSION_UNKNOWN,
        STATUS_RECONCILIATION_REQUIRED,
        STATUS_UNKNOWN,
    },
    STATUS_PARTIALLY_FILLED: {
        STATUS_FILLED,
        STATUS_CANCELLED,
        STATUS_EXPIRED,
        STATUS_SUBMISSION_UNKNOWN,
        STATUS_RECONCILIATION_REQUIRED,
        STATUS_UNKNOWN,
    },
    STATUS_SUBMISSION_UNKNOWN: {
        STATUS_FILLED,
        STATUS_CANCELLED,
        STATUS_REJECTED,
        STATUS_EXPIRED,
        STATUS_PARTIALLY_FILLED,
        STATUS_RECONCILIATION_REQUIRED,
    },
    STATUS_UNKNOWN: {
        STATUS_FILLED,
        STATUS_CANCELLED,
        STATUS_REJECTED,
        STATUS_EXPIRED,
        STATUS_PARTIALLY_FILLED,
        STATUS_RECONCILIATION_REQUIRED,
    },
    STATUS_RECONCILIATION_REQUIRED: {
        STATUS_FILLED,
        STATUS_CANCELLED,
        STATUS_REJECTED,
        STATUS_EXPIRED,
        STATUS_PARTIALLY_FILLED,
    },
    # Terminal: no outbound transitions
    STATUS_FILLED: set(),
    STATUS_REJECTED: set(),
    STATUS_CANCELLED: set(),
    STATUS_EXPIRED: set(),
}

# Hard submission gate for D2.7B-2 — must remain True.
ALPACA_SUBMISSION_GATE_DISABLED = True


def normalize_lifecycle_status(status: str) -> str:
    """Map conceptual aliases to durable status tokens."""
    s = str(status or "").strip().upper()
    if s == "PROPOSED":
        return STATUS_AWAITING_APPROVAL
    return s


def is_transition_allowed(from_status: str, to_status: str) -> bool:
    src = normalize_lifecycle_status(from_status)
    dst = normalize_lifecycle_status(to_status)
    if src == dst:
        return True  # idempotent no-op
    allowed = LEGAL_TRANSITIONS.get(src)
    if allowed is None:
        return False
    return dst in allowed


def assert_transition_allowed(from_status: str, to_status: str) -> None:
    if not is_transition_allowed(from_status, to_status):
        raise ValueError(
            f"Illegal lifecycle transition: {from_status} → {to_status}"
        )


def compute_proposal_fingerprint(
    *,
    ticker: str,
    side: str,
    quantity: float,
    limit_price: float,
    notional: float,
    account_id: str,
    broker: str = "alpaca",
    client_order_id: Optional[str] = None,
    version: Optional[int] = None,
) -> str:
    """Immutable fingerprint bound to an approved proposal payload."""
    payload = {
        "ticker": str(ticker).strip().upper(),
        "side": str(side).strip().upper(),
        "quantity": round(float(quantity), 8),
        "limit_price": round(float(limit_price), 6),
        "notional": round(float(notional), 2),
        "account_id": str(account_id).strip().upper(),
        "broker": str(broker).strip().lower(),
        "client_order_id": str(client_order_id or ""),
        "version": int(version) if version is not None else None,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def fingerprint_from_order(order: PaperOrder) -> str:
    return compute_proposal_fingerprint(
        ticker=order.symbol,
        side=order.action,
        quantity=float(order.quantity),
        limit_price=float(order.limit_price),
        notional=float(order.estimated_notional),
        account_id=order.account_id,
        broker=getattr(order, "broker", "alpaca") or "alpaca",
        client_order_id=order.client_order_id,
        version=int(order.version),
    )


def load_approval_metadata(order: PaperOrder) -> Dict[str, Any]:
    try:
        data = json.loads(order.risk_check_json or "{}")
    except Exception:
        data = {}
    meta = data.get("approval_metadata") if isinstance(data, dict) else None
    return meta if isinstance(meta, dict) else {}


def verify_approval_fingerprint(order: PaperOrder) -> Dict[str, Any]:
    """Ensure the order body still matches the fingerprint captured at approval."""
    meta = load_approval_metadata(order)
    stored = meta.get("fingerprint")
    if not stored:
        return {
            "ok": False,
            "reason_codes": ["APPROVAL_FINGERPRINT_MISSING"],
            "detail": "No approval fingerprint bound to this order",
        }
    # Recompute against immutable economic fields (exclude version drift after approve)
    current = compute_proposal_fingerprint(
        ticker=order.symbol,
        side=order.action,
        quantity=float(order.quantity),
        limit_price=float(order.limit_price),
        notional=float(order.estimated_notional),
        account_id=order.account_id,
        broker=getattr(order, "broker", "alpaca") or "alpaca",
        client_order_id=order.client_order_id,
        version=meta.get("approved_version"),
    )
    # Also accept fingerprint computed at approved_version snapshot fields in meta
    snapshot = meta.get("approved_payload") or {}
    if snapshot:
        current = compute_proposal_fingerprint(
            ticker=snapshot.get("ticker", order.symbol),
            side=snapshot.get("side", order.action),
            quantity=float(snapshot.get("quantity", order.quantity)),
            limit_price=float(snapshot.get("limit_price", order.limit_price)),
            notional=float(snapshot.get("notional", order.estimated_notional)),
            account_id=snapshot.get("account_id", order.account_id),
            broker=snapshot.get("broker", getattr(order, "broker", "alpaca")),
            client_order_id=snapshot.get("client_order_id", order.client_order_id),
            version=meta.get("approved_version"),
        )
    # Material change detection vs live order fields
    live = compute_proposal_fingerprint(
        ticker=order.symbol,
        side=order.action,
        quantity=float(order.quantity),
        limit_price=float(order.limit_price),
        notional=float(order.estimated_notional),
        account_id=order.account_id,
        broker=getattr(order, "broker", "alpaca") or "alpaca",
        client_order_id=order.client_order_id,
        version=meta.get("approved_version"),
    )
    ok = stored == live
    return {
        "ok": ok,
        "reason_codes": [] if ok else ["APPROVAL_FINGERPRINT_MISMATCH"],
        "stored_fingerprint": stored,
        "live_fingerprint": live,
        "approved_payload": snapshot,
    }


def submission_gates_status() -> Dict[str, Any]:
    """Report hard-disabled gates. Never treats CONDITIONAL GO as authorization."""
    try:
        from alpaca_adapter.alpaca_paper_adapter import NON_EXECUTING_BUILD_GUARD
    except Exception:
        NON_EXECUTING_BUILD_GUARD = True

    gates = {
        "ALPACA_SUBMISSION_GATE_DISABLED": ALPACA_SUBMISSION_GATE_DISABLED,
        "NON_EXECUTING_BUILD_GUARD": bool(NON_EXECUTING_BUILD_GUARD),
        "ALPACA_EXECUTION_ENABLED": bool(ALPACA_EXECUTION_ENABLED),
        "TRADING_EXECUTION_ENABLED": bool(TRADING_EXECUTION_ENABLED),
        "LIVE_TRADING_ENABLED": bool(LIVE_TRADING_ENABLED),
        "STAGE_APPROVAL_ENABLED": bool(STAGE_APPROVAL_ENABLED),
        "STAGE_SUBMISSION_ENABLED": bool(STAGE_SUBMISSION_ENABLED),
        "IBKR_EMERGENCY_STOP": bool(IBKR_EMERGENCY_STOP),
        "ALPACA_EMERGENCY_STOP_ENV": os.getenv("ALPACA_EMERGENCY_STOP", "true").strip().lower()
        in ("true", "1", "yes"),
    }
    submission_permitted = (
        not gates["ALPACA_SUBMISSION_GATE_DISABLED"]
        and not gates["NON_EXECUTING_BUILD_GUARD"]
        and gates["ALPACA_EXECUTION_ENABLED"]
        and gates["TRADING_EXECUTION_ENABLED"]
        and not gates["LIVE_TRADING_ENABLED"]
        and gates["STAGE_SUBMISSION_ENABLED"]
        and not gates["IBKR_EMERGENCY_STOP"]
        and not gates["ALPACA_EMERGENCY_STOP_ENV"]
    )
    return {
        "submission_permitted": False if ALPACA_SUBMISSION_GATE_DISABLED else submission_permitted,
        "gates": gates,
        "note": (
            "D2.7B-2 keeps ALPACA_SUBMISSION_GATE_DISABLED=True. "
            "Prior CONDITIONAL GO / readiness previews are not authorization."
        ),
    }


def blocks_new_submissions(db: Session) -> Dict[str, Any]:
    """Any quarantine / in-flight ambiguous order blocks new pilot submissions."""
    blockers = (
        db.query(PaperOrder)
        .filter(
            PaperOrder.broker == "alpaca",
            PaperOrder.status.in_(
                list(QUARANTINE_STATUSES)
                + [STATUS_SUBMITTING, STATUS_SUBMITTED, STATUS_PARTIALLY_FILLED, STATUS_CLAIMED]
            ),
        )
        .all()
    )
    return {
        "blocked": len(blockers) > 0,
        "blocking_order_ids": [o.order_id for o in blockers],
        "blocking_statuses": sorted({o.status for o in blockers}),
        "reason": (
            "Ambiguous or in-flight Alpaca orders require reconciliation before new submissions"
            if blockers
            else None
        ),
    }


def pre_submit_revalidate(
    db: Session,
    order_id: str,
    *,
    now_utc: Optional[datetime] = None,
    snapshot_provider: Optional[Callable[..., Dict[str, Any]]] = None,
    market_quote: Optional[Dict[str, Any]] = None,
    market_as_of_date: Optional[str] = None,
    data_freshness: Optional[str] = None,
) -> Dict[str, Any]:
    """Full fail-closed revalidation immediately before any future submission.

    Does not submit. A historical CONDITIONAL GO is never sufficient.
    """
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    order = db.query(PaperOrder).filter(PaperOrder.order_id == order_id).first()
    if not order:
        return {"ok": False, "reason_codes": ["ORDER_NOT_FOUND"], "order_id": order_id}

    reason_codes: List[str] = []
    details: Dict[str, Any] = {"order_id": order_id}

    gates = submission_gates_status()
    details["submission_gates"] = gates
    if gates["gates"].get("LIVE_TRADING_ENABLED"):
        reason_codes.append("LIVE_TRADING_ENABLED")
    if not gates["gates"].get("ALPACA_SUBMISSION_GATE_DISABLED"):
        # Informational — still fail closed unless all other gates open; for B-2 always disabled
        pass
    settings = order_execution_service.get_execution_settings(db)
    if settings.get("emergency_stop", True):
        reason_codes.append("EMERGENCY_STOP_ACTIVE")
    if IBKR_EMERGENCY_STOP:
        reason_codes.append("IBKR_EMERGENCY_STOP_ENGAGED")

    # Approval fingerprint
    fp = verify_approval_fingerprint(order)
    details["approval_fingerprint"] = fp
    if not fp.get("ok"):
        reason_codes.extend(fp.get("reason_codes") or ["APPROVAL_INVALID"])

    if order.status not in (STATUS_APPROVED, STATUS_CLAIMED):
        reason_codes.append("ORDER_NOT_APPROVED_OR_CLAIMED")

    # Broker snapshot
    if snapshot_provider is not None:
        snap = snapshot_provider(db=db, order=order, now_utc=now)
    else:
        # Temporarily use service injection if present
        provider = getattr(order_execution_service, "_alpaca_snapshot_provider", None)
        if provider is not None:
            snap = provider(db=db, proposal=None, now_utc=now)
        else:
            snap = fetch_alpaca_risk_snapshot(now_utc=now)
    details["account_snapshot"] = {
        "ok": snap.get("ok"),
        "reason_codes": snap.get("reason_codes"),
        "env": snap.get("env"),
        "cash": snap.get("cash"),
        "positions_count": snap.get("positions_count"),
        "open_orders_count": snap.get("open_orders_count"),
        "is_stale": snap.get("is_stale"),
    }
    if not snap.get("ok"):
        reason_codes.extend(snap.get("reason_codes") or ["SNAPSHOT_INVALID"])
    if str(snap.get("env") or "").lower() != "paper":
        reason_codes.append("ALPACA_ENV_NOT_PAPER")
    if "LIVE_ENDPOINT_FORBIDDEN" in (snap.get("reason_codes") or []):
        reason_codes.append("LIVE_ENDPOINT_FORBIDDEN")

    notional = float(order.estimated_notional)
    if notional > DEFAULT_MAX_ORDER_NOTIONAL_USD + 1e-9:
        reason_codes.append("NOTIONAL_EXCEEDS_CAP")

    cash = snap.get("cash")
    bp = snap.get("buying_power_cash_only")
    if cash is None:
        reason_codes.append("CASH_UNAVAILABLE")
    elif float(cash) < notional:
        reason_codes.append("INSUFFICIENT_CASH")
    if bp is not None and float(bp) < notional:
        reason_codes.append("INSUFFICIENT_BUYING_POWER")

    # Existing position / open orders
    positions = snap.get("positions") or []
    held = 0.0
    for p in positions:
        if str(p.get("symbol") or "").upper() == order.symbol.upper():
            held = float(p.get("position") or p.get("quantity") or 0.0)
            break
    if order.action.upper() == "BUY" and held > 0:
        reason_codes.append("EXISTING_LONG_POSITION")

    broker_open = snap.get("open_orders") or []
    if len(broker_open) > 0:
        reason_codes.append("BROKER_OPEN_ORDERS_PRESENT")

    # One-order pilot across local DB
    open_local = (
        db.query(PaperOrder)
        .filter(
            PaperOrder.broker == "alpaca",
            PaperOrder.status.in_(list(OPEN_ORDER_STATUSES)),
            PaperOrder.order_id != order.order_id,
        )
        .count()
    )
    max_open = int(settings.get("max_open_orders", DEFAULT_MAX_OPEN_ORDERS))
    if open_local >= max_open:
        reason_codes.append("PILOT_OPEN_ORDER_CAP")

    block = blocks_new_submissions(db)
    # Current order being CLAIMED is expected; filter it out
    foreign_blockers = [oid for oid in block["blocking_order_ids"] if oid != order.order_id]
    if foreign_blockers:
        reason_codes.append("AMBIGUOUS_ORDERS_BLOCK_NEW_SUBMISSION")

    # USER_POLICY
    policy = assert_user_policy_order_permitted(order.symbol)
    details["user_policy"] = {
        "permitted": policy.get("permitted"),
        "status": policy.get("user_policy_status"),
    }
    if not policy.get("permitted"):
        reason_codes.append("USER_POLICY_BLOCKED")

    # Signal + session + quote
    quote = market_quote
    if quote is None and order.market_quote_json:
        try:
            quote = json.loads(order.market_quote_json)
        except Exception:
            quote = None
    session_v = validate_us_regular_session(now_utc=now)
    details["session"] = session_v
    if not session_v.get("ok"):
        reason_codes.extend(session_v.get("reason_codes") or ["MARKET_CLOSED"])

    as_of = market_as_of_date
    freshness = data_freshness
    if as_of is None:
        # Prefer approval metadata signal fields if present
        as_of = (load_approval_metadata(order).get("signal") or {}).get("market_as_of_date")
        freshness = freshness or (load_approval_metadata(order).get("signal") or {}).get(
            "data_freshness"
        )
    signal_v = validate_signal_for_pilot(
        {
            "market_as_of_date": as_of,
            "data_freshness": freshness or "FRESH",
            "ticker": order.symbol,
        },
        now_utc=now,
    )
    details["signal"] = signal_v
    if not signal_v.get("ok"):
        reason_codes.extend(signal_v.get("reason_codes") or ["SIGNAL_INVALID"])

    if not quote:
        reason_codes.append("MARKET_QUOTE_MISSING")
        quote_v = {"ok": False, "reason_codes": ["MARKET_QUOTE_MISSING"]}
    else:
        quote_v = validate_quote_for_pilot(quote, now_utc=now)
        if not quote_v.get("ok"):
            reason_codes.extend(quote_v.get("reason_codes") or ["QUOTE_INVALID"])
    details["quote"] = quote_v

    # Deduplicate
    seen = set()
    uniq: List[str] = []
    for c in reason_codes:
        if c not in seen:
            seen.add(c)
            uniq.append(c)

    ok = len(uniq) == 0
    return {
        "ok": ok,
        "go_for_submit": False,  # never true while ALPACA_SUBMISSION_GATE_DISABLED
        "reason_codes": uniq,
        "details": details,
        "evaluated_at_utc": now.isoformat(),
        "conditional_go_insufficient": True,
        "submission_gate_disabled": ALPACA_SUBMISSION_GATE_DISABLED,
    }


def lookup_broker_order_by_client_order_id(
    orders: List[Dict[str, Any]],
    client_order_id: str,
) -> Optional[Dict[str, Any]]:
    cid = str(client_order_id or "").strip()
    if not cid:
        return None
    matches = [o for o in orders if str(o.get("client_order_id") or "") == cid]
    if not matches:
        return None
    if len(matches) > 1:
        # Contradictory — caller must quarantine
        return {
            "ambiguous": True,
            "matches": matches,
            "client_order_id": cid,
            "count": len(matches),
        }
    return matches[0]


def map_broker_status_to_lifecycle(broker_status: str) -> str:
    s = str(broker_status or "").upper().replace("ORDERSTATUS.", "")
    mapping = {
        "NEW": STATUS_SUBMITTED,
        "ACCEPTED": STATUS_SUBMITTED,
        "PENDING_NEW": STATUS_SUBMITTING,
        "PARTIALLY_FILLED": STATUS_PARTIALLY_FILLED,
        "PARTIAL_FILL": STATUS_PARTIALLY_FILLED,
        "FILLED": STATUS_FILLED,
        "CANCELED": STATUS_CANCELLED,
        "CANCELLED": STATUS_CANCELLED,
        "EXPIRED": STATUS_EXPIRED,
        "REJECTED": STATUS_REJECTED,
        "DONE_FOR_DAY": STATUS_EXPIRED,
        "PENDING_CANCEL": STATUS_SUBMITTED,
        "REPLACED": STATUS_SUBMITTED,
    }
    return mapping.get(s, STATUS_SUBMISSION_UNKNOWN)


def reconcile_alpaca_order_readonly(
    db: Session,
    order_id: str,
    *,
    broker_orders: Optional[List[Dict[str, Any]]] = None,
    broker_positions: Optional[List[Dict[str, Any]]] = None,
    account_info: Optional[Dict[str, Any]] = None,
    apply_status: bool = True,
    actor: str = "RECONCILE_READONLY",
) -> Dict[str, Any]:
    """Read-only broker reconciliation by client_order_id.

    Never places/cancels/modifies broker orders. When apply_status=True, only
    updates local PaperOrder into quarantine or terminal states via legal
    transitions — never triggers a new submission.
    """
    order = db.query(PaperOrder).filter(PaperOrder.order_id == order_id).with_for_update().first()
    if not order:
        return {"ok": False, "reason_codes": ["ORDER_NOT_FOUND"]}

    orders = broker_orders if broker_orders is not None else []
    match = lookup_broker_order_by_client_order_id(orders, order.client_order_id)

    result: Dict[str, Any] = {
        "order_id": order_id,
        "client_order_id": order.client_order_id,
        "local_status": order.status,
        "broker_match": match,
        "account_info_present": account_info is not None,
        "positions_count": len(broker_positions or []),
        "can_auto_resubmit": False,
        "applied_status": None,
    }

    if match is None:
        if order.status in (
            STATUS_SUBMITTING,
            STATUS_SUBMITTED,
            STATUS_PARTIALLY_FILLED,
            STATUS_CLAIMED,
            STATUS_SUBMISSION_UNKNOWN,
            STATUS_UNKNOWN,
        ):
            target = STATUS_RECONCILIATION_REQUIRED
            result["outcome"] = "MISSING_BROKER_RECORD"
            result["reason_codes"] = ["BROKER_ORDER_NOT_FOUND"]
        else:
            result["outcome"] = "NO_BROKER_ORDER_EXPECTED"
            result["reason_codes"] = []
            result["ok"] = True
            return result
    elif match.get("ambiguous"):
        target = STATUS_RECONCILIATION_REQUIRED
        result["outcome"] = "AMBIGUOUS_BROKER_MATCH"
        result["reason_codes"] = ["DUPLICATE_CLIENT_ORDER_ID_AT_BROKER"]
    else:
        broker_status = str(match.get("status") or "")
        target = map_broker_status_to_lifecycle(broker_status)
        filled_qty = float(match.get("filled_quantity") or 0.0)
        if target == STATUS_SUBMITTED and filled_qty > 0:
            if filled_qty + 1e-9 < float(order.quantity):
                target = STATUS_PARTIALLY_FILLED
            else:
                target = STATUS_FILLED
        result["outcome"] = "BROKER_STATUS_MAPPED"
        result["mapped_status"] = target
        result["broker_status"] = broker_status
        result["filled_quantity"] = filled_qty

        # Contradictory: local FILLED but broker not filled
        if order.status == STATUS_FILLED and target not in (STATUS_FILLED,):
            target = STATUS_RECONCILIATION_REQUIRED
            result["outcome"] = "CONTRADICTORY_STATE"
            result["reason_codes"] = ["LOCAL_FILLED_BROKER_NOT_FILLED"]

    result["ok"] = True
    if not apply_status:
        result["proposed_status"] = target
        return result

    # Apply fail-closed local transition without broker mutation
    try:
        assert_transition_allowed(order.status, target)
    except ValueError:
        # Force quarantine if illegal
        target = STATUS_RECONCILIATION_REQUIRED

    prev = order.status
    if prev == target:
        result["applied_status"] = target
        result["idempotent"] = True
        return result

    order.status = target
    order.can_auto_resubmit = False
    if target in QUARANTINE_STATUSES:
        order.requires_manual_reconciliation = True
    if target == STATUS_FILLED:
        order.filled_quantity = float(order.quantity)
        order.completed_at = datetime.utcnow()
        order.requires_manual_reconciliation = False
    elif target == STATUS_PARTIALLY_FILLED and match and not match.get("ambiguous"):
        order.filled_quantity = float(match.get("filled_quantity") or order.filled_quantity or 0)
        order.requires_manual_reconciliation = True
    elif target in (STATUS_CANCELLED, STATUS_REJECTED, STATUS_EXPIRED):
        order.requires_manual_reconciliation = False

    order.version += 1
    order.updated_at = datetime.utcnow()
    order.execution_report_json = json.dumps(
        {"reconcile_readonly": result, "broker_match": match}, default=str
    )

    last_ev = (
        db.query(PaperOrderEvent)
        .filter(PaperOrderEvent.order_id == order_id)
        .count()
    )
    db.add(
        PaperOrderEvent(
            order_id=order_id,
            event_sequence=last_ev + 1,
            from_status=prev,
            to_status=target,
            action="RECONCILE_READONLY",
            actor=actor,
            reason=f"Read-only broker reconcile: {result.get('outcome')}",
            event_data_json=json.dumps(result, default=str),
            created_at=datetime.utcnow(),
        )
    )
    # Release claim on terminal / quarantine
    claim = (
        db.query(PaperExecutionClaim)
        .filter(PaperExecutionClaim.order_id == order_id, PaperExecutionClaim.is_active == True)
        .first()
    )
    if claim and target in (
        STATUS_FILLED,
        STATUS_CANCELLED,
        STATUS_REJECTED,
        STATUS_EXPIRED,
        *QUARANTINE_STATUSES,
    ):
        claim.is_active = False
        claim.released_at = datetime.utcnow()
        claim.release_reason = f"Reconcile → {target}"

    db.commit()
    result["applied_status"] = target
    result["from_status"] = prev
    return result


def recover_after_restart(
    db: Session,
    *,
    broker_orders: Optional[List[Dict[str, Any]]] = None,
    actor: str = "RESTART_RECOVERY",
) -> Dict[str, Any]:
    """On application restart: reconcile in-flight Alpaca orders by client_order_id.

    Never resubmits. Ambiguous states → RECONCILIATION_REQUIRED and block new orders.
    """
    in_flight = (
        db.query(PaperOrder)
        .filter(
            PaperOrder.broker == "alpaca",
            PaperOrder.status.in_(
                [
                    STATUS_CLAIMED,
                    STATUS_SUBMITTING,
                    STATUS_SUBMITTED,
                    STATUS_PARTIALLY_FILLED,
                    STATUS_SUBMISSION_UNKNOWN,
                    STATUS_UNKNOWN,
                    STATUS_RECONCILIATION_REQUIRED,
                ]
            ),
        )
        .all()
    )
    results = []
    for order in in_flight:
        # Expire stale claims without enabling re-submit automatically
        claim = (
            db.query(PaperExecutionClaim)
            .filter(
                PaperExecutionClaim.order_id == order.order_id,
                PaperExecutionClaim.is_active == True,
            )
            .first()
        )
        if claim and claim.lease_expires_at and claim.lease_expires_at < datetime.utcnow():
            claim.is_active = False
            claim.released_at = datetime.utcnow()
            claim.release_reason = "Restart recovery: lease expired"
            if order.status == STATUS_CLAIMED and broker_orders is not None:
                # If never submitted to broker, quarantine rather than re-queue for auto submit
                pass

        rec = reconcile_alpaca_order_readonly(
            db,
            order.order_id,
            broker_orders=broker_orders if broker_orders is not None else [],
            apply_status=True,
            actor=actor,
        )
        results.append(rec)

    block = blocks_new_submissions(db)
    return {
        "recovered_count": len(results),
        "results": results,
        "new_submissions_blocked": block["blocked"],
        "block_detail": block,
        "can_auto_resubmit": False,
    }


def run_guarded_cycle(
    db: Session,
    *,
    agent_id: str = "alpaca_guarded_agent_d27b2",
    agent_account: Optional[str] = None,
    now_utc: Optional[datetime] = None,
    snapshot_provider: Optional[Callable[..., Dict[str, Any]]] = None,
    market_as_of_date: Optional[str] = None,
    data_freshness: Optional[str] = "FRESH",
    dry_run_claim: bool = False,
) -> Dict[str, Any]:
    """Poll → Claim → Revalidate → Approval Check → Submission Gate → (no submit) → Report/Reconcile.

    Submission gate is always closed in D2.7B-2.
    """
    now = now_utc or datetime.now(timezone.utc)
    gates = submission_gates_status()
    cycle: Dict[str, Any] = {
        "agent_id": agent_id,
        "evaluated_at_utc": now.isoformat() if now.tzinfo else now.replace(tzinfo=timezone.utc).isoformat(),
        "submission_gates": gates,
        "steps": [],
        "orders_processed": [],
        "submitted": False,
        "submissions_attempted": 0,
    }

    # Poll
    poll = order_execution_service.poll_approved_orders(db, agent_id=agent_id)
    cycle["steps"].append(
        {
            "step": "poll",
            "order_count": len(poll.get("orders") or []),
            "emergency_stop": poll.get("emergency_stop"),
        }
    )
    if poll.get("emergency_stop"):
        cycle["halted"] = "EMERGENCY_STOP"
        return cycle

    # Only Alpaca orders
    alpaca_orders = [
        o
        for o in (poll.get("orders") or [])
        if str(o.get("broker") or "").lower() == "alpaca"
    ]
    cycle["steps"].append({"step": "filter_alpaca", "order_count": len(alpaca_orders)})

    for o in alpaca_orders:
        order_id = o["order_id"]
        item: Dict[str, Any] = {"order_id": order_id, "actions": []}
        if dry_run_claim:
            item["actions"].append({"action": "claim", "skipped": True, "reason": "dry_run_claim"})
            cycle["orders_processed"].append(item)
            continue

        try:
            claimed = order_execution_service.claim_order(
                db, order_id, agent_id=agent_id, agent_account=agent_account or o.get("account_id")
            )
            item["actions"].append({"action": "claim", "status": claimed.get("status")})
        except Exception as exc:
            item["actions"].append({"action": "claim", "error": str(exc)})
            cycle["orders_processed"].append(item)
            continue

        # Revalidate
        reval = pre_submit_revalidate(
            db,
            order_id,
            now_utc=now,
            snapshot_provider=snapshot_provider,
            market_as_of_date=market_as_of_date,
            data_freshness=data_freshness,
        )
        item["actions"].append({"action": "revalidate", "ok": reval.get("ok"), "reason_codes": reval.get("reason_codes")})

        # Approval fingerprint check (also inside revalidate)
        order_row = db.query(PaperOrder).filter(PaperOrder.order_id == order_id).first()
        fp = verify_approval_fingerprint(order_row) if order_row else {"ok": False}
        item["actions"].append({"action": "approval_check", "ok": fp.get("ok"), "reason_codes": fp.get("reason_codes")})

        # Submission gate — always blocked
        item["actions"].append(
            {
                "action": "submission_gate",
                "permitted": False,
                "reason": "ALPACA_SUBMISSION_GATE_DISABLED",
                "gates": gates["gates"],
            }
        )

        # Never move to SUBMITTING/SUBMITTED here — that would imply a broker attempt.
        if not reval.get("ok") or not fp.get("ok"):
            target = STATUS_RECONCILIATION_REQUIRED
            reason = "Pre-submit revalidation or approval fingerprint failed; gate closed"
        else:
            # Pre-broker gate block: cancel local lifecycle so the one-order cap is freed.
            target = STATUS_CANCELLED
            reason = "Submission gate hard-disabled in D2.7B-2; no broker submit attempted"

        try:
            reported = order_execution_service.report_execution_status(
                db,
                order_id,
                agent_id=agent_id,
                target_status=target,
                details={
                    "reason": reason,
                    "gate": "ALPACA_SUBMISSION_GATE_DISABLED",
                    "revalidation": reval,
                    "broker_submit_attempted": False,
                },
            )
            item["actions"].append(
                {
                    "action": "report",
                    "status": reported.get("status"),
                    "note": "No broker submission attempted",
                }
            )
        except Exception as exc:
            item["actions"].append({"action": "report", "error": str(exc)})

        # Inspect-only reconcile (do not re-apply status after the report above)
        try:
            rec = reconcile_alpaca_order_readonly(
                db,
                order_id,
                broker_orders=[],
                apply_status=False,
                actor=agent_id,
            )
            item["actions"].append(
                {
                    "action": "reconcile",
                    "result": rec.get("outcome"),
                    "proposed_status": rec.get("proposed_status"),
                }
            )
        except Exception as exc:
            item["actions"].append({"action": "reconcile", "error": str(exc)})

        cycle["orders_processed"].append(item)

    cycle["submitted"] = False
    cycle["submissions_attempted"] = 0
    cycle["block_state"] = blocks_new_submissions(db)
    return cycle
