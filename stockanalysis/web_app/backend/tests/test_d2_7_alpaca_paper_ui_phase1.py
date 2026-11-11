"""D2.7 UI Phase 1 — Alpaca paper read-only API contract tests (mocked).

Covers: broker unavailable, stale snapshot, missing quotes, USER_POLICY rejection,
no eligible candidates, valid read-only trade preview, execution controls disabled,
no broker submissions.
"""
from __future__ import annotations

import os
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

_BACKEND_DIR = Path(__file__).resolve().parent.parent
_PROJECT_ROOT = _BACKEND_DIR.parent.parent
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

os.environ["ENVIRONMENT"] = "development"
os.environ["STOCKANALYSIS_ADMIN_KEY"] = "test_admin_key_2026"
os.environ["IBKR_INGESTION_KEY"] = "test_gateway_ibkr_ingest_key_2026"
os.environ["IBKR_EXECUTION_KEY"] = "test_execution_key_2026"
# Do not flip fail-closed execution globals.

from app.main import app  # noqa: E402
from app.services.alpaca_guarded_lifecycle import ALPACA_SUBMISSION_GATE_DISABLED  # noqa: E402
from app.services.alpaca_risk_snapshot import build_alpaca_risk_snapshot_from_payload  # noqa: E402

client = TestClient(app)
ADMIN = {"X-Admin-Key": "test_admin_key_2026"}
NOW = datetime(2026, 11, 10, 15, 30, tzinfo=timezone.utc)


def _ok_snap(**overrides):
    base = build_alpaca_risk_snapshot_from_payload(
        summary={
            "cash": 25000.0,
            "equity": 25000.0,
            "non_margin_buying_power": 25000.0,
            "cash_available_for_risk": 25000.0,
            "currency": "USD",
            "status": "ACTIVE",
            "trading_blocked": False,
            "account_blocked": False,
            "transfers_blocked": False,
            "account_type": "PAPER",
        },
        account_id="PA1234567",
        positions=[],
        open_orders=[],
        trading_url="https://paper-api.alpaca.markets",
        env="paper",
        retrieved_at=NOW,
        now_utc=NOW,
        max_age_seconds=30.0,
    )
    base.update(overrides)
    return base


def _fresh_quote(symbol="PYPL"):
    return {
        symbol: {
            "symbol": symbol,
            "source": "ALPACA_IEX",
            "bid": 59.40,
            "ask": 59.45,
            "midpoint": 59.425,
            "spread_pct": 0.084,
            "quote_timestamp": NOW.isoformat(),
            "quote_age_seconds": 2.0,
            "meets_30s_freshness": True,
            "is_delayed": False,
            "is_synthetic": False,
        }
    }


