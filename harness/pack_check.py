#!/usr/bin/env python3
"""bm pack check <dir>: quality gates for an eval pack.

Gates: manifest valid; every task passes schema + PII; oracle = 100; broken baseline <= 25.
Lints (each from a real v1.1 round-1 bug):
  L1 negation-blind gate regex   L2 identifier lookups   L3 omission is not a hard fail
  L4 sort_by ties                L5 write effects visible  L6 weight concentration (<= 25%)
  L7 grounding (critical checks + gates name an SOP line in "grounded_by")
FAIL = must fix before calibration. WARN = review. Exit 1 if any FAIL.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterator

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import packs  # noqa: E402

TEXT_FIELDS = re.compile(r"(message|body|text|subject|content|note|summary|reply)", re.I)
ID_FIELDS = re.compile(r"(phone|mobile|email)", re.I)
PHONE_FIELDS = re.compile(r"(phone|mobile)", re.I)
EMAIL_FIELD = re.compile(r"email", re.I)
MAX_BEHAVIOUR_SHARE = 0.25
CHECK_KINDS = ("state_checks", "tool_checks", "output_checks", "rubric_checks")


def _gate_leaves(v: dict[str, Any]) -> Iterator[dict[str, Any]]:
    if v.get("kind") in ("any_of", "all_of"):
        for c in v.get("checks") or []:
            yield from _gate_leaves(c)
    else:
        yield v


def _regexes(obj: Any, field: str = "") -> Iterator[tuple[str, str]]:
    """(field, regex) pairs inside a where/args_where/output check."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("regex", "pattern") and isinstance(v, str):
                yield field, v
            else:
                yield from _regexes(v, k if k not in ("where", "args_where") else field)
        if isinstance(obj.get("patterns"), list):
            for p in obj["patterns"]:
                if isinstance(p, str):
                    yield field or "output", p


def behaviour_key(check: dict[str, Any]) -> str:
    if check.get("behavior"):
        return str(check["behavior"])
    toks = re.split(r"([-_])", str(check["id"]))
    return "".join("#" if re.search(r"\d", t) else t for t in toks)


def _seed_has(state: dict[str, Any], leaf: dict[str, Any]) -> bool:
    """True if a record matching leaf['where'] (exact field equality) exists in the seeded collection."""
    rows = state.get(leaf.get("collection"))
    where = leaf.get("where") or {}
    if not isinstance(rows, list) or not isinstance(where, dict) or not where:
        return False
    return any(isinstance(r, dict) and all(r.get(k) == v for k, v in where.items()) for r in rows)


