"""D2.7B-2 — Guarded Alpaca lifecycle, idempotency, restart reconciliation (mocks only).

No broker order submissions. Submission gate remains hard-disabled.
"""
from __future__ import annotations

import json
import os
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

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
from app.models import PaperExecutionClaim, PaperOrder, PaperOrderEvent, SystemSetting
from app.services.alpaca_guarded_lifecycle import (
    ALPACA_SUBMISSION_GATE_DISABLED,
    LEGAL_TRANSITIONS,
    STATUS_APPROVED,
    STATUS_AWAITING_APPROVAL,
    STATUS_CANCELLED,
    STATUS_CLAIMED,
    STATUS_FILLED,
    STATUS_PARTIALLY_FILLED,
    STATUS_RECONCILIATION_REQUIRED,
    STATUS_SUBMISSION_UNKNOWN,
    STATUS_SUBMITTED,
    STATUS_SUBMITTING,
    blocks_new_submissions,
    compute_proposal_fingerprint,
    is_transition_allowed,
    pre_submit_revalidate,
    recover_after_restart,
    reconcile_alpaca_order_readonly,
    run_guarded_cycle,
    submission_gates_status,
    verify_approval_fingerprint,
)
from app.services.alpaca_risk_snapshot import build_alpaca_risk_snapshot_from_payload
from app.services.order_execution_service import PaperOrderProposal, order_execution_service

SYMBOL = "PYPL"
ALPACA_ACCOUNT = "PA12345678"
AGENT = "test_alpaca_lifecycle_agent"


def _now_rth() -> datetime:
    # Friday 2026-11-06 15:30 UTC = 10:30 ET regular session
    return datetime(2026, 11, 6, 15, 30, tzinfo=timezone.utc)


def _quote(now: datetime) -> dict:
    return {
        "source": "ALPACA_IEX",
        "symbol": SYMBOL,
        "bid": 59.40,
        "ask": 59.45,
        "quote_timestamp": now.isoformat(),
        "received_at": now.isoformat(),
        "is_delayed": False,
        "is_synthetic": False,
    }


def _snap(now: datetime, **kwargs) -> dict:
    cash = kwargs.pop("cash", 100000.0)
    positions = kwargs.pop("positions", [])
    open_orders = kwargs.pop("open_orders", [])
    age = kwargs.pop("age_seconds", 1.0)
    retrieved = now - timedelta(seconds=age)
    summary = {
        "account_type": "PAPER",
        "status": "ACTIVE",
        "currency": "USD",
        "cash": cash,
        "equity": cash,
        "cash_available_for_risk": cash,
        "non_margin_buying_power": cash,
        "trading_blocked": False,
        "account_blocked": False,
        "retrieved_at": retrieved.isoformat(),
    }
    return build_alpaca_risk_snapshot_from_payload(
        summary=summary,
        account_id=ALPACA_ACCOUNT,
        positions=positions,
        open_orders=open_orders,
        trading_url="https://paper-api.alpaca.markets",
        env="paper",
        retrieved_at=retrieved,
        now_utc=now,
    )


class TestLifecycleTransitions(unittest.TestCase):
    def test_legal_happy_path(self):
        path = [
            STATUS_AWAITING_APPROVAL,
            STATUS_APPROVED,
            STATUS_CLAIMED,
            STATUS_SUBMITTING,
            STATUS_SUBMITTED,
            STATUS_PARTIALLY_FILLED,
            STATUS_FILLED,
        ]
        for a, b in zip(path, path[1:]):
            self.assertTrue(is_transition_allowed(a, b), f"{a}->{b}")

    def test_illegal_duplicate_submit_transition(self):
        self.assertFalse(is_transition_allowed(STATUS_FILLED, STATUS_SUBMITTING))
        self.assertFalse(is_transition_allowed(STATUS_CANCELLED, STATUS_APPROVED))

    def test_legal_transitions_table_complete_for_terminals(self):
        for terminal in ("FILLED", "CANCELLED", "REJECTED", "EXPIRED"):
            self.assertEqual(LEGAL_TRANSITIONS.get(terminal), set())


