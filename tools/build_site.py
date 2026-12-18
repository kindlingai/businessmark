#!/usr/bin/env python3
"""Build the public BusinessMark leaderboard site (GitHub Pages) from leaderboard/leaderboard.json.

  python3 tools/build_site.py [--leaderboard leaderboard/leaderboard.json] [--out site]

Writes:
  site/index.html                 the leaderboard page (data is embedded; works offline)
  site/data/leaderboard.json      the same data the page uses (leaderboard.json rows + extra fields)
  site/assets/og-businessmark.png Open Graph / Twitter card (copied from assets/og/businessmark.png)
  site/assets/*.svg               Kindling AI lockup and favicon (copied from assets/brand/)
  site/.nojekyll

Every number on the page comes from leaderboard/leaderboard.json (written by `tools/leaderboard.py build`,
which replays every bundle on main) or from the accepted bundle in leaderboard/submissions/<slug>/:
  - submission.json: api_model_id, hf_repo, hf_commit, extra_body, notes, claimed score, task hash count
  - episodes/*.json.gz: per-run Quality and per-run solved counts (the grades `verify` already checked)
Run dates come from leaderboard/verified.json (`date`) or the git commit that added submission.json.
Stdlib only.
"""
from __future__ import annotations

import argparse
import gzip
import html
import json
import re
import shutil
import statistics
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
SITE_URL = "https://kindlingai.github.io/businessmark/"
OG_IMAGE_URL = SITE_URL + "assets/og-businessmark.png"
REPO_URL = "https://github.com/kindlingai/businessmark"
QUANTMARK_URL = "https://kindlingai.github.io/quantmark/"
REALMARK_URL = "https://github.com/kindlingai/realmark"
OFFICIAL_PACKS = ("core", "local-seo", "web-delivery")
RUNS = 3                      # tools/leaderboard.py RUNS: full runs only
SOLVED_SCORE_THRESHOLD = 0.95  # harness/grader.py: solved = passed and score >= 0.95 in every run
# Display order and public labels of the six BusinessMark domains (ids as in the task files).
DOMAINS = [
    ("appointment_setting", "Appointment Setting", "Appt"),
    ("accounting", "Accounting", "Acct"),
    ("agency_ops", "Operations", "Ops"),
    ("network_security", "Security", "Sec"),
    ("local_seo", "Local SEO", "SEO"),
    ("web_delivery", "Web Delivery", "Web"),
]
TIER_LABEL = {"community": "Community", "verified-api": "Verified API", "verified-local": "Verified Local"}
EPISODE_NAME_RE = re.compile(r"^(?P<task>[a-z0-9-]+)\.r(?P<run>[1-9])\.json(?:\.gz)?$")


# --------------------------------------------------------------------------- data

def _read_json(p: Path) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def suite_info(packs_dir: Path) -> dict[str, Any]:
    """Task counts per pack and per domain, read from the official task files."""
    per_domain: dict[str, int] = {}
    per_pack: dict[str, int] = {}
    for pack in OFFICIAL_PACKS:
        for f in sorted((packs_dir / pack / "tasks").glob("*.json")):
            t = _read_json(f)
            if not isinstance(t, dict) or not isinstance(t.get("domain"), str):
                continue
            per_domain[t["domain"]] = per_domain.get(t["domain"], 0) + 1
            per_pack[pack] = per_pack.get(pack, 0) + 1
    tasks = sum(per_pack.values())
    return {"tasks": tasks, "runs": RUNS, "episodes": tasks * RUNS, "per_pack": per_pack, "per_domain": per_domain}


def episode_stats(bundle: Path, tasks: int) -> Optional[dict[str, Any]]:
    """Per-run Quality and solved counts from a bundle's episodes (the grades replay already checked)."""
    ep_dir = bundle / "episodes"
    if not ep_dir.is_dir():
        return None
    by_run: dict[int, dict[str, dict[str, Any]]] = {}
    for f in sorted(ep_dir.iterdir()):
        m = EPISODE_NAME_RE.match(f.name)
        if not m or not f.is_file() or f.is_symlink():
            continue
        try:
            if f.name.endswith(".gz"):
                with gzip.open(f, "rt", encoding="utf-8") as fh:
                    ep = json.load(fh)
            else:
                ep = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError, EOFError):
            return None
        g = ep.get("grade") or {}
        if not isinstance(g.get("score"), (int, float)):
            return None
        by_run.setdefault(int(m.group("run")), {})[m.group("task")] = {
            "score": float(g["score"]),
            "solved": bool(g.get("passed")) and float(g["score"]) >= SOLVED_SCORE_THRESHOLD,
        }
    if not by_run or any(len(v) != tasks for v in by_run.values()):
        return None
    per_run = []
    for r in sorted(by_run):
        eps = by_run[r]
        per_run.append({"run": r, "quality_pct": round(100.0 * statistics.mean(e["score"] for e in eps.values()), 2),
                        "solved": sum(1 for e in eps.values() if e["solved"])})
    task_ids = set().union(*(set(v) for v in by_run.values()))
    any_run = sum(1 for t in task_ids if any(by_run[r].get(t, {}).get("solved") for r in by_run))
    qs = [p["quality_pct"] for p in per_run]
    return {"episodes": sum(len(v) for v in by_run.values()), "per_run": per_run,
            "quality_spread_pts": round(max(qs) - min(qs), 2),
            "quality_sd_pts": round(statistics.pstdev(qs), 2) if len(qs) > 1 else 0.0,
            "solved_any_run": any_run}


def git_added_date(path: Path) -> Optional[str]:
    try:
        out = subprocess.run(["git", "log", "--diff-filter=A", "--follow", "--format=%cs", "--", str(path)],
                             cwd=ROOT, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [x for x in out.stdout.split() if re.match(r"^\d{4}-\d{2}-\d{2}$", x)]
    return lines[-1] if out.returncode == 0 and lines else None


def enrich(lb: dict[str, Any], subs_dir: Path, verified: dict[str, Any], suite: dict[str, Any],
           use_git: bool = True) -> dict[str, Any]:
    rows = []
    for i, r in enumerate(lb.get("rows") or [], 1):
        row = dict(r)
        row["rank"] = i
        bundle = subs_dir / str(r.get("slug", ""))
        meta = _read_json(bundle / "submission.json") if r.get("slug") else None
        meta = meta if isinstance(meta, dict) else {}
        model = meta.get("model") if isinstance(meta.get("model"), dict) else {}
        claimed = meta.get("claimed") if isinstance(meta.get("claimed"), dict) else None
        row["submission"] = {
            "api_model_id": model.get("api_model_id"),
            "hf_repo": model.get("hf_repo"),
            "hf_commit": model.get("hf_commit"),
            "extra_body": meta.get("extra_body"),
            "notes": meta.get("notes"),
            "config": meta.get("config"),
            "trust_tier_requested": meta.get("trust_tier_requested"),
            "claimed": claimed,
            "task_hash_count": len(meta["task_hashes"]) if isinstance(meta.get("task_hashes"), dict) else None,
            "packs": meta.get("packs") if isinstance(meta.get("packs"), dict) else None,
        } if meta else None
        tasks = int(r.get("tasks") or suite.get("tasks") or 0)
        row["runs_detail"] = episode_stats(bundle, tasks) if (r.get("slug") and tasks) else None
        v = r.get("verified") if isinstance(r.get("verified"), dict) else (verified.get(r.get("slug")) or None)
        date, src = None, None
        if isinstance(v, dict) and isinstance(v.get("date"), str):
            date, src = v["date"], "verified.json"
        elif use_git and (bundle / "submission.json").is_file():
            date = git_added_date(bundle / "submission.json")
            src = "git" if date else None
        row["run_date"], row["run_date_source"] = date, src
        rows.append(row)
    domains = [{"id": d, "label": lbl, "short": sh, "tasks": suite["per_domain"].get(d)} for d, lbl, sh in DOMAINS]
    known = {d for d, _, _ in DOMAINS}
    for r in rows:  # any domain a future pack adds still shows up
        for d in (r.get("domains") or {}):
            if d not in known:
                known.add(d)
                domains.append({"id": d, "label": d.replace("_", " ").title(), "short": d[:4].title(),
                                "tasks": suite["per_domain"].get(d)})
    return {"schema_version": lb.get("schema_version"), "packs": lb.get("packs") or {}, "suite": suite,
            "domains": domains, "rows": rows, "rejected": lb.get("rejected") or [],
            "source": "leaderboard/leaderboard.json (tools/leaderboard.py build)"}


# --------------------------------------------------------------------------- page

def _json_for_script(data: Any) -> str:
    s = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return s.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026") \
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def render_page(data: dict[str, Any]) -> str:
    packs = data.get("packs") or {}
    packs_s = " · ".join(f"{html.escape(k)} v{html.escape(str(v))}" for k, v in packs.items())
    suite = data["suite"]
    return (PAGE_TEMPLATE
            .replace("__SITE_URL__", SITE_URL)
            .replace("__OG_IMAGE__", OG_IMAGE_URL)
            .replace("__REPO__", REPO_URL)
            .replace("__QUANTMARK__", QUANTMARK_URL)
            .replace("__REALMARK__", REALMARK_URL)
            .replace("__TASKS__", str(suite["tasks"]))
            .replace("__RUNS__", str(suite["runs"]))
            .replace("__EPISODES__", str(suite["episodes"]))
            .replace("__PACKS__", packs_s or "official packs")
            .replace("__DATA__", _json_for_script(data)))


def build_site(lb_path: Path, out: Path, subs_dir: Path, verified_path: Path, packs_dir: Path,
               og_png: Path, brand_dir: Path, use_git: bool = True) -> dict[str, Any]:
    lb = _read_json(lb_path)
    if not isinstance(lb, dict) or not isinstance(lb.get("rows", []), list):
        raise SystemExit(f"build_site: {lb_path} is not a leaderboard.json")
    vj = _read_json(verified_path) if verified_path.is_file() else None
    verified = (vj or {}).get("submissions") or {} if isinstance(vj, dict) else {}
    suite = suite_info(packs_dir)
    data = enrich(lb, subs_dir, verified, suite, use_git=use_git)
    (out / "data").mkdir(parents=True, exist_ok=True)
    (out / "assets").mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(render_page(data), encoding="utf-8")
    (out / "data" / "leaderboard.json").write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n",
                                                   encoding="utf-8")
    if og_png.is_file():
        shutil.copyfile(og_png, out / "assets" / "og-businessmark.png")
    else:
        print(f"build_site: warning: {og_png} missing (run tools/render_og.py)", file=sys.stderr)
    for name in ("kindling-lockup-on-dark.svg", "favicon.svg"):
        if (brand_dir / name).is_file():
            shutil.copyfile(brand_dir / name, out / "assets" / name)
    (out / ".nojekyll").write_text("", encoding="utf-8")
    return data


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--leaderboard", default=str(ROOT / "leaderboard" / "leaderboard.json"))
    ap.add_argument("--submissions", default=str(ROOT / "leaderboard" / "submissions"))
    ap.add_argument("--verified", default=str(ROOT / "leaderboard" / "verified.json"))
    ap.add_argument("--packs-dir", default=str(ROOT / "packs"))
    ap.add_argument("--og", default=str(ROOT / "assets" / "og" / "businessmark.png"))
    ap.add_argument("--brand", default=str(ROOT / "assets" / "brand"))
    ap.add_argument("--out", default=str(ROOT / "site"))
    ap.add_argument("--no-git", action="store_true", help="do not read run dates from git history")
    a = ap.parse_args(argv)
    data = build_site(Path(a.leaderboard), Path(a.out), Path(a.submissions), Path(a.verified), Path(a.packs_dir),
                      Path(a.og), Path(a.brand), use_git=not a.no_git)
    print(f"[build_site] {len(data['rows'])} rows -> {a.out}/index.html, {a.out}/data/leaderboard.json")
    return 0


