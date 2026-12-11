#!/usr/bin/env python3
"""Write packs/<id>/refs/SPEED_REF.json: per-task median wall seconds from reference report(s).

Usage: make_speed_ref.py LABEL OUT.json REPORT.json [REPORT2.json ...]
(core pack ref: packs/core/refs/SPEED_REF.json; each pack keeps its own ref.)
Later reports override earlier ones per task (e.g. a rerun of one fixed task).
"""
import json, statistics, sys
from pathlib import Path
from datetime import datetime, timezone

label, out, *reports = sys.argv[1:]
tasks = {}
for f in reports:
    d = json.load(open(f))
    per = {}
    for e in d["episodes"]:
        if e["metrics"].get("stop_reason") == "api_error":
            continue
        per.setdefault(e["task_id"], []).append(e["metrics"]["wall_ms"] / 1000.0)
    for t, v in per.items():
        tasks[t] = round(statistics.median(v), 1)
json.dump({"reference": label, "created_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
           "sources": [Path(r).name for r in reports], "unit": "median wall seconds per task", "tasks": dict(sorted(tasks.items()))},
          open(out, "w"), indent=2)
print(f"{out}: {len(tasks)} tasks", tasks)
