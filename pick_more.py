# -*- coding: utf-8 -*-
"""从候选池里挑出「还没入库」的 AppID，写成待采清单（第 6 步扩量用）。"""

import json
import sqlite3
from pathlib import Path

BASE = Path(__file__).resolve().parent
pool = json.loads((BASE / "data" / "pool.json").read_text(encoding="utf-8"))["items"]

conn = sqlite3.connect(str(BASE / "steam.db"))
have = {str(r[0]) for r in conn.execute("SELECT app_id FROM games")}

# 评分档优先级：先要有档位的，再要褒贬不一，最后才补「评价较少」
ORDER = ["overwhelming", "very_positive", "mostly_positive", "mixed",
         "mostly_negative", "negative", "very_negative", "few"]

buckets = {k: [] for k in ORDER}
for app_id, item in pool.items():
    if app_id in have:
        continue
    lv = item.get("review_level") or "few"
    buckets.setdefault(lv, []).append((item.get("review_count") or 0, app_id))

picked = []
TARGET = 1000
for lv in ORDER:
    items = sorted(buckets.get(lv, []), reverse=True)
    for cnt, app_id in items:
        if len(picked) >= TARGET:
            break
        picked.append(app_id)

(BASE / "data" / "appids2.txt").write_text("\n".join(picked) + "\n", encoding="utf-8")
print("候选池 %d，库内已有 %d，新增待采 %d" % (len(pool), len(have), len(picked)))
