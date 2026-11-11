"""Stage D2.6C — operator-controlled catch-up post-close refresh (manual only).

Generates a new observation evidence directory using the existing V4.0 scanner.
Never submits broker orders, never flips execution flags, never earns soak credit,
and never auto-promotes the result to pilot source eligibility.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional

from app.services.multi_session_soak import MultiSessionSoak
from app.services.observation_safety import assert_observation_safety
from app.services.paper_pilot_bundle import (
    PILOT_SOURCE_ACCEPTANCE_POLICY_ID,
    annotate_operator_catchup_bundle,
    required_completed_session,
)
from app.services.us_session_freshness import last_completed_us_equity_session


def describe_catchup_prerequisites() -> Dict[str, Any]:
    return {
        "command": "python -u scratch/run_d2_6c_pilot_catchup.py run --authorize-live-scan",
        "prerequisites": [
            "Execution flags remain disabled (ALPACA/TRADING/LIVE/STAGE)",
            "IBKR_EMERGENCY_STOP remains True",
            "Windows Task Scheduler / DigitalOcean cron stay disabled",
            "Yahoo/price cache available for full-universe V4.0 scan",
            "Operator explicitly passes --authorize-live-scan (no unattended trigger)",
            "Expect multi-minute full-universe runtime",
        ],
        "effects": [
            "Creates a NEW evidence directory + session_bundle.json",
            "Does not overwrite historical soak evidence",
            "Does not count toward soak credit",
            "Does not auto-promote to pilot source (CATCH_UP_NOT_ACCEPTED)",
            "Does not submit or approve broker orders",
        ],
        "acceptance_policy_id": PILOT_SOURCE_ACCEPTANCE_POLICY_ID,
        "pilot_promotion": "DISABLED_UNTIL_FUTURE_POLICY",
    }


def run_operator_catchup_post_close(
    *,
    authorize_live_scan: bool = False,
    now_utc: Optional[datetime] = None,
    refresh_prices: bool = True,
    resume: bool = False,
    soak: Optional[MultiSessionSoak] = None,
) -> Dict[str, Any]:
    """Run (or dry-describe) an operator catch-up post-close observation.

    authorize_live_scan=False → no market scan; returns prerequisites only.
    """
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    safety = assert_observation_safety(phase="d2_6c_catchup_pre", submissions_attempted=0)
    required = required_completed_session(now)
    last_completed = last_completed_us_equity_session(now)

    base = {
        "stage": "D2.6C",
        "mode": "operator_catchup_post_close",
        "observation_kind": "OPERATOR_CATCH_UP",
        "authorize_live_scan": bool(authorize_live_scan),
        "required_completed_session": required.isoformat(),
        "last_completed_us_equity_session": last_completed.isoformat(),
        "counts_toward_soak": False,
        "pilot_source_accepted": False,
        "acceptance_policy_id": PILOT_SOURCE_ACCEPTANCE_POLICY_ID,
        "auto_promote_to_pilot": False,
        "broker_orders": False,
        "submissions_attempted": 0,
        "execution_attempted": False,
        "safety": safety,
        "prerequisites": describe_catchup_prerequisites(),
        "evaluated_at_utc": now.astimezone(timezone.utc).isoformat(),
    }

    if not safety.get("passed"):
        return {
            **base,
            "status": "ABORTED_SAFETY",
            "reason_code": "OBSERVATION_SAFETY_FAILED",
            "note": "Catch-up refused — execution safeguards failed.",
        }

    if not authorize_live_scan:
        return {
            **base,
            "status": "DRY_RUN_NO_SCAN",
            "reason_code": "LIVE_SCAN_NOT_AUTHORIZED",
            "note": (
                "No market refresh performed. Re-run with --authorize-live-scan "
                "only when an operator intentionally requests a catch-up scan."
            ),
        }

    runner = soak or MultiSessionSoak()
    # Outside the scheduled window force_run allows the scan; soak credit stays off.
    result = runner.run_post_close_session(
        now_utc=now,
        refresh_prices=refresh_prices,
        force_run=True,
        resume=resume,
        count_toward_soak=False,
        tickers=None,
    )

    evidence_dir = Path(result.get("evidence_dir") or "")
    bundle_path = result.get("bundle_path")
    annotation = {"annotated_paths": []}
    if evidence_dir.exists():
        annotation = annotate_operator_catchup_bundle(
            evidence_dir=evidence_dir,
            bundle_path=Path(bundle_path) if bundle_path else None,
            now_utc=now,
            authorized_by="operator_cli",
        )

    return {
        **base,
        "status": "COMPLETED_CATCHUP_NOT_PILOT_ELIGIBLE",
        "reason_code": "CATCH_UP_RECORDED_NOT_ACCEPTED",
        "soak_result": {
            "run_id": result.get("run_id"),
            "trading_day_et": result.get("trading_day_et"),
            "eligible": result.get("eligible"),
            "counts_toward_pair": result.get("counts_toward_pair"),
            "diagnostic_force_run": result.get("diagnostic_force_run"),
            "eligibility_reason_code": result.get("eligibility_reason_code"),
            "freshness": (result.get("freshness") or {}).get("status"),
            "evidence_dir": result.get("evidence_dir"),
            "bundle_path": result.get("bundle_path"),
            "universe_count": result.get("universe_count"),
            "successfully_scanned": result.get("successfully_scanned"),
        },
        "annotation": annotation,
        "note": (
            "Catch-up evidence written to a new directory. Historical soak "
            "evidence was not overwritten. Bundle is NOT accepted as pilot "
            "source under D2_6C_NO_AUTO_CATCHUP_PROMOTION."
        ),
    }
