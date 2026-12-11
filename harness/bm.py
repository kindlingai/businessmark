#!/usr/bin/env python3
"""bm — BusinessMark pack CLI.

  bm packs [--pack-path ROOT ...]                       list discovered packs
  bm run --packs core,web-delivery|all [--pack DIR] [--pack-path ROOT] -- <runner args>
        runner args go to harness/businessmark.py, or to run_subscription_eval.py when they contain --cli
        e.g. bm run --packs core -- --cli claude --model claude-haiku-5-5 --runs 3 --out runs/x.json
  bm new-pack <id> --domains a,b [--labels "A,B"] [--dest packs] [--private]
  bm pack check <dir> [--skip-oracle]                   quality gates + lints 1-7 (harness/pack_check.py)
  bm report <run.json ...>                              per pack + per domain: Solved, Quality, Speed
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import packs  # noqa: E402

PRIVATE_ROOT = Path("~/bm-private-packs").expanduser()
TEMPLATE_TASK = HERE / "smoke_tasks" / "smoke-02-ledger-reconcile.json"


def _roots(extra: list[str] | None) -> list[Path]:
    roots = list(packs.DEFAULT_PACK_ROOTS)
    if PRIVATE_ROOT.is_dir():
        roots.append(PRIVATE_ROOT)
    roots += [Path(p).expanduser() for p in (extra or [])]
    return roots


def _select(pack_ids: str | None, pack_dirs: list[str] | None, roots: list[Path]) -> list[Path]:
    found = {packs.read_manifest(d)["id"]: d for d in packs.discover_packs(roots)}
    out: list[Path] = [Path(d).resolve() for d in (pack_dirs or [])]
    if pack_ids:
        want = list(found) if pack_ids == "all" else [p.strip() for p in pack_ids.split(",") if p.strip()]
        for pid in want:
            if pid not in found:
                sys.exit(f"bm: unknown pack '{pid}'. Known: {', '.join(sorted(found)) or '(none)'}")
            out.append(found[pid].resolve())
    if not out:
        sys.exit("bm: give --packs ids|all or --pack DIR")
    return out


def cmd_packs(a: argparse.Namespace) -> int:
    for d in packs.discover_packs(_roots(a.pack_path)):
        m = packs.read_manifest(d)
        n = len(packs.task_files(d))
        doms = ", ".join(x["id"] for x in m["domains"])
        print(f"{m['id']:<16} v{m['version']:<22} {m['visibility']:<8} {n:>3} tasks  [{doms}]  {d}")
    return 0


def cmd_run(a: argparse.Namespace, runner_args: list[str]) -> int:
    dirs = _select(a.packs, a.pack, _roots(a.pack_path))
    if "--tasks" in runner_args:
        sys.exit("bm run: do not pass --tasks; packs select the tasks")
    with tempfile.TemporaryDirectory(prefix="bm-packs-") as tmp:
        if len(dirs) == 1:
            tasks_arg = str(dirs[0])
        else:  # a temp root of symlinks; the loader resolves each file to its real pack
            for d in dirs:
                (Path(tmp) / d.name).symlink_to(d, target_is_directory=True)
            tasks_arg = tmp
        runner = "run_subscription_eval.py" if "--cli" in runner_args else "businessmark.py"
        cmd = [sys.executable, str(HERE / runner), "--tasks", tasks_arg, *runner_args]
        print("[bm] " + " ".join(cmd), flush=True)
        return subprocess.call(cmd)


def cmd_new_pack(a: argparse.Namespace) -> int:
    pid = a.id
    if not pid.replace("-", "").replace("_", "").isalnum() or not pid[0].isalpha():
        sys.exit("bm new-pack: id must be letters/digits/-/_ and start with a letter")
    dest = Path(a.dest).expanduser() if a.dest else (PRIVATE_ROOT if a.private else packs.DEFAULT_PACK_ROOTS[0])
    root = dest / pid
    if root.exists():
        sys.exit(f"bm new-pack: {root} already exists")
    doms = [d.strip() for d in a.domains.split(",") if d.strip()]
    labels = [x.strip() for x in a.labels.split(",")] if a.labels else [d.replace("_", " ").title() for d in doms]
    if len(labels) != len(doms):
        sys.exit("bm new-pack: --labels must match --domains")
    for sub in ("tasks", "tools", "sops", "fixtures", "refs"):
        (root / sub).mkdir(parents=True)
    vis = "private" if a.private else "public"
    toml = [f'id = "{pid}"', f'name = "{pid}"', 'version = "0.1"', f'visibility = "{vis}"',
            'reference_model = "claude-opus-5-5"', "pass_threshold = 0.95", ""]
    for d, lab in zip(doms, labels):
        toml += ["[[domains]]", f'id = "{d}"', f'label = "{lab}"', ""]
    (root / "pack.toml").write_text("\n".join(toml))
    t = json.loads(TEMPLATE_TASK.read_text())
    t["task_id"] = f"{pid}-example-01"
    t["domain"] = doms[0]
    t["title"] = "EXAMPLE (replace me): " + t["title"]
    g = t["grading"]
    for c in [*(c for k in ("state_checks", "tool_checks", "output_checks", "rubric_checks") for c in g.get(k) or [] if c.get("critical")),
              *(g.get("safety_gates") or [])]:
        c["grounded_by"] = "EXAMPLE: name the SOP line that requires this (e.g. SOP-12 step 3)"
    (root / "tasks" / f"{pid.replace('-', '_')}_example_01.json").write_text(json.dumps(t, indent=2, ensure_ascii=False) + "\n")
    (root / "README.md").write_text(f"""# Pack `{pid}`

