import re
from pathlib import Path

text = Path(r"../../dist/assets/index-DS_qXKeo.js").read_text(encoding="utf-8", errors="ignore")
m = re.search(r"On=typeof window<`u`&&window\.location\.pathname\.startsWith\(`/stockanalysis`\)\?`([^`]+)`:`([^`]+)`", text)
print("On groups", m.groups() if m else None)
# login / token set
for term in ["login", "setItem(`adaptive_token", "admin_key", "STOCKANALYSIS"]:
    print(term, text.count(term))
idx = text.find("setItem(`adaptive_token")
print(text[idx - 200 : idx + 400] if idx >= 0 else "no setItem")
