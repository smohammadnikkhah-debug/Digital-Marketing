import re
from pathlib import Path

text = Path(r"../../dist/assets/index-DS_qXKeo.js").read_text(encoding="utf-8", errors="ignore")
print("adaptive_token", text.count("adaptive_token"))
print("X-Admin-Key", text.count("X-Admin-Key"))
print("X-Admin", text.count("X-Admin"))
for m in re.finditer(r"On=.{0,80}", text):
    s = m.group(0)
    if "api" in s.lower() or "/" in s:
        print("On cand", s[:100])
# extract paper order component chunk around Limit Price with more context
idx = text.find("Limit Price ($ USD)")
print("limit idx", idx)
print(text[idx - 2500 : idx + 3500][:6000])
