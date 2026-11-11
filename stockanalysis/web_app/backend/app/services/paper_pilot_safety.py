"""Stage D2.6A — quote / session / signal safety for paper-pilot readiness.

Hard-fail validators only. Does not submit orders or alter execution flags.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from app.cli import is_us_market_early_close, is_us_market_holiday
from app.services.market_data_service import (
    DEFAULT_MAX_FUTURE_SKEW_SECONDS,
    MarketDataService,
)
from app.services.us_session_freshness import evaluate_signal_session_freshness

NY_TZ = ZoneInfo("America/New_York")

# Pilot-specific thresholds (D2.6A)
PILOT_MAX_QUOTE_AGE_SECONDS = 30.0
PILOT_MAX_FUTURE_SKEW_SECONDS = DEFAULT_MAX_FUTURE_SKEW_SECONDS  # 2.0
PILOT_MAX_SPREAD_PCT = 1.0

_TZ_OFFSET_RE = re.compile(r"(Z|[z]|[+-]\d{2}:?\d{2})$")


def extract_broker_quote_timestamp(quote: Dict[str, Any]) -> Any:
    """Prefer exchange emission timestamp fields — never received_at / now."""
    if not quote:
        return None
    for key in (
        "quote_timestamp",
        "timestamp",
        "t",
        "asof",
        "as_of",
        "quote_ts",
    ):
        val = quote.get(key)
        if val is not None and str(val).strip():
            return val
    return None


def parse_aware_quote_timestamp(raw: Any) -> Tuple[Optional[datetime], Optional[str]]:
    """Parse broker timestamp; reject missing / naive / malformed."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None, "QUOTE_TIMESTAMP_MISSING"
    if isinstance(raw, datetime):
        if raw.tzinfo is None:
            return None, "QUOTE_TIMESTAMP_INVALID"
        return raw.astimezone(timezone.utc), None

    text = str(raw).strip().replace(" ", "T")
    if not _TZ_OFFSET_RE.search(text):
        # Explicitly reject timezone-naive strings (do not invent UTC).
        return None, "QUOTE_TIMESTAMP_INVALID"
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        return None, "QUOTE_TIMESTAMP_INVALID"
    if dt.tzinfo is None:
        return None, "QUOTE_TIMESTAMP_INVALID"
    return dt.astimezone(timezone.utc), None