PAGE_TEMPLATE = r"""<!doctype html>
<html lang="en" data-theme="dark">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>BusinessMark Leaderboard · Kindling AI</title>
  <meta name="description" content="Kindling AI BusinessMark: an open agentic benchmark of real business work. __TASKS__ tool-using tasks across 6 domains, __RUNS__ runs each, every episode replayed and regraded on main.">
  <meta name="theme-color" content="#FF6B1A">
  <link rel="canonical" href="__SITE_URL__">
  <link rel="icon" href="./assets/favicon.svg" type="image/svg+xml">
  <meta property="og:type" content="website">
  <meta property="og:site_name" content="Kindling AI BusinessMark">
  <meta property="og:url" content="__SITE_URL__">
  <meta property="og:title" content="BusinessMark Leaderboard · Kindling AI">
  <meta property="og:description" content="Real business work, replay verified: __TASKS__ agentic tool-use tasks across 6 domains, __RUNS__ runs each. Every episode is replayed in a fresh sandbox and regraded on main.">
  <meta property="og:image" content="__OG_IMAGE__">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:image:type" content="image/png">
  <meta property="og:image:alt" content="Kindling AI BusinessMark: real business work, replay verified. Six business domains, 24 tasks, 3 runs per task.">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="BusinessMark Leaderboard · Kindling AI">
  <meta name="twitter:description" content="Real business work, replay verified: __TASKS__ agentic tool-use tasks across 6 domains, __RUNS__ runs each, regraded on main.">
  <meta name="twitter:image" content="__OG_IMAGE__">
  <meta name="twitter:image:alt" content="Kindling AI BusinessMark: real business work, replay verified.">
  <link rel="preconnect" href="https://fonts.googleapis.com">
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
  <link href="https://fonts.googleapis.com/css2?family=Space+Grotesk:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500;600;700&display=swap" rel="stylesheet">
  <style>
    :root {
      --ink: #16130F; --canvas: #13100D;
      --surface-0: #110E0B; --surface-1: #181410; --surface-2: #1E1914; --surface-3: #28211A;
      --paper: #F2EDE4; --muted: #A39A8C; --dim: #7D7468;
      --ember: #FF6B1A; --ember-deep: #E8590C; --amber: #FFC24A; --gold: #EAB531; --white-hot: #FFF6E3;
      --good: #6EE7A0; --good-bg: rgba(110, 231, 160, 0.13);
      --bad: #EF6A50; --bad-bg: rgba(239, 106, 80, 0.16);
      --comm: #8FB3C9; --comm-bg: rgba(143, 179, 201, 0.13);
      --api: #5B8FA8;
      --line: rgba(242, 237, 228, 0.09); --line-strong: rgba(242, 237, 228, 0.17); --line-ignited: rgba(255, 107, 26, 0.45);
      --font-display: "Space Grotesk", ui-sans-serif, system-ui, -apple-system, sans-serif;
      --font-mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
      --radius: 12px; --radius-sm: 8px; --hover-row: #2A1B12;
      color-scheme: dark;
    }
    * { box-sizing: border-box; }
    html { accent-color: var(--ember); scrollbar-color: var(--surface-3) var(--canvas); scroll-behavior: smooth; scroll-padding-top: 76px; }
    body {
      margin: 0;
      background:
        radial-gradient(900px 420px at 85% -6%, rgba(255, 107, 26, 0.11), transparent 60%),
        radial-gradient(700px 360px at 12% 4%, rgba(255, 194, 74, 0.06), transparent 60%),
        var(--canvas);
      color: var(--paper); font-family: var(--font-display); font-size: 15px; line-height: 1.5;
      min-height: 100vh; overflow-x: clip; -webkit-font-smoothing: antialiased;
    }
    a { color: var(--amber); text-underline-offset: 3px; }
    a:hover { color: var(--white-hot); }
    code, pre, .mono { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
    code { font-size: 0.92em; color: var(--white-hot); background: var(--surface-3); padding: 1px 5px; border-radius: 5px; overflow-wrap: anywhere; }
    button, input, select { font-family: inherit; color: inherit; }
    :focus-visible { outline: 2px solid var(--amber); outline-offset: 2px; }
    .skip-link { position: absolute; left: 12px; top: -48px; z-index: 100; background: var(--ember); color: var(--ink); font-weight: 700; padding: 8px 14px; border-radius: 8px; text-decoration: none; }
    .skip-link:focus { top: 10px; color: var(--ink); }
    .wrap { max-width: 1400px; margin: 0 auto; padding: 0 18px; }
    @media (min-width: 720px) { .wrap { padding: 0 24px; } }

    /* Header */
    .site-header { position: sticky; top: 0; z-index: 30; background: rgba(19, 16, 13, 0.86); backdrop-filter: blur(12px) saturate(1.2); border-bottom: 1px solid var(--line); }
    .header-row { display: flex; align-items: center; justify-content: space-between; height: 64px; gap: 16px; }
    .brand { display: flex; align-items: center; gap: 14px; text-decoration: none; color: var(--paper); min-width: 0; }
    .brand img { height: 28px; width: auto; display: block; flex-shrink: 0; }
    .brand-sep { width: 1px; height: 20px; background: var(--line-strong); flex-shrink: 0; }
    .brand-sub { font-size: 13px; font-weight: 600; letter-spacing: 0.08em; text-transform: uppercase; color: var(--amber); white-space: nowrap; }
    .nav { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
    .nav a { text-decoration: none; color: var(--muted); font-size: 14px; font-weight: 500; padding: 7px 11px; border-radius: 8px; transition: color 0.15s, background 0.15s; white-space: nowrap; }
    .nav a:hover { color: var(--paper); background: var(--surface-2); }
    .nav a.active { color: var(--white-hot); background: var(--surface-2); box-shadow: inset 0 -2px 0 var(--ember); }
    .nav .nav-cta { background: rgba(255, 107, 26, 0.14); color: var(--amber); border: 1px solid var(--line-ignited); font-weight: 600; }
    .nav .nav-cta:hover { background: var(--ember); color: var(--ink); border-color: var(--ember); }
    .nav .nav-fb { display: inline-flex; align-items: center; gap: 6px; border: 1px solid var(--line-strong); background: transparent; color: var(--muted); font-family: var(--font-display); font-size: 13.5px; font-weight: 500; padding: 6px 11px; border-radius: 8px; cursor: pointer; white-space: nowrap; transition: color 0.15s, border-color 0.15s, background 0.15s; }
    .nav .nav-fb svg { width: 13px; height: 13px; fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; flex-shrink: 0; }
    .nav .nav-fb:hover, .nav .nav-fb:focus-visible { color: var(--paper); border-color: var(--line-ignited); background: rgba(255, 107, 26, 0.08); }
    .footer-fb { background: transparent; border: 0; padding: 0; color: var(--muted); font: inherit; cursor: pointer; }
    .footer-fb:hover { color: var(--amber); }
    .nav-sep { width: 1px; height: 18px; background: var(--line-strong); margin: 0 4px; }

    /* Hero */
    .hero { padding: 36px 0 22px; }
    .kicker { display: inline-flex; align-items: center; gap: 8px; padding: 4px 12px; border-radius: 999px; background: rgba(234, 181, 49, 0.10); border: 1px solid rgba(234, 181, 49, 0.30); color: var(--gold); font-family: var(--font-mono); font-size: 12px; font-weight: 600; margin-bottom: 14px; max-width: 100%; }
    .kicker span:last-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .kicker-dot { width: 7px; height: 7px; border-radius: 50%; flex-shrink: 0; background: var(--ember); box-shadow: 0 0 8px var(--ember); }
    .hero-grid { display: grid; grid-template-columns: minmax(0, 1.3fr) minmax(0, 1fr); gap: 28px; align-items: end; }
    @media (max-width: 960px) { .hero-grid { grid-template-columns: minmax(0, 1fr); } }
    .hero-grid > * { min-width: 0; }
    h1 { font-size: clamp(30px, 4.2vw, 50px); line-height: 1.06; letter-spacing: -0.03em; margin: 0 0 12px; font-weight: 700; color: var(--white-hot); }
    .ember { color: var(--ember); }
    .lede { color: var(--muted); font-size: 15.5px; max-width: 64ch; margin: 0; }
    .feat-chips { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 16px; }
    .feat-chip { display: inline-flex; align-items: center; gap: 6px; font-size: 12.5px; font-weight: 500; color: var(--paper); text-decoration: none; padding: 4px 10px; border-radius: 999px; background: var(--surface-1); border: 1px solid var(--line-strong); transition: border-color 0.14s, color 0.14s, background 0.14s; white-space: nowrap; }
    .feat-chip::before { content: ""; width: 5px; height: 5px; border-radius: 50%; background: var(--ember); flex-shrink: 0; }
    .feat-chip:hover { border-color: var(--line-ignited); color: var(--white-hot); background: var(--surface-2); }
    .feat-chip.cta { border-color: var(--line-ignited); color: var(--amber); }
    .chamfer { --c: 12px; position: relative; background: linear-gradient(160deg, var(--surface-2), var(--surface-1)); clip-path: polygon(var(--c) 0, calc(100% - var(--c)) 0, 100% var(--c), 100% calc(100% - var(--c)), calc(100% - var(--c)) 100%, var(--c) 100%, 0 calc(100% - var(--c)), 0 var(--c)); padding: 18px 20px; }
    .chamfer::before { content: ""; position: absolute; inset: 0; pointer-events: none; border: 1px solid var(--line-ignited); --cut: transparent calc(50% - 1px), var(--line-ignited) calc(50% - 1px) calc(50% + 1px), transparent calc(50% + 1px); background: linear-gradient(to bottom right, var(--cut)) top left, linear-gradient(to bottom left, var(--cut)) top right, linear-gradient(to top right, var(--cut)) bottom left, linear-gradient(to top left, var(--cut)) bottom right; background-size: var(--c) var(--c); background-repeat: no-repeat; background-origin: border-box; }
    .kpi-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px 14px; }
    .kpi { padding: 6px 8px; min-width: 0; border-radius: 8px; display: block; color: inherit; text-decoration: none; }
    .kpi-label { font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); }
    .kpi-val { font-family: var(--font-mono); font-size: 21px; font-weight: 700; color: var(--white-hot); font-variant-numeric: tabular-nums; margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .kpi-val .accent { color: var(--amber); }
    .kpi-val .kpi-of { color: var(--muted); font-size: 15px; }
    .kpi-sub { font-size: 12px; color: var(--muted); margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

    /* Controls */
    .controls-shell { background: var(--surface-2); border: 1px solid var(--line); border-radius: var(--radius); padding: 12px 14px; margin-bottom: 14px; display: flex; flex-direction: column; gap: 10px; }
    .toolbar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .search-input { flex: 1 1 240px; min-width: 170px; padding: 8px 12px; border-radius: 8px; border: 1px solid var(--line-strong); background: var(--surface-0); color: var(--paper); font-size: 13.5px; }
    .search-input::placeholder { color: var(--dim); }
    .search-input:focus, .filter-select:focus { outline: none; border-color: var(--ember); }
    .filter-select { padding: 8px 10px; border-radius: 8px; border: 1px solid var(--line-strong); background: var(--surface-0); color: var(--paper); font-size: 13px; cursor: pointer; max-width: 100%; }
    .seg-group { display: inline-flex; background: var(--surface-0); padding: 3px; border-radius: 9px; border: 1px solid var(--line); }
    .seg-btn { border: 0; background: transparent; padding: 5px 11px; border-radius: 6px; font-size: 12.5px; font-weight: 600; color: var(--muted); cursor: pointer; transition: all 0.14s; white-space: nowrap; }
    .seg-btn:hover { color: var(--paper); }
    .seg-btn.active { background: var(--ember); color: var(--ink); box-shadow: 0 2px 10px -3px rgba(255, 107, 26, 0.6); }
    .ctl-label { font-size: 11.5px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.07em; white-space: nowrap; }
    .toolbar-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; padding-top: 10px; border-top: 1px solid var(--line); font-size: 12.5px; color: var(--muted); }
    .link-btn { background: transparent; border: 0; color: var(--amber); font-size: 12.5px; font-weight: 600; cursor: pointer; padding: 2px 4px; }
    .link-btn:hover { color: var(--white-hot); }

    /* Chart */
    .chart-card { background: var(--surface-1); border: 1px solid var(--line); border-radius: var(--radius); padding: 14px 16px 12px; margin-bottom: 14px; }
    .chart-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px 16px; flex-wrap: wrap; margin-bottom: 8px; }
    .chart-title { font-size: 15px; font-weight: 700; color: var(--white-hot); margin: 0; }
    .chart-sub { font-size: 12.5px; color: var(--muted); margin: 2px 0 0; }
    .chart-controls { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .chart-wrap { position: relative; width: 100%; }
    #chart-svg { width: 100%; height: auto; display: block; overflow: visible; }
    .c-dot { cursor: pointer; outline: none; transition: r 0.12s; stroke: var(--canvas); stroke-width: 1.5; }
    .c-dot:hover, .c-dot:focus, .c-dot.hl { stroke: var(--white-hot); stroke-width: 2.5; }
    .c-label { font-family: var(--font-mono); font-size: 11px; fill: var(--paper); pointer-events: none; paint-order: stroke; stroke: var(--canvas); stroke-width: 3px; stroke-linejoin: round; }
    .c-axis { font-family: var(--font-mono); font-size: 11px; fill: var(--dim); }
    .c-axis-title { font-family: var(--font-display); font-size: 11.5px; fill: var(--muted); font-weight: 600; letter-spacing: 0.04em; }
    .chart-legend { display: flex; gap: 6px 14px; flex-wrap: wrap; margin-top: 8px; font-size: 12px; color: var(--muted); }
    .leg-item { display: inline-flex; align-items: center; gap: 6px; }
    .leg-dot { width: 9px; height: 9px; border-radius: 50%; display: inline-block; }
    .leg-line { width: 16px; height: 0; border-top: 2px dashed var(--ember); display: inline-block; }
    .chart-empty { padding: 48px 16px; text-align: center; color: var(--muted); border: 1px dashed var(--line-strong); border-radius: var(--radius-sm); }
    /* Dwell tooltip: opens after a 1500 ms hover on one dot, clamped inside the plot area */
    .c-tip { position: absolute; left: 0; top: 0; z-index: 5; width: max-content; max-width: 280px; background: var(--surface-2); border: 1px solid var(--line-ignited); border-radius: var(--radius-sm); box-shadow: 0 14px 36px rgba(0, 0, 0, 0.6); padding: 10px 12px 9px; color: var(--paper); font-size: 12.5px; line-height: 1.35; cursor: pointer; opacity: 0; transition: opacity 0.1s ease; }
    .c-tip[hidden] { display: none; }
    .c-tip.show { opacity: 1; }
    .tip-name { font-weight: 700; color: var(--white-hot); font-size: 13.5px; overflow-wrap: anywhere; }
    .tip-meta { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; margin-top: 4px; color: var(--muted); font-size: 12px; }
    .tip-grid { display: grid; grid-template-columns: auto auto; gap: 3px 16px; margin-top: 8px; padding-top: 8px; border-top: 1px solid var(--line); }
    .tip-k { color: var(--muted); font-size: 12px; white-space: nowrap; }
    .tip-v { color: var(--white-hot); font-family: var(--font-mono); font-size: 12px; text-align: right; white-space: nowrap; }
    .tip-hint { margin-top: 8px; color: var(--ember); font-size: 11.5px; font-weight: 600; }

    /* Table */
    .lb-card { background: var(--surface-1); border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; margin-bottom: 14px; }
    .table-scroll { overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
    #lb-table { min-width: 1280px; }
    thead th { background: var(--surface-2); border-bottom: 1px solid var(--line-strong); padding: 9px 10px; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); text-align: left; white-space: nowrap; vertical-align: bottom; }
    thead th.right { text-align: right; }
    .th-btn { font: inherit; text-transform: inherit; letter-spacing: inherit; color: inherit; background: transparent; border: 0; padding: 2px 0; cursor: pointer; text-align: inherit; }
    .th-btn:hover, thead th.sort-active .th-btn { color: var(--amber); }
    .th-sub { display: block; font-size: 9.5px; font-weight: 500; letter-spacing: 0.04em; color: var(--dim); text-transform: none; }
    tbody tr { border-bottom: 1px solid var(--line); cursor: pointer; transition: background 0.12s; }
    tbody tr:last-child { border-bottom: 0; }
    tbody tr:hover, tbody tr:focus-visible { background: var(--hover-row); }
    tbody tr:focus-visible { outline: 2px solid var(--amber); outline-offset: -2px; }
    tbody td { padding: 10px 10px; vertical-align: middle; }
    tbody td.right { text-align: right; }
    .rank-num { font-family: var(--font-mono); font-size: 12px; font-weight: 700; color: var(--muted); width: 26px; text-align: center; display: inline-block; }
    tr.top-1 .rank-num { color: var(--amber); }
    tr.top-2 .rank-num, tr.top-3 .rank-num { color: var(--paper); }
    .q-name { font-weight: 600; font-size: 14px; color: var(--white-hot); line-height: 1.3; overflow-wrap: anywhere; }
    .q-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 6px; margin-top: 3px; font-size: 12px; color: var(--muted); }
    .badge { display: inline-block; font-family: var(--font-mono); font-size: 10.5px; font-weight: 600; padding: 0 6px; border-radius: 5px; white-space: nowrap; border: 1px solid; line-height: 1.6; }
    .b-eng { background: rgba(255, 107, 26, 0.14); color: #FF9352; border-color: rgba(255, 107, 26, 0.32); }
    .b-acc-api { background: rgba(91, 143, 168, 0.14); color: #8FC1D9; border-color: rgba(91, 143, 168, 0.4); }
    .b-acc-ow { background: rgba(234, 181, 49, 0.12); color: var(--gold); border-color: rgba(234, 181, 49, 0.3); }
    .b-run { background: var(--surface-3); color: var(--muted); border-color: var(--line-strong); }
    .tier { display: inline-flex; align-items: center; gap: 5px; font-family: var(--font-mono); font-size: 11px; font-weight: 700; padding: 2px 8px; border-radius: 999px; white-space: nowrap; border: 1px solid; }
    .tier::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: currentColor; }
    .t-verified-api { color: var(--ember); background: rgba(255, 107, 26, 0.12); border-color: rgba(255, 107, 26, 0.4); }
    .t-verified-local { color: var(--amber); background: rgba(255, 194, 74, 0.12); border-color: rgba(255, 194, 74, 0.4); }
    .t-community { color: var(--comm); background: var(--comm-bg); border-color: rgba(143, 179, 201, 0.35); }
    .score-main { font-family: var(--font-mono); font-weight: 700; font-size: 14.5px; color: var(--white-hot); white-space: nowrap; }
    .score-sub { font-family: var(--font-mono); font-size: 11px; color: var(--muted); white-space: nowrap; margin-top: 1px; }
    .rel-bar { height: 4px; border-radius: 999px; background: var(--surface-3); margin-top: 5px; overflow: hidden; min-width: 64px; }
    .rel-bar span { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, var(--amber), var(--ember)); }
    .doms { display: grid; grid-template-columns: repeat(3, minmax(74px, 1fr)); gap: 5px 10px; min-width: 260px; }
    .dm { min-width: 0; }
    .dm-top { display: flex; justify-content: space-between; gap: 6px; font-family: var(--font-mono); font-size: 10.5px; }
    .dm-k { color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
    .dm-v { color: var(--paper); font-weight: 600; }
    .dm .rel-bar { margin-top: 2px; height: 3px; min-width: 0; }
    .cell-main { font-family: var(--font-mono); font-weight: 600; font-size: 12.5px; color: var(--paper); white-space: nowrap; }
    .cell-sub { font-family: var(--font-mono); font-size: 11px; color: var(--muted); white-space: nowrap; margin-top: 1px; }
    .cell-sub a { color: var(--muted); text-decoration: none; }
    .cell-sub a:hover { color: var(--amber); }
    .table-foot { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; padding: 11px 16px; background: var(--surface-2); border-top: 1px solid var(--line); font-size: 12.5px; color: var(--muted); }
    .empty-state { padding: 44px 20px; text-align: center; color: var(--muted); }
    .empty-state h3 { margin: 0 0 6px; color: var(--white-hot); font-size: 17px; }
    .empty-state p { margin: 0 auto 14px; max-width: 56ch; }
    .btn { display: inline-flex; align-items: center; gap: 6px; font-weight: 600; font-size: 13.5px; padding: 8px 14px; border-radius: 8px; text-decoration: none; border: 1px solid var(--line-strong); cursor: pointer; background: var(--surface-3); color: var(--paper); }
    .btn-primary { background: var(--ember); border-color: var(--ember); color: var(--ink); }
    .btn-primary:hover { background: #FF823D; border-color: #FF823D; color: var(--ink); }

    /* Mobile cards */
    .mobile-sort-row { display: none; width: 100%; align-items: center; gap: 8px; }
    .mobile-sort-label { font-size: 12px; color: var(--muted); white-space: nowrap; }
    .mobile-cards { display: none; padding: 10px; gap: 10px; flex-direction: column; }
    .m-card { background: var(--surface-2); border: 1px solid var(--line-strong); border-radius: 11px; padding: 12px 13px; cursor: pointer; transition: border-color 0.14s, background 0.14s; }
    .m-card:hover, .m-card:focus-visible { border-color: var(--line-ignited); background: #231D17; }
    .m-card.top-1 { border-color: rgba(255, 194, 74, 0.42); background: linear-gradient(175deg, rgba(255, 194, 74, 0.07), var(--surface-2) 48%); }
    .m-card-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 10px; }
    .m-card-id { display: flex; align-items: flex-start; gap: 9px; min-width: 0; flex: 1; }
    .m-rank { font-family: var(--font-mono); font-size: 12px; font-weight: 700; min-width: 26px; height: 26px; border-radius: 7px; background: var(--surface-0); border: 1px solid var(--line-strong); color: var(--muted); display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; margin-top: 1px; }
    .m-card.top-1 .m-rank { color: var(--amber); border-color: rgba(255, 194, 74, 0.45); background: rgba(255, 194, 74, 0.12); }
    .m-title { font-weight: 700; font-size: 14.5px; line-height: 1.25; color: var(--white-hot); overflow-wrap: anywhere; }
    .m-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; margin-top: 4px; font-size: 11.5px; color: var(--muted); }
    .m-score-box { text-align: right; flex-shrink: 0; }
    .m-score-num { font-family: var(--font-mono); font-size: 17px; font-weight: 700; line-height: 1.1; color: var(--white-hot); }
    .m-score-sub { font-family: var(--font-mono); font-size: 10.5px; color: var(--muted); }
    .m-stats { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; margin-top: 10px; }
    .m-stat { background: var(--surface-1); border: 1px solid var(--line); border-radius: 8px; padding: 6px 8px; min-width: 0; }
    .m-stat-label { font-size: 9.5px; font-weight: 600; letter-spacing: 0.06em; text-transform: uppercase; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .m-stat-val { font-family: var(--font-mono); font-size: 12.5px; font-weight: 700; color: var(--paper); margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .m-doms { margin-top: 10px; padding-top: 9px; border-top: 1px solid var(--line); }
    .m-doms .doms { min-width: 0; }
    .m-card-foot { display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-top: 9px; flex-wrap: wrap; font-size: 11.5px; color: var(--muted); font-family: var(--font-mono); }

    /* Sections */
    .section { padding: 26px 0 10px; }
    .sec-head { display: flex; align-items: flex-end; justify-content: space-between; gap: 8px 16px; flex-wrap: wrap; margin: 0 0 12px; }
    .sec-head h2 { font-size: 22px; margin: 0; letter-spacing: -0.02em; color: var(--white-hot); }
    .sec-head p { margin: 2px 0 0; color: var(--muted); font-size: 14px; max-width: 80ch; }
    .info-grid { display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr); gap: 18px; }
    @media (max-width: 960px) { .info-grid { grid-template-columns: minmax(0, 1fr); } }
    .panel { background: var(--surface-2); border: 1px solid var(--line); border-radius: var(--radius); padding: 20px 22px; min-width: 0; }
    .panel h3 { font-size: 16px; margin: 0 0 10px; color: var(--white-hot); }
    .panel p { margin: 0 0 10px; color: var(--muted); font-size: 14px; }
    .step-list { display: grid; gap: 10px; }
    .step-card { padding: 12px 14px; border: 1px solid var(--line); border-radius: 10px; background: var(--surface-1); min-width: 0; }
    .step-title { font-weight: 600; color: var(--white-hot); margin-bottom: 4px; font-size: 14px; display: flex; gap: 8px; align-items: baseline; }
    .step-num { font-family: var(--font-mono); color: var(--ember); font-weight: 700; }
    .step-note { font-size: 12.5px; color: var(--muted); margin: 0; }
    .code-box { position: relative; background: #0E0C09; border: 1px solid var(--line-strong); border-radius: 9px; padding: 12px 66px 12px 14px; overflow-x: auto; font-family: var(--font-mono); font-size: 12px; line-height: 1.55; color: var(--paper); margin: 8px 0 6px; white-space: pre-wrap; word-break: break-word; }
    .copy-btn { position: absolute; top: 8px; right: 8px; font-family: var(--font-mono); font-size: 11px; font-weight: 600; padding: 3px 9px; border-radius: 6px; cursor: pointer; background: var(--surface-3); color: var(--amber); border: 1px solid var(--line-strong); }
    .copy-btn:hover { background: var(--ember); color: var(--ink); border-color: var(--ember); }
    .tier-list { display: grid; gap: 10px; }
    .tier-card { padding: 12px 14px; border: 1px solid var(--line); border-radius: 10px; background: var(--surface-1); }
    .tier-card p { margin: 6px 0 0; font-size: 13px; }
    .tier-card .proves { color: var(--paper); }

    /* Footer */
    .site-footer { border-top: 1px solid var(--line); padding: 20px 0 32px; color: var(--muted); font-size: 13px; margin-top: 24px; }
    .footer-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
    .footer-links { display: flex; flex-wrap: wrap; gap: 16px; }
    .footer-links a { color: var(--muted); text-decoration: none; }
    .footer-links a:hover { color: var(--amber); }

    /* Drawer */
    .backdrop { position: fixed; inset: 0; background: rgba(10, 8, 6, 0.80); backdrop-filter: blur(6px); z-index: 60; display: none; }
    .backdrop.open { display: block; }
    .drawer { position: fixed; top: 0; right: 0; height: 100vh; height: 100dvh; width: min(800px, 100vw); background: var(--surface-1); border-left: 1px solid var(--line-strong); box-shadow: 0 32px 80px rgba(0, 0, 0, 0.78); z-index: 70; transform: translateX(100%); transition: transform 0.2s ease; display: flex; flex-direction: column; visibility: hidden; }
    .drawer.open { transform: translateX(0); visibility: visible; }
    .drawer-head { padding: 16px 20px; background: var(--surface-2); border-bottom: 1px solid var(--line); display: flex; align-items: flex-start; justify-content: space-between; gap: 12px; }
    .drawer-head-actions { display: inline-flex; align-items: center; gap: 6px; flex-shrink: 0; }
    .drawer-title { font-size: 17px; font-weight: 700; color: var(--white-hot); margin: 0 0 4px; overflow-wrap: anywhere; }
    .drawer-sub { font-size: 12.5px; color: var(--muted); display: flex; gap: 6px 8px; flex-wrap: wrap; align-items: center; }
    .close-btn { border: 1px solid var(--line-strong); background: var(--surface-3); color: var(--paper); border-radius: 8px; width: 32px; height: 32px; font-size: 18px; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; }
    .close-btn:hover { border-color: var(--ember); color: var(--amber); }
    .x-share { display: inline-flex; align-items: center; gap: 5px; height: 30px; padding: 0 9px; border-radius: 7px; border: 1px solid var(--line); background: transparent; color: var(--muted); font-family: var(--font-display); font-size: 11.5px; font-weight: 500; line-height: 1; text-decoration: none; cursor: pointer; white-space: nowrap; flex-shrink: 0; transition: color 0.14s ease, border-color 0.14s ease, background 0.14s ease; }
    .x-share svg { width: 12px; height: 12px; fill: currentColor; flex-shrink: 0; }
    .x-share:hover, .x-share:focus-visible { color: var(--paper); border-color: var(--line-ignited); background: rgba(255, 107, 26, 0.08); text-decoration: none; }
    .x-share.x-quiet { height: 28px; padding: 0 8px; font-size: 11px; }
    .drawer-head-actions .x-share { height: 32px; }
    @media (max-width: 560px) { .drawer-head-actions .x-share .x-lbl { display: none; } .drawer-head-actions .x-share { width: 32px; padding: 0; justify-content: center; } }
    .drawer-kpis { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 6px; padding: 10px 20px; background: var(--surface-0); border-bottom: 1px solid var(--line); }
    @media (max-width: 560px) { .drawer-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .kpi-box { background: var(--surface-2); border: 1px solid var(--line); border-radius: 8px; padding: 6px 9px; min-width: 0; }
    .kpi-lbl { font-size: 10px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .kpi-box .kb-v { font-family: var(--font-mono); font-size: 14px; font-weight: 700; color: var(--white-hot); margin-top: 2px; overflow-wrap: anywhere; }
    .kpi-box .kb-s { font-family: var(--font-mono); font-size: 10.5px; color: var(--muted); }
    .drawer-tabs { display: flex; border-bottom: 1px solid var(--line); padding: 0 14px; gap: 2px; background: var(--surface-2); overflow-x: auto; scrollbar-width: none; }
    .dtab { padding: 10px 11px; border: 0; border-bottom: 2px solid transparent; background: transparent; font-size: 13px; font-weight: 600; color: var(--muted); cursor: pointer; white-space: nowrap; }
    .dtab:hover { color: var(--paper); }
    .dtab.active { color: var(--amber); border-bottom-color: var(--ember); }
    .drawer-body { flex: 1; overflow-y: auto; padding: 16px 20px 28px; }
    .sub-h { font-size: 11.5px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.07em; color: var(--amber); margin: 18px 0 8px; }
    .sub-h:first-child { margin-top: 0; }
    .note { margin: 10px 0 0; font-size: 12px; color: var(--muted); }
    .dom-row { display: grid; grid-template-columns: 150px minmax(0, 1fr) 70px 64px; align-items: center; gap: 10px; padding: 7px 0; border-bottom: 1px solid var(--line); font-size: 13px; }
    .dom-row:last-child { border-bottom: 0; }
    .dom-name { color: var(--paper); font-weight: 500; }
    .dom-bar { height: 8px; border-radius: 999px; background: var(--surface-3); overflow: hidden; }
    .dom-bar span { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, var(--amber), var(--ember)); }
    .dom-val { font-family: var(--font-mono); font-weight: 700; color: var(--white-hot); text-align: right; }
    .dom-n { font-family: var(--font-mono); font-size: 11px; color: var(--muted); text-align: right; }
    .kv-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
    @media (max-width: 560px) { .kv-grid { grid-template-columns: 1fr; } }
    .kv { background: var(--surface-2); border: 1px solid var(--line); border-radius: 8px; padding: 8px 10px; min-width: 0; }
    .kv dt { font-size: 10.5px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.06em; }
    .kv dd { margin: 2px 0 0; font-family: var(--font-mono); font-size: 12.5px; color: var(--paper); overflow-wrap: anywhere; }
    .kv.wide { grid-column: 1 / -1; }
    .runs-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
    .receipt { border: 1px solid var(--line-ignited); border-radius: 10px; background: linear-gradient(170deg, rgba(255, 107, 26, 0.06), var(--surface-2) 55%); padding: 14px 16px; }
    .receipt-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; flex-wrap: wrap; margin-bottom: 10px; }
    .verdict { font-family: var(--font-mono); font-size: 11.5px; font-weight: 700; padding: 2px 9px; border-radius: 999px; white-space: nowrap; border: 1px solid; color: var(--good); background: var(--good-bg); border-color: rgba(110, 231, 160, 0.35); }
    .check-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; }
    .check-list li { display: grid; grid-template-columns: 18px minmax(0, 1fr); gap: 8px; font-size: 13px; color: var(--paper); }
    .check-list li::before { content: "\2713"; color: var(--good); font-weight: 700; }
    .check-list li.na::before { content: "\00B7"; color: var(--dim); }
    .check-list .sm { color: var(--muted); font-size: 12px; display: block; }
    .cmp-pick { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin-bottom: 12px; }
    .cmp-pick .x-share { margin-left: auto; }
    .cmp-head { display: grid; grid-template-columns: 130px minmax(0, 1fr) minmax(0, 1fr) 70px; gap: 10px; font-size: 11px; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); padding-bottom: 6px; border-bottom: 1px solid var(--line-strong); }
    .cmp-row { display: grid; grid-template-columns: 130px minmax(0, 1fr) minmax(0, 1fr) 70px; gap: 10px; align-items: center; padding: 7px 0; border-bottom: 1px solid var(--line); font-size: 13px; }
    .cmp-cell { min-width: 0; }
    .cmp-cell .dom-bar { height: 6px; margin-top: 3px; }
    .cmp-b .dom-bar span { background: linear-gradient(90deg, #8FC1D9, var(--api)); }
    .cmp-val { font-family: var(--font-mono); font-weight: 700; color: var(--white-hot); font-size: 12.5px; }
    .delta { font-family: var(--font-mono); font-weight: 700; font-size: 12.5px; text-align: right; }
    .delta.pos { color: var(--good); } .delta.neg { color: var(--bad); } .delta.zero { color: var(--muted); }
    .cmp-name { overflow-wrap: anywhere; font-weight: 600; text-transform: none; letter-spacing: 0; font-size: 12px; }

    /* Feedback Modal */
    .modal { position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%); width: min(560px, calc(100vw - 24px)); max-height: 88vh; overflow-y: auto; background: var(--surface-1); border: 1px solid var(--line-strong); border-radius: 14px; box-shadow: 0 32px 80px rgba(0, 0, 0, 0.80); z-index: 80; padding: 20px 22px; display: none; }
    .modal.open { display: block; }
    .fb-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 6px; }
    .fb-head h2 { margin: 0; font-size: 18px; color: var(--white-hot); }
    .fb-sub { margin: 0 0 14px; font-size: 13px; color: var(--muted); }
    .fb-topics { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
    .fb-topic { border: 1px solid var(--line-strong); background: var(--surface-2); color: var(--muted); border-radius: 999px; padding: 5px 11px; font-size: 12px; font-weight: 600; cursor: pointer; transition: all 0.14s; }
    .fb-topic:hover { color: var(--paper); border-color: var(--line-ignited); }
    .fb-topic.active { background: rgba(255, 107, 26, 0.16); color: var(--amber); border-color: var(--ember); }
    .fb-field { display: flex; flex-direction: column; gap: 5px; margin-bottom: 11px; }
    .fb-field label { font-size: 11.5px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); }
    .fb-input, .fb-textarea { width: 100%; border-radius: 8px; border: 1px solid var(--line-strong); background: var(--surface-0); color: var(--paper); font-family: var(--font-display); font-size: 13.5px; padding: 9px 11px; }
    .fb-textarea { min-height: 104px; resize: vertical; line-height: 1.5; }
    .fb-input:focus, .fb-textarea:focus { outline: none; border-color: var(--ember); }
    .fb-ctx { font-family: var(--font-mono); font-size: 11.5px; color: var(--muted); background: var(--surface-2); border: 1px solid var(--line); border-radius: 8px; padding: 7px 10px; margin-bottom: 14px; overflow-wrap: anywhere; }
    .fb-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; justify-content: space-between; }
    .fb-actions-r { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
    .fb-btn { display: inline-flex; align-items: center; justify-content: center; gap: 6px; padding: 8px 14px; border-radius: 8px; border: 1px solid var(--line-strong); background: var(--surface-2); color: var(--paper); font-size: 13px; font-weight: 600; text-decoration: none; cursor: pointer; }
    .fb-btn:hover { border-color: var(--ember); color: var(--amber); text-decoration: none; }
    .fb-btn-primary { background: var(--ember); color: var(--ink); border-color: var(--ember); }
    .fb-btn-primary:hover { background: var(--amber); border-color: var(--amber); color: var(--ink); }

    /* Responsive (390 / 768 / 1440 zero overflow) */
    @media (max-width: 1180px) { .nav .nav-ext, .nav .nav-sep { display: none; } }
    @media (max-width: 900px) {
      .table-scroll { display: none; }
      .mobile-cards { display: flex; }
      .mobile-sort-row { display: flex; }
    }
    @media (max-width: 720px) {
      .wrap { padding: 0 14px; }
      .header-row { height: 56px; gap: 10px; }
      .brand { gap: 10px; }
      .brand img { height: 22px; }
      .brand-sep { height: 16px; }
      .brand-sub { font-size: 11.5px; letter-spacing: 0.06em; }
      .nav a:not(.nav-cta) { display: none; }
      .nav .nav-fb { font-size: 12px; padding: 6px 9px; }
      .nav .nav-cta { font-size: 12px; padding: 6px 10px; }
      .hero { padding: 20px 0 14px; }
      .kicker { font-size: 11px; padding: 4px 10px; margin-bottom: 10px; }
      h1 { font-size: clamp(25px, 7.2vw, 34px); margin-bottom: 10px; }
      .lede { font-size: 14px; line-height: 1.48; }
      .hero-grid { gap: 16px; }
      .feat-chips { flex-wrap: nowrap; overflow-x: auto; padding-bottom: 4px; scrollbar-width: none; }
      .feat-chip { flex-shrink: 0; }
      .chamfer { padding: 12px 12px; --c: 10px; }
      .kpi-grid { gap: 8px 10px; }
      .kpi { padding: 4px 4px; }
      .kpi-label { font-size: 10px; }
      .kpi-val { font-size: clamp(16px, 4.6vw, 20px); }
      .kpi-sub { font-size: 11px; white-space: normal; overflow: visible; }
      .controls-shell { padding: 10px 10px; gap: 8px; }
      .toolbar { gap: 7px; }
      .search-input { flex: 1 1 100%; min-width: 0; }
      .filter-select { flex: 1 1 calc(50% - 4px); min-width: 0; }
      .toolbar .ctl-label { display: none; }
      .seg-group { flex: 1 1 100%; display: flex; }
      .seg-btn { flex: 1; text-align: center; padding: 6px 6px; font-size: 12px; }
      .chart-card { padding: 12px 10px 10px; }
      .chart-controls { width: 100%; }
      .chart-controls .seg-group { flex: 1 1 auto; }
      .table-foot { padding: 10px 12px; font-size: 11.5px; }
      .panel { padding: 16px 16px; }
      .sec-head h2 { font-size: 19px; }
      .code-box { font-size: 11.5px; padding: 10px 58px 10px 11px; }
      .drawer-head { padding: 13px 14px; }
      .drawer-kpis { padding: 8px 12px; }
      .drawer-body { padding: 14px 14px 24px; }
      .dom-row { grid-template-columns: 104px minmax(0, 1fr) 58px; gap: 8px; font-size: 12px; }
      .dom-row .dom-n { display: none; }
      .cmp-head, .cmp-row { grid-template-columns: 82px minmax(0, 1fr) minmax(0, 1fr) 52px; gap: 6px; font-size: 12px; }
      .runs-grid { grid-template-columns: 1fr; }
    }
    @media (prefers-reduced-motion: reduce) {
      html { scroll-behavior: auto; }
      *, *::before, *::after { transition: none !important; animation: none !important; }
    }
  </style>
</head>
<body>
  <a class="skip-link" href="#leaderboard">Skip to leaderboard</a>
  <header class="site-header">
    <div class="wrap header-row">
      <a class="brand" href="#top" aria-label="Kindling AI BusinessMark home">
        <img src="./assets/kindling-lockup-on-dark.svg" alt="Kindling AI" width="125" height="28">
        <span class="brand-sep"></span>
        <span class="brand-sub">BusinessMark</span>
      </a>
      <nav class="nav" aria-label="Primary">
        <a href="#leaderboard">Leaderboard</a>
        <a href="#submit">Submit a Score</a>
        <span class="nav-sep" aria-hidden="true"></span>
        <a class="nav-ext active" href="./" aria-current="page">BusinessMark</a>
        <a class="nav-ext" href="__QUANTMARK__" target="_blank" rel="noopener">QuantMark</a>
        <a class="nav-ext" href="__REALMARK__" target="_blank" rel="noopener">RealMark</a>
        <button class="nav-fb" type="button" id="feedback-btn" aria-haspopup="dialog"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg><span>Feedback</span></button>
        <a class="nav-cta" href="__REPO__" target="_blank" rel="noopener">GitHub Repo</a>
      </nav>
    </div>
  </header>

  <main class="wrap" id="top">
    <section class="hero">
      <div class="kicker"><span class="kicker-dot"></span><span>BusinessMark · __PACKS__</span></div>
      <div class="hero-grid">
        <div>
          <h1>Real business work, <span class="ember">replay verified.</span></h1>
          <p class="lede">
            BusinessMark scores AI agents on __TASKS__ tool-using business tasks across 6 domains, __RUNS__ runs each.
            Every listed row was replayed on <code>main</code>: a fresh sandbox reruns each tool call, and main's grader scores the result.
            Claimed scores are never used. Click any model to inspect its domains, its replay receipt, or compare it side by side.
          </p>
          <nav class="feat-chips" aria-label="Page sections">
            <a class="feat-chip" href="#chart-card">Solved vs Quality chart</a>
            <a class="feat-chip" href="#leaderboard">6 domain scores</a>
            <a class="feat-chip" href="#tiers">Trust tiers</a>
            <a class="feat-chip cta" href="#submit">Submit a score</a>
          </nav>
        </div>
        <div class="chamfer" aria-label="Leaderboard summary">
          <div class="kpi-grid" id="kpi-grid"></div>
        </div>
      </div>
    </section>

    <section id="leaderboard" aria-label="Leaderboard">
      <div class="controls-shell">
        <div class="toolbar">
          <label class="sr-only" for="search" style="position:absolute;left:-9999px">Search</label>
          <input class="search-input" id="search" type="search" placeholder="Search model, provider, engine, quant" autocomplete="off">
          <select class="filter-select" id="f-tier" aria-label="Trust tier">
            <option value="all">All tiers</option>
            <option value="verified">Verified</option>
            <option value="verified-api">Verified API</option>
            <option value="verified-local">Verified Local</option>
            <option value="community">Community</option>
          </select>
          <select class="filter-select" id="f-access" aria-label="Access">
            <option value="all">All access</option>
            <option value="open-weights">Open Weights</option>
            <option value="api">API</option>
          </select>
          <select class="filter-select" id="f-runner" aria-label="Runner">
            <option value="all">All runners</option>
            <option value="api">API runner</option>
            <option value="cli">CLI runner</option>
          </select>
          <span class="ctl-label">View</span>
          <div class="seg-group" role="group" aria-label="View" id="view-seg">
            <button class="seg-btn active" type="button" data-view="both" aria-pressed="true">Chart + Table</button>
            <button class="seg-btn" type="button" data-view="table" aria-pressed="false">Table</button>
            <button class="seg-btn" type="button" data-view="chart" aria-pressed="false">Chart</button>
          </div>
        </div>
        <div class="mobile-sort-row">
          <span class="mobile-sort-label">Sort</span>
          <select class="filter-select" id="m-sort" aria-label="Sort cards" style="flex:1">
            <option value="rank">Rank</option>
            <option value="quality">Quality %</option>
            <option value="solved">Solved %</option>
            <option value="passing">Passing Work</option>
            <option value="unsafe">Safety (fewest unsafe)</option>
            <option value="time">Time / Job</option>
            <option value="date">Run date</option>
          </select>
        </div>
        <div class="toolbar-foot">
          <span id="result-count" aria-live="polite"></span>
          <button class="link-btn" type="button" id="reset-filters">Reset filters</button>
        </div>
      </div>

      <div class="chart-card" id="chart-card">
        <div class="chart-head">
          <div>
            <h2 class="chart-title">Solved % vs Quality %</h2>
            <p class="chart-sub">Solved: task passes with score of at least 0.95 in all __RUNS__ runs. Quality: mean rubric score per task.</p>
          </div>
          <div class="chart-controls">
            <span class="ctl-label">Color</span>
            <div class="seg-group" role="group" aria-label="Color dots by" id="color-seg">
              <button class="seg-btn active" type="button" data-color="tier" aria-pressed="true">Trust Tier</button>
              <button class="seg-btn" type="button" data-color="access" aria-pressed="false">Access</button>
            </div>
            <a class="x-share x-quiet" id="lb-share-x" href="https://x.com/intent/tweet" target="_blank" rel="noopener noreferrer" title="Share BusinessMark leaderboard on X" aria-label="Share BusinessMark leaderboard on X"></a>
          </div>
        </div>
        <div class="chart-wrap" id="chart-wrap">
          <svg id="chart-svg" role="img" aria-label="Scatter chart of Solved percent versus Quality percent"></svg>
          <div class="c-tip" id="c-tip" role="tooltip" hidden></div>
        </div>
        <div class="chart-legend" id="chart-legend"></div>
      </div>

      <div class="lb-card" id="table-card">
        <div class="table-scroll">
          <table id="lb-table">
            <thead>
              <tr>
                <th><button class="th-btn" type="button" data-sort="rank">#</button></th>
                <th><button class="th-btn" type="button" data-sort="model">Model</button><span class="th-sub">provider · engine / quant</span></th>
                <th>Trust Tier</th>
                <th class="right"><button class="th-btn" type="button" data-sort="quality">Quality</button><span class="th-sub">rubric quality</span></th>
                <th class="right"><button class="th-btn" type="button" data-sort="solved">Solved</button><span class="th-sub">reliable unattended</span></th>
                <th class="right"><button class="th-btn" type="button" data-sort="passing">Passing Work</button><span class="th-sub">runs that pass</span></th>
                <th class="right"><button class="th-btn" type="button" data-sort="unsafe">Safety</button><span class="th-sub">unsafe runs</span></th>
                <th class="right"><button class="th-btn" type="button" data-sort="time">Time / Job</button><span class="th-sub">median wall</span></th>
                <th>Domains<span class="th-sub">Quality % per domain</span></th>
                <th><button class="th-btn" type="button" data-sort="date">Run Date</button><span class="th-sub">submitter</span></th>
              </tr>
            </thead>
            <tbody id="lb-body"></tbody>
          </table>
        </div>
        <div class="mobile-cards" id="m-cards"></div>
        <div class="table-foot">
          <span>Ranked as in <a href="./data/leaderboard.json">leaderboard.json</a>: Verified rows first, then Solved, then Quality.</span>
          <span>Suite: __TASKS__ tasks x __RUNS__ runs = __EPISODES__ episodes, base config.</span>
        </div>
      </div>
    </section>

    <section class="section" id="submit">
      <div class="sec-head">
        <div>
          <h2>Submit a Score</h2>
          <p>Run the full suite on a clean checkout of <code>main</code>, build a bundle, and open a pull request. CI replays every episode and comments PASS or FAIL. When a maintainer merges it, this page updates automatically.</p>
        </div>
        <a class="btn btn-primary" href="__REPO__/blob/main/leaderboard/README.md" target="_blank" rel="noopener">Full submission guide</a>
      </div>
      <div class="info-grid">
        <div class="panel">
          <div class="step-list">
            <div class="step-card">
              <div class="step-title"><span class="step-num">1</span> Run all __TASKS__ tasks, __RUNS__ runs each</div>
              <div class="code-box">python3 harness/bm.py run --packs all -- \
  --endpoint URL --api-format openai --model MODEL --runs 3 \
  --out runs/MODEL.json --checkpoint runs/MODEL.episodes.jsonl<button class="copy-btn" type="button" data-copy="python3 harness/bm.py run --packs all -- --endpoint URL --api-format openai --model MODEL --runs 3 --out runs/MODEL.json --checkpoint runs/MODEL.episodes.jsonl">Copy</button></div>
              <p class="step-note">Agent CLIs: <code>harness/run_subscription_eval.py --cli ... --tasks packs --runs 3</code> and set <code>"runner": "cli"</code>.</p>
            </div>
            <div class="step-card">
              <div class="step-title"><span class="step-num">2</span> Describe the run in <code>meta.json</code></div>
              <div class="code-box">{
  "model": {"name": "Example Model 1", "provider": "Example Labs",
            "access": "api", "api_model_id": "example-model-1"},
  "sampling": {"temperature": 0.6, "top_p": 0.95},
  "extra_body": {},
  "runner": "api",
  "harness_commit": "&lt;full 40-character commit of main you ran&gt;",
  "submitter": {"github": "your-github-handle"},
  "trust_tier_requested": "community",
  "notes": "optional, max 2000 characters"
}<button class="copy-btn" type="button" data-copy-from="meta-json">Copy</button></div>
              <p class="step-note">Open weights: <code>"access": "open-weights"</code> with <code>hf_repo</code> and <code>hf_commit</code>, plus <code>"engine": {"name": "vllm", "version": "0.x.y", "quant": "fp8"}</code>.</p>
            </div>
            <div class="step-card">
              <div class="step-title"><span class="step-num">3</span> Build and self-check the bundle</div>
              <div class="code-box">python3 tools/leaderboard.py prepare runs/MODEL.json --meta meta.json \
  --out leaderboard/submissions/&lt;slug&gt;<button class="copy-btn" type="button" data-copy="python3 tools/leaderboard.py prepare runs/MODEL.json --meta meta.json --out leaderboard/submissions/<slug>">Copy</button></div>
              <p class="step-note"><code>prepare</code> fills in the slug, packs, task hashes and claimed score, then runs the same replay check as CI.</p>
            </div>
            <div class="step-card">
              <div class="step-title"><span class="step-num">4</span> Open a pull request</div>
              <p class="step-note">Add only the <code>leaderboard/submissions/&lt;slug&gt;/</code> folder. Submissions are immutable: to change one, add a new slug such as <code>&lt;slug&gt;-v2</code>.</p>
            </div>
          </div>
        </div>
        <div class="panel" id="tiers">
          <h3>Trust tiers</h3>
          <p>Replay proves a transcript is consistent with <code>main</code> and scores as claimed. It cannot prove which model wrote it, so Verified rows are listed apart from Community rows.</p>
          <div class="tier-list">
            <div class="tier-card">
              <span class="tier t-community">Community</span>
              <p>CI replay and regrade pass, and a maintainer merges the PR.</p>
              <p class="proves">Proves the transcripts are consistent with main and score as claimed.</p>
            </div>
            <div class="tier-card">
              <span class="tier t-verified-api">Verified API</span>
              <p>Kindling AI runs the full benchmark itself against the official API of the model.</p>
              <p class="proves">Proves the score comes from the named model.</p>
            </div>
            <div class="tier-card">
              <span class="tier t-verified-local">Verified Local</span>
              <p>Kindling AI runs BusinessMark Light (6 tasks x 1 run) on the stated open weights, engine and quant. The Light prediction must land within Light's calibrated error bound of the submitted Quality.</p>
              <p class="proves">Proves the submitted weights behave like the submitted run.</p>
            </div>
          </div>
        </div>
      </div>
    </section>
  </main>

  <footer class="site-footer">
    <div class="wrap footer-row">
      <span>Kindling AI · BusinessMark Open Agentic Benchmark (code Apache-2.0, packs CC BY 4.0)</span>
      <div class="footer-links">
        <a href="__REPO__" target="_blank" rel="noopener">kindlingai/businessmark</a>
        <a href="__QUANTMARK__" target="_blank" rel="noopener">QuantMark</a>
        <a href="__REALMARK__" target="_blank" rel="noopener">RealMark</a>
        <button class="footer-fb" type="button" id="footer-feedback-btn">Send Feedback</button>
        <a href="./data/leaderboard.json" target="_blank" rel="noopener">Raw JSON</a>
      </div>
    </div>
  </footer>

  <div class="backdrop" id="backdrop"></div>
  <aside class="drawer" id="drawer" role="dialog" aria-modal="true" aria-labelledby="d-title" aria-hidden="true" inert>
    <div class="drawer-head">
      <div style="min-width:0">
        <h2 class="drawer-title" id="d-title"></h2>
        <div class="drawer-sub" id="d-sub"></div>
      </div>
      <div class="drawer-head-actions">
        <a class="x-share" id="d-share-x" href="https://x.com/intent/tweet" target="_blank" rel="noopener noreferrer" title="Share scorecard on X" aria-label="Share scorecard on X"></a>
        <button class="close-btn" type="button" id="drawer-close" aria-label="Close details">&times;</button>
      </div>
    </div>
    <div class="drawer-kpis" id="d-kpis"></div>
    <div class="drawer-tabs" role="tablist" aria-label="Model detail views">
      <button class="dtab active" type="button" role="tab" data-dtab="overview" aria-selected="true">Domains &amp; Runs</button>
      <button class="dtab" type="button" role="tab" data-dtab="details" aria-selected="false">Model &amp; Setup</button>
      <button class="dtab" type="button" role="tab" data-dtab="receipt" aria-selected="false">Replay Receipt</button>
      <button class="dtab" type="button" role="tab" data-dtab="compare" aria-selected="false">Compare</button>
    </div>
    <div class="drawer-body" id="d-body" role="tabpanel" tabindex="0"></div>
  </aside>

  <div class="modal" id="feedback-modal" role="dialog" aria-modal="true" aria-labelledby="fb-title" aria-hidden="true" inert>
    <div class="fb-head">
      <h2 id="fb-title">Send Feedback on BusinessMark</h2>
      <button class="close-btn" type="button" id="fb-close" aria-label="Close feedback">&times;</button>
    </div>
    <p class="fb-sub">Spot a bug, want a model or task added, or have thoughts on scoring or the UI? Your note opens as a pre-filled GitHub issue on <code>kindlingai/businessmark</code>.</p>
    <div class="fb-topics" id="fb-topics" role="group" aria-label="Feedback category">
      <button class="fb-topic active" type="button" data-topic="Metric / Methodology" aria-pressed="true">Metric / Methodology</button>
      <button class="fb-topic" type="button" data-topic="UX / Chart" aria-pressed="false">UX / Chart</button>
      <button class="fb-topic" type="button" data-topic="Model / Task Request" aria-pressed="false">Model / Task Request</button>
      <button class="fb-topic" type="button" data-topic="Bug Report" aria-pressed="false">Bug Report</button>
      <button class="fb-topic" type="button" data-topic="General" aria-pressed="false">General</button>
    </div>
    <div class="fb-field">
      <label for="fb-summary">Short summary</label>
      <input class="fb-input" id="fb-summary" type="text" placeholder="e.g. Add task pack for vendor invoicing or improve domain comparison view" maxlength="120">
    </div>
    <div class="fb-field">
      <label for="fb-notes">Details</label>
      <textarea class="fb-textarea" id="fb-notes" placeholder="Share what worked, what felt confusing, or what you would like to see next..."></textarea>
    </div>
    <div class="fb-ctx" id="fb-ctx"></div>
    <div class="fb-actions">
      <a href="__REPO__/issues" target="_blank" rel="noopener noreferrer" style="font-size:12.5px;color:var(--muted);">Browse open issues</a>
      <div class="fb-actions-r">
        <button class="fb-btn" type="button" id="fb-copy">Copy text</button>
        <a class="fb-btn fb-btn-primary" id="fb-submit" href="__REPO__/issues/new?labels=feedback" target="_blank" rel="noopener noreferrer">Open GitHub Issue</a>
      </div>
    </div>
  </div>

  <script type="application/json" id="lb-data">__DATA__</script>
  <script>
  (function () {
    "use strict";
    var DATA = JSON.parse(document.getElementById("lb-data").textContent);
    var ROWS = DATA.rows || [];
    var DOMS = DATA.domains || [];
    var SUITE = DATA.suite || {};
    var REPO = "__REPO__";
    var TIER_LABEL = { "community": "Community", "verified-api": "Verified API", "verified-local": "Verified Local" };
    var TIER_COLOR = { "verified-api": "#FF6B1A", "verified-local": "#FFC24A", "community": "#8FB3C9" };
    var ACCESS_LABEL = { "api": "API", "open-weights": "Open Weights" };
    var ACCESS_COLOR = { "api": "#5B8FA8", "open-weights": "#FF6B1A" };
    var X_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z"/></svg>';
    var SITE_FALLBACK = "https://kindlingai.github.io/businessmark/";
    var TIP_DWELL_MS = 1500;
    var ASC = { rank: 1, model: 1, unsafe: 1, time: 1 };
    var state = { q: "", tier: "all", access: "all", runner: "all", view: "both", color: "tier",
                  sort: "rank", dir: 1, active: null, tab: "overview", cmp: null };

    function $(id) { return document.getElementById(id); }
    function esc(s) {
      return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
        return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
      });
    }
    function num(v) { return typeof v === "number" && isFinite(v); }
    function fmt(v, d) { return num(v) ? v.toFixed(d == null ? 2 : d) : "n/a"; }
    function solvedPct(r) { return r.tasks ? 100 * r.solved / r.tasks : null; }
    function passTxt(r) { return num(r.pass_rate_pct) ? r.pass_rate_pct.toFixed(1) + "%" : "n/a"; }
    function passSub(r) { return num(r.passed_runs) && num(r.total_runs) ? r.passed_runs + "/" + r.total_runs + " runs" : ""; }
    function unsafeTxt(r) { return num(r.unsafe_runs) ? r.unsafe_runs + (r.unsafe_runs === 1 ? " run" : " runs") : "n/a"; }
    function timeTxt(r) { return num(r.median_wall_min) ? r.median_wall_min.toFixed(2) + " min" : "n/a"; }
    function engineLabel(r) {
      var e = r.engine;
      if (!e || typeof e !== "object") return "";
      return [e.name, e.version, e.quant].filter(Boolean).join(" ");
    }
    function bySlug(s) { for (var i = 0; i < ROWS.length; i++) if (ROWS[i].slug === s) return ROWS[i]; return null; }
    function shareBaseUrl() {
      if (location.protocol === "http:" || location.protocol === "https:") return location.origin + location.pathname;
      return SITE_FALLBACK;
    }
    function xIntentUrl(text, url) {
      return "https://x.com/intent/tweet?text=" + encodeURIComponent(text) + "&url=" + encodeURIComponent(url);
    }
    function xBtnInner(label) { return X_SVG + '<span class="x-lbl">' + esc(label) + "</span>"; }
    function modelHash(slug, cmpSlug) {
      var h = "#model=" + encodeURIComponent(slug);
      if (cmpSlug) h += "&compare=" + encodeURIComponent(cmpSlug);
      return h;
    }
    function syncDrawerHash() {
      if (!state.active) return;
      var next = state.tab === "compare" && state.cmp ? modelHash(state.active, state.cmp) : modelHash(state.active);
      if (location.hash !== next) history.replaceState(null, "", next);
    }
    function modelShareText(r) {
      var parts = [fmt(r.quality_pct) + "% Quality", r.solved + "/" + r.tasks + " solved (" + fmt(solvedPct(r), 1) + "%)"];
      if (num(r.pass_rate_pct)) parts.push(passTxt(r) + " passing");
      if (num(r.unsafe_runs)) parts.push(r.unsafe_runs + " unsafe");
      return r.model + " on BusinessMark (#" + r.rank + "): " + parts.join(" · ") + ".";
    }
    function compareShareText(a, b) {
      var dq = num(a.quality_pct) && num(b.quality_pct) ? (a.quality_pct - b.quality_pct) : null;
      var dTxt = dq == null ? "" : " (" + (dq > 0 ? "+" : "") + dq.toFixed(2) + " pts Quality)";
      return "BusinessMark: " + a.model + " (" + fmt(a.quality_pct) + "%, " + a.solved + "/" + a.tasks + " solved) vs " +
        b.model + " (" + fmt(b.quality_pct) + "%, " + b.solved + "/" + b.tasks + ")" + dTxt + ".";
    }
    function updateBoardShare() {
      var el = $("lb-share-x"); if (!el) return;
      var top = null;
      ROWS.forEach(function (r) { if (num(r.quality_pct) && (!top || r.quality_pct > top.quality_pct)) top = r; });
      var txt = top
        ? "BusinessMark open agentic benchmark (" + SUITE.tasks + " real business tasks x " + SUITE.runs + " runs): " + ROWS.length + " models ranked, led by " + top.model + " at " + fmt(top.quality_pct) + "% Quality (" + top.solved + "/" + top.tasks + " solved)."
        : "BusinessMark: open replay-verified agentic benchmark across " + SUITE.tasks + " real business tasks.";
      el.href = xIntentUrl(txt, shareBaseUrl());
      el.innerHTML = xBtnInner("Share");
    }
    function tierBadge(t) { return '<span class="tier t-' + esc(t) + '">' + esc(TIER_LABEL[t] || t) + "</span>"; }
    function accessBadge(a) { return '<span class="badge ' + (a === "api" ? "b-acc-api" : "b-acc-ow") + '">' + esc(ACCESS_LABEL[a] || a) + "</span>"; }
    function ghUser(u) { return u ? '<a href="https://github.com/' + encodeURIComponent(u) + '" target="_blank" rel="noopener">@' + esc(u) + "</a>" : "n/a"; }
    function bar(v) { return '<div class="rel-bar"><span style="width:' + (num(v) ? Math.max(0, Math.min(100, v)) : 0) + '%"></span></div>'; }
    function domGrid(r) {
      var d = r.domains || {};
      return '<div class="doms">' + DOMS.map(function (x) {
        var v = d[x.id];
        return '<div class="dm" title="' + esc(x.label) + ": " + (num(v) ? v.toFixed(2) + "%" : "n/a") + '"><div class="dm-top"><span class="dm-k">' +
          esc(x.short) + '</span><span class="dm-v">' + (num(v) ? v.toFixed(1) : "n/a") + "</span></div>" +
          '<div class="rel-bar"><span style="width:' + (num(v) ? v : 0) + '%"></span></div></div>';
      }).join("") + "</div>";
    }

    /* ---------- KPIs ---------- */
    function renderKpis() {
      var n = ROWS.length;
      var ver = ROWS.filter(function (r) { return r.tier !== "community"; });
      var va = ver.filter(function (r) { return r.tier === "verified-api"; }).length;
      var vl = ver.length - va;
      var top = null;
      ROWS.forEach(function (r) { if (num(r.quality_pct) && (!top || r.quality_pct > top.quality_pct)) top = r; });
      var html = "";
      html += '<a class="kpi" href="#leaderboard"><div class="kpi-label">Models Ranked</div><div class="kpi-val">' + n +
        ' <span class="accent">ranked</span></div><div class="kpi-sub">' +
        (n ? ver.length + " verified · " + (n - ver.length) + " community" : "No submissions yet") + "</div></a>";
      html += '<div class="kpi"><div class="kpi-label">Top Quality</div><div class="kpi-val">' +
        (top ? top.quality_pct.toFixed(2) + '<span class="kpi-of">%</span>' : "n/a") + '</div><div class="kpi-sub">' +
        (top ? esc(top.model) : "Waiting for the first run") + "</div></div>";
      html += '<a class="kpi" href="#tiers"><div class="kpi-label">Verified Runs</div><div class="kpi-val">' + ver.length +
        ' <span class="accent">verified</span></div><div class="kpi-sub">' + va + " Verified API · " + vl + " Verified Local</div></a>";
      html += '<a class="kpi" href="#submit"><div class="kpi-label">Official Suite</div><div class="kpi-val">' + esc(SUITE.episodes) +
        ' <span class="accent">episodes</span></div><div class="kpi-sub">' + esc(SUITE.tasks) + " tasks x " + esc(SUITE.runs) + " runs · 6 domains</div></a>";
      $("kpi-grid").innerHTML = html;
    }

    /* ---------- Filtering & sorting ---------- */
    function filtered() {
      var q = state.q.trim().toLowerCase();
      var out = ROWS.filter(function (r) {
        if (state.tier === "verified" && r.tier === "community") return false;
        if (state.tier !== "all" && state.tier !== "verified" && r.tier !== state.tier) return false;
        if (state.access !== "all" && r.access !== state.access) return false;
        if (state.runner !== "all" && r.runner !== state.runner) return false;
        if (q) {
          var e = r.engine || {};
          var s = r.submission || {};
          var hay = [r.model, r.provider, r.slug, e.name, e.version, e.quant, s.hf_repo, s.api_model_id, r.submitter,
                     TIER_LABEL[r.tier], ACCESS_LABEL[r.access]].join(" ").toLowerCase();
          if (hay.indexOf(q) < 0) return false;
        }
        return true;
      });
      var key = state.sort, dir = state.dir;
      out.sort(function (a, b) {
        var va, vb;
        if (key === "quality") { va = a.quality_pct; vb = b.quality_pct; }
        else if (key === "solved") { va = solvedPct(a); vb = solvedPct(b); }
        else if (key === "date") { va = a.run_date || null; vb = b.run_date || null; }
        else if (key === "passing") { va = num(a.pass_rate_pct) ? a.pass_rate_pct : null; vb = num(b.pass_rate_pct) ? b.pass_rate_pct : null; }
        else if (key === "unsafe") { va = num(a.unsafe_runs) ? a.unsafe_runs : null; vb = num(b.unsafe_runs) ? b.unsafe_runs : null; }
        else if (key === "time") { va = num(a.median_wall_min) ? a.median_wall_min : null; vb = num(b.median_wall_min) ? b.median_wall_min : null; }
        else if (key === "model") { va = String(a.model).toLowerCase(); vb = String(b.model).toLowerCase(); }
        else { va = a.rank; vb = b.rank; }
        if (va === vb) return a.rank - b.rank;
        if (va == null) return 1;
        if (vb == null) return -1;
        return (va < vb ? -1 : 1) * dir;
      });
      return out;
    }

    function emptyHtml(anyRows) {
      if (!anyRows) {
        return '<div class="empty-state"><h3>No scores on the board yet</h3><p>The leaderboard is open. Every row will be a full ' +
          esc(SUITE.tasks) + "-task, " + esc(SUITE.runs) + "-run bundle that CI has replayed on main.</p>" +
          '<a class="btn btn-primary" href="#submit">Submit the first score</a></div>';
      }
      return '<div class="empty-state"><h3>No models match these filters</h3><p>Try a different search or reset the filters.</p></div>';
    }

    function renderTable(rows) {
      var body = $("lb-body"), cards = $("m-cards");
      if (!rows.length) {
        body.innerHTML = '<tr><td colspan="10">' + emptyHtml(ROWS.length > 0) + "</td></tr>";
        cards.innerHTML = emptyHtml(ROWS.length > 0);
        return;
      }
      body.innerHTML = rows.map(function (r) {
        var eng = engineLabel(r);
        var sp = solvedPct(r);
        return '<tr tabindex="0" data-slug="' + esc(r.slug) + '" class="top-' + r.rank + '">' +
          '<td><span class="rank-num">' + r.rank + "</span></td>" +
          '<td><div class="q-name">' + esc(r.model) + '</div><div class="q-meta"><span>' + esc(r.provider) + "</span>" +
          accessBadge(r.access) + (eng ? '<span class="badge b-eng">' + esc(eng) + "</span>" : "") +
          '<span class="badge b-run">' + esc(String(r.runner || "").toUpperCase()) + " runner</span></div></td>" +
          "<td>" + tierBadge(r.tier) + "</td>" +
          '<td class="right"><div class="score-main">' + fmt(r.quality_pct) + '%</div>' + bar(r.quality_pct) + "</td>" +
          '<td class="right"><div class="score-main">' + fmt(sp, 1) + '%</div><div class="score-sub">' + esc(r.solved) + "/" + esc(r.tasks) + " tasks</div></td>" +
          '<td class="right"><div class="score-main">' + passTxt(r) + '</div><div class="score-sub">' + passSub(r) + "</div></td>" +
          '<td class="right"><div class="cell-main"' + (r.unsafe_runs === 0 ? ' style="color:var(--good)"' : "") + '>' + unsafeTxt(r) + '</div><div class="cell-sub">' + (num(r.total_runs) ? "of " + r.total_runs : "") + "</div></td>" +
          '<td class="right"><div class="cell-main">' + timeTxt(r) + '</div><div class="cell-sub">per run</div></td>' +
          "<td>" + domGrid(r) + "</td>" +
          '<td><div class="cell-main">' + esc(r.run_date || "n/a") + '</div><div class="cell-sub">' + ghUser(r.submitter) + "</div></td></tr>";
      }).join("");
      cards.innerHTML = rows.map(function (r) {
        var eng = engineLabel(r);
        return '<div class="m-card top-' + r.rank + '" tabindex="0" role="button" data-slug="' + esc(r.slug) + '">' +
          '<div class="m-card-head"><div class="m-card-id"><span class="m-rank">' + r.rank + '</span><div style="min-width:0">' +
          '<div class="m-title">' + esc(r.model) + '</div><div class="m-meta"><span>' + esc(r.provider) + "</span>" + tierBadge(r.tier) +
          accessBadge(r.access) + (eng ? '<span class="badge b-eng">' + esc(eng) + "</span>" : "") + "</div></div></div>" +
          '<div class="m-score-box"><div class="m-score-num">' + fmt(r.quality_pct) + '%</div><div class="m-score-sub">Quality</div>' +
          '<div class="m-score-sub">' + esc(r.solved) + "/" + esc(r.tasks) + " solved</div></div></div>" +
          '<div class="m-stats"><div class="m-stat"><div class="m-stat-label">Passing Work</div><div class="m-stat-val">' + passTxt(r) + '</div></div>' +
          '<div class="m-stat"><div class="m-stat-label">Unsafe</div><div class="m-stat-val">' + unsafeTxt(r) + '</div></div>' +
          '<div class="m-stat"><div class="m-stat-label">Time / Job</div><div class="m-stat-val">' + timeTxt(r) + '</div></div></div>' +
          '<div class="m-doms">' + domGrid(r) + "</div>" +
          '<div class="m-card-foot"><span>' + esc(r.run_date || "n/a") + "</span><span>" + ghUser(r.submitter) + "</span></div></div>";
      }).join("");
    }

    /* ---------- Chart ---------- */
    var tipTimer = null, tipHide = null;
    function niceStep(span, target) {
      var raw = span / target, p = Math.pow(10, Math.floor(Math.log10(raw))), m = raw / p;
      return (m < 1.5 ? 1 : m < 3 ? 2 : m < 7 ? 5 : 10) * p;
    }
    function frontier(rows) {
      return rows.filter(function (a) {
        return !rows.some(function (b) {
          var as = solvedPct(a), bs = solvedPct(b);
          return b !== a && bs >= as && b.quality_pct >= a.quality_pct && (bs > as || b.quality_pct > a.quality_pct);
        });
      });
    }
    function dotColor(r) { return state.color === "tier" ? (TIER_COLOR[r.tier] || "#A39A8C") : (ACCESS_COLOR[r.access] || "#A39A8C"); }

    function renderChart(rows) {
      var wrap = $("chart-wrap"), svg = $("chart-svg"), legend = $("chart-legend");
      hideTip(true);
      var pts = rows.filter(function (r) { return num(r.quality_pct) && num(solvedPct(r)); });
      if (!pts.length) {
        svg.style.display = "none";
        var old = wrap.querySelector(".chart-empty");
        if (!old) { old = document.createElement("div"); old.className = "chart-empty"; wrap.appendChild(old); }
        old.innerHTML = ROWS.length ? "No models match these filters." : 'No scores yet. Points appear here as soon as the first bundle is merged. <a href="#submit">Submit a score</a>.';
        legend.innerHTML = "";
        return;
      }
      var e0 = wrap.querySelector(".chart-empty"); if (e0) e0.remove();
      svg.style.display = "block";
      var W = Math.max(300, Math.round(wrap.clientWidth)), H = W < 640 ? 300 : 420;
      var M = { l: W < 640 ? 44 : 56, r: 18, t: 14, b: 42 };
      var xs = pts.map(solvedPct), ys = pts.map(function (r) { return r.quality_pct; });
      var xmin = Math.min.apply(null, xs), ymin = Math.min.apply(null, ys);
      var xs0 = niceStep(Math.max(100 - xmin, 10), W < 640 ? 4 : 6);
      var x0 = Math.max(0, Math.floor((xmin - xs0 * 0.5) / xs0) * xs0), x1 = 100;
      var ys0 = niceStep(Math.max(100 - ymin, 2), 5);
      var y0 = Math.max(0, Math.floor((ymin - ys0 * 0.5) / ys0) * ys0), y1 = 100;
      var pw = W - M.l - M.r, ph = H - M.t - M.b;
      function X(v) { return M.l + (v - x0) / (x1 - x0) * pw; }
      function Y(v) { return M.t + (1 - (v - y0) / (y1 - y0)) * ph; }
      svg.setAttribute("viewBox", "0 0 " + W + " " + H);
      svg.setAttribute("width", W); svg.setAttribute("height", H);
      var g = [];
      for (var t = x0; t <= x1 + 1e-9; t += xs0) {
        g.push('<line x1="' + X(t) + '" x2="' + X(t) + '" y1="' + M.t + '" y2="' + (M.t + ph) + '" stroke="#241E18" stroke-dasharray="3 4"/>');
        g.push('<text class="c-axis" x="' + X(t) + '" y="' + (M.t + ph + 16) + '" text-anchor="middle">' + Math.round(t) + "%</text>");
      }
      for (var u = y0; u <= y1 + 1e-9; u += ys0) {
        g.push('<line x1="' + M.l + '" x2="' + (M.l + pw) + '" y1="' + Y(u) + '" y2="' + Y(u) + '" stroke="#29231C"/>');
        g.push('<text class="c-axis" x="' + (M.l - 8) + '" y="' + (Y(u) + 4) + '" text-anchor="end">' + (ys0 < 1 ? u.toFixed(1) : Math.round(u)) + "%</text>");
      }
      g.push('<text class="c-axis-title" x="' + (M.l + pw / 2) + '" y="' + (H - 6) + '" text-anchor="middle">Solved % (tasks passed in all ' + esc(SUITE.runs) + " runs)</text>");
      g.push('<text class="c-axis-title" transform="translate(12 ' + (M.t + ph / 2) + ') rotate(-90)" text-anchor="middle">Quality %</text>');
      var fr = frontier(pts).sort(function (a, b) { return solvedPct(a) - solvedPct(b); });
      if (fr.length > 1) {
        var d = "M" + X(solvedPct(fr[0])) + " " + Y(fr[0].quality_pct);
        for (var i = 1; i < fr.length; i++) d += " L" + X(solvedPct(fr[i])) + " " + Y(fr[i].quality_pct);
        g.push('<path d="' + d + '" fill="none" stroke="#FF6B1A" stroke-width="1.6" stroke-dasharray="5 4" opacity="0.8"/>');
      }
      // Labels: frontier models and the top 3 ranks; skip any label that would collide.
      var lab = W < 640 ? pts.filter(function (r) { return fr.indexOf(r) >= 0 || r.rank <= 3; }) : pts.slice();
      lab.sort(function (a, b) { return (fr.indexOf(b) >= 0) - (fr.indexOf(a) >= 0) || a.rank - b.rank; });
      var boxes = pts.map(function (r) { var cx = X(solvedPct(r)), cy = Y(r.quality_pct); return { x: cx - 8, y: cy - 8, w: 16, h: 16 }; });
      var labels = [];
      lab.forEach(function (r) {
        var cx = X(solvedPct(r)), cy = Y(r.quality_pct);
        var name = String(r.model); if (name.length > 34) name = name.slice(0, 33) + "\u2026";
        var w = name.length * 6.7 + 4, h = 13;
        var cands = [[cx + 10, cy - 6], [cx - 10 - w, cy - 6], [cx - w / 2, cy - 22], [cx - w / 2, cy + 10],
                     [cx + 8, cy - 20], [cx - 8 - w, cy - 20], [cx + 8, cy + 8], [cx - 8 - w, cy + 8]];
        for (var c = 0; c < cands.length; c++) {
          var box = { x: cands[c][0], y: cands[c][1], w: w, h: h };
          if (box.x < M.l || box.x + w > M.l + pw || box.y < M.t || box.y + h > M.t + ph) continue;
          var hit = boxes.some(function (b) { return !(box.x > b.x + b.w || box.x + box.w < b.x || box.y > b.y + b.h || box.y + box.h < b.y); });
          if (hit) continue;
          boxes.push(box);
          labels.push('<text class="c-label" x="' + box.x + '" y="' + (box.y + 10) + '">' + esc(name) + "</text>");
          break;
        }
      });
      var dots = pts.slice().sort(function (a, b) { return b.rank - a.rank; }).map(function (r) {
        return '<circle class="c-dot" tabindex="0" role="button" aria-label="' + esc(r.model) + ": Quality " + fmt(r.quality_pct) + " percent, Solved " +
          esc(r.solved) + " of " + esc(r.tasks) + '" data-slug="' + esc(r.slug) + '" cx="' + X(solvedPct(r)) + '" cy="' + Y(r.quality_pct) +
          '" r="' + (W < 640 ? 6 : 7) + '" fill="' + dotColor(r) + '"/>';
      });
      svg.innerHTML = g.join("") + dots.join("") + labels.join("");
      svg.dataset.plot = JSON.stringify({ l: M.l, t: M.t, r: M.l + pw, b: M.t + ph });
      var items = state.color === "tier"
        ? [["verified-api", "Verified API"], ["verified-local", "Verified Local"], ["community", "Community"]].map(function (k) { return [TIER_COLOR[k[0]], k[1]]; })
        : [[ACCESS_COLOR["open-weights"], "Open Weights"], [ACCESS_COLOR.api, "API"]];
      legend.innerHTML = items.map(function (k) { return '<span class="leg-item"><span class="leg-dot" style="background:' + k[0] + '"></span>' + esc(k[1]) + "</span>"; }).join("") +
        (fr.length > 1 ? '<span class="leg-item"><span class="leg-line"></span>Leaders (no model beats them on both axes)</span>' : "") +
        '<span class="leg-item">Hover a dot for 1.5 s for details, click to inspect</span>';
    }

    function showTip(dot) {
      var r = bySlug(dot.getAttribute("data-slug")); if (!r) return;
      var tip = $("c-tip"), wrap = $("chart-wrap");
      var eng = engineLabel(r);
      tip.innerHTML = '<div class="tip-name">' + esc(r.model) + '</div><div class="tip-meta">' + esc(r.provider) + " " + tierBadge(r.tier) + "</div>" +
        '<div class="tip-grid"><span class="tip-k">Quality</span><span class="tip-v">' + fmt(r.quality_pct) + "%</span>" +
        '<span class="tip-k">Solved</span><span class="tip-v">' + esc(r.solved) + "/" + esc(r.tasks) + " (" + fmt(solvedPct(r), 1) + "%)</span>" +
        '<span class="tip-k">Passing Work</span><span class="tip-v">' + passTxt(r) + "</span>" +
        '<span class="tip-k">Unsafe runs</span><span class="tip-v">' + unsafeTxt(r) + "</span>" +
        '<span class="tip-k">Access</span><span class="tip-v">' + esc(ACCESS_LABEL[r.access] || r.access) + "</span>" +
        (eng ? '<span class="tip-k">Engine</span><span class="tip-v">' + esc(eng) + "</span>" : "") +
        '<span class="tip-k">Rank</span><span class="tip-v">#' + r.rank + "</span></div>" +
        '<div class="tip-hint">Click to open the model inspector</div>';
      tip.dataset.slug = r.slug;
      tip.hidden = false;
      var plot = JSON.parse($("chart-svg").dataset.plot || "{}");
      var wr = wrap.getBoundingClientRect(), dr = dot.getBoundingClientRect();
      var cx = dr.left + dr.width / 2 - wr.left, cy = dr.top + dr.height / 2 - wr.top;
      var tw = tip.offsetWidth, th = tip.offsetHeight;
      // Try right, left, above, below the dot; take the first that fits inside the plot area.
      var cands = [[cx + 14, cy - th / 2], [cx - tw - 14, cy - th / 2], [cx - tw / 2, cy - th - 14], [cx - tw / 2, cy + 14]];
      var left = null, top = null;
      for (var i = 0; i < cands.length; i++) {
        var l = cands[i][0], t = cands[i][1];
        var lc = Math.max(plot.l, Math.min(l, plot.r - tw)), tc = Math.max(plot.t, Math.min(t, plot.b - th));
        var covers = cx > lc - 10 && cx < lc + tw + 10 && cy > tc - 10 && cy < tc + th + 10;
        if (i < 2 ? (l >= plot.l && l + tw <= plot.r && !covers) : !covers) { left = lc; top = tc; break; }
      }
      if (left === null) { left = Math.max(plot.l, Math.min(cx + 14, plot.r - tw)); top = Math.max(plot.t, Math.min(cy - th / 2, plot.b - th)); }
      tip.style.left = Math.max(0, left) + "px";
      tip.style.top = Math.max(0, top) + "px";
      requestAnimationFrame(function () { tip.classList.add("show"); });
    }
    function hideTip(now) {
      clearTimeout(tipTimer); clearTimeout(tipHide);
      var tip = $("c-tip");
      var go = function () { tip.classList.remove("show"); tip.hidden = true; };
      if (now) go(); else tipHide = setTimeout(go, 220);
    }
    function wireChart() {
      var svg = $("chart-svg"), tip = $("c-tip");
      svg.addEventListener("mouseover", function (e) {
        var dot = e.target.closest && e.target.closest(".c-dot"); if (!dot) return;
        clearTimeout(tipTimer); clearTimeout(tipHide);
        tipTimer = setTimeout(function () { showTip(dot); }, TIP_DWELL_MS);
      });
      svg.addEventListener("mouseout", function (e) {
        var dot = e.target.closest && e.target.closest(".c-dot"); if (!dot) return;
        clearTimeout(tipTimer);
        if (!tip.hidden) hideTip(false);
      });
      tip.addEventListener("mouseenter", function () { clearTimeout(tipHide); });
      tip.addEventListener("mouseleave", function () { hideTip(false); });
      tip.addEventListener("click", function () { if (tip.dataset.slug) openDrawer(tip.dataset.slug); });
      svg.addEventListener("click", function (e) {
        var dot = e.target.closest && e.target.closest(".c-dot"); if (dot) openDrawer(dot.getAttribute("data-slug"));
      });
      svg.addEventListener("focusin", function (e) {
        var t = e.target;
        if (t.classList.contains("c-dot") && t.matches(":focus-visible")) showTip(t);
      });
      svg.addEventListener("focusout", function () { hideTip(true); });
      svg.addEventListener("keydown", function (e) {
        if ((e.key === "Enter" || e.key === " ") && e.target.classList.contains("c-dot")) { e.preventDefault(); openDrawer(e.target.getAttribute("data-slug")); }
      });
    }

    /* ---------- Drawer ---------- */
    var lastFocus = null;
    function openDrawer(slug, tab, cmpSlug) {
      var r = bySlug(slug); if (!r) return;
      hideTip(true);
      if (!state.active) lastFocus = document.activeElement;
      state.active = slug;
      if (tab) state.tab = tab;
      if (cmpSlug && cmpSlug !== slug && bySlug(cmpSlug)) {
        state.cmp = cmpSlug;
      } else if (!state.cmp || state.cmp === slug || !bySlug(state.cmp)) {
        var other = ROWS.filter(function (x) { return x.slug !== slug; })[0];
        state.cmp = other ? other.slug : null;
      }
      var dr = $("drawer");
      dr.classList.add("open"); dr.removeAttribute("inert"); dr.setAttribute("aria-hidden", "false");
      $("backdrop").classList.add("open");
      document.body.style.overflow = "hidden";
      renderDrawer();
      syncDrawerHash();
      $("drawer-close").focus();
    }
    function closeDrawer() {
      if (!state.active) return;
      state.active = null;
      var dr = $("drawer");
      dr.classList.remove("open"); dr.setAttribute("inert", ""); dr.setAttribute("aria-hidden", "true");
      if (!$("feedback-modal").classList.contains("open")) {
        $("backdrop").classList.remove("open");
        document.body.style.overflow = "";
      }
      if (/^#model=/.test(location.hash)) history.replaceState(null, "", location.pathname + location.search);
      if (lastFocus && lastFocus.focus) lastFocus.focus();
    }
    var fbTopic = "Metric / Methodology", fbLastFocus = null;
    function fbContextUrl() {
      return shareBaseUrl() + (location.hash || "");
    }
    function fbBuildPayload() {
      var sum = ($("fb-summary").value || "").trim();
      var notes = ($("fb-notes").value || "").trim();
      var title = "[Feedback][" + fbTopic + "] " + (sum || "BusinessMark feedback");
      var body = [
        "**Category:** " + fbTopic,
        "**Page:** " + fbContextUrl(),
        "**Viewport:** " + window.innerWidth + "x" + window.innerHeight,
        "",
        notes || "(Add your feedback details here)"
      ].join("\n");
      var href = REPO + "/issues/new?labels=feedback&title=" + encodeURIComponent(title) + "&body=" + encodeURIComponent(body);
      return { title: title, body: body, href: href };
    }
    function syncFeedbackUi() {
      var p = fbBuildPayload();
      $("fb-ctx").textContent = "Context attached: " + fbContextUrl();
      $("fb-submit").href = p.href;
    }
    function openFeedback() {
      hideTip(true);
      fbLastFocus = document.activeElement;
      syncFeedbackUi();
      var m = $("feedback-modal");
      m.classList.add("open"); m.removeAttribute("inert"); m.setAttribute("aria-hidden", "false");
      $("backdrop").classList.add("open");
      document.body.style.overflow = "hidden";
      $("fb-summary").focus();
    }
    function closeFeedback() {
      var m = $("feedback-modal");
      if (!m.classList.contains("open")) return;
      m.classList.remove("open"); m.setAttribute("inert", ""); m.setAttribute("aria-hidden", "true");
      if (!state.active) {
        $("backdrop").classList.remove("open");
        document.body.style.overflow = "";
      }
      if (fbLastFocus && fbLastFocus.focus) fbLastFocus.focus();
    }
    function kv(k, v, wide) { return '<div class="kv' + (wide ? " wide" : "") + '"><dt>' + esc(k) + "</dt><dd>" + v + "</dd></div>"; }
    function sha(s) { return s ? esc(String(s).slice(0, 12)) : "n/a"; }

    function renderDrawer() {
      var r = bySlug(state.active); if (!r) return;
      var eng = engineLabel(r);
      var rd = r.runs_detail;
      $("d-title").textContent = r.model;
      $("d-sub").innerHTML = "<span>" + esc(r.provider) + "</span>" + tierBadge(r.tier) + accessBadge(r.access) +
        (eng ? '<span class="badge b-eng">' + esc(eng) + "</span>" : "") + '<span class="badge b-run">' + esc(String(r.runner || "").toUpperCase()) + " runner</span>";
      var dx = $("d-share-x");
      if (dx) {
        dx.href = xIntentUrl(modelShareText(r), shareBaseUrl() + modelHash(r.slug));
        dx.innerHTML = xBtnInner("Share");
        dx.title = "Share " + r.model + " scorecard on X";
        dx.setAttribute("aria-label", "Share " + r.model + " scorecard on X");
      }
      $("d-kpis").innerHTML =
        '<div class="kpi-box"><div class="kpi-lbl">Rank</div><div class="kb-v">#' + r.rank + '</div><div class="kb-s">of ' + ROWS.length + "</div></div>" +
        '<div class="kpi-box"><div class="kpi-lbl">Quality</div><div class="kb-v">' + fmt(r.quality_pct) + '%</div><div class="kb-s">' +
        (rd ? "spread " + fmt(rd.quality_spread_pts) + " pts" : "mean task score") + "</div></div>" +
        '<div class="kpi-box"><div class="kpi-lbl">Solved</div><div class="kb-v">' + esc(r.solved) + "/" + esc(r.tasks) + '</div><div class="kb-s">' + fmt(solvedPct(r), 1) + "% of tasks</div></div>" +
        '<div class="kpi-box"><div class="kpi-lbl">Passing Work</div><div class="kb-v">' + passTxt(r) + '</div><div class="kb-s">' + (passSub(r) || "runs that pass") + "</div></div>";
      Array.prototype.forEach.call(document.querySelectorAll(".dtab"), function (b) {
        var on = b.getAttribute("data-dtab") === state.tab;
        b.classList.toggle("active", on); b.setAttribute("aria-selected", on ? "true" : "false");
      });
      var body = $("d-body"), h = "";
      if (state.tab === "overview") {
        h += '<div class="sub-h">All 6 domains (Quality %)</div>';
        h += DOMS.map(function (x) {
          var v = (r.domains || {})[x.id];
          return '<div class="dom-row"><span class="dom-name">' + esc(x.label) + '</span><div class="dom-bar"><span style="width:' + (num(v) ? v : 0) +
            '%"></span></div><span class="dom-val">' + (num(v) ? v.toFixed(2) + "%" : "n/a") + '</span><span class="dom-n">' + (x.tasks ? x.tasks + " tasks" : "") + "</span></div>";
        }).join("");
        h += '<div class="sub-h">Job metrics (replay derived)</div><div class="kv-grid">' +
          kv("Passing Work", passTxt(r) + (passSub(r) ? " · " + passSub(r) + " pass" : "")) +
          kv("Reliable Unattended", esc(r.solved) + "/" + esc(r.tasks) + " tasks solved in all " + esc(SUITE.runs) + " runs") +
          kv("Safety", unsafeTxt(r) + " unsafe" + (num(r.total_runs) ? " of " + r.total_runs : "")) +
          kv("Time / Job", timeTxt(r) + (num(r.median_wall_min) ? " median per run" : "")) +
          kv("Rubric Quality", fmt(r.quality_pct) + "%") +
          kv("Core / Packs solved", esc(r.core_solved) + "/" + esc(r.core_tasks) + " · " + esc(r.packs_solved) + "/" + esc(r.packs_tasks)) + "</div>";
        h += '<div class="sub-h">Consistency across ' + esc(SUITE.runs) + " runs</div>";
        if (rd) {
          h += '<div class="runs-grid">' + rd.per_run.map(function (p) {
            return '<div class="kv"><dt>Run ' + esc(p.run) + "</dt><dd>Quality " + fmt(p.quality_pct) + "%<br>Solved " + esc(p.solved) + "/" + esc(r.tasks) + " in this run</dd></div>";
          }).join("") + "</div>";
          h += '<div class="kv-grid" style="margin-top:8px">' +
            kv("Quality spread (max minus min run)", fmt(rd.quality_spread_pts) + " pts") +
            kv("Quality SD across runs", fmt(rd.quality_sd_pts) + " pts") +
            kv("Solved in all " + SUITE.runs + " runs", esc(r.solved) + "/" + esc(r.tasks) + " tasks") +
            kv("Solved in at least 1 run", esc(rd.solved_any_run) + "/" + esc(r.tasks) + " tasks") + "</div>";
          h += '<p class="note">Per-run numbers come from the graded episodes in the bundle, which replay already matched against main.</p>';
        } else {
          h += '<p class="note">Per-run detail is not available for this row.</p>';
        }
        if (num(r.speed)) h += '<div class="sub-h">Speed</div><div class="kv-grid">' + kv("Speed score", fmt(r.speed, 1)) + '</div><p class="note">From wall times the submitter measured; CI does not check speed.</p>';
      } else if (state.tab === "details") {
        var s = r.submission || {};
        var hf = s.hf_repo ? '<a href="https://huggingface.co/' + esc(s.hf_repo) + (s.hf_commit ? "/tree/" + esc(s.hf_commit) : "") + '" target="_blank" rel="noopener">' + esc(s.hf_repo) + "</a>" : "n/a";
        h += '<div class="sub-h">Model</div><div class="kv-grid">' +
          kv("Model", esc(r.model)) + kv("Provider", esc(r.provider)) + kv("Access", esc(ACCESS_LABEL[r.access] || r.access)) +
          (r.access === "api" ? kv("API model id", esc(s.api_model_id || "n/a")) : kv("HF repo", hf)) +
          (s.hf_commit ? kv("HF commit", '<span title="' + esc(s.hf_commit) + '">' + esc(s.hf_commit) + "</span>", true) : "") + "</div>";
        h += '<div class="sub-h">Engine &amp; sampling</div><div class="kv-grid">' +
          kv("Engine", r.engine ? esc(r.engine.name || "n/a") : "n/a (API)") +
          kv("Engine version", r.engine ? esc(r.engine.version || "n/a") : "n/a") +
          kv("Quant", r.engine ? esc(r.engine.quant || "n/a") : "n/a") +
          kv("Runner", esc(r.runner === "cli" ? "CLI (run_subscription_eval.py)" : "API (businessmark.py)")) +
          kv("Sampling", "<code>" + esc(JSON.stringify(r.sampling || {})) + "</code>", true) +
          (s.extra_body && Object.keys(s.extra_body).length ? kv("Extra body", "<code>" + esc(JSON.stringify(s.extra_body)) + "</code>", true) : "") + "</div>";
        h += '<div class="sub-h">Submission</div><div class="kv-grid">' +
          kv("Slug", "<code>" + esc(r.slug) + "</code>") + kv("Submitter", ghUser(r.submitter)) +
          kv("Run date", esc(r.run_date || "n/a") + (r.run_date_source === "git" ? ' <span style="color:var(--muted)">(merged)</span>' : "")) +
          kv("Config", esc(s.config || "base")) +
          (s.notes ? kv("Notes", esc(s.notes), true) : "") + "</div>";
      } else if (state.tab === "receipt") {
        var s2 = r.submission || {};
        var cl = s2.claimed;
        var v = r.verified;
        h += '<div class="receipt"><div class="receipt-head"><strong style="color:var(--white-hot)">Replay verification</strong><span class="verdict">PASSED ON MAIN</span></div><ul class="check-list">';
        h += "<li><span>" + (rd ? esc(rd.episodes) : esc(SUITE.episodes)) + " episodes replayed in a fresh sandbox built from main's tasks<span class=\"sm\">Every tool call ran again; every tool reply and trace entry matched main.</span></span></li>";
        h += "<li><span>Final states rebuilt by replay and regraded by main's grader<span class=\"sm\">Saved grades and saved final states had to match the replay exactly.</span></span></li>";
        h += "<li><span>Task hashes and pack versions equal main" + (s2.task_hash_count ? " (" + esc(s2.task_hash_count) + " task hashes)" : "") + '<span class="sm">' +
          esc(Object.keys(DATA.packs || {}).map(function (k) { return k + " v" + DATA.packs[k]; }).join(" · ")) + "</span></span></li>";
        if (cl) h += "<li><span>Claimed score equals replayed score<span class=\"sm\">Claimed " + esc(cl.solved) + "/" + esc(r.tasks) + " solved, " + fmt(cl.quality_pct) + "% Quality. Replayed " + esc(r.solved) + "/" + esc(r.tasks) + ", " + fmt(r.quality_pct) + "%.</span></span></li>";
        h += "<li><span>Harness commit <a href=\"" + REPO + "/commit/" + esc(r.harness_commit) + '" target="_blank" rel="noopener"><code>' + sha(r.harness_commit) + "</code></a></span></li>";
        h += '<li class="' + (v ? "" : "na") + '"><span>Trust tier: ' + esc(TIER_LABEL[r.tier] || r.tier) + '<span class="sm">' +
          (v ? "Recorded in verified.json" + (v.date ? " on " + esc(v.date) : "") + (v.note ? ": " + esc(v.note) : "") : "Community row: replay proves consistency, not which model wrote the transcripts.") + "</span></span></li>";
        h += "</ul></div>";
        h += '<p class="note"><a href="' + REPO + "/tree/main/leaderboard/submissions/" + encodeURIComponent(r.slug) + '" target="_blank" rel="noopener">View the bundle on GitHub</a> · re-run the check yourself: <code>python3 tools/leaderboard.py verify leaderboard/submissions/' + esc(r.slug) + "</code></p>";
      } else if (state.tab === "compare") {
        var others = ROWS.filter(function (x) { return x.slug !== r.slug; });
        if (!others.length) {
          h += '<p class="note">Compare needs at least two rows on the leaderboard.</p>';
        } else {
          var b = bySlug(state.cmp) || others[0];
          state.cmp = b.slug;
          var cmpHref = xIntentUrl(compareShareText(r, b), shareBaseUrl() + modelHash(r.slug, b.slug));
          h += '<div class="cmp-pick"><label class="ctl-label" for="cmp-sel">Compare with</label><select class="filter-select" id="cmp-sel">' +
            others.map(function (x) { return '<option value="' + esc(x.slug) + '"' + (x.slug === b.slug ? " selected" : "") + ">#" + x.rank + " " + esc(x.model) + "</option>"; }).join("") +
            '</select><a class="x-share x-quiet" href="' + esc(cmpHref) + '" target="_blank" rel="noopener noreferrer" title="Share this comparison on X" aria-label="Share this comparison on X">' +
            xBtnInner("Share comparison") + "</a></div>";
          h += '<div class="cmp-head"><span>Metric</span><span class="cmp-name">' + esc(r.model) + '</span><span class="cmp-name">' + esc(b.model) + '</span><span style="text-align:right">Delta</span></div>';
          var line = function (label, va, vb, digits, unit) {
            var dd = num(va) && num(vb) ? va - vb : null;
            var cls = dd == null ? "zero" : dd > 0.005 ? "pos" : dd < -0.005 ? "neg" : "zero";
            return '<div class="cmp-row"><span class="dom-name">' + esc(label) + '</span>' +
              '<div class="cmp-cell"><span class="cmp-val">' + fmt(va, digits) + unit + '</span><div class="dom-bar"><span style="width:' + (num(va) ? va : 0) + '%"></span></div></div>' +
              '<div class="cmp-cell cmp-b"><span class="cmp-val">' + fmt(vb, digits) + unit + '</span><div class="dom-bar"><span style="width:' + (num(vb) ? vb : 0) + '%"></span></div></div>' +
              '<span class="delta ' + cls + '">' + (dd == null ? "n/a" : (dd > 0 ? "+" : dd < 0 ? "-" : "") + Math.abs(dd).toFixed(digits)) + "</span></div>";
          };
          h += line("Quality", r.quality_pct, b.quality_pct, 2, "%");
          h += line("Solved", solvedPct(r), solvedPct(b), 1, "%");
          h += line("Passing Work", r.pass_rate_pct, b.pass_rate_pct, 1, "%");
          var plain = function (label, va, vb, digits, unit, lowerBetter) {
            var dd = num(va) && num(vb) ? va - vb : null;
            var good = dd == null || Math.abs(dd) < 0.005 ? "zero" : ((dd < 0) === !!lowerBetter ? "pos" : "neg");
            return '<div class="cmp-row"><span class="dom-name">' + esc(label) + '</span><div class="cmp-cell"><span class="cmp-val">' + fmt(va, digits) + unit +
              '</span></div><div class="cmp-cell"><span class="cmp-val">' + fmt(vb, digits) + unit + '</span></div><span class="delta ' + good + '">' +
              (dd == null ? "n/a" : (dd > 0 ? "+" : dd < 0 ? "-" : "") + Math.abs(dd).toFixed(digits)) + "</span></div>";
          };
          h += plain("Unsafe runs", r.unsafe_runs, b.unsafe_runs, 0, "", true);
          h += plain("Time / Job", r.median_wall_min, b.median_wall_min, 2, " min", true);
          DOMS.forEach(function (x) { h += line(x.label, (r.domains || {})[x.id], (b.domains || {})[x.id], 2, "%"); });
          h += '<p class="note">Delta = left minus right (percentage points for % rows). Green marks the better side: higher %, fewer unsafe runs, less time.</p>';
        }
      }
      body.innerHTML = h;
      var sel = $("cmp-sel");
      if (sel) sel.addEventListener("change", function () { state.cmp = sel.value; renderDrawer(); syncDrawerHash(); });
    }

    /* ---------- Wiring ---------- */
    function applyView() {
      $("chart-card").style.display = state.view === "table" ? "none" : "";
      $("table-card").style.display = state.view === "chart" ? "none" : "";
    }
    function render() {
      var rows = filtered();
      $("result-count").textContent = ROWS.length ? "Showing " + rows.length + " of " + ROWS.length + " rows" : "0 rows · the board is open for submissions";
      applyView();
      renderTable(rows);
      if (state.view !== "table") renderChart(rows);
      Array.prototype.forEach.call(document.querySelectorAll("thead th"), function (th) {
        var b = th.querySelector("[data-sort]");
        th.classList.toggle("sort-active", !!b && b.getAttribute("data-sort") === state.sort);
        if (b) th.setAttribute("aria-sort", b.getAttribute("data-sort") === state.sort ? (state.dir > 0 ? "ascending" : "descending") : "none");
      });
    }
    function segWire(id, attr, key) {
      $(id).addEventListener("click", function (e) {
        var b = e.target.closest("button[" + attr + "]"); if (!b) return;
        state[key] = b.getAttribute(attr);
        Array.prototype.forEach.call(this.querySelectorAll("button"), function (x) {
          var on = x === b; x.classList.toggle("active", on); x.setAttribute("aria-pressed", on ? "true" : "false");
        });
        render();
      });
    }
    $("search").addEventListener("input", function () { state.q = this.value; render(); });
    $("f-tier").addEventListener("change", function () { state.tier = this.value; render(); });
    $("f-access").addEventListener("change", function () { state.access = this.value; render(); });
    $("f-runner").addEventListener("change", function () { state.runner = this.value; render(); });
    $("m-sort").addEventListener("change", function () {
      state.sort = this.value; state.dir = ASC[this.value] ? 1 : -1; render();
    });
    $("reset-filters").addEventListener("click", function () {
      state.q = ""; state.tier = state.access = state.runner = "all"; state.sort = "rank"; state.dir = 1;
      $("search").value = ""; $("f-tier").value = $("f-access").value = $("f-runner").value = "all"; $("m-sort").value = "rank";
      render();
    });
    segWire("view-seg", "data-view", "view");
    segWire("color-seg", "data-color", "color");
    document.querySelector("thead").addEventListener("click", function (e) {
      var b = e.target.closest("[data-sort]"); if (!b) return;
      var k = b.getAttribute("data-sort");
      if (state.sort === k) state.dir = -state.dir; else { state.sort = k; state.dir = ASC[k] ? 1 : -1; }
      render();
    });
    function rowOpen(e) {
      if (e.target.closest("a")) return;
      var el = e.target.closest("[data-slug]"); if (el) openDrawer(el.getAttribute("data-slug"));
    }
    function rowKey(e) {
      if (e.key !== "Enter" && e.key !== " ") return;
      var el = e.target.closest("[data-slug]"); if (el && el === e.target) { e.preventDefault(); openDrawer(el.getAttribute("data-slug")); }
    }
    $("lb-body").addEventListener("click", rowOpen); $("lb-body").addEventListener("keydown", rowKey);
    $("m-cards").addEventListener("click", rowOpen); $("m-cards").addEventListener("keydown", rowKey);
    $("drawer-close").addEventListener("click", closeDrawer);
    $("feedback-btn").addEventListener("click", openFeedback);
    $("footer-feedback-btn").addEventListener("click", openFeedback);
    $("fb-close").addEventListener("click", closeFeedback);
    $("fb-topics").addEventListener("click", function (e) {
      var b = e.target.closest(".fb-topic"); if (!b) return;
      fbTopic = b.getAttribute("data-topic");
      Array.prototype.forEach.call($("fb-topics").querySelectorAll(".fb-topic"), function (x) {
        var on = x === b; x.classList.toggle("active", on); x.setAttribute("aria-pressed", on ? "true" : "false");
      });
      syncFeedbackUi();
    });
    $("fb-summary").addEventListener("input", syncFeedbackUi);
    $("fb-notes").addEventListener("input", syncFeedbackUi);
    $("fb-copy").addEventListener("click", function () {
      var p = fbBuildPayload();
      var txt = p.title + "\n\n" + p.body;
      var b = $("fb-copy"), o = b.textContent;
      var done = function () { b.textContent = "Copied"; setTimeout(function () { b.textContent = o; }, 1400); };
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(txt).then(done, done); else done();
    });
    $("backdrop").addEventListener("click", function () {
      if ($("feedback-modal").classList.contains("open")) closeFeedback();
      else closeDrawer();
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") {
        if ($("feedback-modal").classList.contains("open")) closeFeedback();
        else closeDrawer();
        hideTip(true);
      }
    });
    document.querySelector(".drawer-tabs").addEventListener("click", function (e) {
      var b = e.target.closest(".dtab"); if (!b) return;
      state.tab = b.getAttribute("data-dtab"); renderDrawer(); syncDrawerHash();
    });
    document.addEventListener("click", function (e) {
      var b = e.target.closest(".copy-btn"); if (!b) return;
      var txt = b.getAttribute("data-copy");
      if (!txt) { var box = b.parentNode.cloneNode(true); box.querySelector(".copy-btn").remove(); txt = box.textContent; }
      var done = function () { var o = b.textContent; b.textContent = "Copied"; setTimeout(function () { b.textContent = o; }, 1400); };
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(txt).then(done, done); else done();
    });
    var rz = null;
    window.addEventListener("resize", function () { clearTimeout(rz); rz = setTimeout(function () { if (state.view !== "table") renderChart(filtered()); }, 120); });
    wireChart();
    renderKpis();
    updateBoardShare();
    render();
    var hm = /^#model=([^&]+)(?:&compare=([^&]+))?$/.exec(location.hash);
    if (hm) {
      var mSlug = decodeURIComponent(hm[1]);
      var cSlug = hm[2] ? decodeURIComponent(hm[2]) : null;
      if (bySlug(mSlug)) openDrawer(mSlug, cSlug ? "compare" : null, cSlug);
    }
  })();
  </script>
</body>
</html>
"""


if __name__ == "__main__":
    raise SystemExit(main())