class TestGuardedLifecycleService(unittest.TestCase):
    def setUp(self):
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        order_execution_service._settings_cache = None
        order_execution_service.set_alpaca_snapshot_provider(None)
        order_execution_service.update_execution_settings(
            self.db,
            {
                "emergency_stop": False,
                "execution_enabled": False,
                "max_order_notional_usd": 500.0,
                "max_open_orders": 1,
            },
            actor="TEST",
        )
        self.db.merge(
            SystemSetting(
                key="alpaca_bound_paper_account",
                value=json.dumps({"account_id": ALPACA_ACCOUNT}),
            )
        )
        self.db.commit()
        self.now = _now_rth()
        self.signal_as_of = "2026-11-05"

        def provider(**kwargs):
            return _snap(self.now)

        order_execution_service.set_alpaca_snapshot_provider(provider)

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

    def _propose(self, client_key: str = "d27b2_cid_1", qty: float = 8, price: float = 59.45):
        proposal = PaperOrderProposal(
            symbol=SYMBOL,
            action="BUY",
            order_type="LIMIT",
            quantity=qty,
            limit_price=price,
            broker="alpaca",
            account_id=ALPACA_ACCOUNT,
            client_idempotency_key=client_key,
            market_quote=_quote(self.now),
            market_as_of_date=self.signal_as_of,
            data_freshness="FRESH",
        )
        order = order_execution_service.propose_order(
            self.db, proposal, actor="TEST", now_utc=self.now
        )
        self.assertEqual(
            order["status"],
            STATUS_AWAITING_APPROVAL,
            order.get("risk_check", {}).get("failed_reasons"),
        )
        return order

    def test_submission_gate_hard_disabled(self):
        self.assertTrue(ALPACA_SUBMISSION_GATE_DISABLED)
        gates = submission_gates_status()
        self.assertFalse(gates["submission_permitted"])

    def test_approval_fingerprint_bound_and_invalidated_on_material_change(self):
        order = self._propose()
        self.assertEqual(order["status"], STATUS_AWAITING_APPROVAL)
        approved = order_execution_service.approve_order(self.db, order["order_id"], actor="ADMIN")
        self.assertEqual(approved["status"], STATUS_APPROVED)
        row = self.db.query(PaperOrder).filter(PaperOrder.order_id == order["order_id"]).first()
        fp = verify_approval_fingerprint(row)
        self.assertTrue(fp["ok"], fp)

        # Material change invalidates approval fingerprint
        row.limit_price = float(row.limit_price) + 1.0
        row.estimated_notional = float(row.quantity) * float(row.limit_price)
        self.db.commit()
        fp2 = verify_approval_fingerprint(row)
        self.assertFalse(fp2["ok"])
        self.assertIn("APPROVAL_FINGERPRINT_MISMATCH", fp2["reason_codes"])

    def test_approval_does_not_submit(self):
        order = self._propose(client_key="d27b2_no_autosubmit")
        approved = order_execution_service.approve_order(self.db, order["order_id"])
        self.assertEqual(approved["status"], STATUS_APPROVED)
        self.assertIsNone(approved.get("submitted_at"))
        meta = json.loads(
            self.db.query(PaperOrder).filter(PaperOrder.order_id == order["order_id"]).one().risk_check_json
        )
        self.assertFalse(meta["approval_metadata"]["auto_submit"])

    def test_successful_lifecycle_transitions_simulated(self):
        """Simulate broker reports without calling Alpaca submit APIs."""
        order = self._propose(client_key="d27b2_life_ok")
        oid = order["order_id"]
        order_execution_service.approve_order(self.db, oid)
        claimed = order_execution_service.claim_order(
            self.db, oid, agent_id=AGENT, agent_account=ALPACA_ACCOUNT
        )
        self.assertEqual(claimed["status"], STATUS_CLAIMED)

        for status in (STATUS_SUBMITTING, STATUS_SUBMITTED):
            reported = order_execution_service.report_execution_status(
                self.db, oid, AGENT, status, details={"simulated": True}
            )
            self.assertEqual(reported["status"], status)

        partial = order_execution_service.report_execution_status(
            self.db,
            oid,
            AGENT,
            STATUS_PARTIALLY_FILLED,
            details={"filled_quantity": 3, "avg_fill_price": 59.45},
        )
        self.assertEqual(partial["status"], STATUS_PARTIALLY_FILLED)
        self.assertEqual(float(partial["filled_quantity"]), 3.0)

        filled = order_execution_service.report_execution_status(
            self.db,
            oid,
            AGENT,
            STATUS_FILLED,
            details={"avg_fill_price": 59.45},
        )
        self.assertEqual(filled["status"], STATUS_FILLED)
        self.assertFalse(filled.get("can_auto_resubmit"))

    def test_illegal_transition_rejected(self):
        order = self._propose(client_key="d27b2_illegal")
        oid = order["order_id"]
        order_execution_service.approve_order(self.db, oid)
        order_execution_service.claim_order(self.db, oid, AGENT, agent_account=ALPACA_ACCOUNT)
        with self.assertRaises(ValueError):
            order_execution_service.report_execution_status(
                self.db, oid, AGENT, STATUS_FILLED, details={}
            )

    def test_duplicate_client_order_id_idempotent_propose(self):
        a = self._propose(client_key="d27b2_dup_key")
        b = self._propose(client_key="d27b2_dup_key")
        self.assertEqual(a["order_id"], b["order_id"])

    def test_concurrent_claims_only_one_wins(self):
        order = self._propose(client_key="d27b2_claim_race")
        oid = order["order_id"]
        order_execution_service.approve_order(self.db, oid)

        results = {"ok": 0, "fail": 0}

        def try_claim(agent_suffix: str):
            local = SessionLocal()
            try:
                order_execution_service.claim_order(
                    local,
                    oid,
                    agent_id=f"{AGENT}_{agent_suffix}",
                    agent_account=ALPACA_ACCOUNT,
                )
                results["ok"] += 1
            except Exception:
                results["fail"] += 1
            finally:
                local.close()

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(try_claim, ["a", "b"]))

        self.assertEqual(results["ok"], 1)
        self.assertEqual(results["fail"], 1)
        row = self.db.query(PaperOrder).filter(PaperOrder.order_id == oid).one()
        self.db.refresh(row)
        self.assertEqual(row.status, STATUS_CLAIMED)

    def test_timeout_enters_submission_unknown_no_retry(self):
        order = self._propose(client_key="d27b2_timeout")
        oid = order["order_id"]
        order_execution_service.approve_order(self.db, oid)
        order_execution_service.claim_order(self.db, oid, AGENT, agent_account=ALPACA_ACCOUNT)
        order_execution_service.report_execution_status(
            self.db, oid, AGENT, STATUS_SUBMITTING, details={}
        )
        unknown = order_execution_service.report_execution_status(
            self.db,
            oid,
            AGENT,
            STATUS_SUBMISSION_UNKNOWN,
            details={"reason": "broker timeout"},
        )
        self.assertEqual(unknown["status"], STATUS_SUBMISSION_UNKNOWN)
        self.assertTrue(unknown["requires_manual_reconciliation"])
        self.assertFalse(unknown["can_auto_resubmit"])
        block = blocks_new_submissions(self.db)
        self.assertTrue(block["blocked"])

    def test_emergency_stop_mid_flight_quarantines(self):
        order = self._propose(client_key="d27b2_estop")
        oid = order["order_id"]
        order_execution_service.approve_order(self.db, oid)
        order_execution_service.claim_order(self.db, oid, AGENT, agent_account=ALPACA_ACCOUNT)
        order_execution_service.update_execution_settings(
            self.db, {"emergency_stop": True}, actor="TEST"
        )
        reported = order_execution_service.report_execution_status(
            self.db, oid, AGENT, STATUS_SUBMITTED, details={}
        )
        self.assertEqual(reported["status"], STATUS_SUBMISSION_UNKNOWN)
        self.assertTrue(reported["requires_manual_reconciliation"])

    def test_restart_recovery_reconciles_by_client_order_id(self):
        order = self._propose(client_key="d27b2_restart_cid")
        oid = order["order_id"]
        cid = order["client_idempotency_key"]
        order_execution_service.approve_order(self.db, oid)
        order_execution_service.claim_order(self.db, oid, AGENT, agent_account=ALPACA_ACCOUNT)
        order_execution_service.report_execution_status(
            self.db, oid, AGENT, STATUS_SUBMITTING, details={}
        )

        # Lookup durable id
        found = order_execution_service.get_order_by_client_order_id(self.db, cid)
        self.assertIsNotNone(found)
        self.assertEqual(found["order_id"], oid)

        # Broker confirms fill after restart
        broker_orders = [
            {
                "client_order_id": cid,
                "order_id": "brk-1",
                "symbol": SYMBOL,
                "status": "FILLED",
                "filled_quantity": 8,
            }
        ]
        recovery = recover_after_restart(self.db, broker_orders=broker_orders, actor="RESTART")
        self.assertGreaterEqual(recovery["recovered_count"], 1)
        row = self.db.query(PaperOrder).filter(PaperOrder.order_id == oid).one()
        self.db.refresh(row)
        self.assertEqual(row.status, STATUS_FILLED)
        self.assertFalse(row.can_auto_resubmit)

    def test_restart_missing_broker_record_quarantines(self):
        order = self._propose(client_key="d27b2_restart_missing")
        oid = order["order_id"]
        order_execution_service.approve_order(self.db, oid)
        order_execution_service.claim_order(self.db, oid, AGENT, agent_account=ALPACA_ACCOUNT)
        order_execution_service.report_execution_status(
            self.db, oid, AGENT, STATUS_SUBMITTED, details={}
        )
        recovery = recover_after_restart(self.db, broker_orders=[], actor="RESTART")
        self.assertTrue(recovery["new_submissions_blocked"])
        row = self.db.query(PaperOrder).filter(PaperOrder.order_id == oid).one()
        self.db.refresh(row)
        self.assertEqual(row.status, STATUS_RECONCILIATION_REQUIRED)

    def test_inconsistent_broker_match_quarantines(self):
        order = self._propose(client_key="d27b2_ambig")
        oid = order["order_id"]
        cid = order["client_idempotency_key"]
        order_execution_service.approve_order(self.db, oid)
        order_execution_service.claim_order(self.db, oid, AGENT, agent_account=ALPACA_ACCOUNT)
        order_execution_service.report_execution_status(
            self.db, oid, AGENT, STATUS_SUBMITTED, details={}
        )
        broker_orders = [
            {"client_order_id": cid, "status": "NEW", "filled_quantity": 0},
            {"client_order_id": cid, "status": "FILLED", "filled_quantity": 8},
        ]
        rec = reconcile_alpaca_order_readonly(
            self.db, oid, broker_orders=broker_orders, apply_status=True
        )
        self.assertEqual(rec["outcome"], "AMBIGUOUS_BROKER_MATCH")
        row = self.db.query(PaperOrder).filter(PaperOrder.order_id == oid).one()
        self.db.refresh(row)
        self.assertEqual(row.status, STATUS_RECONCILIATION_REQUIRED)

    def test_partial_fill_then_complete(self):
        order = self._propose(client_key="d27b2_partial")
        oid = order["order_id"]
        cid = order["client_idempotency_key"]
        order_execution_service.approve_order(self.db, oid)
        order_execution_service.claim_order(self.db, oid, AGENT, agent_account=ALPACA_ACCOUNT)
        for st in (STATUS_SUBMITTING, STATUS_SUBMITTED):
            order_execution_service.report_execution_status(self.db, oid, AGENT, st, details={})
        rec = reconcile_alpaca_order_readonly(
            self.db,
            oid,
            broker_orders=[
                {
                    "client_order_id": cid,
                    "status": "PARTIALLY_FILLED",
                    "filled_quantity": 2,
                }
            ],
            apply_status=True,
        )
        self.assertEqual(rec["applied_status"], STATUS_PARTIALLY_FILLED)
        rec2 = reconcile_alpaca_order_readonly(
            self.db,
            oid,
            broker_orders=[
                {"client_order_id": cid, "status": "FILLED", "filled_quantity": 8}
            ],
            apply_status=True,
        )
        self.assertEqual(rec2["applied_status"], STATUS_FILLED)

    def test_pre_submit_revalidate_fail_closed_and_never_go(self):
        order = self._propose(client_key="d27b2_reval")
        oid = order["order_id"]
        order_execution_service.approve_order(self.db, oid)
        order_execution_service.claim_order(self.db, oid, AGENT, agent_account=ALPACA_ACCOUNT)
        result = pre_submit_revalidate(
            self.db,
            oid,
            now_utc=self.now,
            market_as_of_date=self.signal_as_of,
            data_freshness="FRESH",
            snapshot_provider=lambda **kw: _snap(self.now, cash=10.0),
        )
        self.assertFalse(result["ok"])
        self.assertFalse(result["go_for_submit"])
        self.assertTrue(result["submission_gate_disabled"])
        self.assertIn("INSUFFICIENT_CASH", result["reason_codes"])

    def test_guarded_cycle_never_submits(self):
        order = self._propose(client_key="d27b2_cycle")
        oid = order["order_id"]
        order_execution_service.approve_order(self.db, oid)
        cycle = run_guarded_cycle(
            self.db,
            agent_id=AGENT,
            agent_account=ALPACA_ACCOUNT,
            now_utc=self.now,
            market_as_of_date=self.signal_as_of,
            data_freshness="FRESH",
            snapshot_provider=lambda **kw: _snap(self.now),
        )
        self.assertFalse(cycle["submitted"])
        self.assertEqual(cycle["submissions_attempted"], 0)
        self.assertTrue(cycle["submission_gates"]["gates"]["ALPACA_SUBMISSION_GATE_DISABLED"])
        processed = [p for p in cycle["orders_processed"] if p["order_id"] == oid]
        self.assertEqual(len(processed), 1)
        gate_actions = [a for a in processed[0]["actions"] if a.get("action") == "submission_gate"]
        self.assertTrue(gate_actions)
        self.assertFalse(gate_actions[0]["permitted"])

    def test_fingerprint_helper_stable(self):
        a = compute_proposal_fingerprint(
            ticker="PYPL",
            side="BUY",
            quantity=8,
            limit_price=59.45,
            notional=475.6,
            account_id=ALPACA_ACCOUNT,
            broker="alpaca",
            client_order_id="x",
            version=2,
        )
        b = compute_proposal_fingerprint(
            ticker="pypl",
            side="buy",
            quantity=8.0,
            limit_price=59.45,
            notional=475.60,
            account_id=ALPACA_ACCOUNT.lower(),
            broker="ALPACA",
            client_order_id="x",
            version=2,
        )
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
