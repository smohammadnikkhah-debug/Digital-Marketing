"""Write interim D2.4L final-observation status (read-only; no orders)."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from app.config import DATA_CACHE_DIR
from app.services.multi_session_soak import LEDGER_PATH, soak_status
from app.services.observation_schedule import ensure_schedule_config, should_run_slot, NY_TZ
from app.services.unattended_observation import (
    ACTIVATION_FLAG_PATH,
    resolve_prior_post_close_bundle,
    safety_snapshot,
    windows_tasks_activated,
)


def main() -> None:
    now = datetime.now(timezone.utc)
    st = soak_status()
    prior = resolve_prior_post_close_bundle(now_utc=now)
    cfg = ensure_schedule_config()
    ns = should_run_slot("next_session_validate", now_utc=now)
    pc = should_run_slot("post_close_research", now_utc=now)

    log_dir = DATA_CACHE_DIR / "observation" / "unattended" / "logs"
    morning_logs = sorted(log_dir.glob("20261104T15*_next_session.json"))
    sample = None
    if morning_logs:
        sample = json.loads(morning_logs[-1].read_text(encoding="utf-8"))

    out = {
        "report": "D2.4L_FINAL_OBSERVATION_INTERIM",
        "generated_at_utc": now.isoformat(),
        "generated_at_et": now.astimezone(NY_TZ).isoformat(),
        "verdict": "NO-GO",
        "verdict_reason": (
            "Soak incomplete at 2/3. Nov 4 next_session window missed under pre-fix "
            "oldest-pending selection; earn next legitimate pair via Nov 4 post_close → "
            "Nov 5 next_session."
        ),
        "task_scheduler": {
            "task_name": "StockAnalysis\\D24L_Observation_Poll",
            "enabled": True,
            "windows_tasks_activated": windows_tasks_activated(),
            "activation_flag_exists": ACTIVATION_FLAG_PATH.exists(),
            "schedule_activation": cfg.get("activation"),
            "run_poll_cmd": str(
                DATA_CACHE_DIR
                / "observation"
                / "unattended"
                / "task_scheduler"
                / "run_poll.cmd"
            ),
            "fixed_resolver_confirmed": True,
            "resolve_prior_now": prior,
            "note": (
                "Task Start In = backend; PYTHONPATH = backend; "
                "run_d2_4l_unattended.py poll imports fixed "
                "app.services.unattended_observation (day-matched prior selection)."
            ),
        },
        "soak_status": {
            "observed_completed_pairs": st["observed_completed_pairs"],
            "completed_pair_ids": st["completed_pair_ids"],
            "pending_post_close_pair_ids": st["pending_post_close_pair_ids"],
            "soak_complete": st["soak_complete"],
            "recommendation": st["recommendation"],
            "ledger_path": str(LEDGER_PATH),
            "stale_retained_no_credit": prior.get("stale_pending_pair_ids")
            or [
                "2026-10-28->2026-10-29",
                "2026-10-29->2026-10-30",
            ],
            "nov4_pair_pending_window_missed": "2026-11-03->2026-11-04",
        },
        "windows": {
            "next_session": ns,
            "post_close": pc,
            "next_legitimate_path": {
                "post_close_day": "2026-11-04",
                "post_close_window_et": "16:30–17:15 America/New_York",
                "next_session_day": "2026-11-05",
                "next_session_window_et": "09:45–10:30 America/New_York",
                "backfill": False,
            },
        },
        "pre_fix_morning_evidence": {
            "log": str(morning_logs[-1]) if morning_logs else None,
            "status": (sample or {}).get("status"),
            "eligibility_reason_code": (sample or {}).get("eligibility_reason_code"),
            "prior_pair_id": ((sample or {}).get("prior_resolution") or {}).get("pair_id"),
            "note": (
                "Morning Nov 4 next_session polls used oldest pending "
                "2026-10-28->2026-10-29 before fix landed; correctly no soak credit."
            ),
        },
        "soak_test_failures_triage": {
            "tests": [
                "test_d2_4l_multi_session_soak.py::TestSchedulePairing::test_weekday_pair",
                "test_d2_4l_multi_session_soak.py::TestSchedulePairing::test_plan_three_pairs_chained",
                "test_d2_4l_multi_session_soak.py::TestSoakLedger::test_preflight_does_not_activate",
            ],
            "classification": "CONFIGURATION / TEST ASSUMPTION",
            "readiness_risk": False,
            "explanation": (
                "Tests assert schedule_config.activation.windows_task_enabled and "
                "unattended_enabled are False (pre-activation defaults). Live "
                "schedule_config intentionally has both True for the approved local "
                "Windows poller. Pairing logic itself is correct; failures do not "
                "indicate soak or safety regressions. Do not disable the scheduler "
                "to make these assertions pass."
            ),
        },
        "safety": safety_snapshot(),
        "orders_submitted": 0,
        "trading_enabled": False,
        "backfill": False,
    }

    out_dir = DATA_CACHE_DIR / "evidence" / f"d2_4l_status_{now.strftime('%Y%m%dT%H%M%SZ')}"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "D2_4L_FINAL_OBSERVATION_INTERIM.json"
    path.write_text(json.dumps(out, indent=2, default=str), encoding="utf-8")
    md = out_dir / "D2_4L_FINAL_OBSERVATION_INTERIM.md"
    md.write_text(
        f"""# D2.4L Final Observation — Interim Status

**Generated:** {out['generated_at_utc']} ({out['generated_at_et']})
**Verdict:** **{out['verdict']}** — {out['verdict_reason']}

## 1. Task Scheduler uses fixed code — YES

- Task `StockAnalysis\\D24L_Observation_Poll` **Enabled / Ready**
- `run_poll.cmd` → backend `PYTHONPATH` + `scratch/run_d2_4l_unattended.py poll`
- Live `resolve-prior` returns day-matched selection fields
- `windows_tasks_activated`: **{out['task_scheduler']['windows_tasks_activated']}** (left active)

## 2. Three soak-test failures — configuration, not readiness risk

{out['soak_test_failures_triage']['explanation']}

## 3–4. Scheduler active; next legitimate pair

| Item | Value |
|---|---|
| Completed | {st['observed_completed_pairs']}/3 — {st['completed_pair_ids']} |
| Stale retained (no credit) | {out['soak_status']['stale_retained_no_credit']} |
| Nov 4 next_session | Missed under pre-fix selection |
| Next earnable | Post-close **2026-11-04** 16:30–17:15 ET → next-session **2026-11-05** 09:45–10:30 ET |

## 5–6. Pending

Await automatic post-close then next-session. If soak reaches 3/3, rerun D2.6 readiness (USER_POLICY + PLTR exclusion). No backfill / no orders / no deploy.
""",
        encoding="utf-8",
    )
    print(path)
    print(md)
    print("VERDICT", out["verdict"])


if __name__ == "__main__":
    main()