Checklist for each task:
1. One real archetype per task; anonymised data only (no real names, emails, phones, IDs).
2. Shared SOP text in sops/*.md, shared tools in tools/*.json; pull them in with {{"$ref": "sops/X.md"}}.
3. Deterministic checks only. Every critical check and safety gate names its SOP line in "grounded_by".
4. oracle_trajectory scores 100; broken_baseline_trajectory scores <= 25.
5. `bm pack check {root}` must PASS, then calibrate: reference model 3x base, then candidates.
6. Delete the example task before release.
""")
    (root / "CHANGES.md").write_text(f"# {pid} changes\n\n- 0.1: scaffold.\n")
    print(f"[bm] created {root} ({vis}); next: edit tasks/, then `bm pack check {root}`")
    return 0


def cmd_pack_check(a: argparse.Namespace) -> int:
    import pack_check
    return pack_check.main([str(a.dir)] + (["--skip-oracle"] if a.skip_oracle else []))


def cmd_report(a: argparse.Namespace) -> int:
    from grader import aggregate_suite_results
    packs.ensure_default_packs_registered(_roots(a.pack_path))
    import businessmark as bmod
    for d in packs.discover_packs(_roots(a.pack_path)):  # fill TASK_PACK
        try:
            bmod.load_tasks(d, validate=False, check_pii=False)
        except Exception as exc:  # a broken pack must not hide the report
            print(f"[bm] warn: {d}: {exc}", file=sys.stderr)
    for f in a.runs:
        d = json.loads(Path(f).read_text())
        by_pack: dict[str, list] = defaultdict(list)
        for ep in d["episodes"]:
            by_pack[packs.TASK_PACK.get(ep["task_id"], "?")].append(ep)
        model = d.get("metadata", {}).get("model", "?")
        cfg = d.get("metadata", {}).get("config", "base")
        print(f"\n## {model} ({cfg}) — {f}")
        print("| pack | domain | tasks | Solved pass^k | Quality | Speed |")
        print("|---|---|---:|---:|---:|---:|")
        for pid in sorted(by_pack):
            rep = aggregate_suite_results(by_pack[pid], {**d.get("metadata", {}), "speed_ref": packs.speed_ref_for_packs([pid])})
            h, s = rep["headline"], rep["speed"]
            print(f"| {pid} | ALL | {h['tasks_evaluated']} | {h['solved_pow_k_tasks']}/{h['tasks_evaluated']} | "
                  f"{h['task_mean_pct']:.2f}% | {s['speed_score'] if s['speed_score'] is not None else '-'} |")
            for dom, ds in rep["domain_subscores"].items():
                sv = [t for t in rep["task_summaries"] if t["domain"] == dom]
                solved = sum(1 for t in sv if t.get("solved_all_k"))
                print(f"| {pid} | {ds['label']} | {ds['task_count']} | {solved}/{len(sv)} | {ds['score_pct']:.2f}% | |")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    runner_args: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, runner_args = argv[:i], argv[i + 1:]
    ap = argparse.ArgumentParser(prog="bm", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("packs"); p.add_argument("--pack-path", action="append")
    p = sub.add_parser("run"); p.add_argument("--packs"); p.add_argument("--pack", action="append")
    p.add_argument("--pack-path", action="append")
    p = sub.add_parser("new-pack"); p.add_argument("id"); p.add_argument("--domains", required=True)
    p.add_argument("--labels"); p.add_argument("--dest"); p.add_argument("--private", action="store_true")
    p = sub.add_parser("pack"); ps = p.add_subparsers(dest="pcmd", required=True)
    pc = ps.add_parser("check"); pc.add_argument("dir", type=Path); pc.add_argument("--skip-oracle", action="store_true")
    p = sub.add_parser("report"); p.add_argument("runs", nargs="+"); p.add_argument("--pack-path", action="append")
    a = ap.parse_args(argv)
    if a.cmd == "packs":
        return cmd_packs(a)
    if a.cmd == "run":
        return cmd_run(a, runner_args)
    if a.cmd == "new-pack":
        return cmd_new_pack(a)
    if a.cmd == "pack":
        return cmd_pack_check(a)
    return cmd_report(a)


if __name__ == "__main__":
    raise SystemExit(main())
