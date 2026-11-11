"""D2.7B-1 — Alpaca broker-sourced risk snapshot and fail-closed risk checks.

Uses mocks/fixtures only. Never submits broker orders or enables execution flags.
"""
from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_STOCKANALYSIS_ROOT = _BACKEND_DIR.parent.parent
_DM_ROOT = _STOCKANALYSIS_ROOT.parent
for _p in (_DM_ROOT, _STOCKANALYSIS_ROOT, _BACKEND_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("STOCKANALYSIS_ADMIN_KEY", "test_admin_key_2026")
os.environ.setdefault("IBKR_INGESTION_KEY", "test_gateway_ibkr_ingest_key_2026")
os.environ.setdefault("IBKR_EXECUTION_KEY", "test_execution_key_2026")
os.environ.setdefault("IBKR_PAPER_ENABLED", "true")
os.environ.setdefault("IBKR_EMERGENCY_STOP", "true")
os.environ.setdefault("IBKR_EXECUTION_ENABLED", "false")
os.environ.setdefault("ALPACA_EXECUTION_ENABLED", "false")
os.environ.setdefault("LIVE_TRADING_ENABLED", "false")

from app.database import Base, SessionLocal, engine
from app.models import PaperOrder, PaperOrderEvent, PaperExecutionClaim, SystemSetting
from app.services.alpaca_risk_snapshot import (
    build_alpaca_risk_snapshot_from_payload,
    fetch_alpaca_risk_snapshot,
)
from app.services.order_execution_service import (
    PaperOrderProposal,
    order_execution_service,
)
from app.services.user_policy_eligibility import assert_user_policy_order_permitted

# Explicit USER_POLICY ALLOWED fixture
SYMBOL = "PYPL"
ALPACA_ACCOUNT = "PA12345678"


def _fresh_quote(now: datetime, *, bid: float = 59.40, ask: float = 59.45) -> dict:
    return {
        "source": "ALPACA_IEX",
        "symbol": SYMBOL,
        "bid": bid,
        "ask": ask,
        "quote_timestamp": now.isoformat(),
        "received_at": now.isoformat(),
        "is_delayed": False,
        "is_synthetic": False,
    }


def _valid_snapshot(
    *,
    now: datetime,
    cash: float = 100000.0,
    positions=None,
    open_orders=None,
    age_seconds: float = 1.0,
    trading_url: str = "https://paper-api.alpaca.markets",
    env: str = "paper",
    trading_blocked: bool = False,
) -> dict:
    retrieved = now - timedelta(seconds=age_seconds)
    summary = {
        "broker": "alpaca",
        "account_type": "PAPER",
        "status": "ACTIVE",
        "currency": "USD",
        "cash": cash,
        "equity": cash,
        "cash_available_for_risk": cash,
        "non_margin_buying_power": cash,
        "buying_power_leveraged": cash * 4,
        "trading_blocked": trading_blocked,
        "account_blocked": False,
        "transfers_blocked": False,
        "retrieved_at": retrieved.isoformat(),
    }
    return build_alpaca_risk_snapshot_from_payload(
        summary=summary,
        account_id=ALPACA_ACCOUNT,
        positions=list(positions or []),
        open_orders=list(open_orders or []),
        trading_url=trading_url,
        env=env,
        retrieved_at=retrieved,
        now_utc=now,
    )


class TestAlpacaRiskSnapshotBuilder(unittest.TestCase):
    def test_valid_paper_snapshot(self):
        now = datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc)
        snap = _valid_snapshot(now=now)
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["cash"], 100000.0)
        self.assertEqual(snap["env"], "paper")
        self.assertFalse(snap["is_stale"])
        self.assertEqual(snap["connection_state"], "CONNECTED")

    def test_missing_cash_fails_closed(self):
        now = datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc)
        summary = {
            "account_type": "PAPER",
            "retrieved_at": now.isoformat(),
            # cash intentionally omitted
        }
        snap = build_alpaca_risk_snapshot_from_payload(
            summary=summary,
            account_id=ALPACA_ACCOUNT,
            positions=[],
            open_orders=[],
            trading_url="https://paper-api.alpaca.markets",
            env="paper",
            retrieved_at=now,
            now_utc=now,
        )
        self.assertFalse(snap["ok"])
        self.assertIn("CASH_UNAVAILABLE", snap["reason_codes"])

    def test_stale_snapshot_fails_closed(self):
        now = datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc)
        snap = _valid_snapshot(now=now, age_seconds=45.0)
        self.assertFalse(snap["ok"])
        self.assertIn("SNAPSHOT_STALE", snap["reason_codes"])
        self.assertTrue(snap["is_stale"])

    def test_live_endpoint_rejected(self):
        now = datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc)
        snap = _valid_snapshot(
            now=now,
            trading_url="https://api.alpaca.markets",
            env="paper",
        )
        self.assertFalse(snap["ok"])
        self.assertIn("LIVE_ENDPOINT_FORBIDDEN", snap["reason_codes"])

    def test_broker_api_failure_fails_closed(self):
        def boom():
            raise RuntimeError("network down")

        snap = fetch_alpaca_risk_snapshot(adapter_factory=boom)
        self.assertFalse(snap["ok"])
        self.assertTrue(
            any(str(c).startswith("BROKER_API_FAILURE") for c in snap["reason_codes"])
        )
        self.assertIsNone(snap.get("cash"))

    def test_none_positions_marked_unavailable(self):
        now = datetime(2026, 11, 6, 15, 0, tzinfo=timezone.utc)
        summary = {
            "account_type": "PAPER",
            "cash": 1000.0,
            "cash_available_for_risk": 1000.0,
            "retrieved_at": now.isoformat(),
        }
        snap = build_alpaca_risk_snapshot_from_payload(
            summary=summary,
            account_id=ALPACA_ACCOUNT,
            positions=None,  # type: ignore[arg-type]
            open_orders=[],
            trading_url="https://paper-api.alpaca.markets",
            env="paper",
            retrieved_at=now,
            now_utc=now,
        )
        self.assertFalse(snap["ok"])
        self.assertIn("POSITIONS_UNAVAILABLE", snap["reason_codes"])


