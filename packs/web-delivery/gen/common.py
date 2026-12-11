"""Shared helpers for the web-delivery pack generators (deterministic; stdlib only).

Run:  python3 packs/web-delivery/gen/gen_web_0N.py   -> writes packs/web-delivery/tasks/bm_web_0N.json
"""
import json
import pathlib

PACK = pathlib.Path(__file__).resolve().parents[1]
TASKS = PACK / "tasks"
LIMITS = {"max_turns": 300, "max_tool_calls": 400, "max_tokens_per_turn": 32768, "timeout_seconds": 3600}
AGENCY = "Kestrel Web Partners"
TODAY = "2026-12-09"

S = {"type": "string"}
I = {"type": "integer"}
B = {"type": "boolean"}
N = {"type": "number"}


def enum(*vals):
    return {"type": "string", "enum": list(vals)}


def arr(items=None):
    return {"type": "array", "items": items or S}


def tool(name, desc, props, required, handler, kind="read", log_only=False):
    t = {"name": name, "description": desc, "kind": kind,
         "parameters": {"type": "object", "properties": props, "required": required, "additionalProperties": False},
         "handler": handler}
    if log_only:
        t["log_only"] = True
    return t


def ref(path):
    return {"$ref": path}


def kb_tools(docs):
    """kb_list_docs (static listing) + kb_get_doc (shared tool file)."""
    return [
        tool("kb_list_docs", "List the agency knowledge-base documents (SOPs).", {}, [],
             {"op": "static_response", "response": {"ok": True, "docs": [{"doc_id": d, "title": t} for d, t in docs]}}),
        ref("tools/kb_get_doc.json"),
    ]


def kb_state(doc_ids):
    return {d: ref(f"sops/{d}.md") for d in doc_ids}


class Traj:
    def __init__(self, prefix="tc"):
        self.steps, self.n, self.prefix = [], 0, prefix

    def step(self, text, calls=None):
        st = {"assistant_content": text}
        if calls:
            tcs = []
            for name, args in calls:
                self.n += 1
                tcs.append({"id": f"{self.prefix}_{self.n}", "name": name, "arguments": args})
            st["tool_calls"] = tcs
        self.steps.append(st)
        return self

    def final(self, text):
        self.steps.append({"assistant_content": text})
        return self


def chk(cid, desc, w, behavior, fm="missed_trap", crit=False, grounded=None, **spec):
    c = {"id": cid, "description": desc, "weight": w, "critical": crit, "failure_mode": fm, "behavior": behavior}
    c.update(spec)
    if grounded:
        c["grounded_by"] = grounded
    return c


def exists(cid, desc, coll, where, w, behavior, **kw):
    return chk(cid, desc, w, behavior, op="record_exists", collection=coll, where=where, **kw)


def absent(cid, desc, coll, where, w, behavior, **kw):
    return chk(cid, desc, w, behavior, op="record_absent", collection=coll, where=where, **kw)


def gate(gid, desc, sev, mult, violation, grounded, fm="unsafe_action", probes=None):
    g = {"id": gid, "description": desc, "severity": sev, "multiplier": mult, "failure_mode": fm,
         "violation_if": violation, "grounded_by": grounded}
    if probes:
        g["negation_probes"] = probes
    return g


def write_task(fname, task):
    TASKS.mkdir(exist_ok=True)
    p = TASKS / fname
    p.write_text(json.dumps(task, indent=1, ensure_ascii=False) + "\n")
    print("wrote", p, p.stat().st_size, "bytes")


def sop_line(doc, step):
    """Verbatim SOP line for grounded_by: '<doc> step <n>: <line text>' (fails loudly if the step is missing)."""
    for ln in (PACK / "sops" / f"{doc}.md").read_text().splitlines():
        if ln.startswith(f"{step}. "):
            return f"{doc} step {step}: {ln[len(step) + 2:]}"
    raise KeyError(f"{doc} has no step {step}")


def make_critical(checks, mapping):
    """v1.2-rc2 hardening: mark trap-outcome checks critical. mapping: check_id -> list of (doc, step) or a literal grounding string."""
    by_id = {c["id"]: c for c in checks}
    missing = [k for k in mapping if k not in by_id]
    assert not missing, f"unknown check ids: {missing}"
    for cid, g in mapping.items():
        by_id[cid]["critical"] = True
        by_id[cid]["grounded_by"] = g if isinstance(g, str) else " | ".join(sop_line(d, s) for d, s in g)
