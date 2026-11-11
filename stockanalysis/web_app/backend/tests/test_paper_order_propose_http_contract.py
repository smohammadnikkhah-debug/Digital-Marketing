"""HTTP contract tests for legacy D2.1 paper-order propose (Task 1–5).

Covers:
- AAPL USER_POLICY fail-closed → structured 422 (not opaque 500)
- Allowed ticker (PYPL) proposal → 200 AWAITING_APPROVAL when risk-ready
- Invalid prices / quantities → 422 from pydantic
- Missing/stale quote preview handling (mocked, no live broker)
- Database failure → structured 500
- Duplicate idempotency key → same order, no second insert
- No broker submission attempted on propose

Restrictions honored: mocked only; no live/paper broker orders; no flag flips.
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
os.environ["IBKR_PAPER_ENABLED"] = "true"
# Do NOT flip IBKR_EMERGENCY_STOP / *_EXECUTION_ENABLED here — those are
# fail-closed process globals asserted by neighboring safety suites.

from app.database import Base, engine, SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models import PaperOrder, PaperOrderEvent, SystemSetting  # noqa: E402
from app.services.order_execution_service import order_execution_service  # noqa: E402
from app.services.user_policy_eligibility import (  # noqa: E402
    assert_user_policy_order_permitted,
)
from tests.test_stage_d2_2_transactional_pipeline import seed_test_paper_account  # noqa: E402

client = TestClient(app)
ADMIN_AUTH = {"X-Admin-Key": "test_admin_key_2026"}


class TestPaperOrderProposeHttpContract(unittest.TestCase):
    def setUp(self):
        Base.metadata.create_all(bind=engine)
        order_execution_service._settings_cache = None
        self.db = SessionLocal()
        try:
            self.db.query(PaperOrderEvent).delete()
            self.db.query(PaperOrder).delete()
            self.db.commit()
        except Exception:
            self.db.rollback()
        seed_test_paper_account(self.db, account_id="DU1234567", cash=50000.0, positions=[])
        # Disarm emergency stop for propose path where needed
        settings = order_execution_service.get_execution_settings(self.db)
        settings["emergency_stop"] = False
        settings["execution_enabled"] = False
        row = (
            self.db.query(SystemSetting)
            .filter(SystemSetting.key == "ibkr_execution_settings")
            .first()
        )
        import json

        if row:
            row.value = json.dumps(settings)
        else:
            self.db.add(
                SystemSetting(key="ibkr_execution_settings", value=json.dumps(settings))
            )
        self.db.commit()
        order_execution_service._settings_cache = None

    def tearDown(self):
        try:
            self.db.query(PaperOrderEvent).delete()
            self.db.query(PaperOrder).delete()
            self.db.commit()
        except Exception:
            self.db.rollback()
        finally:
            self.db.close()
            order_execution_service._settings_cache = None

    def test_aapl_policy_gate_fail_closed_without_industry(self):
        gate = assert_user_policy_order_permitted("AAPL")
        self.assertFalse(gate["permitted"])
        self.assertEqual(gate["user_policy_status"], "REVIEW REQUIRED")
        self.assertIn("POLICY_UNKNOWN_CLASSIFICATION", gate["reason_codes"])

    def test_aapl_propose_returns_structured_422_not_500(self):
        resp = client.post(
            "/api/portfolio/ibkr/orders/propose",
            headers=ADMIN_AUTH,
            json={
                "symbol": "AAPL",
                "action": "BUY",
                "quantity": 2,
                "limit_price": 200.0,
                "client_idempotency_key": "contract_aapl_policy_1",
            },
        )
        self.assertEqual(resp.status_code, 422, resp.text)
        body = resp.json()
        detail = body["detail"]
        self.assertIsInstance(detail, dict)
        self.assertEqual(detail["error_code"], "USER_POLICY_REJECTED")
        self.assertIn("POLICY_UNKNOWN_CLASSIFICATION", detail.get("reason_codes") or [])
        self.assertEqual(detail["pipeline"], "D2.1_IBKR_LEGACY_PROPOSE")
        self.assertFalse(detail["broker_submission_attempted"])
        self.assertTrue(detail["proposal_persisted"])
        self.assertEqual(detail["order"]["status"], "REJECTED")
        self.assertEqual(detail["order"]["symbol"], "AAPL")
        # Persisted for audit, but never submitted
        row = (
            self.db.query(PaperOrder)
            .filter(PaperOrder.client_order_id == "contract_aapl_policy_1")
            .first()
        )
        self.assertIsNotNone(row)
        self.assertEqual(row.status, "REJECTED")
        self.assertIsNone(row.submitted_at)

    def test_allowed_ticker_pypl_proposal_awaits_approval(self):
        gate = assert_user_policy_order_permitted("PYPL")
        self.assertTrue(gate["permitted"])

        resp = client.post(
            "/api/portfolio/ibkr/orders/propose",
            headers=ADMIN_AUTH,
            json={
                "symbol": "PYPL",
                "action": "BUY",
                "quantity": 1,
                "limit_price": 70.0,
                "client_idempotency_key": "contract_pypl_ok_1",
            },
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["success"])
        self.assertEqual(body["pipeline"], "D2.1_IBKR_LEGACY_PROPOSE")
        self.assertFalse(body["broker_submission_attempted"])
        self.assertEqual(body["order"]["status"], "AWAITING_APPROVAL")
        self.assertEqual(body["order"]["broker"], "ibkr")
        self.assertIsNone(body["order"].get("submitted_at"))

    def test_invalid_quantity_and_price_rejected_by_schema(self):
        bad_qty = client.post(
            "/api/portfolio/ibkr/orders/propose",
            headers=ADMIN_AUTH,
            json={"symbol": "PYPL", "action": "BUY", "quantity": 0, "limit_price": 70},
        )
        self.assertEqual(bad_qty.status_code, 422)

        bad_px = client.post(
            "/api/portfolio/ibkr/orders/propose",
            headers=ADMIN_AUTH,
            json={"symbol": "PYPL", "action": "BUY", "quantity": 1, "limit_price": -5},
        )
        self.assertEqual(bad_px.status_code, 422)

    def test_duplicate_idempotency_returns_same_order(self):
        payload = {
            "symbol": "PYPL",
            "action": "BUY",
            "quantity": 1,
            "limit_price": 70.0,
            "client_idempotency_key": "contract_dup_key_1",
        }
        r1 = client.post(
            "/api/portfolio/ibkr/orders/propose", headers=ADMIN_AUTH, json=payload
        )
        r2 = client.post(
            "/api/portfolio/ibkr/orders/propose", headers=ADMIN_AUTH, json=payload
        )
        self.assertEqual(r1.status_code, 200, r1.text)
        self.assertEqual(r2.status_code, 200, r2.text)
        self.assertEqual(r1.json()["order"]["order_id"], r2.json()["order"]["order_id"])
        count = (
            self.db.query(PaperOrder)
            .filter(PaperOrder.client_order_id == "contract_dup_key_1")
            .count()
        )
        self.assertEqual(count, 1)

    def test_database_failure_returns_structured_500(self):
        with patch.object(
            order_execution_service,
            "propose_order",
            side_effect=RuntimeError("simulated boom"),
        ):
            # TestClient re-raises unhandled by default unless raise_server_exceptions=False
            local = TestClient(app, raise_server_exceptions=False)
            resp = local.post(
                "/api/portfolio/ibkr/orders/propose",
                headers=ADMIN_AUTH,
                json={
                    "symbol": "PYPL",
                    "action": "BUY",
                    "quantity": 1,
                    "limit_price": 70.0,
                    "client_idempotency_key": "contract_db_fail_1",
                },
            )
        self.assertEqual(resp.status_code, 500, resp.text)
        detail = resp.json()["detail"]
        self.assertEqual(detail["error_code"], "PROPOSAL_INTERNAL_ERROR")
        self.assertFalse(detail["broker_submission_attempted"])
        self.assertFalse(detail["proposal_persisted"])

    def test_unbound_ibkr_account_returns_structured_400(self):
        with patch.object(
            order_execution_service, "get_bound_paper_account_id", return_value=None
        ):
            resp = client.post(
                "/api/portfolio/ibkr/orders/propose",
                headers=ADMIN_AUTH,
                json={
                    "symbol": "PYPL",
                    "action": "BUY",
                    "quantity": 1,
                    "limit_price": 70.0,
                    "client_idempotency_key": "contract_unbound_1",
                },
            )
        self.assertEqual(resp.status_code, 400, resp.text)
        detail = resp.json()["detail"]
        self.assertEqual(detail["error_code"], "PROPOSAL_VALIDATION_ERROR")
        self.assertFalse(detail["broker_submission_attempted"])

    def test_quote_preview_missing_quote_is_safe(self):
        mock_client = MagicMock()
        mock_client.get_quotes.return_value = {}
        with patch(
            "app.services.alpaca_readonly.AlpacaReadOnlyClient",
            return_value=mock_client,
        ):
            resp = client.get(
                "/api/portfolio/ibkr/market-data/quote-preview/PYPL",
                headers=ADMIN_AUTH,
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertFalse(body["quote_available"])
        self.assertFalse(body["broker_submission_attempted"])
        mock_client.get_quotes.assert_called_once()

    def test_quote_preview_stale_marked_not_fresh(self):
        stale_ts = "2020-01-01T15:00:00+00:00"
        mock_client = MagicMock()
        mock_client.get_quotes.return_value = {
            "PYPL": {
                "bid": 70.0,
                "ask": 70.1,
                "source": "ALPACA_IEX",
                "quote_timestamp": stale_ts,
                "quote_age_seconds": 9999.0,
                "meets_30s_freshness": False,
                "midpoint": 70.05,
                "spread_pct": 0.14,
                "is_delayed": False,
                "is_synthetic": False,
            }
        }
        with patch(
            "app.services.alpaca_readonly.AlpacaReadOnlyClient",
            return_value=mock_client,
        ):
            resp = client.get(
                "/api/portfolio/ibkr/market-data/quote-preview/PYPL",
                headers=ADMIN_AUTH,
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        body = resp.json()
        self.assertTrue(body["quote_available"])
        self.assertEqual(body["source"], "ALPACA_IEX")
        self.assertFalse(body["fresh"])
        self.assertFalse(body["broker_submission_attempted"])

    def test_propose_never_calls_broker_submit(self):
        """Guard: propose path must not invoke broker placement or claim/report."""
        blocked = []

        def _block(name):
            def _inner(*_a, **_k):
                blocked.append(name)
                raise AssertionError(f"{name} must not run during propose")

            return _inner

        with patch.object(
            order_execution_service, "claim_order", side_effect=_block("claim_order")
        ), patch.object(
            order_execution_service,
            "report_execution_status",
            side_effect=_block("report_execution_status"),
        ):
            resp = client.post(
                "/api/portfolio/ibkr/orders/propose",
                headers=ADMIN_AUTH,
                json={
                    "symbol": "PYPL",
                    "action": "BUY",
                    "quantity": 1,
                    "limit_price": 70.0,
                    "client_idempotency_key": "contract_no_broker_1",
                },
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(blocked, [])
        self.assertFalse(resp.json()["broker_submission_attempted"])
        self.assertIsNone(resp.json()["order"].get("submitted_at"))
        row = (
            self.db.query(PaperOrder)
            .filter(PaperOrder.client_order_id == "contract_no_broker_1")
            .first()
        )
        self.assertIsNotNone(row)
        self.assertIsNone(row.submitted_at)
        self.assertIsNone(row.claimed_by_agent)


if __name__ == "__main__":
    unittest.main()
