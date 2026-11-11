"""Stage D2.6C — session-aware pilot observation-bundle selection.

Selects a post-close session_bundle whose market_as_of matches the required
completed US equity session. Never silently treats an older session as current.

Soak 3/3 remains a separate authorization prerequisite; new pilot bundles do not
need soak credit. Operator catch-up scans are recorded but not auto-promoted.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from app.config import DATA_CACHE_DIR, V40_SIGNAL_SOURCE, V40_STRATEGY_VERSION
from app.services.us_session_freshness import (
    last_completed_us_equity_session,
    parse_market_as_of,
)

EVIDENCE_DIR = DATA_CACHE_DIR / "evidence"
SESSIONS_DIR = DATA_CACHE_DIR / "observation" / "sessions"
SOAK_LEDGER_PATH = DATA_CACHE_DIR / "observation" / "soak_ledger.json"

# Explicit policy stub — catch-up must not become pilot-ready until a future
# documented acceptance policy is implemented and tested.
PILOT_SOURCE_ACCEPTANCE_POLICY_ID = "D2_6C_NO_AUTO_CATCHUP_PROMOTION"
OBSERVATION_KIND_SCHEDULED = "SCHEDULED_WINDOW"
OBSERVATION_KIND_CATCHUP = "OPERATOR_CATCH_UP"


def required_completed_session(now_utc: Optional[datetime] = None) -> date:
    """US equity session the pilot signal must be as-of."""
    return last_completed_us_equity_session(now_utc)


def _load_json(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def bundle_market_as_of(bundle: Dict[str, Any]) -> Optional[date]:
    """Resolve the bundle's authoritative market session date."""
    for key in ("trading_day", "market_as_of_date"):
        parsed = parse_market_as_of(bundle.get(key))
        if parsed:
            return parsed
    fresh = bundle.get("freshness") or {}
    parsed = parse_market_as_of(fresh.get("expected_session"))
    if parsed:
        return parsed
    # Majority vote from signal rows
    counts: Dict[date, int] = {}
    for sig in bundle.get("signals") or []:
        as_of = parse_market_as_of(
            sig.get("market_as_of_date") or sig.get("as_of")
        )
        if as_of:
            counts[as_of] = counts.get(as_of, 0) + 1
    if not counts:
        dist = (fresh.get("as_of_distribution") or {}) if isinstance(fresh, dict) else {}
        for raw, n in dist.items():
            as_of = parse_market_as_of(raw)
            if as_of:
                counts[as_of] = counts.get(as_of, 0) + int(n or 0)
    if not counts:
        return None
    return max(counts.items(), key=lambda kv: kv[1])[0]


def observation_kind(bundle: Dict[str, Any]) -> str:
    kind = str(bundle.get("observation_kind") or "").strip().upper()
    if kind in (OBSERVATION_KIND_CATCHUP, OBSERVATION_KIND_SCHEDULED):
        return kind
    if bundle.get("diagnostic_force_run") or bundle.get("operator_catchup"):
        return OBSERVATION_KIND_CATCHUP
    meta = bundle.get("pilot_source") or {}
    if str(meta.get("observation_kind") or "").upper() == OBSERVATION_KIND_CATCHUP:
        return OBSERVATION_KIND_CATCHUP
    if bool(meta.get("operator_catchup")):
        return OBSERVATION_KIND_CATCHUP
    return OBSERVATION_KIND_SCHEDULED


def catchup_is_accepted(bundle: Dict[str, Any]) -> bool:
    """Catch-up promotion is disabled until a future acceptance policy exists."""
    meta = bundle.get("pilot_source") or {}
    accepted = bool(
        bundle.get("pilot_source_accepted")
        or meta.get("accepted")
        or str(meta.get("acceptance_status") or "").upper() == "ACCEPTED"
    )
    if not accepted:
        return False
    # Even if a flag were set, reject until policy id is upgraded beyond the stub.
    policy = str(
        bundle.get("pilot_source_acceptance_policy")
        or meta.get("acceptance_policy_id")
        or ""
    )
    return policy not in ("", PILOT_SOURCE_ACCEPTANCE_POLICY_ID, "NONE", "NONE_DOCUMENTED")


def discover_post_close_bundle_paths(
    *,
    evidence_dir: Path = EVIDENCE_DIR,
    sessions_dir: Path = SESSIONS_DIR,
) -> List[Path]:
    """Discover post-close bundle JSON paths without mutating anything."""
    found: Dict[str, Path] = {}

    def _consider(path: Path) -> None:
        data = _load_json(path)
        if not data or str(data.get("mode") or "") != "post_close":
            return
        run_id = str(data.get("run_id") or path.parent.name or path.stem)
        # Prefer evidence_dir/session_bundle.json over sessions mirror
        prev = found.get(run_id)
        if prev is None or path.name == "session_bundle.json":
            found[run_id] = path

    if evidence_dir.exists():
        for path in evidence_dir.glob("*/session_bundle.json"):
            _consider(path)
    if sessions_dir.exists():
        for path in sessions_dir.glob("*_post_close.json"):
            _consider(path)
    return list(found.values())


