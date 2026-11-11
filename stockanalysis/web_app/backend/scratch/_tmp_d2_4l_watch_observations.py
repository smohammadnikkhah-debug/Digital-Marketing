"""Poll soak/logs until post-close then next-session complete (read-only).

Prints AGENT_LOOP_TICK lines for local monitored wakeups. Does not force-run slots.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from app.config import DATA_CACHE_DIR
from app.services.multi_session_soak import soak_status
from app.services.observation_schedule import NY_TZ, should_run_slot
from app.services.unattended_observation import resolve_prior_post_close_bundle


LOG_DIR = DATA_CACHE_DIR / "observation" / "unattended" / "logs"


def _latest(glob_pat: str):
    files = sorted(LOG_DIR.glob(glob_pat), key=lambda p: p.stat().st_mtime, reverse=True)
    return files[0] if files else None


def snapshot() -> dict:
    now = datetime.now(timezone.utc)
    st = soak_status()
    prior = resolve_prior_post_close_bundle(now_utc=now)
    pc_log = _latest("*_post_close.json")
    ns_log = _latest("*_next_session.json")
    pc = {}
    ns = {}
    if pc_log:
        try:
            pc = json.loads(pc_log.read_text(encoding="utf-8"))
        except Exception as exc:
            pc = {"error": str(exc), "path": str(pc_log)}
    if ns_log:
        try:
            ns = json.loads(ns_log.read_text(encoding="utf-8"))
        except Exception as exc:
            ns = {"error": str(exc), "path": str(ns_log)}
    return {
        "ts_et": now.astimezone(NY_TZ).isoformat(),
        "soak_complete": st.get("soak_complete"),
        "observed_completed_pairs": st.get("observed_completed_pairs"),
        "completed_pair_ids": st.get("completed_pair_ids"),
        "pending": st.get("pending_post_close_pair_ids"),
        "prior": {
            "found": prior.get("found"),
            "reason_code": prior.get("reason_code"),
            "pair_id": prior.get("pair_id"),
            "today_ny": prior.get("today_ny"),
            "stale": prior.get("stale_pending_pair_ids"),
            "future": prior.get("future_pending_pair_ids"),
        },
        "slot_post_close": should_run_slot("post_close_research", now_utc=now).get("reason_code"),
        "slot_next_session": should_run_slot("next_session_validate", now_utc=now).get(
            "reason_code"
        ),
        "latest_post_close": {
            "path": str(pc_log) if pc_log else None,
            "status": pc.get("status"),
            "eligible": pc.get("eligible"),
            "pair_id": pc.get("pair_id") or (pc.get("prior_resolution") or {}).get("pair_id"),
            "run_id": pc.get("run_id"),
        },
        "latest_next_session": {
            "path": str(ns_log) if ns_log else None,
            "status": ns.get("status"),
            "eligible": ns.get("eligible"),
            "pair_id": ns.get("pair_id") or (ns.get("prior_resolution") or {}).get("pair_id"),
            "run_id": ns.get("run_id"),
        },
    }


def main() -> None:
    # Phase A: wait for Nov 4 post_close eligible (up to ~90 minutes)
    deadline_pc = time.time() + 90 * 60
    saw_pc = False
    while time.time() < deadline_pc:
        snap = snapshot()
        print(
            "AGENT_LOOP_TICK_d24l_watch "
            + json.dumps(
                {"phase": "await_post_close", "prompt": "Check D2.4L post-close progress", **snap},
                default=str,
            ),
            flush=True,
        )
        if (
            snap["latest_post_close"].get("status") == "COMPLETED"
            and snap["latest_post_close"].get("eligible") is True
            and str(snap["latest_post_close"].get("run_id") or "").startswith("d2_4l_20261104")
        ) or (
            any(str(p).startswith("2026-11-04->") for p in (snap.get("pending") or []))
        ):
            saw_pc = True
            print(
                "AGENT_LOOP_TICK_d24l_watch "
                + json.dumps(
                    {
                        "phase": "post_close_seen",
                        "prompt": "Post-close observed; continue to next-session",
                        **snap,
                    },
                    default=str,
                ),
                flush=True,
            )
            break
        # Poll slowly outside window; tighten once post-close slot opens.
        sleep_s = 120 if snap.get("slot_post_close") == "IN_WINDOW" else 300
        time.sleep(sleep_s)

    if not saw_pc:
        print(
            "AGENT_LOOP_TICK_d24l_watch "
            + json.dumps(
                {
                    "phase": "post_close_timeout",
                    "prompt": "Post-close not confirmed within window; report NO-GO interim",
                    **snapshot(),
                },
                default=str,
            ),
            flush=True,
        )

    # Phase B: wait through to Nov 5 next_session window (~18h), poll every 10 minutes
    deadline_ns = time.time() + 20 * 3600
    while time.time() < deadline_ns:
        snap = snapshot()
        print(
            "AGENT_LOOP_TICK_d24l_watch "
            + json.dumps(
                {
                    "phase": "await_next_session",
                    "prompt": "Check D2.4L next-session / soak 3/3",
                    **snap,
                },
                default=str,
            ),
            flush=True,
        )
        if snap.get("soak_complete") or snap.get("observed_completed_pairs", 0) >= 3:
            print(
                "AGENT_LOOP_TICK_d24l_watch "
                + json.dumps(
                    {
                        "phase": "soak_complete",
                        "prompt": "Soak 3/3 — write final D2.4L report and run D2.6 readiness",
                        **snap,
                    },
                    default=str,
                ),
                flush=True,
            )
            return
        # Eligible next_session for Nov 5 pair
        if (
            snap["latest_next_session"].get("status") == "COMPLETED"
            and snap["latest_next_session"].get("eligible") is True
            and "2026-11-05" in str(snap["latest_next_session"].get("pair_id") or "")
        ):
            print(
                "AGENT_LOOP_TICK_d24l_watch "
                + json.dumps(
                    {
                        "phase": "next_session_seen",
                        "prompt": "Next-session observed — write final D2.4L status report",
                        **snap,
                    },
                    default=str,
                ),
                flush=True,
            )
            return
        time.sleep(600)

    print(
        "AGENT_LOOP_TICK_d24l_watch "
        + json.dumps(
            {
                "phase": "next_session_timeout",
                "prompt": "Next-session not confirmed — write final NO-GO D2.4L report",
                **snapshot(),
            },
            default=str,
        ),
        flush=True,
    )


if __name__ == "__main__":
    main()
