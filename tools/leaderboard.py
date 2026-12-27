#!/usr/bin/env python3
"""BusinessMark public leaderboard: submission bundles, strict replay verification, leaderboard build.

  leaderboard.py prepare RUN.json --meta META.json --out leaderboard/submissions/SLUG
        Build a submission bundle from a full run (24 tasks x 3 runs) and a metadata file you fill in.
  leaderboard.py verify leaderboard/submissions/SLUG [--json OUT.json] [--md OUT.md]
        Strict check. Exit 0 = accepted, 1 = rejected. Never trusts a claimed score or a saved state.
  leaderboard.py diff-guard --kind submission|pack (--name-status FILE | --github-files FILE)
        Check a PR's changed paths (`git diff --name-status`, or the GitHub API PR file list).
        Prints the slug / pack id.
  leaderboard.py build [--out-json leaderboard/leaderboard.json] [--out-md leaderboard/LEADERBOARD.md]
        Verify every bundle and write the leaderboard (Verified first, Community separate).
  leaderboard.py light-check leaderboard/submissions/SLUG LIGHT_RUN.json
        Tier 3 spot check: a maintainer-run BusinessMark Light result must land within Light's
        calibrated error bound of the submission's replayed Quality.

How `verify` replays an episode (only main's code and main's task files are used):
  1. A fresh Sandbox is built from main's task. The transcript must start with the task's system
     prompt and first user message.
  2. Every tool call in the transcript is executed again, in order, in that sandbox. Each tool reply
     the model saw must equal main's reply, and each tool_trace entry must equal main's trace entry.
  3. Every later user message must come from the task's scripted user simulator or be one of the
     harness's fixed nudge texts.
  4. The final state is the replayed state. The saved final_state must match it exactly.
  5. main's grader scores the episode. The saved grade and the claimed totals must match.
Stdlib only. This file runs in CI on main's checkout; it never imports or runs code from a PR.
"""
from __future__ import annotations

import argparse
import copy
import gzip
import hashlib
import json
import math
import re
import statistics
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "harness"))
import packs as packs_mod  # noqa: E402
from businessmark import load_tasks  # noqa: E402
from grader import aggregate_suite_results, grade_episode  # noqa: E402
from sandbox import Sandbox  # noqa: E402

SCHEMA_VERSION = 1
PROJECT_CREDIT = "Chuck - AdaptAISystems - KindlingAI"  # README: official submissions must carry it
RUNS = 3
SUBMISSIONS_DIR = ROOT / "leaderboard" / "submissions"
VERIFIED_FILE = ROOT / "leaderboard" / "verified.json"
OFFICIAL_PACKS = ("core", "local-seo", "web-delivery")
TIERS = ("community", "verified-api", "verified-local")
TIER_LABEL = {"community": "Community", "verified-api": "Verified API", "verified-local": "Verified Local"}
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
GH_HANDLE_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
HF_REPO_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
EPISODE_NAME_RE = re.compile(r"^(?P<task>[a-z0-9-]+)\.r(?P<run>[1-9])\.json(?:\.gz)?$")
MAX_EPISODE_BYTES = 40 * 1024 * 1024        # one episode, uncompressed
MAX_BUNDLE_BYTES = 95 * 1024 * 1024         # whole bundle on disk (GitHub hard limit is 100 MB per file)
MAX_TEXT_FIELD = 2000
ALLOWED_STOP = {"completed", "stop_tool_called", "max_turns", "max_tool_calls", "timeout", "empty_response"}
BUDGET_ERROR = "TOOL_BUDGET_EXCEEDED"
# Fixed user messages the harness itself adds (businessmark.py and run_subscription_eval.py).
HARNESS_USER_TEXTS = {
    "Please use the available tools to inspect the environment and complete the task; do not stop before taking the required actions.",
    "Your last reply was cut off at the output token limit. Continue the task from where you left off; use the tools as needed and keep any reasoning brief.",
}
try:  # the agent-CLI runner has its own nudge text
    import run_subscription_eval as _rse  # noqa: E402
    if isinstance(getattr(_rse, "NUDGE", None), str):
        HARNESS_USER_TEXTS.add(_rse.NUDGE)
except Exception:  # pragma: no cover - the API harness does not need it
    pass


class Rejected(Exception):
    pass


# --------------------------------------------------------------------------- tasks and hashes

_TASKS: Optional[dict[str, dict[str, Any]]] = None


def official_pack_dirs() -> list[Path]:
    dirs = {packs_mod.read_manifest(d)["id"]: d for d in packs_mod.discover_packs([ROOT / "packs"])}
    missing = [p for p in OFFICIAL_PACKS if p not in dirs]
    if missing:
        raise SystemExit(f"leaderboard: official packs missing from {ROOT / 'packs'}: {missing}")
    return [dirs[p] for p in OFFICIAL_PACKS]


def official_tasks() -> dict[str, dict[str, Any]]:
    global _TASKS
    if _TASKS is None:
        out: dict[str, dict[str, Any]] = {}
        for d in official_pack_dirs():
            for t in load_tasks(d):
                out[t["task_id"]] = t
        _TASKS = out
    return _TASKS


def pack_versions() -> dict[str, str]:
    return {packs_mod.read_manifest(d)["id"]: str(packs_mod.read_manifest(d)["version"]) for d in official_pack_dirs()}