def _bundle_recency_key(bundle: Dict[str, Any], path: Path) -> Tuple[str, str, str]:
    fresh = bundle.get("freshness") or {}
    return (
        str(fresh.get("scan_completed_at_max") or ""),
        str(bundle.get("run_id") or ""),
        str(path),
    )


def validate_bundle_for_pilot_source(
    bundle: Dict[str, Any],
    *,
    required_session: date,
    now_utc: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Hard validation for using a bundle as the current pilot signal source."""
    del now_utc  # reserved for future clock-aware provenance checks
    reason_codes: List[str] = []
    as_of = bundle_market_as_of(bundle)

    if str(bundle.get("mode") or "") != "post_close":
        reason_codes.append("BUNDLE_MODE_INVALID")

    if as_of is None:
        reason_codes.append("BUNDLE_MARKET_AS_OF_MISSING")
    elif as_of != required_session:
        reason_codes.append("BUNDLE_SESSION_MISMATCH")

    fresh = bundle.get("freshness") or {}
    if not isinstance(fresh, dict) or not fresh:
        reason_codes.append("BUNDLE_FRESHNESS_MISSING")
    else:
        if str(fresh.get("status") or "").upper() != "FRESH":
            reason_codes.append("BUNDLE_NOT_FRESH")
        expected = parse_market_as_of(fresh.get("expected_session"))
        if expected is not None and expected != required_session:
            reason_codes.append("BUNDLE_FRESHNESS_SESSION_MISMATCH")
        if bool(fresh.get("fabricated_freshness")):
            reason_codes.append("BUNDLE_FRESHNESS_FABRICATED")

    signals = bundle.get("signals")
    if not isinstance(signals, list) or len(signals) == 0:
        reason_codes.append("BUNDLE_SIGNALS_MISSING")

    scan_summary = bundle.get("scan_summary") or {}
    universe_n = int(scan_summary.get("universe_count") or 0)
    scanned_n = int(scan_summary.get("successfully_scanned") or 0)
    if universe_n <= 0 or scanned_n <= 0:
        reason_codes.append("BUNDLE_INCOMPLETE")
    elif scanned_n < universe_n:
        reason_codes.append("BUNDLE_PARTIAL_UNIVERSE")

    # Provenance
    strat = str(bundle.get("strategy_version") or "")
    src = str(bundle.get("signal_source") or "")
    if strat and strat != V40_STRATEGY_VERSION:
        reason_codes.append("BUNDLE_STRATEGY_MISMATCH")
    if src and src != V40_SIGNAL_SOURCE:
        reason_codes.append("BUNDLE_SIGNAL_SOURCE_MISMATCH")

    for phase in ("safety_pre", "safety_post"):
        safety = bundle.get(phase)
        if safety is None:
            reason_codes.append("BUNDLE_SAFETY_EVIDENCE_MISSING")
            break
        if isinstance(safety, dict) and safety.get("passed") is False:
            reason_codes.append("BUNDLE_SAFETY_FAILED")
            break

    if bundle.get("broker_orders") or int(bundle.get("submissions_attempted") or 0) != 0:
        reason_codes.append("BUNDLE_EXECUTION_CONTAMINATION")

    kind = observation_kind(bundle)
    if kind == OBSERVATION_KIND_CATCHUP and not catchup_is_accepted(bundle):
        reason_codes.append("CATCH_UP_NOT_ACCEPTED")

    # Deduplicate while preserving order
    seen = set()
    uniq: List[str] = []
    for code in reason_codes:
        if code not in seen:
            seen.add(code)
            uniq.append(code)

    return {
        "ok": len(uniq) == 0,
        "reason_codes": uniq,
        "market_as_of": as_of.isoformat() if as_of else None,
        "required_completed_session": required_session.isoformat(),
        "observation_kind": kind,
        "freshness_status": (fresh.get("status") if isinstance(fresh, dict) else None),
        "universe_count": universe_n,
        "successfully_scanned": scanned_n,
        "catchup_accepted": catchup_is_accepted(bundle) if kind == OBSERVATION_KIND_CATCHUP else None,
        "acceptance_policy_id": PILOT_SOURCE_ACCEPTANCE_POLICY_ID,
    }


def select_current_session_pilot_bundle(
    *,
    now_utc: Optional[datetime] = None,
    evidence_dir: Path = EVIDENCE_DIR,
    sessions_dir: Path = SESSIONS_DIR,
    bundle_paths: Optional[Sequence[Path]] = None,
) -> Dict[str, Any]:
    """Select newest validated post-close bundle for the required completed session.

    Never returns an older-session bundle as current. Missing current →
    CURRENT_SESSION_BUNDLE_MISSING.
    """
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    required = required_completed_session(now)
    paths = list(bundle_paths) if bundle_paths is not None else discover_post_close_bundle_paths(
        evidence_dir=evidence_dir, sessions_dir=sessions_dir
    )

    inspected: List[Dict[str, Any]] = []
    matching_valid: List[Tuple[Tuple[str, str, str], Path, Dict[str, Any], Dict[str, Any]]] = []
    older_found: List[Dict[str, Any]] = []
    catchup_blocked: List[Dict[str, Any]] = []

    for path in paths:
        bundle = _load_json(path)
        if not bundle:
            inspected.append({"path": str(path), "reason_codes": ["BUNDLE_UNREADABLE"]})
            continue
        validation = validate_bundle_for_pilot_source(
            bundle, required_session=required, now_utc=now
        )
        row = {
            "path": str(path),
            "run_id": bundle.get("run_id"),
            "trading_day": bundle.get("trading_day"),
            "market_as_of": validation.get("market_as_of"),
            "observation_kind": validation.get("observation_kind"),
            "reason_codes": validation.get("reason_codes"),
            "ok": validation.get("ok"),
        }
        inspected.append(row)

        as_of = parse_market_as_of(validation.get("market_as_of"))
        if as_of is not None and as_of < required:
            older_found.append(row)
            continue
        if "CATCH_UP_NOT_ACCEPTED" in (validation.get("reason_codes") or []):
            catchup_blocked.append(row)
        if validation.get("ok"):
            matching_valid.append((_bundle_recency_key(bundle, path), path, bundle, validation))

    matching_valid.sort(key=lambda item: item[0], reverse=True)

    if matching_valid:
        _key, path, bundle, validation = matching_valid[0]
        return {
            "ok": True,
            "reason_code": "CURRENT_SESSION_BUNDLE_OK",
            "reason_codes": [],
            "required_completed_session": required.isoformat(),
            "bundle_path": str(path),
            "bundle": bundle,
            "validation": validation,
            "selection_method": "NEWEST_VALIDATED_MATCHING_COMPLETED_SESSION",
            "candidates_same_session": len(matching_valid),
            "older_bundles_ignored": older_found,
            "catchup_blocked": catchup_blocked,
            "inspected_count": len(inspected),
            "evaluated_at_utc": now.astimezone(timezone.utc).isoformat(),
            "acceptance_policy_id": PILOT_SOURCE_ACCEPTANCE_POLICY_ID,
            "note": (
                "Selected newest validated post-close bundle for the required "
                "completed US equity session. Older soak bundles are never "
                "silently promoted as current."
            ),
        }

    # Fail closed — do not return older bundle as current
    return {
        "ok": False,
        "reason_code": "CURRENT_SESSION_BUNDLE_MISSING",
        "reason_codes": ["CURRENT_SESSION_BUNDLE_MISSING"],
        "required_completed_session": required.isoformat(),
        "bundle_path": None,
        "bundle": None,
        "validation": None,
        "selection_method": "NEWEST_VALIDATED_MATCHING_COMPLETED_SESSION",
        "candidates_same_session": 0,
        "older_bundles_ignored": older_found,
        "catchup_blocked": catchup_blocked,
        "inspected_count": len(inspected),
        "inspected_sample": inspected[:20],
        "evaluated_at_utc": now.astimezone(timezone.utc).isoformat(),
        "acceptance_policy_id": PILOT_SOURCE_ACCEPTANCE_POLICY_ID,
        "note": (
            "No validated current-session post-close bundle found. "
            "Historical soak evidence was left unchanged and was not used as current."
        ),
    }


def annotate_operator_catchup_bundle(
    *,
    evidence_dir: Path,
    bundle_path: Optional[Path] = None,
    now_utc: Optional[datetime] = None,
    authorized_by: str = "operator",
) -> Dict[str, Any]:
    """Tag a newly written catch-up bundle. Never modifies other evidence dirs."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    targets: List[Path] = []
    primary = evidence_dir / "session_bundle.json"
    if primary.exists():
        targets.append(primary)
    if bundle_path and Path(bundle_path).exists():
        bp = Path(bundle_path)
        if bp not in targets:
            targets.append(bp)

    annotated: List[str] = []
    payload_meta = {
        "observation_kind": OBSERVATION_KIND_CATCHUP,
        "operator_catchup": True,
        "pilot_source_accepted": False,
        "pilot_source_acceptance_policy": PILOT_SOURCE_ACCEPTANCE_POLICY_ID,
        "pilot_source": {
            "observation_kind": OBSERVATION_KIND_CATCHUP,
            "operator_catchup": True,
            "accepted": False,
            "acceptance_status": "NOT_ACCEPTED",
            "acceptance_policy_id": PILOT_SOURCE_ACCEPTANCE_POLICY_ID,
            "authorized_by": authorized_by,
            "annotated_at_utc": now.astimezone(timezone.utc).isoformat(),
            "soak_credit": False,
            "auto_promote_to_pilot": False,
            "note": (
                "Operator catch-up evidence only. Not soak-eligible and not "
                "pilot-source-eligible until a future documented acceptance "
                "policy is implemented."
            ),
        },
        "diagnostic_force_run": True,
        "counts_toward_soak": False,
    }

    for path in targets:
        data = _load_json(path)
        if not data:
            continue
        data.update(payload_meta)
        path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
        annotated.append(str(path))

    return {
        "annotated_paths": annotated,
        "pilot_source_accepted": False,
        "observation_kind": OBSERVATION_KIND_CATCHUP,
        "acceptance_policy_id": PILOT_SOURCE_ACCEPTANCE_POLICY_ID,
    }
