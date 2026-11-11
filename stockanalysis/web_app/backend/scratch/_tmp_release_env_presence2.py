from __future__ import annotations

import sys
from pathlib import Path

DM = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(DM))
sys.path.insert(0, str(DM / "stockanalysis" / "web_app" / "backend"))

WATCH = {
    "ALPACA_API_KEY",
    "ALPACA_SECRET_KEY",
    "ALPACA_ENV",
    "ALPACA_TRADING_URL",
    "ALPACA_EXECUTION_ENABLED",
    "LIVE_TRADING_ENABLED",
    "STOCKANALYSIS_ADMIN_KEY",
    "IBKR_EMERGENCY_STOP",
}

for fp in [DM / ".env", DM / "alpaca_adapter" / ".env"]:
    print("FILE", fp, "exists", fp.exists())
    if not fp.exists():
        continue
    for line in fp.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        if k in WATCH:
            print(f"  {k}=SET(len={len(v)})" if v else f"  {k}=EMPTY")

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

print("ALPACA_SUBMISSION_GATE_DISABLED", ALPACA_SUBMISSION_GATE_DISABLED)
print("ALPACA_EXECUTION_ENABLED", ALPACA_EXECUTION_ENABLED)
print("LIVE_TRADING_ENABLED", LIVE_TRADING_ENABLED)
print("TRADING_EXECUTION_ENABLED", TRADING_EXECUTION_ENABLED)
print("STAGE_APPROVAL_ENABLED", STAGE_APPROVAL_ENABLED)
print("STAGE_SUBMISSION_ENABLED", STAGE_SUBMISSION_ENABLED)
print("NON_EXECUTING_BUILD_GUARD", NON_EXECUTING_BUILD_GUARD)
print("IBKR_EMERGENCY_STOP", IBKR_EMERGENCY_STOP)
print("submission_permitted", submission_gates_status()["submission_permitted"])

# Proxy routing check
proxy = (DM / "routes" / "stockanalysisProxy.js").read_text(encoding="utf-8")
print("proxy_allows_/api/portfolio", "'/api/portfolio'" in proxy)
print("proxy_admin_key_missing_guard", "STOCKANALYSIS_ADMIN_KEY_MISSING" in proxy)

# Frontend build artifact markers
sa_dist = Path(r"C:\Users\zeiva\OneDrive\Desktop\Project\StockAnalysis\web_app\frontend\dist")
dm_dist = DM / "stockanalysis" / "dist"
print("SA_frontend_dist_exists", sa_dist.exists())
print("DM_stockanalysis_dist_exists", dm_dist.exists())
if sa_dist.exists():
    js = list((sa_dist / "assets").glob("index-*.js"))
    print("SA_build_js", [p.name for p in js])
    text = js[0].read_text(encoding="utf-8", errors="ignore") if js else ""
    print("SA_build_has_alpaca_paper_tab", "alpaca-paper" in text)
    print("SA_build_has_alpaca_api", "/portfolio/alpaca/" in text)
if dm_dist.exists():
    js = list((dm_dist / "assets").glob("index-*.js"))
    print("DM_dist_js", [p.name for p in js][:3])
    text = js[0].read_text(encoding="utf-8", errors="ignore") if js else ""
    print("DM_dist_has_alpaca_paper_tab", "alpaca-paper" in text)
    print("DM_dist_has_alpaca_api", "/portfolio/alpaca/" in text)

# app.yaml alpaca secrets
yaml = (DM / ".do" / "app.yaml").read_text(encoding="utf-8")
for k in ("ALPACA_API_KEY", "ALPACA_SECRET_KEY", "ALPACA_ENV", "ALPACA_EXECUTION_ENABLED"):
    print(f"app_yaml_has_{k}", k in yaml)