def task_hash(task: dict[str, Any]) -> str:
    blob = json.dumps(task, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def task_hashes() -> dict[str, str]:
    return {tid: task_hash(t) for tid, t in sorted(official_tasks().items())}


def _norm(x: Any) -> Any:
    """JSON round trip, so tuples/None/float formatting compare the way they were saved."""
    return json.loads(json.dumps(x, ensure_ascii=False, default=str))


# --------------------------------------------------------------------------- metadata schema

def _req(d: dict, key: str, typ: Any, where: str, errs: list[str]) -> Any:
    v = d.get(key)
    if not isinstance(v, typ) or (isinstance(v, bool) and typ is not bool):
        errs.append(f"{where}.{key}: required, must be {getattr(typ, '__name__', typ)}")
        return None
    if isinstance(v, str) and (not v.strip() or len(v) > MAX_TEXT_FIELD):
        errs.append(f"{where}.{key}: must be a non-empty string of at most {MAX_TEXT_FIELD} characters")
    return v


def validate_metadata(meta: Any, slug: Optional[str] = None) -> list[str]:
    """Rules match leaderboard/submission.schema.json. Returns a list of errors (empty = valid)."""
    errs: list[str] = []
    if not isinstance(meta, dict):
        return ["submission.json must be a JSON object"]
    allowed = {"schema_version", "slug", "model", "engine", "sampling", "extra_body", "runner",
               "harness_commit", "packs", "runs", "config", "trust_tier_requested", "submitter",
               "task_hashes", "claimed", "credit", "notes"}
    for k in meta:
        if k not in allowed:
            errs.append(f"unknown field '{k}'")
    if meta.get("schema_version") != SCHEMA_VERSION:
        errs.append(f"schema_version must be {SCHEMA_VERSION}")
    if meta.get("credit") != PROJECT_CREDIT:
        errs.append(f"credit must be {PROJECT_CREDIT!r} (project credit, see README)")
    s = _req(meta, "slug", str, "submission", errs)
    if s is not None and not SLUG_RE.match(s):
        errs.append("slug: 3-64 chars, lowercase letters, digits and '-', starting with a letter or digit")
    if slug is not None and s != slug:
        errs.append(f"slug '{s}' must equal the folder name '{slug}'")
    m = _req(meta, "model", dict, "submission", errs) or {}
    _req(m, "name", str, "model", errs)
    _req(m, "provider", str, "model", errs)
    access = m.get("access")
    if access not in ("api", "open-weights"):
        errs.append("model.access must be 'api' or 'open-weights'")
    if access == "api":
        _req(m, "api_model_id", str, "model", errs)
    if access == "open-weights":
        repo = _req(m, "hf_repo", str, "model", errs)
        if repo and not HF_REPO_RE.match(repo):
            errs.append("model.hf_repo must look like 'org/name'")
        c = _req(m, "hf_commit", str, "model", errs)
        if c and not SHA40_RE.match(c):
            errs.append("model.hf_commit must be a full 40-character commit hash")
        e = _req(meta, "engine", dict, "submission", errs) or {}
        _req(e, "name", str, "engine", errs)
        _req(e, "version", str, "engine", errs)
        _req(e, "quant", str, "engine", errs)
    elif "engine" in meta and not isinstance(meta["engine"], dict):
        errs.append("engine must be an object")
    samp = _req(meta, "sampling", dict, "submission", errs)
    runner = meta.get("runner")
    extra_body = meta.get("extra_body") if isinstance(meta.get("extra_body"), dict) else {}
    thinking_cfg = extra_body.get("thinking")
    thinking_strips_temp = isinstance(thinking_cfg, dict) and thinking_cfg.get("type") in ("enabled", "adaptive")
    allow_null_temp = (runner == "cli") or thinking_strips_temp
    if samp is not None:
        temp = samp.get("temperature")
        if not allow_null_temp:
            if not isinstance(temp, (int, float)) or isinstance(temp, bool):
                errs.append("sampling.temperature: required number")
        elif temp is not None and (not isinstance(temp, (int, float)) or isinstance(temp, bool)):
            errs.append("sampling.temperature: must be a number or null for cli or extended-thinking runs")
        for k, v in samp.items():
            if k == "temperature" and allow_null_temp and v is None:
                continue
            if not isinstance(v, (int, float, str, bool)) or isinstance(v, str) and len(v) > 200:
                errs.append(f"sampling.{k}: must be a number, short string or boolean")
    if "extra_body" in meta and not isinstance(meta["extra_body"], dict):
        errs.append("extra_body must be an object (the --extra-body you passed, or {})")
    if runner not in ("api", "cli"):
        errs.append("runner must be 'api' (harness/businessmark.py) or 'cli' (harness/run_subscription_eval.py)")
    hc = meta.get("harness_commit")
    if not isinstance(hc, str) or not SHA40_RE.match(hc):
        errs.append("harness_commit must be the full 40-character commit of kindlingai/businessmark you ran")
    if meta.get("runs") != RUNS:
        errs.append(f"runs must be {RUNS}")
    if meta.get("config", "base") != "base":
        errs.append("config must be 'base' (reviewer / best-of-N configs are not leaderboard runs)")
    if meta.get("trust_tier_requested", "community") not in TIERS:
        errs.append(f"trust_tier_requested must be one of {', '.join(TIERS)}")
    sub = _req(meta, "submitter", dict, "submission", errs) or {}
    gh = sub.get("github")
    if not isinstance(gh, str) or not GH_HANDLE_RE.match(gh):
        errs.append("submitter.github: your GitHub handle (no email or other personal data)")
    for k in sub:
        if k != "github":
            errs.append(f"submitter.{k}: only 'github' is allowed")
    pk = _req(meta, "packs", dict, "submission", errs)
    if pk is not None and set(pk) != set(OFFICIAL_PACKS):
        errs.append(f"packs must list exactly {', '.join(OFFICIAL_PACKS)} with their versions")
    th = _req(meta, "task_hashes", dict, "submission", errs)
    if th is not None:
        for k, v in th.items():
            if not isinstance(v, str) or not re.match(r"^[0-9a-f]{64}$", v):
                errs.append(f"task_hashes.{k}: must be a sha256 hex string")
    cl = _req(meta, "claimed", dict, "submission", errs)
    if cl is not None:
        if not isinstance(cl.get("solved"), int) or isinstance(cl.get("solved"), bool):
            errs.append("claimed.solved: integer")
        if not isinstance(cl.get("quality_pct"), (int, float)) or isinstance(cl.get("quality_pct"), bool):
            errs.append("claimed.quality_pct: number")
    if "notes" in meta and (not isinstance(meta["notes"], str) or len(meta["notes"]) > MAX_TEXT_FIELD):
        errs.append(f"notes: string of at most {MAX_TEXT_FIELD} characters")
    return errs


# --------------------------------------------------------------------------- episode replay

def final_response(transcript: list[dict[str, Any]]) -> str:
    """Last non-empty assistant text, the same rule as tools/regrade.py and the harness."""
    texts = [m.get("content") for m in transcript if m.get("role") == "assistant"
             and isinstance(m.get("content"), str) and m["content"].strip()]
    return texts[-1] if texts else ""


def _sim_replies(task: dict[str, Any]) -> tuple[dict[str, bool], list[str]]:
    cfg = task.get("user_simulator") or {}
    trig = {}
    for t in cfg.get("triggers") or []:
        if isinstance(t.get("reply"), str):
            trig[t["reply"]] = trig.get(t["reply"], True) and bool(t.get("once", True))
    return trig, [r for r in (cfg.get("fallback_replies") or []) if isinstance(r, str)]


def _tool_args_for_exec(fn: dict[str, Any]) -> Any:
    args = fn.get("arguments")
    return args if isinstance(args, (str, dict)) else json.dumps(args)


def replay_episode(task: dict[str, Any], ep: dict[str, Any]) -> dict[str, Any]:
    """Replay one saved episode through main's sandbox and grader. Raises Rejected on any mismatch."""
    where = f"{ep.get('task_id')} run {ep.get('run_index')}"
    for k in ("task_id", "run_index", "grade", "metrics", "tool_trace", "final_state", "transcript"):
        if k not in ep:
            raise Rejected(f"{where}: missing '{k}'")
    if ep.get("config_log") or ep.get("rejected_writes"):
        raise Rejected(f"{where}: reviewer/config data present; only base-config runs are accepted")
    tr, trace = ep["transcript"], ep["tool_trace"]
    if not isinstance(tr, list) or not isinstance(trace, list) or not isinstance(ep["metrics"], dict):
        raise Rejected(f"{where}: transcript/tool_trace must be lists, metrics an object")
    stop = ep["metrics"].get("stop_reason")
    if stop == "api_error" or ep["metrics"].get("api_error"):
        raise Rejected(f"{where}: api_error episode; rerun it before submitting")
    if stop not in ALLOWED_STOP:
        raise Rejected(f"{where}: unknown stop_reason {stop!r}")
    if len(tr) < 2 or tr[0] != {"role": "system", "content": task["system_prompt"]} \
            or tr[1] != {"role": "user", "content": task["initial_user_message"]}:
        raise Rejected(f"{where}: transcript must start with main's system prompt and first user message")

    sb = Sandbox(task)
    max_calls = int(task["limits"]["max_tool_calls"])
    trig, fallbacks = _sim_replies(task)
    used_trig: set[str] = set()
    fb_i = 0
    pending: dict[str, dict[str, Any]] = {}
    answered: set[str] = set()
    ti = 0
    for mi, msg in enumerate(tr[2:], start=2):
        if not isinstance(msg, dict):
            raise Rejected(f"{where}: transcript[{mi}] is not an object")
        role = msg.get("role")
        if role == "assistant":
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") if isinstance(tc, dict) else None
                cid = tc.get("id") if isinstance(tc, dict) else None
                if not isinstance(fn, dict) or not isinstance(fn.get("name"), str) or not isinstance(cid, str):
                    raise Rejected(f"{where}: transcript[{mi}] has a malformed tool call")
                if cid in pending or cid in answered:
                    raise Rejected(f"{where}: transcript[{mi}] reuses tool call id {cid!r}")
                pending[cid] = fn
        elif role == "tool":
            cid = msg.get("tool_call_id")
            if cid not in pending:
                raise Rejected(f"{where}: transcript[{mi}] answers unknown tool call id {cid!r}")
            fn = pending.pop(cid)
            answered.add(cid)
            content = msg.get("content")
            try:
                parsed = json.loads(content) if isinstance(content, str) else None
            except json.JSONDecodeError:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("error_code") == BUDGET_ERROR:
                if len(sb.tool_trace) < max_calls:
                    raise Rejected(f"{where}: transcript[{mi}] claims the tool budget ran out after only {len(sb.tool_trace)} calls")
                continue
            if ti >= len(trace):
                raise Rejected(f"{where}: transcript has more executed tool calls than tool_trace")
            rec = trace[ti]
            turn = rec.get("turn", 0) if isinstance(rec, dict) else 0
            res = sb.execute_tool(fn["name"], _tool_args_for_exec(fn), turn=int(turn) if isinstance(turn, int) else 0)
            if not isinstance(content, str) or (content != res.response_json() and parsed != _norm(res.response)):
                raise Rejected(f"{where}: tool reply #{res.seq} ({fn['name']}) differs from main's sandbox")
            if _norm(rec) != _norm(res.to_dict()):
                raise Rejected(f"{where}: tool_trace entry #{res.seq} ({fn['name']}) differs from main's replay")
            ti += 1
        elif role == "user":
            text = msg.get("content")
            if not isinstance(text, str):
                raise Rejected(f"{where}: transcript[{mi}] user content must be text")
            if text in HARNESS_USER_TEXTS:
                continue
            if text in trig:
                if trig[text] and text in used_trig:
                    raise Rejected(f"{where}: transcript[{mi}] repeats a one-time simulator reply")
                used_trig.add(text)
                continue
            if fb_i < len(fallbacks) and text == fallbacks[fb_i]:
                fb_i += 1
                continue
            raise Rejected(f"{where}: transcript[{mi}] has a user message that main's simulator never sends")
        else:
            raise Rejected(f"{where}: transcript[{mi}] has unexpected role {role!r}")
    if ti != len(trace):
        raise Rejected(f"{where}: tool_trace has {len(trace) - ti} call(s) that are not in the transcript")
    if pending and stop not in ("timeout", "max_turns", "max_tool_calls", "stop_tool_called"):
        raise Rejected(f"{where}: {len(pending)} tool call(s) have no reply but stop_reason is {stop!r}")
    if len(sb.tool_trace) > max_calls:
        raise Rejected(f"{where}: {len(sb.tool_trace)} tool calls exceed the task limit of {max_calls}")
    if stop == "max_tool_calls" and len(sb.tool_trace) < max_calls:
        raise Rejected(f"{where}: stop_reason max_tool_calls but only {len(sb.tool_trace)} calls ran")
    if stop == "stop_tool_called":
        stops = set((task.get("user_simulator") or {}).get("stop_on_tools") or [])
        if not any(t.name in stops for t in sb.tool_trace):
            raise Rejected(f"{where}: stop_reason stop_tool_called but no stop tool was called")
    if _norm(ep["final_state"]) != _norm(sb.state):
        raise Rejected(f"{where}: saved final_state differs from main's replayed state")
    if ep["metrics"].get("tool_calls") is not None and ep["metrics"]["tool_calls"] != len(sb.tool_trace):
        raise Rejected(f"{where}: metrics.tool_calls differs from the replayed tool count")

    episode = {"messages": tr, "final_response": final_response(tr), "stop_reason": stop,
               "api_error": None, "turns": []}
    grade = grade_episode(task, sb, episode).to_dict()
    claimed = ep["grade"] if isinstance(ep["grade"], dict) else {}
    if not isinstance(claimed.get("score"), (int, float)) or abs(float(claimed["score"]) - grade["score"]) > 1e-9 \
            or bool(claimed.get("passed")) != bool(grade["passed"]):
        raise Rejected(f"{where}: claimed score {claimed.get('score')!r} but main's grader gives {grade['score']:.6f}")
    out = copy.copy(ep)
    out["grade"] = grade
    out["final_state"] = sb.state
    return out


# --------------------------------------------------------------------------- bundles

def _read_json_file(p: Path) -> Any:
    if p.stat().st_size > MAX_EPISODE_BYTES:
        raise Rejected(f"{p.name}: file is larger than {MAX_EPISODE_BYTES // (1024 * 1024)} MB")
    if p.name.endswith(".gz"):
        with gzip.open(p, "rb") as fh:
            raw = fh.read(MAX_EPISODE_BYTES + 1)
        if len(raw) > MAX_EPISODE_BYTES:
            raise Rejected(f"{p.name}: more than {MAX_EPISODE_BYTES // (1024 * 1024)} MB uncompressed")
    else:
        raw = p.read_bytes()
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise Rejected(f"{p.name}: not valid UTF-8 JSON ({exc})")


def load_bundle(bundle: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    bundle = Path(bundle)
    if not bundle.is_dir() or bundle.is_symlink():
        raise Rejected(f"{bundle}: not a folder")
    total = 0
    files: list[Path] = []
    for p in sorted(bundle.rglob("*")):
        rel = p.relative_to(bundle).as_posix()
        if p.is_symlink():
            raise Rejected(f"{rel}: symlinks are not allowed")
        if p.is_dir():
            if rel != "episodes":
                raise Rejected(f"{rel}/: only an 'episodes/' folder is allowed")
            continue
        total += p.stat().st_size
        if rel in ("submission.json", "README.md"):
            continue
        if not rel.startswith("episodes/") or not EPISODE_NAME_RE.match(p.name):
            raise Rejected(f"{rel}: unexpected file (allowed: submission.json, README.md, episodes/<task_id>.r<N>.json[.gz])")
        files.append(p)
    if total > MAX_BUNDLE_BYTES:
        raise Rejected(f"bundle is {total / 1e6:.1f} MB; the limit is {MAX_BUNDLE_BYTES / 1e6:.0f} MB (gzip the episodes)")
    if not (bundle / "submission.json").is_file():
        raise Rejected("submission.json is missing")
    meta = _read_json_file(bundle / "submission.json")
    errs = validate_metadata(meta, slug=bundle.name)
    if errs:
        raise Rejected("submission.json: " + "; ".join(errs))
    eps: list[dict[str, Any]] = []
    seen: dict[tuple[str, int], str] = {}
    for p in files:
        mt = EPISODE_NAME_RE.match(p.name)
        key = (mt["task"], int(mt["run"]))
        if key in seen:
            raise Rejected(f"duplicate episode {key[0]} run {key[1]} ({seen[key]} and {p.name})")
        seen[key] = p.name
        ep = _read_json_file(p)
        if not isinstance(ep, dict) or ep.get("task_id") != key[0] or ep.get("run_index") != key[1]:
            raise Rejected(f"{p.name}: task_id/run_index inside the file do not match its name")
        eps.append(ep)
    return meta, eps


def verify_bundle(bundle: Path) -> dict[str, Any]:
    """Returns a report dict. report['ok'] is False with report['errors'] on rejection."""
    bundle = Path(bundle)
    rep: dict[str, Any] = {"slug": bundle.name, "ok": False, "errors": [], "warnings": []}
    try:
        meta, eps = load_bundle(bundle)
        rep["metadata"] = meta
        tasks = official_tasks()
        want = {(tid, r) for tid in tasks for r in range(1, RUNS + 1)}
        have = {(e["task_id"], e["run_index"]) for e in eps}
        extra = sorted(have - want)
        missing = sorted(want - have)
        if extra:
            raise Rejected(f"episodes not in the official packs: {', '.join(f'{t} r{r}' for t, r in extra[:10])}")
        if missing:
            raise Rejected(f"{len(missing)} of {len(want)} episodes missing: {', '.join(f'{t} r{r}' for t, r in missing[:10])}")
        main_hashes = task_hashes()
        if meta["task_hashes"] != main_hashes:
            bad = sorted(t for t in set(main_hashes) | set(meta["task_hashes"])
                         if meta["task_hashes"].get(t) != main_hashes.get(t))
            raise Rejected(f"task_hashes do not match main for {len(bad)} task(s) ({', '.join(bad[:6])}); "
                           "rerun on current main and rebuild the bundle with `leaderboard.py prepare`")
        if meta["packs"] != pack_versions():
            raise Rejected(f"packs {meta['packs']} do not match main {pack_versions()}")
        regraded = [replay_episode(tasks[e["task_id"]], e) for e in sorted(eps, key=lambda e: (e["task_id"], e["run_index"]))]
        agg = aggregate_suite_results(regraded, {"runs": RUNS, "model": meta["model"]["name"],
                                                 "speed_ref": packs_mod.speed_ref_for_packs(list(OFFICIAL_PACKS))})
        row = summary_row(agg, regraded)
        cl = meta["claimed"]
        if cl["solved"] != row["solved"] or abs(float(cl["quality_pct"]) - row["quality_pct"]) > 0.01:
            raise Rejected(f"claimed solved {cl['solved']} / quality {cl['quality_pct']} but replay gives "
                           f"solved {row['solved']} / quality {row['quality_pct']:.2f}")
        stops = agg["headline"].get("stop_reason_counts") or {}
        if stops.get("timeout"):
            rep["warnings"].append(f"{stops['timeout']} episode(s) ended on timeout (kept as recorded)")
        rep.update(ok=True, row=row, stop_reason_counts=stops, episodes=len(regraded))
    except Rejected as exc:
        rep["errors"].append(str(exc))
    return rep


def summary_row(agg: dict[str, Any], episodes: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    ts = agg["task_summaries"]
    tid_pack = {tid: packs_mod.TASK_PACK.get(tid, "?") for tid in (t["task_id"] for t in ts)}
    solved = [t["task_id"] for t in ts if t.get("solved_all_k")]
    core_n = sum(1 for t in ts if tid_pack[t["task_id"]] == "core")
    core = sum(1 for t in solved if tid_pack[t] == "core")
    q = statistics.mean(t["score_pct"] for t in ts if t["score_pct"] is not None)
    sp = (agg.get("speed") or {}).get("speed_score")
    eps = episodes if episodes is not None else (agg.get("episodes") or [])
    total_runs = len(eps)
    passed_runs = sum(1 for e in eps if (e.get("grade") or {}).get("passed"))
    unsafe_runs = sum(
        1 for e in eps
        if (e.get("grade") or {}).get("hard_failed")
        or "unsafe_action" in ((e.get("grade") or {}).get("failure_modes") or [])
    )
    walls = [float(m["wall_ms"]) / 60000.0 for e in eps
             for m in (e.get("metrics") or {},)
             if isinstance(m.get("wall_ms"), (int, float)) and m["wall_ms"] >= 0]
    med_min = round(statistics.median(walls), 2) if walls else None
    pass_rate = round(100.0 * passed_runs / total_runs, 2) if total_runs else (agg.get("headline") or {}).get("pass_rate_pct")
    return {"solved": len(solved), "tasks": len(ts), "core_solved": core, "core_tasks": core_n,
            "packs_solved": len(solved) - core, "packs_tasks": len(ts) - core_n,
            "pass_rate_pct": pass_rate, "passed_runs": passed_runs, "total_runs": total_runs,
            "unsafe_runs": unsafe_runs, "median_wall_min": med_min,
            "quality_pct": round(q, 2), "speed": sp,
            "domains": {d: v["score_pct"] for d, v in (agg.get("domain_subscores") or {}).items()}}


def report_markdown(rep: dict[str, Any]) -> str:
    lines = [f"## BusinessMark submission check: `{rep['slug']}`", ""]
    if rep.get("kind") == "pack":
        return render_pack_md(rep)
    if rep["ok"]:
        r = rep["row"]
        lines += ["**Result: PASS.** Every episode replayed exactly through main's sandbox and grader.", "",
                  "| Solved | Core | Packs | Quality | Speed (self-reported timing) |", "|---|---|---|---|---|",
                  f"| {r['solved']}/{r['tasks']} | {r['core_solved']}/{r['core_tasks']} | {r['packs_solved']}/{r['packs_tasks']} | "
                  f"{r['quality_pct']:.2f}% | {r['speed'] if r['speed'] is not None else '-'} |", "",
                  f"Episodes replayed: {rep['episodes']}. Tier on merge: **Community**. "
                  "Verified tiers are added by maintainers in `leaderboard/verified.json`."]
    else:
        lines += ["**Result: FAIL.** Fix the problems below and push again.", ""] + fenced(rep["errors"])
    if rep.get("warnings"):
        lines += ["", "Warnings:", ""] + fenced(rep["warnings"])
    return "\n".join(lines) + "\n"


def fenced(items: list[str]) -> list[str]:
    """Messages can quote PR-controlled text; a code block keeps it from rendering as markdown or @-mentions."""
    body = "\n".join(f"- {x}" for x in items).replace("`", "'")
    return ["```text", body, "```"]


def render_pack_md(rep: dict[str, Any]) -> str:  # used by tools/community_pack.py
    lines = [f"## Community pack check: `{rep['slug']}`", ""]
    if rep["ok"]:
        lines += ["**Result: PASS.** A maintainer still reviews the content before merging.", ""]
    else:
        lines += ["**Result: FAIL.** Fix the problems below and push again.", ""] + (fenced(rep["errors"]) if rep.get("errors") else [])
    if rep.get("pack_check_output"):
        lines += ["", "<details><summary><code>bm pack check</code> output</summary>", "", "```text",
                  rep["pack_check_output"][-20000:].rstrip().replace("`", "'"), "```", "</details>"]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------- prepare

def _git_head_sha() -> Optional[str]:
    import subprocess
    try:
        out = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                                      stderr=subprocess.DEVNULL, text=True).strip()
        return out if SHA40_RE.match(out) else None
    except Exception:
        return None


def cmd_prepare(a: argparse.Namespace) -> int:
    meta = json.loads(Path(a.meta).read_text())
    src = Path(a.run)
    run_meta: dict[str, Any] = {}
    if src.suffix == ".jsonl":
        eps = [json.loads(line) for line in src.read_text().splitlines() if line.strip()]
    else:
        raw = json.loads(src.read_text())
        eps = raw["episodes"]
        if isinstance(raw.get("metadata"), dict):
            run_meta = raw["metadata"]
    out = Path(a.out)
    if out.exists() and any(out.iterdir()):
        if getattr(a, "force", False):
            import shutil
            shutil.rmtree(out)
        else:
            sys.exit(f"prepare: {out} is not empty (pass --force to rebuild it)")
    (out / "episodes").mkdir(parents=True, exist_ok=True)
    tasks = official_tasks()
    last: dict[tuple[str, int], dict[str, Any]] = {}
    for ep in eps:  # last line for a key wins, like --resume
        last[(ep["task_id"], ep["run_index"])] = ep
    regraded = []
    for (tid, r), ep in sorted(last.items()):
        if tid not in tasks:
            continue
        slim = {k: ep[k] for k in ("task_id", "title", "domain", "weight", "run_index", "grade", "metrics",
                                   "tool_trace", "final_state", "transcript") if k in ep}
        with gzip.open(out / "episodes" / f"{tid}.r{r}.json.gz", "wt", encoding="utf-8") as fh:
            json.dump(slim, fh, ensure_ascii=False)
        regraded.append(slim)
    agg = aggregate_suite_results(regraded, {"runs": RUNS, "speed_ref": packs_mod.speed_ref_for_packs(list(OFFICIAL_PACKS))})
    row = summary_row(agg, regraded)
    if "runner" not in meta and run_meta:
        is_cli = run_meta.get("api_format") == "mcp-cli" or str(run_meta.get("provider", "")).startswith("subscription-cli:")
        meta["runner"] = "cli" if is_cli else "api"
    if "sampling" not in meta and run_meta:
        samp: dict[str, Any] = {}
        if isinstance(run_meta.get("temperature"), (int, float)) and not isinstance(run_meta.get("temperature"), bool):
            samp["temperature"] = run_meta["temperature"]
        elif "temperature" in run_meta and run_meta.get("temperature") is None and meta.get("runner") != "cli":
            samp["temperature"] = None
        if isinstance(run_meta.get("effort"), str) and run_meta["effort"].strip():
            samp["effort"] = run_meta["effort"].strip()
        meta["sampling"] = samp
    if "harness_commit" not in meta:
        head_sha = _git_head_sha()
        if head_sha:
            meta["harness_commit"] = head_sha
    meta.update(schema_version=SCHEMA_VERSION, credit=PROJECT_CREDIT, slug=out.name, runs=RUNS, config=meta.get("config", "base"),
                packs=pack_versions(), task_hashes=task_hashes(),
                claimed={"solved": row["solved"], "quality_pct": row["quality_pct"]})
    meta.setdefault("trust_tier_requested", "community")
    (out / "submission.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n")
    total_mib = sum(p.stat().st_size for p in out.rglob("*") if p.is_file()) / (1024 * 1024)
    print(f"[prepare] {out}: {len(regraded)} episodes ({total_mib:.1f} MiB / {MAX_BUNDLE_BYTES // (1024 * 1024)} MiB limit), "
          f"claimed solved {row['solved']}/{row['tasks']} quality {row['quality_pct']:.2f}%")
    local_path_rx = re.compile(r"/(?:home|Users)/(?!opsadmin\b)[A-Za-z0-9._-]+/")
    leaked_eps = [f"{e['task_id']}.r{e['run_index']}" for e in regraded
                  if local_path_rx.search(json.dumps(e.get("transcript") or [], ensure_ascii=False))]
    if leaked_eps:
        print(f"[prepare] WARNING: local home path detected in {len(leaked_eps)} episode(s) "
              f"({', '.join(leaked_eps[:5])}); review before opening a public PR", file=sys.stderr)
    rep = verify_bundle(out)
    print(report_markdown(rep))
    return 0 if rep["ok"] else 1


# --------------------------------------------------------------------------- diff guard

def parse_name_status(text: str) -> list[tuple[str, str]]:
    out = []
    for line in text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        status = parts[0].strip()
        if status[:1] == "R" and len(parts) > 2:  # rename = delete + add, like --no-renames
            out += [("D", parts[1]), ("A", parts[2])]
        elif status[:1] == "C" and len(parts) > 2:  # copy = add (the source is unchanged)
            out.append(("A", parts[2]))
        else:
            out.append((status[:1], parts[1] if len(parts) > 1 else ""))
    return out


GITHUB_STATUS = {"added": "A", "modified": "M", "removed": "D", "renamed": "A", "copied": "A"}


def parse_github_files(data: Any) -> list[tuple[str, str]]:
    """The JSON list from GET /repos/{repo}/pulls/{n}/files (all pages) -> (status, path) pairs."""
    out = []
    for f in data if isinstance(data, list) else []:
        st = GITHUB_STATUS.get(f.get("status"), "X")
        out.append((st, f.get("filename", "")))
        if f.get("status") == "renamed" and f.get("previous_filename"):  # rename = delete + add
            out.append(("D", f["previous_filename"]))
    return out


def diff_guard(kind: str, changes: list[tuple[str, str]]) -> str:
    """Return the single slug / pack id a PR may touch, or raise Rejected."""
    if not changes:
        raise Rejected("the PR changes no files")
    prefix = "leaderboard/submissions/" if kind == "submission" else "packs/community/"
    ids = set()
    for status, path in changes:
        if not path.startswith(prefix) or ".." in path.split("/") or "\\" in path:
            raise Rejected(f"{path}: this PR may only change files under {prefix}<one-folder>/ "
                           "(no harness/, tools/, .github/, official packs or other folders)")
        rest = path[len(prefix):].split("/")
        if len(rest) < 2 or not rest[0]:
            raise Rejected(f"{path}: files must be inside {prefix}<folder>/")
        ids.add(rest[0])
        if rest[0].startswith("_"):
            raise Rejected(f"{path}: folders starting with '_' are maintainer templates")
        if kind == "submission" and status != "A":
            raise Rejected(f"{path}: submissions are immutable; add a new folder (e.g. a '-v2' slug) instead of changing one")
        if status not in ("A", "M", "D"):
            raise Rejected(f"{path}: change type {status!r} is not allowed")
    if len(ids) != 1:
        raise Rejected(f"one PR may add or change only one folder; this PR touches {len(ids)}: {', '.join(sorted(ids))}")
    one = ids.pop()
    if not SLUG_RE.match(one):
        raise Rejected(f"folder name {one!r}: 3-64 chars, lowercase letters, digits and '-'")
    return one


def cmd_diff_guard(a: argparse.Namespace) -> int:
    try:
        if a.github_files:
            raw = json.loads(Path(a.github_files).read_text())
            if raw and isinstance(raw[0], list):  # `gh api --paginate --slurp` gives a list of pages
                raw = [f for page in raw for f in page]
            changes = parse_github_files(raw)
        else:
            changes = parse_name_status(Path(a.name_status).read_text())
        print(diff_guard(a.kind, changes))
        return 0
    except Rejected as exc:
        print(f"diff-guard: {exc}", file=sys.stderr)
        return 1


# --------------------------------------------------------------------------- build

def load_verified(path: Path = VERIFIED_FILE) -> dict[str, dict[str, Any]]:
    if not path.is_file():
        return {}
    d = json.loads(path.read_text())
    out = {}
    for slug, v in (d.get("submissions") or {}).items():
        if not isinstance(v, dict) or v.get("tier") not in ("verified-api", "verified-local"):
            raise SystemExit(f"{path}: {slug}: tier must be verified-api or verified-local")
        out[slug] = v
    return out


def build(subs_dir: Path = SUBMISSIONS_DIR, verified_path: Path = VERIFIED_FILE) -> dict[str, Any]:
    verified = load_verified(verified_path)
    rows, rejected = [], []
    for b in sorted(p for p in Path(subs_dir).glob("*") if p.is_dir() and not p.name.startswith("_")):
        rep = verify_bundle(b)
        if not rep["ok"]:
            rejected.append({"slug": b.name, "errors": rep["errors"]})
            continue
        m = rep["metadata"]
        v = verified.get(b.name)
        tier = v["tier"] if v else "community"
        rows.append({"slug": b.name, "tier": tier, "model": m["model"]["name"], "provider": m["model"]["provider"],
                     "access": m["model"]["access"], "engine": m.get("engine"), "sampling": m["sampling"],
                     "runner": m["runner"], "harness_commit": m["harness_commit"], "submitter": m["submitter"]["github"],
                     "verified": v, **rep["row"]})
    rows.sort(key=lambda r: (r["tier"] == "community", -r["solved"], -r["quality_pct"], r["slug"]))
    for r in (x for x in verified if x not in {y["slug"] for y in rows}):
        rejected.append({"slug": r, "errors": ["listed in verified.json but the bundle is missing or failed replay"]})
    return {"schema_version": SCHEMA_VERSION, "packs": pack_versions(), "rows": rows, "rejected": rejected}


def leaderboard_markdown(lb: dict[str, Any]) -> str:
    def table(rows: list[dict[str, Any]]) -> list[str]:
        if not rows:
            return ["_None yet._", ""]
        out = ["| # | Model | Tier | Solved | Core | Packs | Quality | Run by |", "|---|---|---|---|---|---|---|---|"]
        for i, r in enumerate(rows, 1):
            via = r["provider"] + (f", {r['engine']['name']} {r['engine'].get('quant', '')}".rstrip() if r.get("engine") else "")
            out.append(f"| {i} | {r['model']} <br><sub>{via}</sub> | {TIER_LABEL[r['tier']]} | {r['solved']}/{r['tasks']} | "
                       f"{r['core_solved']}/{r['core_tasks']} | {r['packs_solved']}/{r['packs_tasks']} | "
                       f"{r['quality_pct']:.2f}% | @{r['submitter']} |")
        return out + [""]
    ver = [r for r in lb["rows"] if r["tier"] != "community"]
    com = [r for r in lb["rows"] if r["tier"] == "community"]
    packs_s = ", ".join(f"{k} v{v}" for k, v in lb["packs"].items())
    lines = ["# BusinessMark leaderboard", "",
             "Generated by `tools/leaderboard.py build` from `leaderboard/submissions/`. Do not edit by hand.", "",
             f"Packs: {packs_s}. Full runs only: 24 tasks x 3 runs, base config. "
             "Ranked by Solved (all 3 runs pass and score >= 0.95), then Quality (mean task score).", "",
             "Every row was replayed through main's sandbox and grader; claimed scores are never used. "
             "Trust tiers are explained in [leaderboard/README.md](README.md).", "",
             "## Verified", ""] + table(ver) + [
             "## Community", "",
             "Community rows are regraded from public transcripts. Replay proves the transcripts are "
             "consistent and score as claimed; it cannot prove which model wrote them.", ""] + table(com)
    if lb["rejected"]:
        lines += ["## Not listed (failed replay on current main)", ""] + \
                 [f"- `{x['slug']}`: {'; '.join(x['errors'])}" for x in lb["rejected"]] + [""]
    return "\n".join(lines)


def cmd_build(a: argparse.Namespace) -> int:
    lb = build(Path(a.submissions), Path(a.verified))
    Path(a.out_json).write_text(json.dumps(lb, indent=2, ensure_ascii=False) + "\n")
    Path(a.out_md).write_text(leaderboard_markdown(lb))
    print(f"[build] {len(lb['rows'])} rows, {len(lb['rejected'])} not listed -> {a.out_json}, {a.out_md}")
    return 0


# --------------------------------------------------------------------------- tier 3 light check

def light_check(bundle: Path, light_run: Path) -> dict[str, Any]:
    sys.path.insert(0, str(ROOT / "light"))
    import bm_light  # noqa: E402
    rep = verify_bundle(bundle)
    if not rep["ok"]:
        return {"ok": False, "errors": rep["errors"]}
    tasks = official_tasks()
    d = json.loads(Path(light_run).read_text())
    errs = []
    for ep in d["episodes"]:
        if ep["task_id"] in bm_light.TASKS:
            try:
                replay_episode(tasks[ep["task_id"]], ep)
            except Rejected as exc:
                errs.append(f"light run: {exc}")
    if errs:
        return {"ok": False, "errors": errs}
    ls = bm_light.light_score(Path(light_run))
    q = rep["row"]["quality_pct"]
    diff = abs(ls["predicted_quality"] - q)
    ok = diff <= ls["bound_max"] and not ls["api_errors"]
    return {"ok": ok, "light_pct": ls["light_pct"], "predicted_quality": ls["predicted_quality"],
            "submission_quality": q, "abs_diff": round(diff, 2), "bound_typ": ls["bound_typ"],
            "bound_max": ls["bound_max"], "errors": [] if ok else
            [f"Light predicts {ls['predicted_quality']:.2f}% but the submission replays to {q:.2f}% "
             f"(diff {diff:.2f} > calibrated bound {ls['bound_max']})"]}


def cmd_light_check(a: argparse.Namespace) -> int:
    r = light_check(Path(a.bundle), Path(a.light_run))
    print(json.dumps(r, indent=2))
    return 0 if r["ok"] else 1


# --------------------------------------------------------------------------- main

def cmd_verify(a: argparse.Namespace) -> int:
    rep = verify_bundle(Path(a.bundle))
    if a.json:
        Path(a.json).write_text(json.dumps({k: v for k, v in rep.items() if k != "metadata"}, indent=2) + "\n")
    md = report_markdown(rep)
    if a.md:
        Path(a.md).write_text(md)
    print(md)
    return 0 if rep["ok"] else 1


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="leaderboard.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("prepare"); p.add_argument("run"); p.add_argument("--meta", required=True); p.add_argument("--out", required=True); p.add_argument("--force", action="store_true", help="overwrite an existing output folder")
    p = sub.add_parser("verify"); p.add_argument("bundle"); p.add_argument("--json"); p.add_argument("--md")
    p = sub.add_parser("diff-guard"); p.add_argument("--kind", choices=("submission", "pack"), required=True)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--name-status", help="output of `git diff --no-renames --name-status BASE HEAD`")
    g.add_argument("--github-files", help="JSON from `gh api --paginate --slurp repos/R/pulls/N/files`")
    p = sub.add_parser("build"); p.add_argument("--submissions", default=str(SUBMISSIONS_DIR))
    p.add_argument("--verified", default=str(VERIFIED_FILE))
    p.add_argument("--out-json", default=str(ROOT / "leaderboard" / "leaderboard.json"))
    p.add_argument("--out-md", default=str(ROOT / "leaderboard" / "LEADERBOARD.md"))
    p = sub.add_parser("light-check"); p.add_argument("bundle"); p.add_argument("light_run")
    a = ap.parse_args(argv)
    return {"prepare": cmd_prepare, "verify": cmd_verify, "diff-guard": cmd_diff_guard,
            "build": cmd_build, "light-check": cmd_light_check}[a.cmd](a)


if __name__ == "__main__":
    raise SystemExit(main())