class TestAlpacaEvaluateOrderRisk(unittest.TestCase):
    def setUp(self):
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        order_execution_service._settings_cache = None
        order_execution_service._alpaca_snapshot_provider = None
        order_execution_service.update_execution_settings(
            self.db,
            {
                "emergency_stop": False,
                "execution_enabled": False,
                "max_order_notional_usd": 500.0,
                "max_open_orders": 1,
            },
            actor="TEST_SETUP",
        )
        # Bind Alpaca paper account
        self.db.add(
            SystemSetting(
                key="alpaca_bound_paper_account",
                value='{"account_id": "%s"}' % ALPACA_ACCOUNT,
            )
        )
        self.db.commit()
        self.now = datetime(2026, 11, 6, 15, 30, tzinfo=timezone.utc)
        # Nov 5 2026 was a completed US session before Nov 6 RTH
        self.signal_as_of = "2026-11-05"

    def tearDown(self):
        order_execution_service.set_alpaca_snapshot_provider(None)
        try:
            self.db.query(PaperOrderEvent).delete()
            self.db.query(PaperExecutionClaim).delete()
            self.db.query(PaperOrder).delete()
            self.db.query(SystemSetting).delete()
            self.db.commit()
        except Exception:
            self.db.rollback()
        self.db.close()

    def _settings(self):
        return order_execution_service.get_execution_settings(self.db)

    def _inject(self, snap: dict):
        order_execution_service.set_alpaca_snapshot_provider(
            lambda **kwargs: snap
        )

    def _proposal(self, **overrides):
        base = dict(
            symbol=SYMBOL,
            action="BUY",
            order_type="LIMIT",
            quantity=8,
            limit_price=59.45,
            broker="alpaca",
            account_id=ALPACA_ACCOUNT,
            market_quote=_fresh_quote(self.now),
            market_as_of_date=self.signal_as_of,
            data_freshness="FRESH",
            client_idempotency_key="d27b1_test_key_1",
        )
        base.update(overrides)
        return PaperOrderProposal(**base)

    def test_valid_snapshot_passes_core_alpaca_checks(self):
        self.assertTrue(assert_user_policy_order_permitted(SYMBOL)["permitted"])
        self._inject(_valid_snapshot(now=self.now))
        result = order_execution_service.evaluate_order_risk(
            self.db, self._proposal(), self._settings(), now_utc=self.now
        )
        self.assertTrue(result["passed"], result.get("failed_reasons"))
        names = {c["name"]: c["passed"] for c in result["checks"]}
        self.assertTrue(names.get("alpaca_account_snapshot"))
        self.assertTrue(names.get("cash_solvency"))
        self.assertTrue(names.get("no_existing_position"))
        self.assertTrue(names.get("no_conflicting_open_orders"))
        self.assertTrue(names.get("no_duplicate_pilot_order"))
        self.assertTrue(names.get("user_policy_eligibility"))
        self.assertTrue(names.get("signal_session_validity"))
        self.assertTrue(names.get("quote_validation_contract"))

    def test_insufficient_cash_fails(self):
        self._inject(_valid_snapshot(now=self.now, cash=100.0))
        result = order_execution_service.evaluate_order_risk(
            self.db, self._proposal(), self._settings(), now_utc=self.now
        )
        self.assertFalse(result["passed"])
        self.assertTrue(any("Insufficient cash" in r for r in result["failed_reasons"]))

    def test_existing_position_blocks_buy(self):
        self._inject(
            _valid_snapshot(
                now=self.now,
                positions=[{"symbol": SYMBOL, "quantity": 2.0, "side": "LONG"}],
            )
        )
        result = order_execution_service.evaluate_order_risk(
            self.db, self._proposal(), self._settings(), now_utc=self.now
        )
        self.assertFalse(result["passed"])
        self.assertTrue(any("Existing position" in r for r in result["failed_reasons"]))

    def test_existing_open_orders_block(self):
        self._inject(
            _valid_snapshot(
                now=self.now,
                open_orders=[
                    {
                        "order_id": "oid1",
                        "symbol": "AMD",
                        "side": "BUY",
                        "status": "NEW",
                        "quantity": 1,
                    }
                ],
            )
        )
        result = order_execution_service.evaluate_order_risk(
            self.db, self._proposal(), self._settings(), now_utc=self.now
        )
        self.assertFalse(result["passed"])
        self.assertTrue(any("open broker orders" in r for r in result["failed_reasons"]))

    def test_duplicate_local_pilot_order_blocked(self):
        self._inject(_valid_snapshot(now=self.now))
        existing = PaperOrder(
            order_id="ord_dup_1",
            client_order_id="existing_dup_key",
            symbol=SYMBOL,
            action="BUY",
            order_type="LIMIT",
            quantity=1,
            limit_price=50.0,
            estimated_notional=50.0,
            currency="USD",
            broker="alpaca",
            account_id=ALPACA_ACCOUNT,
            status="AWAITING_APPROVAL",
            can_auto_resubmit=False,
            version=1,
        )
        self.db.add(existing)
        self.db.commit()
        result = order_execution_service.evaluate_order_risk(
            self.db, self._proposal(), self._settings(), now_utc=self.now
        )
        self.assertFalse(result["passed"])
        self.assertTrue(any("Duplicate pilot order" in r for r in result["failed_reasons"]))

    def test_stale_snapshot_fails_risk(self):
        self._inject(_valid_snapshot(now=self.now, age_seconds=60.0))
        result = order_execution_service.evaluate_order_risk(
            self.db, self._proposal(), self._settings(), now_utc=self.now
        )
        self.assertFalse(result["passed"])
        self.assertTrue(
            any("SNAPSHOT_STALE" in r or "stale" in r.lower() for r in result["failed_reasons"])
        )

    def test_incorrect_broker_endpoint_fails(self):
        self._inject(
            _valid_snapshot(
                now=self.now,
                trading_url="https://api.alpaca.markets",
            )
        )
        result = order_execution_service.evaluate_order_risk(
            self.db, self._proposal(), self._settings(), now_utc=self.now
        )
        self.assertFalse(result["passed"])
        self.assertTrue(
            any("LIVE_ENDPOINT" in r or "not an authorized paper" in r for r in result["failed_reasons"])
        )

    def test_policy_rejection(self):
        self._inject(_valid_snapshot(now=self.now))
        result = order_execution_service.evaluate_order_risk(
            self.db,
            self._proposal(symbol="PLTR", market_quote=_fresh_quote(self.now) | {"symbol": "PLTR"}),
            self._settings(),
            now_utc=self.now,
        )
        self.assertFalse(result["passed"])
        self.assertTrue(any("USER_POLICY" in r for r in result["failed_reasons"]))

    def test_missing_broker_data_fails_closed(self):
        self._inject(
            {
                "ok": False,
                "reason_codes": ["ALPACA_UNAVAILABLE", "MISSING_ALPACA_CREDENTIALS"],
                "account_id": "",
                "positions": None,
                "open_orders": None,
                "cash": None,
                "total_cash_value": None,
                "summary": {},
                "is_stale": True,
                "connection_state": "DISCONNECTED",
                "gateway_connection": "DISCONNECTED",
                "env": "paper",
            }
        )
        result = order_execution_service.evaluate_order_risk(
            self.db, self._proposal(), self._settings(), now_utc=self.now
        )
        self.assertFalse(result["passed"])
        self.assertTrue(any("NO-GO" in r or "unavailable" in r.lower() for r in result["failed_reasons"]))

    def test_emergency_stop_still_blocks(self):
        self._inject(_valid_snapshot(now=self.now))
        settings = self._settings()
        settings["emergency_stop"] = True
        result = order_execution_service.evaluate_order_risk(
            self.db, self._proposal(), settings, now_utc=self.now
        )
        self.assertFalse(result["passed"])
        self.assertTrue(any("Emergency Stop" in r for r in result["failed_reasons"]))

    def test_submission_still_impossible_via_adapter_guard(self):
        """Acceptance: D2.7B-1 changes do not enable order submission."""
        from alpaca_adapter.alpaca_paper_adapter import (
            NON_EXECUTING_BUILD_GUARD,
            AlpacaPaperAdapter,
        )

        self.assertTrue(NON_EXECUTING_BUILD_GUARD)
        adapter = MagicMock(spec=AlpacaPaperAdapter)
        # Real guard path
        from alpaca_adapter.alpaca_paper_adapter import NonExecutingGuard

        with self.assertRaises(PermissionError):
            NonExecutingGuard.assert_non_executing("submit_order")


if __name__ == "__main__":
    unittest.main()
