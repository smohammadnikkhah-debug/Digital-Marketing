"""D2.6C operator catch-up post-close (manual; no scheduler; no broker orders).

Usage (from stockanalysis/web_app/backend):

  python scratch/run_d2_6c_pilot_catchup.py describe
  python scratch/run_d2_6c_pilot_catchup.py dry-run
  python -u scratch/run_d2_6c_pilot_catchup.py run --authorize-live-scan

Catch-up evidence is NEVER soak-eligible and NEVER auto-promoted to pilot source
under policy D2_6C_NO_AUTO_CATCHUP_PROMOTION.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from app.services.pilot_catchup_refresh import (  # noqa: E402
    describe_catchup_prerequisites,
    run_operator_catchup_post_close,
)


def _print(payload: dict) -> int:
    print(json.dumps(payload, indent=2, default=str), flush=True)
    status = str(payload.get("status") or "")
    if status == "ABORTED_SAFETY":
        return 2
    if status == "DRY_RUN_NO_SCAN":
        return 0
    if status == "COMPLETED_CATCHUP_NOT_PILOT_ELIGIBLE":
        return 0
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="D2.6C operator catch-up post-close (no unattended scheduling)"
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("describe", help="Show prerequisites and safety boundaries")
    sub.add_parser("dry-run", help="Safety + prerequisite check without scanning")
    p_run = sub.add_parser(
        "run",
        help="Operator-authorized live catch-up scan (explicit flag required)",
    )
    p_run.add_argument(
        "--authorize-live-scan",
        action="store_true",
        help="Required. Without this flag no Yahoo/universe scan is performed.",
    )
    p_run.add_argument(
        "--fresh",
        action="store_true",
        help="Do not resume a same-day checkpoint (full restart)",
    )
    args = parser.parse_args()

    if args.cmd == "describe":
        return _print(describe_catchup_prerequisites())
    if args.cmd == "dry-run":
        return _print(run_operator_catchup_post_close(authorize_live_scan=False))
    if args.cmd == "run":
        return _print(
            run_operator_catchup_post_close(
                authorize_live_scan=bool(args.authorize_live_scan),
                resume=not bool(args.fresh),
            )
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
