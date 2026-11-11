"""Print env key presence only (no secret values)."""
from __future__ import annotations

import os
from pathlib import Path

KEYS = [
    "ALPACA_API_KEY",
    "ALPACA_SECRET_KEY",
    "ALPACA_EXECUTION_ENABLED",
    "LIVE_TRADING_ENABLED",
    "TRADING_EXECUTION_ENABLED",
    "ALPACA_EMERGENCY_STOP",
    "IBKR_EMERGENCY_STOP",
    "STOCKANALYSIS_ADMIN_KEY",
    "ALPACA_ENV",
    "ALPACA_TRADING_URL",
    "ALPACA_DATA_URL",
    "ALPACA_DATA_FEED",
    "ENVIRONMENT",
]

print("=== process env presence ===")
for k in KEYS:
    v = os.environ.get(k)
    if v is None or v == "":
        print(f"{k}=MISSING")
    else:
        print(f"{k}=SET(len={len(v)})")

root = Path(__file__).resolve().parents[4]  # Digital Marketing
print("=== .env files (paths only) ===")
for p in root.rglob(".env*"):
    if "node_modules" in p.parts:
        continue
    print(p)


# Import app config defaults for safety gates (development process)
os.environ.setdefault("ENVIRONMENT", "development")
import sys

backend = Path(__file__).resolve().parents[1]
if str(backend) not in sys.path:
    sys.path.insert(0, str(backend))

from app.config import (  # noqa: E402
    ALPACA_EXECUTION_ENABLED,
    IBKR_EMERGENCY_STOP,
    LIVE_TRADING_ENABLED,
    TRADING_EXECUTION_ENABLED,
)
from app.services.alpaca_guarded_lifecycle import (  # noqa: E402
    ALPACA_SUBMISSION_GATE_DISABLED,
    submission_gates_status,
)
from app.services.order_proposal_engine import (  # noqa: E402
    STAGE_APPROVAL_ENABLED,
    STAGE_SUBMISSION_ENABLED,
)
from alpaca_adapter.alpaca_paper_adapter import NON_EXECUTING_BUILD_GUARD  # noqa: E402

print("=== code-level safety gates ===")
print(f"ALPACA_SUBMISSION_GATE_DISABLED={ALPACA_SUBMISSION_GATE_DISABLED}")
print(f"ALPACA_EXECUTION_ENABLED={ALPACA_EXECUTION_ENABLED}")
print(f"LIVE_TRADING_ENABLED={LIVE_TRADING_ENABLED}")
print(f"TRADING_EXECUTION_ENABLED={TRADING_EXECUTION_ENABLED}")
print(f"STAGE_APPROVAL_ENABLED={STAGE_APPROVAL_ENABLED}")
print(f"STAGE_SUBMISSION_ENABLED={STAGE_SUBMISSION_ENABLED}")
print(f"NON_EXECUTING_BUILD_GUARD={NON_EXECUTING_BUILD_GUARD}")
print(f"IBKR_EMERGENCY_STOP={IBKR_EMERGENCY_STOP}")
print("submission_gates_status=", submission_gates_status())
