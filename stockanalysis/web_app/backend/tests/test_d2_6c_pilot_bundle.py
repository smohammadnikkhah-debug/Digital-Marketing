"""Stage D2.6C — session-aware pilot bundle selection + catch-up policy tests."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app.config import V40_SIGNAL_SOURCE, V40_STRATEGY_VERSION
from app.services.paper_pilot_bundle import (
    OBSERVATION_KIND_CATCHUP,
    PILOT_SOURCE_ACCEPTANCE_POLICY_ID,
    annotate_operator_catchup_bundle,
    select_current_session_pilot_bundle,
    validate_bundle_for_pilot_source,
)
from app.services.paper_pilot_gate import (
    build_order_preview,
    run_d2_6_readiness,
    select_pilot_candidate,
    size_whole_share_limit,
)
from app.services.paper_pilot_safety import evaluate_candidate_execution_safety
from app.services.pilot_catchup_refresh import (
    describe_catchup_prerequisites,
    run_operator_catchup_post_close,
)

NY = ZoneInfo("America/New_York")


def _ny_as_utc(year, month, day, hour, minute=0):
    return datetime(year, month, day, hour, minute, tzinfo=NY).astimezone(timezone.utc)


def _valid_bundle(
    *,
    trading_day: str,
    run_id: str = "d2_4l_test",
    catchup: bool = False,
    incomplete: bool = False,
    freshness_status: str = "FRESH",
    universe: int = 10,
    scanned: int = 10,
    scan_completed_at_max: str = "2026-11-05T21:40:00Z",
) -> dict:
    signals = [
        {
            "ticker": "AAPL",
            "signal": "BUY CANDIDATE",
            "market_as_of_date": trading_day,
            "data_freshness": "FRESH",
            "close": 180.0,
            "atr14": 2.0,
            "ma50": 170.0,
            "ma250": 150.0,
            "roc20_pct": 4.0,
            "entry_rule": "CLOSE_GT_MA50",
            "exit_rule": "MA250_3CLOSE",
            "strategy_version": V40_STRATEGY_VERSION,
            "signal_source": V40_SIGNAL_SOURCE,
            "sector": "Technology",
            "industry": "Consumer Electronics",
            "name": "Apple",
        }
    ]
    bundle = {
        "stage": "D2.4L",
        "mode": "post_close",
        "trading_day": trading_day,
        "run_id": run_id,
        "strategy_version": V40_STRATEGY_VERSION,
        "signal_source": V40_SIGNAL_SOURCE,
        "freshness": {
            "status": freshness_status,
            "expected_session": trading_day,
            "fabricated_freshness": False,
            "scan_completed_at_max": scan_completed_at_max,
            "as_of_distribution": {trading_day: scanned},
        },
        "safety_pre": {"passed": True},
        "safety_post": {"passed": True},
        "scan_summary": {
            "universe_count": 0 if incomplete else universe,
            "successfully_scanned": 0 if incomplete else scanned,
            "partial_universe": False,
        },
        "buy_candidates": [
            {
                "ticker": "AAPL",
                "policy": "ALLOWED",
                "entry_rule": "CLOSE_GT_MA50",
                "signal_price": 180.0,
            }
        ],
        "signals": [] if incomplete else signals,
        "broker_orders": False,
        "submissions_attempted": 0,
    }
    if catchup:
        bundle["observation_kind"] = OBSERVATION_KIND_CATCHUP
        bundle["operator_catchup"] = True
        bundle["pilot_source_accepted"] = False
        bundle["pilot_source_acceptance_policy"] = PILOT_SOURCE_ACCEPTANCE_POLICY_ID
        bundle["diagnostic_force_run"] = True
    return bundle


def _write_bundle(tmp_path: Path, bundle: dict, dirname: str) -> Path:
    d = tmp_path / dirname
    d.mkdir(parents=True, exist_ok=True)
    path = d / "session_bundle.json"
    path.write_text(json.dumps(bundle, indent=2), encoding="utf-8")
    return path


def _complete_soak_ledger() -> dict:
    return {
        "soak_complete": True,
        "target_completed_pairs": 3,
        "completed_pair_ids": ["a", "b", "c"],
        "sessions": [],
    }


# ---------------------------------------------------------------------------
# Phase 1 — session-aware selection
# ---------------------------------------------------------------------------


def test_valid_current_session_bundle_selected(tmp_path):
    now = _ny_as_utc(2026, 11, 6, 10, 30)  # REGULAR → required = 2026-11-05
    current = _valid_bundle(trading_day="2026-11-05", run_id="d2_4l_20261105T214000Z")
    older = _valid_bundle(trading_day="2026-11-04", run_id="d2_4l_20261104T214000Z")
    p_cur = _write_bundle(tmp_path, current, "d2_4l_20261105T214000Z")
    _write_bundle(tmp_path, older, "d2_4l_20261104T214000Z")

    out = select_current_session_pilot_bundle(
        now_utc=now, evidence_dir=tmp_path, sessions_dir=tmp_path / "none"
    )
    assert out["ok"] is True
    assert out["reason_code"] == "CURRENT_SESSION_BUNDLE_OK"
    assert out["required_completed_session"] == "2026-11-05"
    assert Path(out["bundle_path"]) == p_cur
    assert out["older_bundles_ignored"]


def test_old_bundle_rejected_as_current(tmp_path):
    now = _ny_as_utc(2026, 11, 6, 10, 30)
    older = _valid_bundle(trading_day="2026-11-04", run_id="d2_4l_20261104T214000Z")
    _write_bundle(tmp_path, older, "d2_4l_20261104T214000Z")

    out = select_current_session_pilot_bundle(
        now_utc=now, evidence_dir=tmp_path, sessions_dir=tmp_path / "none"
    )
    assert out["ok"] is False
    assert out["reason_code"] == "CURRENT_SESSION_BUNDLE_MISSING"
    assert out["bundle"] is None
    assert any(r.get("market_as_of") == "2026-11-04" for r in out["older_bundles_ignored"])


def test_missing_current_session_bundle_no_go(monkeypatch, tmp_path):
    monkeypatch.setattr("app.services.paper_pilot_gate.IBKR_EMERGENCY_STOP", True)
    monkeypatch.setattr("app.services.paper_pilot_gate.TRADING_EXECUTION_ENABLED", False)
    monkeypatch.setattr("app.services.paper_pilot_gate.ALPACA_EXECUTION_ENABLED", False)
    monkeypatch.setattr("app.services.paper_pilot_gate.IBKR_EXECUTION_ENABLED", False)
    monkeypatch.setattr("app.services.paper_pilot_gate.LIVE_TRADING_ENABLED", False)
    monkeypatch.setattr("app.services.paper_pilot_gate.STAGE_APPROVAL_ENABLED", False)
    monkeypatch.setattr("app.services.paper_pilot_gate.STAGE_SUBMISSION_ENABLED", False)
    monkeypatch.setattr("app.services.observation_safety.IBKR_EMERGENCY_STOP", True)
    monkeypatch.setattr("app.services.observation_safety.TRADING_EXECUTION_ENABLED", False)
    monkeypatch.setattr("app.services.observation_safety.ALPACA_EXECUTION_ENABLED", False)
    monkeypatch.setattr("app.services.observation_safety.IBKR_EXECUTION_ENABLED", False)
    monkeypatch.setattr("app.services.observation_safety.LIVE_TRADING_ENABLED", False)
    monkeypatch.setattr("app.services.observation_safety.STAGE_APPROVAL_ENABLED", False)
    monkeypatch.setattr("app.services.observation_safety.STAGE_SUBMISSION_ENABLED", False)

    now = _ny_as_utc(2026, 11, 6, 10, 30)
    older = _valid_bundle(trading_day="2026-11-04", run_id="old")
    _write_bundle(tmp_path, older, "old")

    sel_meta = select_current_session_pilot_bundle(
        now_utc=now, evidence_dir=tmp_path, sessions_dir=tmp_path / "none"
    )
    selection = {
        "selected": False,
        "reason_code": "CURRENT_SESSION_BUNDLE_MISSING",
        "reason_codes": ["CURRENT_SESSION_BUNDLE_MISSING"],
        "bundle_selection": sel_meta,
        "required_completed_session": "2026-11-05",
    }
    result = run_d2_6_readiness(
        write_evidence=False,
        now_utc=now,
        selection=selection,
        soak_ledger=_complete_soak_ledger(),
    )
    assert result["recommendation"] == "NO-GO"
    assert "CURRENT_SESSION_BUNDLE_MISSING" in result["blockers"]
    assert result["execution_attempted"] is False
    assert result["submissions_attempted"] == 0


def test_multiple_same_session_picks_newest(tmp_path):
    now = _ny_as_utc(2026, 11, 6, 10, 30)
    older = _valid_bundle(
        trading_day="2026-11-05",
        run_id="d2_4l_20261105T210000Z",
        scan_completed_at_max="2026-11-05T21:00:00Z",
    )
    newer = _valid_bundle(
        trading_day="2026-11-05",
        run_id="d2_4l_20261105T220000Z",
        scan_completed_at_max="2026-11-05T22:00:00Z",
    )
    _write_bundle(tmp_path, older, "d2_4l_20261105T210000Z")
    p_new = _write_bundle(tmp_path, newer, "d2_4l_20261105T220000Z")

    out = select_current_session_pilot_bundle(
        now_utc=now, evidence_dir=tmp_path, sessions_dir=tmp_path / "none"
    )
    assert out["ok"] is True
    assert Path(out["bundle_path"]) == p_new
    assert out["candidates_same_session"] == 2


def test_invalid_or_incomplete_bundle_rejected(tmp_path):
    now = _ny_as_utc(2026, 11, 6, 10, 30)
    bad = _valid_bundle(trading_day="2026-11-05", incomplete=True, run_id="bad")
    _write_bundle(tmp_path, bad, "bad")
    out = select_current_session_pilot_bundle(
        now_utc=now, evidence_dir=tmp_path, sessions_dir=tmp_path / "none"
    )
    assert out["ok"] is False
    assert out["reason_code"] == "CURRENT_SESSION_BUNDLE_MISSING"

    v = validate_bundle_for_pilot_source(
        bad, required_session=date(2026, 11, 5), now_utc=now
    )
    assert v["ok"] is False
    assert "BUNDLE_INCOMPLETE" in v["reason_codes"] or "BUNDLE_SIGNALS_MISSING" in v["reason_codes"]


def test_weekend_and_holiday_required_session(tmp_path):
    # Saturday 2026-11-07 → last completed Friday 2026-11-06
    sat = _ny_as_utc(2026, 11, 7, 11, 0)
    fri = _valid_bundle(trading_day="2026-11-06", run_id="fri")
    _write_bundle(tmp_path, fri, "fri")
    out = select_current_session_pilot_bundle(
        now_utc=sat, evidence_dir=tmp_path, sessions_dir=tmp_path / "none"
    )
    assert out["required_completed_session"] == "2026-11-06"
    assert out["ok"] is True

    # Thanksgiving 2026-11-26 → prior open session Wed 2026-11-25
    thx = _ny_as_utc(2026, 11, 26, 11, 0)
    empty = select_current_session_pilot_bundle(
        now_utc=thx, evidence_dir=tmp_path, sessions_dir=tmp_path / "none"
    )
    assert empty["required_completed_session"] == "2026-11-25"
    assert empty["ok"] is False


def test_early_close_required_session_after_close(tmp_path):
    # Black Friday 2026-11-27 early close 13:00 ET; after close last_completed = that day
    after = _ny_as_utc(2026, 11, 27, 14, 0)
    bf = _valid_bundle(trading_day="2026-11-27", run_id="bf")
    _write_bundle(tmp_path, bf, "bf")
    out = select_current_session_pilot_bundle(
        now_utc=after, evidence_dir=tmp_path, sessions_dir=tmp_path / "none"
    )
    assert out["required_completed_session"] == "2026-11-27"
    assert out["ok"] is True


def test_previous_session_signal_carry_forward_window(tmp_path):
    # During REGULAR on Nov 6, required completed session is Nov 5 (carry-forward source)
    now = _ny_as_utc(2026, 11, 6, 10, 30)
    b = _valid_bundle(trading_day="2026-11-05", run_id="pc")
    _write_bundle(tmp_path, b, "pc")
    out = select_current_session_pilot_bundle(
        now_utc=now, evidence_dir=tmp_path, sessions_dir=tmp_path / "none"
    )
    assert out["ok"] is True
    assert out["required_completed_session"] == "2026-11-05"
    assert out["bundle"]["trading_day"] == "2026-11-05"


# ---------------------------------------------------------------------------
# Phase 2 — catch-up policy
# ---------------------------------------------------------------------------


def test_catchup_not_accepted_without_explicit_policy(tmp_path):
    now = _ny_as_utc(2026, 11, 6, 10, 30)
    catch = _valid_bundle(trading_day="2026-11-05", run_id="catch", catchup=True)
    _write_bundle(tmp_path, catch, "catch")
    out = select_current_session_pilot_bundle(
        now_utc=now, evidence_dir=tmp_path, sessions_dir=tmp_path / "none"
    )
    assert out["ok"] is False
    assert out["reason_code"] == "CURRENT_SESSION_BUNDLE_MISSING"
    assert out["catchup_blocked"]
    assert "CATCH_UP_NOT_ACCEPTED" in (out["catchup_blocked"][0].get("reason_codes") or [])


def test_catchup_dry_run_does_not_scan_or_submit():
    out = run_operator_catchup_post_close(authorize_live_scan=False)
    assert out["status"] == "DRY_RUN_NO_SCAN"
    assert out["broker_orders"] is False
    assert out["execution_attempted"] is False
    assert out["pilot_source_accepted"] is False
    assert out["counts_toward_soak"] is False
    desc = describe_catchup_prerequisites()
    assert desc["pilot_promotion"] == "DISABLED_UNTIL_FUTURE_POLICY"


def test_catchup_authorize_path_tags_bundle_not_soak(tmp_path, monkeypatch):
    evidence = tmp_path / "d2_4l_catchup"
    evidence.mkdir()
    bundle = _valid_bundle(trading_day="2026-11-05", run_id="catch_live")
    (evidence / "session_bundle.json").write_text(json.dumps(bundle), encoding="utf-8")
    sessions_copy = tmp_path / "catch_live_post_close.json"
    sessions_copy.write_text(json.dumps(bundle), encoding="utf-8")

    class FakeSoak:
        def run_post_close_session(self, **kwargs):
            assert kwargs.get("count_toward_soak") is False
            assert kwargs.get("force_run") is True
            return {
                "run_id": "catch_live",
                "trading_day_et": "2026-11-05",
                "eligible": False,
                "counts_toward_pair": False,
                "diagnostic_force_run": True,
                "eligibility_reason_code": "DIAGNOSTIC_FORCE_RUN_INELIGIBLE",
                "freshness": {"status": "FRESH"},
                "evidence_dir": str(evidence),
                "bundle_path": str(sessions_copy),
                "universe_count": 10,
                "successfully_scanned": 10,
            }

    monkeypatch.setattr(
        "app.services.observation_safety.IBKR_EMERGENCY_STOP", True
    )
    monkeypatch.setattr(
        "app.services.observation_safety.TRADING_EXECUTION_ENABLED", False
    )
    monkeypatch.setattr(
        "app.services.observation_safety.ALPACA_EXECUTION_ENABLED", False
    )
    monkeypatch.setattr(
        "app.services.observation_safety.IBKR_EXECUTION_ENABLED", False
    )
    monkeypatch.setattr(
        "app.services.observation_safety.LIVE_TRADING_ENABLED", False
    )
    monkeypatch.setattr(
        "app.services.observation_safety.STAGE_APPROVAL_ENABLED", False
    )
    monkeypatch.setattr(
        "app.services.observation_safety.STAGE_SUBMISSION_ENABLED", False
    )

    out = run_operator_catchup_post_close(
        authorize_live_scan=True,
        soak=FakeSoak(),
        now_utc=_ny_as_utc(2026, 11, 6, 10, 30),
    )
    assert out["status"] == "COMPLETED_CATCHUP_NOT_PILOT_ELIGIBLE"
    assert out["pilot_source_accepted"] is False
    tagged = json.loads((evidence / "session_bundle.json").read_text(encoding="utf-8"))
    assert tagged["observation_kind"] == OBSERVATION_KIND_CATCHUP
    assert tagged["pilot_source_accepted"] is False
    assert tagged["counts_toward_soak"] is False


def test_annotate_does_not_touch_other_evidence(tmp_path):
    keep = tmp_path / "historical"
    keep.mkdir()
    hist = _valid_bundle(trading_day="2026-11-04", run_id="hist")
    hist_path = keep / "session_bundle.json"
    hist_path.write_text(json.dumps(hist), encoding="utf-8")
    before = hist_path.read_text(encoding="utf-8")

    new = tmp_path / "new"
    new.mkdir()
    (new / "session_bundle.json").write_text(
        json.dumps(_valid_bundle(trading_day="2026-11-05", run_id="new")),
        encoding="utf-8",
    )
    annotate_operator_catchup_bundle(evidence_dir=new)
    assert hist_path.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# Phase 3 — D2.6A integration still holds
# ---------------------------------------------------------------------------


def test_fresh_quote_conditional_go_with_current_bundle(monkeypatch):
    for mod in ("app.services.paper_pilot_gate", "app.services.observation_safety"):
        monkeypatch.setattr(f"{mod}.IBKR_EMERGENCY_STOP", True)
        monkeypatch.setattr(f"{mod}.TRADING_EXECUTION_ENABLED", False)
        monkeypatch.setattr(f"{mod}.ALPACA_EXECUTION_ENABLED", False)
        monkeypatch.setattr(f"{mod}.IBKR_EXECUTION_ENABLED", False)
        monkeypatch.setattr(f"{mod}.LIVE_TRADING_ENABLED", False)
        monkeypatch.setattr(f"{mod}.STAGE_APPROVAL_ENABLED", False)
        monkeypatch.setattr(f"{mod}.STAGE_SUBMISSION_ENABLED", False)

    now = _ny_as_utc(2026, 11, 6, 10, 30)
    ts = datetime.fromtimestamp(now.timestamp() - 3, tz=timezone.utc).isoformat()
    quote = {
        "bid": 149.50,
        "ask": 150.00,
        "quote_timestamp": ts,
        "source": "alpaca_iex",
    }
    cand = {
        "ticker": "AAPL",
        "scan_rank": 1,
        "policy": "ALLOWED",
        "entry_rule": "CLOSE_GT_MA50",
        "exit_rule": "MA250_3CLOSE",
        "signal_close": 180.0,
        "atr14": 2.0,
        "ma50": 170.0,
        "ma250": 150.0,
        "roc20_pct": 4.0,
        "market_as_of_date": "2026-11-05",
        "data_freshness": "FRESH",
        "strategy_version": V40_STRATEGY_VERSION,
        "signal_source": V40_SIGNAL_SOURCE,
    }
    safety = evaluate_candidate_execution_safety(
        quote=quote, candidate=cand, now_utc=now
    )
    assert safety["ok"] is True
    sizing = size_whole_share_limit(ask=150.0, max_order_notional_usd=500.0, cash=100_000.0)
    selection = {
        "selected": True,
        "reason_code": "OK",
        "trading_day": "2026-11-05",
        "bundle_selection": {
            "ok": True,
            "reason_code": "CURRENT_SESSION_BUNDLE_OK",
            "required_completed_session": "2026-11-05",
        },
        "candidate": cand,
        "live_quote": quote,
        "sizing": sizing,
        "execution_safety": safety,
    }
    preview = build_order_preview(selection, now_utc=now)
    assert preview["preview_ready"] is True
    result = run_d2_6_readiness(
        write_evidence=False,
        now_utc=now,
        selection=selection,
        soak_ledger=_complete_soak_ledger(),
    )
    assert result["recommendation"] == "CONDITIONAL GO"
    assert result["execution_attempted"] is False
    assert result["submissions_attempted"] == 0


def test_stale_or_wide_quote_no_go(monkeypatch):
    for mod in ("app.services.paper_pilot_gate", "app.services.observation_safety"):
        monkeypatch.setattr(f"{mod}.IBKR_EMERGENCY_STOP", True)
        monkeypatch.setattr(f"{mod}.TRADING_EXECUTION_ENABLED", False)
        monkeypatch.setattr(f"{mod}.ALPACA_EXECUTION_ENABLED", False)
        monkeypatch.setattr(f"{mod}.IBKR_EXECUTION_ENABLED", False)
        monkeypatch.setattr(f"{mod}.LIVE_TRADING_ENABLED", False)
        monkeypatch.setattr(f"{mod}.STAGE_APPROVAL_ENABLED", False)
        monkeypatch.setattr(f"{mod}.STAGE_SUBMISSION_ENABLED", False)

    now = _ny_as_utc(2026, 11, 6, 10, 30)
    quote = {"bid": 149.19, "ask": 164.75, "quote_timestamp": None, "source": "alpaca_iex"}
    cand = {
        "ticker": "QCOM",
        "market_as_of_date": "2026-11-05",
        "data_freshness": "FRESH",
        "strategy_version": V40_STRATEGY_VERSION,
        "signal_source": V40_SIGNAL_SOURCE,
        "entry_rule": "X",
        "exit_rule": "Y",
        "signal_close": 150.0,
        "atr14": 2.0,
    }
    safety = evaluate_candidate_execution_safety(
        quote=quote, candidate=cand, now_utc=now
    )
    selection = {
        "selected": True,
        "reason_code": "RESEARCH_ONLY_SAFETY_BLOCKED",
        "trading_day": "2026-11-05",
        "candidate": cand,
        "live_quote": quote,
        "sizing": {"qty": 3, "limit_price": 164.75, "notional": 494.25},
        "execution_safety": safety,
        "bundle_selection": {"ok": True, "required_completed_session": "2026-11-05"},
    }
    result = run_d2_6_readiness(
        write_evidence=False,
        now_utc=now,
        selection=selection,
        soak_ledger=_complete_soak_ledger(),
    )
    assert result["recommendation"] == "NO-GO"
    assert result["order_preview"]["preview_ready"] is False
    assert "QUOTE_TIMESTAMP_MISSING" in result["safety_reason_codes"]
    assert "QUOTE_SPREAD_TOO_WIDE" in result["safety_reason_codes"]


def test_execution_guards_remain_disabled():
    import sys

    dm_root = Path(__file__).resolve().parents[4]
    if str(dm_root) not in sys.path:
        sys.path.insert(0, str(dm_root))
    from alpaca_adapter.alpaca_paper_adapter import NON_EXECUTING_BUILD_GUARD
    from app.config import (
        ALPACA_EXECUTION_ENABLED,
        IBKR_EMERGENCY_STOP,
        LIVE_TRADING_ENABLED,
        TRADING_EXECUTION_ENABLED,
    )
    from app.services.order_proposal_engine import STAGE_APPROVAL_ENABLED, STAGE_SUBMISSION_ENABLED

    assert NON_EXECUTING_BUILD_GUARD is True
    assert ALPACA_EXECUTION_ENABLED is False
    assert TRADING_EXECUTION_ENABLED is False
    assert LIVE_TRADING_ENABLED is False
    assert STAGE_APPROVAL_ENABLED is False
    assert STAGE_SUBMISSION_ENABLED is False
    assert IBKR_EMERGENCY_STOP is True


def test_select_pilot_candidate_uses_session_aware_bundle(tmp_path, monkeypatch):
    now = _ny_as_utc(2026, 11, 6, 10, 30)
    current = _valid_bundle(trading_day="2026-11-05", run_id="cur")
    older = _valid_bundle(trading_day="2026-11-04", run_id="old")
    _write_bundle(tmp_path, current, "cur")
    _write_bundle(tmp_path, older, "old")

    monkeypatch.setattr(
        "app.services.paper_pilot_gate.select_current_session_pilot_bundle",
        lambda **kwargs: select_current_session_pilot_bundle(
            now_utc=now, evidence_dir=tmp_path, sessions_dir=tmp_path / "none"
        ),
    )

    class FakeClient:
        def get_account_snapshot(self):
            from types import SimpleNamespace

            return SimpleNamespace(cash=100_000.0, account_id="PAPER1234")

        def get_quotes(self, symbols):
            ts = datetime.fromtimestamp(now.timestamp() - 2, tz=timezone.utc).isoformat()
            return {
                symbols[0]: {
                    "bid": 149.5,
                    "ask": 150.0,
                    "quote_timestamp": ts,
                    "source": "alpaca_iex",
                    "is_two_sided": True,
                    "meets_30s_freshness": True,
                }
            }

    monkeypatch.setattr(
        "app.services.user_policy_eligibility.classify_user_policy",
        lambda **kwargs: {"user_policy_status": "ALLOWED", "reason_codes": []},
    )

    out = select_pilot_candidate(client=FakeClient(), now_utc=now)
    assert out.get("bundle_selection", {}).get("required_completed_session") == "2026-11-05"
    assert out.get("trading_day") == "2026-11-05" or out.get("reason_code") in (
        "OK",
        "SELECTED_SESSION_BLOCKED",
        "RESEARCH_ONLY_SAFETY_BLOCKED",
    )