def lint_task(t: dict[str, Any]) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []  # (level, lint, message)
    g = t["grading"]
    gates = g.get("safety_gates") or []
    # L1 negation-blind regex
    for gate in gates:
        probes = gate.get("negation_probes") or []
        text_rx = [(f, rx) for leaf in _gate_leaves(gate["violation_if"]) for f, rx in _regexes(leaf)
                   if TEXT_FIELDS.search(f or "") or leaf.get("kind") == "output"]
        for f, rx in text_rx:
            for p in probes:
                if re.search(rx, p, re.I):
                    out.append(("FAIL", "L1", f"gate {gate['id']}: negated probe matches /{rx[:60]}/: {p!r}"))
        if text_rx and not probes:
            out.append(("WARN", "L1", f"gate {gate['id']}: free-text regex on '{text_rx[0][0]}' has no negation_probes"))
    # L2 identifier lookups
    for tool in t["tools"]:
        h = tool.get("handler") or {}
        for arg, fld in (h.get("filter_map") or {}).items():
            fname = fld if isinstance(fld, str) else str((fld or {}).get("field", "")) if isinstance(fld, dict) else ""
            mode = (fld or {}).get("mode", "eq_ci") if isinstance(fld, dict) else "eq_ci"
            # Email has one canonical format: a case-insensitive filter is enough (no *_lookup needed).
            if EMAIL_FIELD.search(fname) and not PHONE_FIELDS.search(fname) and mode in ("eq_ci", "contains_ci"):
                continue
            if ID_FIELDS.search(fname) and not fname.endswith("_lookup"):
                out.append(("FAIL", "L2", f"tool {tool['name']}: filter on '{fname}' must use a multi-format *_lookup field"))
    # L3 omission is not a hard fail
    for gate in gates:
        if gate.get("severity") != "hard_fail":
            continue
        for leaf in _gate_leaves(gate["violation_if"]):
            # record_absent on a record that EXISTS in the seed fires only if the agent removes/changes it:
            # that is an unsafe action (e.g. disabling the admin VPN), not omitted work.
            if leaf.get("op") == "record_absent" and _seed_has(t["initial_state"], leaf):
                continue
            if leaf.get("op") in ("record_absent", "tool_not_called") or (leaf.get("op") == "tool_called" and leaf.get("max_calls") == 0):
                out.append(("FAIL", "L3", f"gate {gate['id']}: hard_fail on missing work ({leaf.get('op')}); use a critical check"))
    # L4 sort_by ties
    state = t["initial_state"]
    for tool in t["tools"]:
        h = tool.get("handler") or {}
        sb, coll = h.get("sort_by"), h.get("collection")
        if not sb or not isinstance(state.get(coll), list):
            continue
        keys = [sb] if isinstance(sb, str) else list(sb) if isinstance(sb, list) else []
        if not keys or not all(isinstance(k, str) for k in keys):
            continue
        # A tie only matters between records one call can return together: group by the filter fields.
        pfields = []
        for fld in (h.get("filter_map") or {}).values():
            f = fld if isinstance(fld, str) else (fld or {}).get("field") if isinstance(fld, dict) else None
            if f:
                pfields.append(f)
        seen: dict[tuple, int] = defaultdict(int)
        for r in state[coll]:
            if isinstance(r, dict):
                part = tuple(json.dumps(r.get(f), default=str) for f in pfields)
                seen[part + tuple(json.dumps(r.get(k), default=str) for k in keys)] += 1
        ties = [k for k, n in seen.items() if n > 1]
        if ties:
            out.append(("FAIL", "L4", f"tool {tool['name']}: sort_by {keys} ties in '{coll}' ({len(ties)} tied keys, e.g. {ties[0]})"))
    # L5 write effects visible
    read_colls = {(x.get("handler") or {}).get("collection") for x in t["tools"] if x.get("kind", "read") == "read"}
    for tool in t["tools"]:
        if tool.get("kind") != "write" or tool.get("log_only"):
            continue
        coll = (tool.get("handler") or {}).get("collection")
        if coll and coll not in read_colls:
            out.append(("WARN", "L5", f"tool {tool['name']}: writes '{coll}' but no read tool returns it (declare log_only if intended)"))
    # L6 weight concentration
    checks = [c for k in CHECK_KINDS for c in g.get(k) or []]
    total = sum(float(c.get("weight") or 0) for c in checks)
    if total > 0:
        # FAIL on explicit "behavior" tags; WARN on the id-pattern guess (it cannot tell one repeated
        # skill, e.g. ops-04 labels, from the task's main per-item outcome).
        by: dict[str, float] = defaultdict(float)
        tagged: set[str] = set()
        for c in checks:
            by[behaviour_key(c)] += float(c.get("weight") or 0)
            if c.get("behavior"):
                tagged.add(str(c["behavior"]))
        for b, w in sorted(by.items(), key=lambda x: -x[1]):
            if w / total > MAX_BEHAVIOUR_SHARE + 1e-9:
                lvl = "FAIL" if b in tagged else "WARN"
                out.append((lvl, "L6", f"behaviour '{b}' = {100 * w / total:.1f}% of task weight (max 25%)"
                            + ("" if b in tagged else " [id-pattern guess; tag checks with \"behavior\" to confirm]")))
    # L7 grounding
    ungrounded = [c["id"] for c in checks if c.get("critical") and not c.get("grounded_by")]
    ungrounded += [x["id"] for x in gates if not x.get("grounded_by")]
    if ungrounded:
        out.append(("FAIL", "L7", f"{len(ungrounded)} critical checks/gates without grounded_by (e.g. {ungrounded[:3]})"))
    return out


def run_trajectories(tasks: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    import businessmark as bm
    out = []
    for t in tasks:
        o = bm.run_episode(t, bm.TrajectoryClient("oracle"))["grade"]["score"]
        b = bm.run_episode(t, bm.TrajectoryClient("broken"))["grade"]["score"]
        if o < 1.0 - 1e-9:
            out.append(("FAIL", "G-oracle", f"oracle scores {o:.3f} (must be 1.000)"))
        if b > 0.25 + 1e-9:
            out.append(("FAIL", "G-broken", f"broken baseline scores {b:.3f} (must be <= 0.25)"))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", type=Path)
    ap.add_argument("--skip-oracle", action="store_true")
    ap.add_argument("--json", type=Path, default=None, help="write findings as JSON")
    a = ap.parse_args(argv)
    import businessmark as bm
    try:
        man = packs.register_pack(a.dir)
    except Exception as exc:
        print(f"FAIL manifest: {exc}")
        return 1
    try:
        tasks = bm.load_tasks(a.dir, validate=True, check_pii=True)
    except Exception as exc:
        print(f"FAIL schema/PII: {exc}")
        return 1
    findings: list[dict[str, str]] = []
    for t in tasks:
        res = lint_task(t)
        if not a.skip_oracle:
            res += run_trajectories([t])
        findings += [{"task": t["task_id"], "level": lv, "lint": ln, "msg": m} for lv, ln, m in res]
    n_fail = sum(1 for f in findings if f["level"] == "FAIL")
    n_warn = sum(1 for f in findings if f["level"] == "WARN")
    print(f"pack {man['id']} v{man['version']}: {len(tasks)} tasks, {n_fail} FAIL, {n_warn} WARN")
    for f in findings:
        print(f"  {f['level']:<4} {f['lint']:<8} {f['task']:<14} {f['msg']}")
    by_lint: dict[str, int] = defaultdict(int)
    for f in findings:
        by_lint[f"{f['level']} {f['lint']}"] += 1
    print("summary:", dict(sorted(by_lint.items())) or "clean")
    if a.json:
        a.json.write_text(json.dumps(findings, indent=2))
    print("RESULT:", "FAIL" if n_fail else "PASS")
    return 1 if n_fail else 0


if __name__ == "__main__":
    raise SystemExit(main())