def validate_quote_for_pilot(
    quote: Dict[str, Any],
    *,
    now_utc: Optional[datetime] = None,
    max_age_seconds: float = PILOT_MAX_QUOTE_AGE_SECONDS,
    max_future_skew_seconds: float = PILOT_MAX_FUTURE_SKEW_SECONDS,
    max_spread_pct: float = PILOT_MAX_SPREAD_PCT,
) -> Dict[str, Any]:
    """Validate broker quote timestamp, bid/ask, and spread for pilot readiness."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    reason_codes: List[str] = []
    raw_ts = extract_broker_quote_timestamp(quote or {})
    q_dt, ts_err = parse_aware_quote_timestamp(raw_ts)
    quote_age_seconds: Optional[float] = None
    clock_skew_seconds: Optional[float] = None

    if ts_err:
        reason_codes.append(ts_err)
    else:
        assert q_dt is not None
        delta = (now - q_dt).total_seconds()
        if delta < 0:
            skew = -delta
            clock_skew_seconds = skew
            if skew > max_future_skew_seconds:
                reason_codes.append("QUOTE_FUTURE_TIMESTAMP")
            else:
                quote_age_seconds = 0.0
                clock_skew_seconds = skew
        else:
            quote_age_seconds = delta
            clock_skew_seconds = 0.0
            if delta > max_age_seconds:
                reason_codes.append("QUOTE_STALE")

    try:
        bid = float((quote or {}).get("bid") or 0)
        ask = float((quote or {}).get("ask") or 0)
    except (TypeError, ValueError):
        bid, ask = 0.0, 0.0

    spread_pct: Optional[float] = None
    midpoint: Optional[float] = None
    if bid <= 0 or ask <= 0 or ask < bid:
        reason_codes.append("INVALID_BID_ASK")
    else:
        midpoint = (bid + ask) / 2.0
        if midpoint > 0:
            spread_pct = ((ask - bid) / midpoint) * 100.0
            if spread_pct > max_spread_pct + 1e-12:
                reason_codes.append("QUOTE_SPREAD_TOO_WIDE")

    ok = len(reason_codes) == 0
    return {
        "ok": ok,
        "reason_codes": reason_codes,
        "bid": bid,
        "ask": ask,
        "midpoint": midpoint,
        "spread_pct": None if spread_pct is None else round(spread_pct, 4),
        "quote_timestamp": q_dt.isoformat() if q_dt else None,
        "quote_timestamp_raw": None if raw_ts is None else str(raw_ts),
        "quote_age_seconds": None
        if quote_age_seconds is None
        else round(quote_age_seconds, 3),
        "clock_skew_seconds": None
        if clock_skew_seconds is None
        else round(clock_skew_seconds, 3),
        "max_age_seconds": max_age_seconds,
        "max_spread_pct": max_spread_pct,
        "max_future_skew_seconds": max_future_skew_seconds,
        "evaluated_at_utc": now.isoformat(),
        "source": (quote or {}).get("source"),
        # Never treat API receipt time as market timestamp
        "received_at_ignored_for_freshness": (quote or {}).get("received_at"),
    }


def validate_us_regular_session(
    *,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Execution-ready previews only during US regular (or early-close regular) hours."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)

    try:
        session, detail = MarketDataService.get_market_session(now)
    except Exception as exc:
        return {
            "ok": False,
            "reason_codes": ["MARKET_SESSION_UNVERIFIED"],
            "session": None,
            "session_detail": str(exc)[:200],
            "ny_date": None,
            "early_close": None,
            "evaluated_at_utc": now.isoformat(),
        }

    now_ny = now.astimezone(NY_TZ)
    ny_date = now_ny.date()
    holiday, hol_name = is_us_market_holiday(ny_date)
    early, early_name = is_us_market_early_close(ny_date)

    reason_codes: List[str] = []
    if holiday or session != "REGULAR":
        reason_codes.append("MARKET_CLOSED")

    return {
        "ok": len(reason_codes) == 0,
        "reason_codes": reason_codes,
        "session": session,
        "session_detail": detail,
        "ny_date": ny_date.isoformat(),
        "holiday": holiday,
        "holiday_name": hol_name if holiday else None,
        "early_close": early,
        "early_close_name": early_name if early else None,
        "timezone": "America/New_York",
        "evaluated_at_utc": now.isoformat(),
    }


def validate_signal_for_pilot(
    candidate: Dict[str, Any],
    *,
    bundle: Optional[Dict[str, Any]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Authorize prior post-close signal only when session-freshness rules say so.

    Existing V4.0 observation flow: post-close research on completed session D is
    the intended signal for the next regular session. During REGULAR on day S,
    last_completed_us_equity_session == previous open day, so D == S-1 is valid.
    Older sessions fail closed as SIGNAL_STALE.
    """
    now = now_utc or datetime.now(timezone.utc)
    market_as_of = candidate.get("market_as_of_date")
    if market_as_of is None and bundle is not None:
        market_as_of = bundle.get("trading_day")

    is_fresh, freshness_code, as_of, expected = evaluate_signal_session_freshness(
        market_as_of, now_utc=now
    )

    reason_codes: List[str] = []
    data_freshness = str(candidate.get("data_freshness") or "").upper()
    if data_freshness and data_freshness != "FRESH":
        reason_codes.append("SIGNAL_STALE")

    if freshness_code == "MISSING_MARKET_AS_OF":
        reason_codes.append("SIGNAL_VALIDITY_UNVERIFIED")
    elif freshness_code == "FUTURE_MARKET_AS_OF":
        reason_codes.append("SIGNAL_SESSION_MISMATCH")
    elif freshness_code == "STALE_MARKET_AS_OF":
        reason_codes.append("SIGNAL_STALE")
    elif not is_fresh:
        reason_codes.append("SIGNAL_VALIDITY_UNVERIFIED")

    # Deduplicate while preserving order
    seen = set()
    uniq: List[str] = []
    for code in reason_codes:
        if code not in seen:
            seen.add(code)
            uniq.append(code)

    session, session_detail = MarketDataService.get_market_session(now)
    return {
        "ok": len(uniq) == 0,
        "reason_codes": uniq,
        "signal_date": as_of.isoformat() if isinstance(as_of, date) else (
            str(market_as_of) if market_as_of is not None else None
        ),
        "expected_completed_session": expected.isoformat() if expected else None,
        "current_market_session": session,
        "current_market_session_detail": session_detail,
        "data_freshness": data_freshness or None,
        "signal_source": candidate.get("signal_source"),
        "strategy_version": candidate.get("strategy_version"),
        "freshness_internal_code": freshness_code,
        "carry_forward_authorized": is_fresh and freshness_code == "SESSION_FRESH",
        "validity_rule": (
            "Post-close signal market_as_of_date must equal the last completed "
            "US equity session (America/New_York calendar). That is the intended "
            "carry-forward into the next regular session; older sessions are rejected."
        ),
        "evaluated_at_utc": now.astimezone(timezone.utc).isoformat(),
    }


def evaluate_candidate_execution_safety(
    *,
    quote: Dict[str, Any],
    candidate: Dict[str, Any],
    bundle: Optional[Dict[str, Any]] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Aggregate hard safety checks for one pilot candidate."""
    now = now_utc or datetime.now(timezone.utc)
    quote_v = validate_quote_for_pilot(quote, now_utc=now)
    session_v = validate_us_regular_session(now_utc=now)
    signal_v = validate_signal_for_pilot(candidate, bundle=bundle, now_utc=now)

    blockers: List[str] = []
    for block in (
        quote_v.get("reason_codes") or [],
        session_v.get("reason_codes") or [],
        signal_v.get("reason_codes") or [],
    ):
        blockers.extend(block)

    seen = set()
    uniq_blockers: List[str] = []
    for code in blockers:
        if code not in seen:
            seen.add(code)
            uniq_blockers.append(code)

    return {
        "ok": len(uniq_blockers) == 0,
        "reason_codes": uniq_blockers,
        "quote_validation": quote_v,
        "session_validation": session_v,
        "signal_validation": signal_v,
        "evaluated_at_utc": now.astimezone(timezone.utc).isoformat()
        if now.tzinfo
        else now.replace(tzinfo=timezone.utc).isoformat(),
    }
