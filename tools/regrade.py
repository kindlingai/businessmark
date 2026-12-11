#!/usr/bin/env python3
"""Deterministically re-grade saved BusinessMark episodes against the CURRENT task files (no model calls).

Usage: regrade.py IN.json OUT.json [--tasks tasks] [--check]
Rebuilds each episode's sandbox from the saved final_state + tool_trace and transcript, re-runs
grade_episode, and re-aggregates. --check: report any episode whose score changes (use with unchanged
tasks to prove the regrade is exact).
"""
import argparse, json, sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
from businessmark import load_tasks  # noqa: E402
from grader import grade_episode, aggregate_suite_results, render_markdown_report  # noqa: E402
from sandbox import Sandbox, ToolExecutionResult  # noqa: E402


def final_response(ep):
    texts = [m.get("content") for m in ep["transcript"] if m.get("role") == "assistant"
             and isinstance(m.get("content"), str) and m["content"].strip()]
    return texts[-1] if texts else ""


def regrade_ep(task, ep):
    sb = Sandbox(task)
    sb.state = ep["final_state"]
    sb.tool_trace = [ToolExecutionResult(**{k: v for k, v in t.items()}) for t in ep["tool_trace"]]
    m = ep["metrics"]
    episode = {"messages": ep["transcript"], "final_response": final_response(ep),
               "stop_reason": m.get("stop_reason", "completed"), "api_error": m.get("api_error"), "turns": []}
    return grade_episode(task, sb, episode).to_dict()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("inp", type=Path); ap.add_argument("out", type=Path)
    ap.add_argument("--tasks", type=Path, default=ROOT / "tasks"); ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    tasks = {t["task_id"]: t for t in load_tasks(a.tasks)}
    d = json.loads(a.inp.read_text())
    eps, changed = [], []
    for ep in d["episodes"]:
        g = regrade_ep(tasks[ep["task_id"]], ep)
        old = ep["grade"]["score"]
        if abs(g["score"] - old) > 1e-9 or g["passed"] != ep["grade"]["passed"]:
            changed.append((ep["task_id"], ep.get("run_index"), round(old, 4), round(g["score"], 4)))
        ep = dict(ep); ep["grade"] = g; eps.append(ep)
    meta = {**d.get("metadata", {}), "regraded_from": str(a.inp), "regraded_tasks": str(a.tasks)}
    rep = aggregate_suite_results(eps, meta)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    a.out.with_suffix(".md").write_text(render_markdown_report(rep))
    h = rep["headline"]
    print(f"[regrade] {a.inp.name}: changed {len(changed)}/{len(eps)} -> solved {h['solved_pow_k_tasks']}/{h['tasks_evaluated']} mean {h['task_mean_pct']:.2f}%")
    for c in changed:
        print("   ", c)
    return 1 if (a.check and changed) else 0


if __name__ == "__main__":
    raise SystemExit(main())
