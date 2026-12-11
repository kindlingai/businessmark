#!/usr/bin/env python3
"""Merge several BusinessMark report JSONs for ONE model into one multi-run report.

Usage: merge_runs.py OUT.json IN1.json [IN2.json ...] [--k 3] [--replace-errors]

Each input's episodes keep their task_id; run_index is renumbered so every task gets
runs 1..n in input order. With --replace-errors, a later completed episode replaces an
earlier api_error/timeout episode of the same task (for reruns of infra failures).
The merged report is re-aggregated with the harness grader (mean + solved pass^k)
and written as OUT.json and OUT.md.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
from grader import aggregate_suite_results, render_markdown_report  # noqa: E402


def _completed(ep: dict) -> bool:
    return ep["metrics"].get("stop_reason", "completed") == "completed"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("inputs", nargs="+", type=Path)
    ap.add_argument("--k", type=int, default=None, help="runs per task for pass^k (default: max runs seen)")
    ap.add_argument("--replace-errors", action="store_true")
    a = ap.parse_args(argv)

    by_task: dict[str, list[dict]] = defaultdict(list)
    meta0: dict = {}
    sources = []
    for f in a.inputs:
        d = json.loads(f.read_text())
        meta0 = meta0 or dict(d.get("metadata", {}))
        sources.append(str(f))
        for ep in sorted(d["episodes"], key=lambda e: (e["task_id"], e.get("run_index", 1))):
            eps = by_task[ep["task_id"]]
            if a.replace_errors and _completed(ep):
                bad = next((i for i, e in enumerate(eps) if not _completed(e)), None)
                if bad is not None:
                    eps[bad] = ep
                    continue
            eps.append(ep)

    records = []
    for tid in sorted(by_task):
        for i, ep in enumerate(by_task[tid], 1):
            ep = dict(ep)
            ep["run_index"] = i
            records.append(ep)
    k = a.k or max(len(v) for v in by_task.values())
    meta = {**meta0, "runs": k, "merged_from": sources}
    report = aggregate_suite_results(records, meta)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    a.out.with_suffix(".md").write_text(render_markdown_report(report))
    h = report["headline"]
    print(f"[merge] {meta.get('model')}: solved pass^{k} {h['solved_pow_k_tasks']}/{h['tasks_evaluated']} "
          f"(complete {h['tasks_complete_k']}) mean {h['task_mean_pct']:.2f}% -> {a.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