class TestAlpacaPaperUiPhase1(unittest.TestCase):
    def test_controls_execution_disabled_and_d27b2_gate(self):
        self.assertTrue(ALPACA_SUBMISSION_GATE_DISABLED)
        resp = client.get("/api/portfolio/alpaca/controls", headers=ADMIN)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertFalse(body["execution_controls"]["approve_enabled"])
        self.assertFalse(body["execution_controls"]["submit_enabled"])
        self.assertFalse(body["d27b2_status"]["approval_controls_enabled"])
        self.assertFalse(body["submission_gates"]["submission_permitted"])
        self.assertFalse(body["broker_submission_attempted"])

    def test_snapshot_broker_unavailable(self):
        with patch(
            "app.routers.alpaca_paper.fetch_alpaca_risk_snapshot",
            return_value={
                "ok": False,
                "reason_codes": ["ALPACA_UNAVAILABLE", "MISSING_ALPACA_CREDENTIALS"],
                "account_id": "",
                "positions": None,
                "open_orders": None,
                "cash": None,
                "is_stale": True,
                "snapshot_fresh": False,
                "source": None,
            },
        ), patch(
            "app.services.alpaca_readonly.try_load_readonly_client",
            return_value=(None, "MISSING_ALPACA_CREDENTIALS"),
        ):
            resp = client.get("/api/portfolio/alpaca/snapshot", headers=ADMIN)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertEqual(body["connection_status"], "UNAVAILABLE")
        self.assertIn("ALPACA_UNAVAILABLE", body["reason_codes"])
        self.assertFalse(body["fabricated"])
        self.assertIsNone(body["cash"])
        self.assertFalse(body["broker_submission_attempted"])

    def test_snapshot_stale(self):
        stale = _ok_snap(
            ok=False,
            reason_codes=["SNAPSHOT_STALE"],
            is_stale=True,
            snapshot_fresh=False,
            snapshot_age_seconds=120.0,
        )
        with patch(
            "app.routers.alpaca_paper.fetch_alpaca_risk_snapshot", return_value=stale
        ), patch(
            "app.services.alpaca_readonly.try_load_readonly_client",
            return_value=(None, "SKIP"),
        ):
            resp = client.get("/api/portfolio/alpaca/snapshot", headers=ADMIN)
        body = resp.json()
        self.assertFalse(body["ok"])
        self.assertTrue(body["is_stale"])
        self.assertEqual(body["connection_status"], "STALE")
        self.assertIn("SNAPSHOT_STALE", body["reason_codes"])

    def test_buy_candidates_none_eligible(self):
        with patch(
            "app.services.snapshot_service.snapshot_service.get_active_snapshot",
            return_value={
                "market_as_of_date": "2026-11-07",
                "signals": [
                    {
                        "ticker": "AAPL",
                        "signal": "BUY CANDIDATE",
                        "name": "Apple",
                        "entry_rule": "DELAYED_STACK",
                        "exit_rule": "MA250_3CLOSE",
                        "strategy_version": "V4.0",
                        "data_freshness": "FRESH",
                        "close": 200.0,
                    }
                ],
            },
        ):
            resp = client.get("/api/portfolio/alpaca/buy-candidates", headers=ADMIN)
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["count"], 0)
        self.assertEqual(body["empty_reason"], "NO_USER_POLICY_ALLOWED_BUY_CANDIDATES")
        self.assertTrue(any(s["ticker"] == "AAPL" for s in body["skipped_policy"]))

    def test_buy_candidates_pypl_allowed(self):
        with patch(
            "app.services.snapshot_service.snapshot_service.get_active_snapshot",
            return_value={
                "market_as_of_date": "2026-11-07",
                "signals": [
                    {
                        "ticker": "PYPL",
                        "signal": "BUY CANDIDATE",
                        "name": "PayPal",
                        "entry_rule": "DELAYED_STACK",
                        "exit_rule": "MA250_3CLOSE",
                        "strategy_version": "V4.0",
                        "data_freshness": "FRESH",
                        "close": 70.0,
                        "sector": "Financial Services",
                        "industry": "Credit Services",
                    }
                ],
            },
        ):
            resp = client.get("/api/portfolio/alpaca/buy-candidates", headers=ADMIN)
        body = resp.json()
        self.assertEqual(body["count"], 1)
        c = body["candidates"][0]
        self.assertEqual(c["ticker"], "PYPL")
        self.assertEqual(c["user_policy_status"], "ALLOWED")
        self.assertTrue(c["eligible_for_preview"])
        self.assertFalse(c["approved_for_trading"])

    def test_trade_preview_policy_rejection_aapl(self):
        with patch(
            "app.routers.alpaca_paper.fetch_alpaca_risk_snapshot", return_value=_ok_snap()
        ), patch(
            "app.services.alpaca_readonly.try_load_readonly_client"
        ) as mock_load:
            mock_client = MagicMock()
            mock_client.get_quotes.return_value = _fresh_quote("AAPL")
            mock_load.return_value = (mock_client, "OK")
            resp = client.post(
                "/api/portfolio/alpaca/trade-preview",
                headers=ADMIN,
                json={"symbol": "AAPL", "quantity": 2, "limit_price": 200},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertEqual(body["go_no_go"], "NO-GO")
        self.assertFalse(body["user_policy"]["permitted"])
        self.assertIn("USER_POLICY_REJECTED", body["reason_codes"])
        self.assertFalse(body["approval_enabled"])
        self.assertFalse(body["submission_enabled"])
        self.assertFalse(body["proposal_persisted"])
        self.assertFalse(body["broker_submission_attempted"])

    def test_trade_preview_missing_quote(self):
        with patch(
            "app.routers.alpaca_paper.fetch_alpaca_risk_snapshot", return_value=_ok_snap()
        ), patch(
            "app.services.alpaca_readonly.try_load_readonly_client"
        ) as mock_load:
            mock_client = MagicMock()
            mock_client.get_quotes.return_value = {}
            mock_load.return_value = (mock_client, "OK")
            resp = client.post(
                "/api/portfolio/alpaca/trade-preview",
                headers=ADMIN,
                json={"symbol": "PYPL"},
            )
        body = resp.json()
        self.assertEqual(body["go_no_go"], "NO-GO")
        self.assertFalse(body["live_quote"]["available"])
        self.assertIn("QUOTE_MISSING", body["reason_codes"])
        self.assertFalse(body["broker_submission_attempted"])

    def test_trade_preview_valid_readonly_no_submit(self):
        snap = _ok_snap()
        risk_ok = {
            "passed": True,
            "checks": [{"name": "user_policy_eligibility", "passed": True}],
            "failed_reasons": [],
            "failure_reasons": [],
        }
        with patch(
            "app.routers.alpaca_paper.fetch_alpaca_risk_snapshot", return_value=snap
        ), patch(
            "app.services.alpaca_readonly.try_load_readonly_client"
        ) as mock_load, patch(
            "app.services.order_execution_service.order_execution_service.evaluate_order_risk",
            return_value=risk_ok,
        ), patch(
            "app.services.order_execution_service.order_execution_service.propose_order",
            side_effect=AssertionError("propose must not run"),
        ):
            mock_client = MagicMock()
            mock_client.get_quotes.return_value = _fresh_quote("PYPL")
            mock_load.return_value = (mock_client, "OK")
            resp = client.post(
                "/api/portfolio/alpaca/trade-preview",
                headers=ADMIN,
                json={"symbol": "PYPL", "quantity": 8, "limit_price": 59.45},
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["preview_ready"])
        self.assertEqual(body["go_no_go"], "GO_PREVIEW_ONLY")
        self.assertEqual(body["live_quote"]["source"], "ALPACA_IEX")
        self.assertTrue(body["live_quote"]["available"])
        self.assertEqual(body["proposed_order"]["quantity"], 8)
        self.assertFalse(body["approval_enabled"])
        self.assertFalse(body["submission_enabled"])
        self.assertFalse(body["proposal_persisted"])
        self.assertFalse(body["broker_submission_attempted"])

    def test_no_eligible_candidates_empty_snapshot(self):
        with patch(
            "app.services.snapshot_service.snapshot_service.get_active_snapshot",
            return_value={"market_as_of_date": "2026-11-07", "signals": []},
        ):
            resp = client.get("/api/portfolio/alpaca/buy-candidates", headers=ADMIN)
        body = resp.json()
        self.assertEqual(body["count"], 0)
        self.assertEqual(body["empty_reason"], "NO_SIGNALS_IN_SNAPSHOT")


if __name__ == "__main__":
    unittest.main()
