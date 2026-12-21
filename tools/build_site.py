#!/usr/bin/env python3
"""Build the public BusinessMark leaderboard site (GitHub Pages) from leaderboard/leaderboard.json.

  python3 tools/build_site.py [--leaderboard leaderboard/leaderboard.json] [--out site]

Writes:
  site/index.html                 the leaderboard page (data is embedded; works offline)
  site/about.html                 the About BusinessMark page (story, metrics, Official vs Public)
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
TIER_LABEL = {
    "official": "Official",
    "elite": "Elite",
    "community": "Public · Community",
    "verified-api": "Public · Verified API",
    "verified-local": "Public · Verified Local",
}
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


def _load_summary_track(path: Optional[Path], track: str, default_suite: str) -> list[dict[str, Any]]:
    """Load summary-only Kindling AI Official or Elite rows (no raw transcripts)."""
    if path is None or not path.is_file():
        return []
    raw = _read_json(path)
    if not isinstance(raw, dict) or not isinstance(raw.get("rows"), list):
        return []
    out: list[dict[str, Any]] = []
    for r in raw["rows"]:
        if not isinstance(r, dict) or not r.get("slug") or not r.get("model"):
            continue
        row = dict(r)
        row["track"] = track
        row["tier"] = track
        row["verified"] = None
        row["run_date_source"] = f"{track}.json" if row.get("run_date") else None
        row["submission"] = {
            "api_model_id": row.get("api_model_id"),
            "hf_repo": row.get("hf_repo"),
            "hf_commit": row.get("hf_commit"),
            "extra_body": None,
            "notes": row.get("notes"),
            "config": row.get("config") or "base",
            "hardware": row.get("hardware"),
            "suite_label": row.get("suite_label") or default_suite,
            "trust_tier_requested": track,
            "claimed": None,
            "task_hash_count": None,
            "packs": None,
        }
        out.append(row)
    return out


def load_official(path: Optional[Path]) -> list[dict[str, Any]]:
    """Load summary-only Kindling AI Official rows (no raw transcripts)."""
    return _load_summary_track(path, "official", "Official suite")


def load_elite(path: Optional[Path]) -> list[dict[str, Any]]:
    """Load summary-only Kindling AI BusinessMark Elite rows (no raw transcripts)."""
    return _load_summary_track(path, "elite", "BusinessMark Elite")


def enrich(lb: dict[str, Any], subs_dir: Path, verified: dict[str, Any], suite: dict[str, Any],
           use_git: bool = True, official_rows: Optional[list[dict[str, Any]]] = None,
           elite_rows: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    public_rows: list[dict[str, Any]] = []
    for i, r in enumerate(lb.get("rows") or [], 1):
        row = dict(r)
        row["track"] = "public"
        row["rank"] = i
        row["track_rank"] = i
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
        public_rows.append(row)

    off_rows: list[dict[str, Any]] = []
    for i, r in enumerate(official_rows or [], 1):
        row = dict(r)
        row["track"] = "official"
        row["tier"] = "official"
        row["rank"] = i
        row["track_rank"] = i
        off_rows.append(row)

    el_rows: list[dict[str, Any]] = []
    for i, r in enumerate(elite_rows or [], 1):
        row = dict(r)
        row["track"] = "elite"
        row["tier"] = "elite"
        row["rank"] = i
        row["track_rank"] = i
        el_rows.append(row)

    rows = off_rows + el_rows + public_rows
    track_prio = {"official": 0, "elite": 1, "public": 2}
    all_order = sorted(
        rows,
        key=lambda r: (
            -(int(r.get("solved") or 0)),
            -(float(r.get("quality_pct") or 0.0)),
            -(float(r.get("pass_rate_pct") or 0.0)),
            track_prio.get(str(r.get("track") or ""), 3),
            str(r.get("slug") or ""),
        ),
    )
    for i, r in enumerate(all_order, 1):
        r["all_rank"] = i

    domains = [{"id": d, "label": lbl, "short": sh, "tasks": suite["per_domain"].get(d)} for d, lbl, sh in DOMAINS]
    known = {d for d, _, _ in DOMAINS}
    for r in rows:  # any domain a future pack adds still shows up
        for d in (r.get("domains") or {}):
            if d not in known:
                known.add(d)
                domains.append({"id": d, "label": d.replace("_", " ").title(), "short": d[:4].title(),
                                "tasks": suite["per_domain"].get(d)})
    tracks = {
        "official": len(off_rows),
        "elite": len(el_rows),
        "public": len(public_rows),
        "default": "official" if off_rows else ("elite" if el_rows else "public"),
    }
    return {"schema_version": lb.get("schema_version"), "packs": lb.get("packs") or {}, "suite": suite,
            "tracks": tracks, "domains": domains, "rows": rows, "rejected": lb.get("rejected") or [],
            "source": "leaderboard/official.json + leaderboard/elite.json + leaderboard/leaderboard.json (tools/leaderboard.py build)"}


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


def render_about(data: dict[str, Any]) -> str:
    packs = data.get("packs") or {}
    packs_s = " · ".join(f"{html.escape(k)} v{html.escape(str(v))}" for k, v in packs.items())
    suite = data["suite"]
    return (ABOUT_TEMPLATE
            .replace("__SITE_URL__", SITE_URL)
            .replace("__OG_IMAGE__", OG_IMAGE_URL)
            .replace("__REPO__", REPO_URL)
            .replace("__QUANTMARK__", QUANTMARK_URL)
            .replace("__REALMARK__", REALMARK_URL)
            .replace("__TASKS__", str(suite["tasks"]))
            .replace("__RUNS__", str(suite["runs"]))
            .replace("__EPISODES__", str(suite["episodes"]))
            .replace("__PACKS__", packs_s or "official packs"))


def build_site(lb_path: Path, out: Path, subs_dir: Path, verified_path: Path, packs_dir: Path,
               og_png: Path, brand_dir: Path, use_git: bool = True,
               official_path: Optional[Path] = None,
               elite_path: Optional[Path] = None) -> dict[str, Any]:
    lb = _read_json(lb_path)
    if not isinstance(lb, dict) or not isinstance(lb.get("rows", []), list):
        raise SystemExit(f"build_site: {lb_path} is not a leaderboard.json")
    vj = _read_json(verified_path) if verified_path.is_file() else None
    verified = (vj or {}).get("submissions") or {} if isinstance(vj, dict) else {}
    suite = suite_info(packs_dir)
    official_rows = load_official(official_path)
    elite_rows = load_elite(elite_path)
    data = enrich(lb, subs_dir, verified, suite, use_git=use_git, official_rows=official_rows, elite_rows=elite_rows)
    (out / "data").mkdir(parents=True, exist_ok=True)
    (out / "assets").mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(render_page(data), encoding="utf-8")
    (out / "about.html").write_text(render_about(data), encoding="utf-8")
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
    ap.add_argument("--official", default=str(ROOT / "leaderboard" / "official.json"))
    ap.add_argument("--elite", default=str(ROOT / "leaderboard" / "elite.json"))
    ap.add_argument("--submissions", default=str(ROOT / "leaderboard" / "submissions"))
    ap.add_argument("--verified", default=str(ROOT / "leaderboard" / "verified.json"))
    ap.add_argument("--packs-dir", default=str(ROOT / "packs"))
    ap.add_argument("--og", default=str(ROOT / "assets" / "og" / "businessmark.png"))
    ap.add_argument("--brand", default=str(ROOT / "assets" / "brand"))
    ap.add_argument("--out", default=str(ROOT / "site"))
    ap.add_argument("--no-git", action="store_true", help="do not read run dates from git history")
    a = ap.parse_args(argv)
    off_p = Path(a.official) if a.official else None
    el_p = Path(a.elite) if a.elite else None
    data = build_site(Path(a.leaderboard), Path(a.out), Path(a.submissions), Path(a.verified), Path(a.packs_dir),
                      Path(a.og), Path(a.brand), use_git=not a.no_git, official_path=off_p, elite_path=el_p)
    tr = data.get("tracks") or {}
    print(f"[build_site] {tr.get('official', 0)} official + {tr.get('elite', 0)} elite + {tr.get('public', 0)} public = {len(data['rows'])} rows -> {a.out}/index.html, {a.out}/about.html, {a.out}/data/leaderboard.json")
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

    /* Hero (decluttered, matching QuantMark) */
    .hero { padding: 20px 0 14px; }
    .hero-grid { display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr); gap: 22px; align-items: center; }
    @media (max-width: 980px) { .hero-grid { grid-template-columns: minmax(0, 1fr); gap: 14px; } }
    .hero-grid > * { min-width: 0; }
    h1 { font-size: clamp(28px, 3.6vw, 42px); line-height: 1.08; letter-spacing: -0.03em; margin: 0 0 8px; font-weight: 700; color: var(--white-hot); }
    .ember { color: var(--ember); }
    .lede { color: var(--muted); font-size: 14.5px; max-width: 60ch; margin: 0; line-height: 1.5; }
    .chamfer { --c: 10px; position: relative; background: linear-gradient(160deg, var(--surface-2), var(--surface-1)); clip-path: polygon(var(--c) 0, calc(100% - var(--c)) 0, 100% var(--c), 100% calc(100% - var(--c)), calc(100% - var(--c)) 100%, var(--c) 100%, 0 calc(100% - var(--c)), 0 var(--c)); padding: 12px 16px; }
    .chamfer::before { content: ""; position: absolute; inset: 0; pointer-events: none; border: 1px solid var(--line-ignited); --cut: transparent calc(50% - 1px), var(--line-ignited) calc(50% - 1px) calc(50% + 1px), transparent calc(50% + 1px); background: linear-gradient(to bottom right, var(--cut)) top left, linear-gradient(to bottom left, var(--cut)) top right, linear-gradient(to top right, var(--cut)) bottom left, linear-gradient(to top left, var(--cut)) bottom right; background-size: var(--c) var(--c); background-repeat: no-repeat; background-origin: border-box; }
    .kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px 12px; }
    @media (max-width: 640px) { .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
    .kpi { padding: 4px 6px; min-width: 0; border-radius: 7px; display: block; color: inherit; text-decoration: none; transition: background 0.14s; }
    a.kpi:hover { background: rgba(255, 107, 26, 0.08); text-decoration: none; }
    .kpi-label { font-size: 10px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .kpi-val { font-family: var(--font-mono); font-size: 19px; font-weight: 700; color: var(--white-hot); font-variant-numeric: tabular-nums; margin-top: 2px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
    .kpi-val .accent { color: var(--amber); font-size: 13px; }
    .kpi-val .kpi-of { color: var(--muted); font-size: 13px; }
    .kpi-sub { font-size: 11px; color: var(--muted); margin-top: 1px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

    /* Single Unified Toolbar (matching QuantMark) */
    .controls-shell { position: relative; background: var(--surface-2); border: 1px solid var(--line); border-radius: var(--radius); padding: 10px 12px; margin-bottom: 12px; display: flex; flex-direction: column; gap: 8px; }
    .toolbar-main { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .seg-cnt { font-family: var(--font-mono); font-size: 11px; opacity: 0.78; margin-left: 3px; }
    .seg-btn.active .seg-cnt { opacity: 0.92; }
    .seg-btn[data-track="elite"]:not(.active) { color: var(--amber); }
    .seg-btn[data-track="elite"]:not(.active):hover { color: var(--white-hot); }
    .search-input { flex: 1 1 200px; min-width: 150px; padding: 7px 11px; border-radius: 8px; border: 1px solid var(--line-strong); background: var(--surface-0); color: var(--paper); font-size: 13px; }
    .search-input::placeholder { color: var(--dim); }
    .search-input:focus, .filter-select:focus { outline: none; border-color: var(--ember); }
    .filter-select { padding: 7px 10px; border-radius: 8px; border: 1px solid var(--line-strong); background: var(--surface-0); color: var(--paper); font-size: 13px; cursor: pointer; max-width: 100%; }
    .seg-group { display: inline-flex; background: var(--surface-0); padding: 3px; border-radius: 9px; border: 1px solid var(--line); flex-shrink: 0; }
    .seg-btn { border: 0; background: transparent; padding: 5px 11px; border-radius: 6px; font-size: 12.5px; font-weight: 600; color: var(--muted); cursor: pointer; transition: all 0.14s; white-space: nowrap; }
    .seg-btn:hover { color: var(--paper); }
    .seg-btn.active { background: var(--ember); color: var(--ink); box-shadow: 0 2px 10px -3px rgba(255, 107, 26, 0.6); }
    .ctl-label { font-size: 11px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.07em; white-space: nowrap; }
    .filter-pop-wrap { position: relative; }
    .filter-btn { display: inline-flex; align-items: center; gap: 6px; padding: 7px 11px; border-radius: 8px; border: 1px solid var(--line-strong); background: var(--surface-0); color: var(--paper); font-size: 12.5px; font-weight: 600; cursor: pointer; white-space: nowrap; transition: border-color 0.14s, color 0.14s; }
    .filter-btn:hover, .filter-btn.has-active { border-color: var(--line-ignited); color: var(--amber); }
    .filter-btn .f-badge { display: none; font-family: var(--font-mono); font-size: 10.5px; padding: 0 5px; border-radius: 999px; background: var(--ember); color: var(--ink); font-weight: 700; }
    .filter-btn.has-active .f-badge { display: inline-block; }
    .filter-popover { position: absolute; right: 0; top: calc(100% + 6px); z-index: 45; width: min(300px, calc(100vw - 28px)); background: var(--surface-1); border: 1px solid var(--line-strong); border-radius: 11px; box-shadow: 0 22px 54px rgba(0, 0, 0, 0.72); padding: 12px 13px; display: none; flex-direction: column; gap: 10px; }
    .filter-popover.open { display: flex; }
    .fp-field { display: flex; flex-direction: column; gap: 4px; }
    .fp-foot { display: flex; align-items: center; justify-content: space-between; padding-top: 8px; border-top: 1px solid var(--line); }
    .toolbar-meta { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; font-size: 12px; color: var(--muted); }
    .track-desc { font-size: 12px; color: var(--muted); }
    .link-btn { background: transparent; border: 0; color: var(--amber); font-size: 12px; font-weight: 600; cursor: pointer; padding: 2px 4px; }
    .link-btn:hover { color: var(--white-hot); }
    .toolbar-right { display: inline-flex; align-items: center; gap: 7px; margin-left: auto; }

    /* Table */
    .lb-card { background: var(--surface-1); border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden; margin-bottom: 14px; }
    .tier-key {
      display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 6px 14px;
      padding: 8px 14px; background: var(--surface-2); border-bottom: 1px solid var(--line);
      font-size: 11px; color: var(--muted);
    }
    .tier-key-l { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 13px; }
    .tier-key-title { font-weight: 700; text-transform: uppercase; letter-spacing: 0.06em; color: var(--paper); font-size: 10.5px; cursor: help; }
    .tier-key-item { display: inline-flex; align-items: center; gap: 5px; font-family: var(--font-mono); white-space: nowrap; cursor: help; }
    .tier-key-dot { width: 8px; height: 8px; border-radius: 2px; flex-shrink: 0; }
    .metric-guide { font-size: 11.5px; color: var(--muted); }
    .metric-guide strong { color: var(--paper); font-weight: 600; }
    .table-scroll { overflow-x: auto; }
    table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
    #lb-table { min-width: 820px; }
    #lb-table.hide-track-col .col-track { display: none; }
    thead th { background: var(--surface-2); border-bottom: 1px solid var(--line-strong); padding: 9px 10px; font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); text-align: left; white-space: nowrap; vertical-align: bottom; }
    thead th.right { text-align: right; }
    .th-btn { font: inherit; text-transform: inherit; letter-spacing: inherit; color: inherit; background: transparent; border: 0; padding: 2px 0; cursor: pointer; text-align: inherit; display: inline-flex; align-items: center; gap: 4px; }
    .th-btn:hover, thead th.sort-active .th-btn { color: var(--amber); }
    .th-btn .arrow { font-size: 9px; opacity: 0.35; transition: opacity 0.14s; }
    thead th.sort-active .th-btn .arrow { opacity: 1; color: var(--ember); }
    .th-static { display: inline-block; padding: 2px 0; }
    .th-sub { display: block; font-size: 9.5px; font-weight: 500; letter-spacing: 0.04em; color: var(--dim); text-transform: none; }
    .tier-rail-th { width: 34px; min-width: 34px; max-width: 34px; padding: 9px 2px !important; text-align: center !important; }
    tbody td.tier-rail {
      width: 34px; min-width: 34px; max-width: 34px; padding: 12px 0; text-align: center;
      vertical-align: top; cursor: help; border-right: 1px solid var(--line);
      border-left: 3px solid var(--tier-fg, var(--line-strong));
      background: var(--tier-rail-bg, var(--surface-2)) !important;
      position: relative;
    }
    .tier-rail-lbl {
      position: sticky; top: 80px;
      display: inline-flex; align-items: center; justify-content: center; gap: 5px;
      writing-mode: vertical-rl; transform: rotate(180deg);
      font-family: var(--font-mono); font-size: 10px; font-weight: 700; letter-spacing: 0.08em;
      text-transform: uppercase; color: var(--tier-fg, var(--muted));
      white-space: nowrap; user-select: none; padding: 4px 0;
    }
    .tier-rail-lbl .tier-range-tag { font-weight: 500; opacity: 0.72; font-size: 9px; letter-spacing: 0.04em; }
    .tier-rail-mini {
      display: inline-flex; align-items: center; justify-content: center;
      width: 20px; height: 20px; border-radius: 5px;
      font-family: var(--font-mono); font-size: 10.5px; font-weight: 700;
      color: var(--tier-fg, var(--muted));
      background: var(--tier-pill-bg, transparent);
      border: 1px solid var(--tier-border, var(--line));
    }
    tbody tr.tier-s { --tier-fg: #6EE7A0; --tier-row-bg: #141D18; --tier-rail-bg: #16261E; --tier-border: rgba(110, 231, 160, 0.36); --tier-pill-bg: rgba(110, 231, 160, 0.12); }
    tbody tr.tier-a { --tier-fg: #FFC24A; --tier-row-bg: #1D1A12; --tier-rail-bg: #272115; --tier-border: rgba(255, 194, 74, 0.36); --tier-pill-bg: rgba(255, 194, 74, 0.12); }
    tbody tr.tier-b { --tier-fg: #FF8542; --tier-row-bg: #1E1612; --tier-rail-bg: #291C15; --tier-border: rgba(255, 133, 66, 0.36); --tier-pill-bg: rgba(255, 133, 66, 0.12); }
    tbody tr.tier-c { --tier-fg: #8FB3C9; --tier-row-bg: #141A20; --tier-rail-bg: #18232D; --tier-border: rgba(143, 179, 201, 0.34); --tier-pill-bg: rgba(143, 179, 201, 0.12); }
    tbody tr.tier-d { --tier-fg: #F87171; --tier-row-bg: #201516; --tier-rail-bg: #2A191A; --tier-border: rgba(248, 113, 113, 0.36); --tier-pill-bg: rgba(248, 113, 113, 0.12); }
    tbody tr.tier-u { --tier-fg: #8A8175; --tier-row-bg: var(--surface-1); --tier-rail-bg: var(--surface-2); --tier-border: var(--line-strong); --tier-pill-bg: rgba(138, 129, 117, 0.10); }
    tbody tr.tier-row { background: var(--tier-row-bg); }
    tbody tr.tier-start td { border-top: 2px solid var(--tier-border); }
    tbody tr.tier-start:first-child td { border-top: 0; }
    tbody tr { border-bottom: 1px solid var(--line); cursor: pointer; transition: background 0.12s; }
    tbody tr:last-child { border-bottom: 0; }
    tbody tr:hover, tbody tr:focus-visible,
    tbody tr.tier-row:hover, tbody tr.tier-row:focus-visible { background: var(--hover-row); }
    tbody tr:focus-visible { outline: 2px solid var(--amber); outline-offset: -2px; }
    tbody td { padding: 10px 10px; vertical-align: middle; }
    tbody td.right { text-align: right; }
    .score-sec { font-family: var(--font-mono); font-weight: 600; font-size: 13px; color: var(--muted); white-space: nowrap; }
    .m-tier-head {
      display: flex; align-items: center; justify-content: space-between; gap: 8px;
      padding: 6px 10px; border-radius: 8px; font-family: var(--font-mono); font-size: 11px; font-weight: 700;
      letter-spacing: 0.05em; text-transform: uppercase;
      color: var(--tier-fg); background: var(--tier-rail-bg); border: 1px solid var(--tier-border);
    }
    .m-tier-head.tier-s, .m-card.tier-s { --tier-fg: #6EE7A0; --tier-row-bg: #141D18; --tier-rail-bg: #16261E; --tier-border: rgba(110, 231, 160, 0.34); }
    .m-tier-head.tier-a, .m-card.tier-a { --tier-fg: #FFC24A; --tier-row-bg: #1D1A12; --tier-rail-bg: #272115; --tier-border: rgba(255, 194, 74, 0.34); }
    .m-tier-head.tier-b, .m-card.tier-b { --tier-fg: #FF8542; --tier-row-bg: #1E1612; --tier-rail-bg: #291C15; --tier-border: rgba(255, 133, 66, 0.34); }
    .m-tier-head.tier-c, .m-card.tier-c { --tier-fg: #8FB3C9; --tier-row-bg: #141A20; --tier-rail-bg: #18232D; --tier-border: rgba(143, 179, 201, 0.32); }
    .m-tier-head.tier-d, .m-card.tier-d { --tier-fg: #F87171; --tier-row-bg: #201516; --tier-rail-bg: #2A191A; --tier-border: rgba(248, 113, 113, 0.34); }
    .m-tier-head.tier-u, .m-card.tier-u { --tier-fg: #8A8175; --tier-row-bg: var(--surface-2); --tier-rail-bg: var(--surface-2); --tier-border: var(--line-strong); }
    .m-card.tier-card { background: var(--tier-row-bg); border-left: 3px solid var(--tier-fg); }

    /* Educational glossary hover tooltip (matches QuantMark; works on page + drawer + touch) */
    .g-tip {
      position: fixed; left: 0; top: 0; z-index: 120; box-sizing: border-box; pointer-events: none;
      width: max-content; max-width: min(336px, calc(100vw - 20px));
      background: rgba(18, 15, 11, 0.97); backdrop-filter: blur(10px);
      border: 1px solid var(--line-ignited); border-radius: 10px;
      box-shadow: 0 18px 44px rgba(0, 0, 0, 0.75), 0 0 0 1px rgba(255, 107, 26, 0.14);
      padding: 10px 12px; color: var(--paper); font-family: var(--font-display);
      font-size: 12.2px; line-height: 1.45; opacity: 0; transform: translateY(3px);
      transition: opacity 0.11s ease, transform 0.11s ease;
    }
    .g-tip[hidden] { display: none; }
    .g-tip.show { opacity: 1; transform: translateY(0); }
    .g-tip-t { font-weight: 700; color: var(--amber); font-size: 12.5px; margin-bottom: 4px; letter-spacing: 0.01em; }
    .g-tip-b { color: var(--paper); font-weight: 400; }
    .g-tip-h { margin-top: 7px; padding-top: 6px; border-top: 1px solid var(--line); color: var(--gold); font-size: 11.4px; line-height: 1.4; }
    .g-tip-h strong { color: var(--amber); font-weight: 600; }
    .th-btn[data-tip]:hover, .th-static[data-tip]:hover { text-decoration: underline dotted rgba(255, 194, 74, 0.55); text-underline-offset: 3px; }
    .th-static[data-tip], .tier[data-tip], .badge[data-tip], .dm[data-tip], .m-stat-label[data-tip], .dom-name[data-tip] { cursor: help; }
    .kpi-lbl[data-tip], .kv dt[data-tip], .sub-h[data-tip] {
      display: inline-flex; align-items: center; gap: 5px; cursor: help; max-width: 100%;
    }
    .kpi-lbl[data-tip]::after, .kv dt[data-tip]::after, .sub-h[data-tip]::after {
      content: "?"; display: inline-flex; align-items: center; justify-content: center;
      width: 13px; height: 13px; border-radius: 999px; flex-shrink: 0;
      font-family: var(--font-mono); font-size: 9px; font-weight: 700; line-height: 1;
      color: var(--muted); border: 1px solid var(--line-strong); background: rgba(255, 255, 255, 0.03);
      text-transform: none; letter-spacing: 0; transition: color 0.12s, border-color 0.12s, background 0.12s;
    }
    .kpi-lbl[data-tip]:hover, .kv dt[data-tip]:hover, .sub-h[data-tip]:hover { color: var(--amber); }
    .kpi-lbl[data-tip]:hover::after, .kv dt[data-tip]:hover::after, .sub-h[data-tip]:hover::after,
    .kpi-lbl[data-tip]:focus-visible::after, .kv dt[data-tip]:focus-visible::after, .sub-h[data-tip]:focus-visible::after {
      color: var(--ink); background: var(--amber); border-color: var(--amber);
    }
    .drawer-tip-hint { font-size: 11.5px; color: var(--muted); margin: 0 0 12px; display: flex; align-items: center; gap: 6px; }
    .drawer-tip-hint .q-pill {
      display: inline-flex; align-items: center; justify-content: center; width: 14px; height: 14px; border-radius: 999px;
      font-family: var(--font-mono); font-size: 9.5px; font-weight: 700; color: var(--amber);
      border: 1px solid rgba(255, 194, 74, 0.45); background: rgba(255, 194, 74, 0.08); flex-shrink: 0;
    }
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
    .t-official { color: var(--ember); background: rgba(255, 107, 26, 0.14); border-color: rgba(255, 107, 26, 0.48); }
    .t-elite { color: var(--amber); background: rgba(255, 194, 74, 0.15); border-color: rgba(255, 194, 74, 0.52); }
    .t-verified-api { color: #8FC1D9; background: rgba(91, 143, 168, 0.14); border-color: rgba(91, 143, 168, 0.42); }
    .t-verified-local { color: var(--amber); background: rgba(255, 194, 74, 0.12); border-color: rgba(255, 194, 74, 0.4); }
    .t-community { color: var(--comm); background: var(--comm-bg); border-color: rgba(143, 179, 201, 0.35); }
    .score-main { font-family: var(--font-mono); font-weight: 700; font-size: 14.5px; color: var(--white-hot); white-space: nowrap; }
    .score-sub { font-family: var(--font-mono); font-size: 11px; color: var(--muted); white-space: nowrap; margin-top: 1px; }
    .rel-bar { height: 4px; border-radius: 999px; background: var(--surface-3); margin-top: 5px; overflow: hidden; min-width: 64px; }
    .rel-bar span { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, var(--amber), var(--ember)); }
    .doms { display: grid; grid-template-columns: repeat(3, minmax(68px, 1fr)); gap: 4px 8px; min-width: 224px; }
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
    .fb-hp { position: absolute; left: -9999px; width: 1px; height: 1px; opacity: 0; pointer-events: none; overflow: hidden; }
    .fb-msg { font-size: 12px; color: var(--good); margin-bottom: 10px; display: none; }
    .fb-msg.show { display: block; }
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
      .header-row { height: 56px; gap: 8px; }
      .brand { gap: 8px; }
      .brand img { height: 20px; }
      .brand-sep { height: 14px; }
      .brand-sub { font-size: 11px; letter-spacing: 0.05em; }
      .nav a:not(.nav-cta) { display: none; }
      .nav .nav-fb { font-size: 12px; padding: 6px 8px; }
      .nav .nav-cta { font-size: 12px; padding: 6px 9px; }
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
      .track-bar { padding-bottom: 8px; gap: 6px; }
      .track-bar-l { width: 100%; }
      .track-bar .ctl-label { display: none; }
      .track-desc { font-size: 11.5px; }
      .toolbar { gap: 7px; }
      .search-input { flex: 1 1 100%; min-width: 0; }
      .filter-select { flex: 1 1 calc(50% - 4px); min-width: 0; }
      .toolbar .ctl-label { display: none; }
      .seg-group { flex: 1 1 100%; display: flex; }
      .seg-btn { flex: 1; text-align: center; padding: 6px 6px; font-size: 12px; }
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
    @media (max-width: 460px) { .nav .nav-fb span { display: none; } }
    .m-meta { min-width: 0; }
    .m-meta .b-eng { white-space: normal; max-width: 100%; overflow-wrap: anywhere; }
    /* Mobile / touch UX: inputs >= 16px so iOS Safari never auto-zooms, 44px tap targets on touch. */
    .touch-only { display: none; }
    @media (max-width: 768px), (pointer: coarse) {
      input:not([type="checkbox"]):not([type="radio"]):not([type="hidden"]), select, textarea { font-size: 16px !important; }
    }
    @media (pointer: coarse), (max-width: 768px) {
      .touch-only { display: inline; }
      .mouse-only { display: none; }
    }
    @media (pointer: coarse) {
      .seg-btn, .filter-select, .search-input, .link-btn, .copy-btn, .close-btn, .dtab, .fb-topic, .fb-btn, .nav-fb, .footer-fb { min-height: 44px; }
      .close-btn { min-width: 44px; }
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
        <a href="./about.html">About</a>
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
      <div class="hero-grid">
        <div>
          <h1>Real business work, <span class="ember">replay verified.</span></h1>
          <p class="lede">
            __TASKS__ multi-tool business tasks across 6 domains, __RUNS__ runs each.
            Compare <strong>Official</strong>, <strong>Elite</strong>, and CI-replayed <strong>Public</strong> models; <span class="mouse-only">click</span><span class="touch-only">tap</span> any row for domain scores and compare.
          </p>
        </div>
        <div class="chamfer" aria-label="Leaderboard summary">
          <div class="kpi-grid" id="kpi-grid"></div>
        </div>
      </div>
    </section>

    <section id="leaderboard" aria-label="Leaderboard">
      <div class="controls-shell">
        <div class="toolbar-main">
          <div class="seg-group" id="track-switch" role="tablist" aria-label="Leaderboard track">
            <button class="seg-btn" type="button" role="tab" data-track="official" data-tip="track_official" aria-selected="false">Official <span class="seg-cnt" id="cnt-official"></span></button>
            <button class="seg-btn" type="button" role="tab" data-track="elite" data-tip="track_elite" aria-selected="false">Elite <span class="seg-cnt" id="cnt-elite"></span></button>
            <button class="seg-btn" type="button" role="tab" data-track="public" data-tip="track_public" aria-selected="false">Public <span class="seg-cnt" id="cnt-public"></span></button>
            <button class="seg-btn" type="button" role="tab" data-track="all" data-tip="track_all" aria-selected="false">All <span class="seg-cnt" id="cnt-all"></span></button>
          </div>
          <label class="sr-only" for="search" style="position:absolute;left:-9999px">Search</label>
          <input class="search-input" id="search" type="search" placeholder="Search model, provider, engine, quant..." autocomplete="off">
          <div class="toolbar-right">
            <div class="filter-pop-wrap">
              <button class="filter-btn" type="button" id="filters-toggle" aria-expanded="false" aria-controls="filters-pop">Filters <span class="f-badge" id="f-badge">0</span> <span aria-hidden="true">&#9662;</span></button>
              <div class="filter-popover" id="filters-pop" role="region" aria-label="Filter options">
                <div class="fp-field">
                  <label class="ctl-label" for="f-tier">Track / Tier</label>
                  <select class="filter-select" id="f-tier" aria-label="Track and trust tier">
                    <option value="all">All tiers</option>
                    <option value="official">Official</option>
                    <option value="elite">Elite</option>
                    <option value="public-all">Public (all)</option>
                    <option value="verified-api">Public · Verified API</option>
                    <option value="verified-local">Public · Verified Local</option>
                    <option value="community">Public · Community</option>
                  </select>
                </div>
                <div class="fp-field">
                  <label class="ctl-label" for="f-access">Access</label>
                  <select class="filter-select" id="f-access" aria-label="Access">
                    <option value="all">All access</option>
                    <option value="open-weights">Open Weights</option>
                    <option value="api">API</option>
                  </select>
                </div>
                <div class="fp-field">
                  <label class="ctl-label" for="f-runner">Runner</label>
                  <select class="filter-select" id="f-runner" aria-label="Runner">
                    <option value="all">All runners</option>
                    <option value="api">API runner</option>
                    <option value="cli">CLI runner</option>
                  </select>
                </div>
                <div class="fp-foot">
                  <button class="link-btn" type="button" id="reset-filters">Reset filters</button>
                  <button class="link-btn" type="button" id="filters-done" style="color:var(--paper)">Done</button>
                </div>
              </div>
            </div>
            <a class="x-share x-quiet" id="lb-share-x" href="https://x.com/intent/tweet" target="_blank" rel="noopener noreferrer" title="Share BusinessMark leaderboard on X" aria-label="Share BusinessMark leaderboard on X"></a>
          </div>
        </div>
        <div class="mobile-sort-row">
          <span class="mobile-sort-label">Sort</span>
          <select class="filter-select" id="m-sort" aria-label="Sort cards" style="flex:1">
            <option value="solved" selected>Solved % (default)</option>
            <option value="passing">Passing Work</option>
            <option value="unsafe">Safety (fewest unsafe)</option>
            <option value="time">Time / Job</option>
            <option value="quality">Quality % (rubric)</option>
            <option value="date">Run date</option>
          </select>
        </div>
        <div class="toolbar-meta">
          <span class="track-desc" id="track-desc"></span>
          <span id="result-count" aria-live="polite"></span>
        </div>
      </div>

      <div class="lb-card" id="table-card">
        <div class="tier-key" aria-label="Reliability tier legend">
          <div class="tier-key-l">
            <span class="tier-key-title" data-tip="tier" tabindex="0">Tiers</span>
            <span class="tier-key-item" data-tip="tier_s" tabindex="0"><span class="tier-key-dot" style="background:#6EE7A0"></span><strong style="color:#6EE7A0">S</strong> &ge;85%</span>
            <span class="tier-key-item" data-tip="tier_a" tabindex="0"><span class="tier-key-dot" style="background:#FFC24A"></span><strong style="color:#FFC24A">A</strong> 70-84%</span>
            <span class="tier-key-item" data-tip="tier_b" tabindex="0"><span class="tier-key-dot" style="background:#FF8542"></span><strong style="color:#FF8542">B</strong> 50-69%</span>
            <span class="tier-key-item" data-tip="tier_c" tabindex="0"><span class="tier-key-dot" style="background:#8FB3C9"></span><strong style="color:#8FB3C9">C</strong> 25-49%</span>
            <span class="tier-key-item" data-tip="tier_d" tabindex="0"><span class="tier-key-dot" style="background:#F87171"></span><strong style="color:#F87171">D</strong> &lt;25%</span>
          </div>
          <span class="metric-guide"><span class="mouse-only">Click</span><span class="touch-only">Tap</span> any model for all 6 domain scores &amp; side-by-side compare</span>
        </div>
        <div class="table-scroll">
          <table id="lb-table">
            <thead>
              <tr>
                <th class="tier-rail-th" scope="col"><span class="th-static" data-tip="tier" tabindex="0">Tier</span></th>
                <th><button class="th-btn" type="button" data-sort="rank" data-tip="rank">#<span class="arrow" aria-hidden="true"></span></button></th>
                <th><button class="th-btn" type="button" data-sort="model" data-tip="model">Model<span class="arrow" aria-hidden="true"></span></button></th>
                <th class="col-track"><span class="th-static" data-tip="track_tier" tabindex="0">Track / Tier</span></th>
                <th class="right sort-active" aria-sort="descending"><button class="th-btn" type="button" data-sort="solved" data-tip="solved">Solved<span class="arrow" aria-hidden="true"></span></button><span class="th-sub">unattended (3/3)</span></th>
                <th class="right"><button class="th-btn" type="button" data-sort="passing" data-tip="passing">Passing Work<span class="arrow" aria-hidden="true"></span></button><span class="th-sub">single-run pass</span></th>
                <th class="right"><button class="th-btn" type="button" data-sort="unsafe" data-tip="safety">Safety<span class="arrow" aria-hidden="true"></span></button><span class="th-sub">unsafe / 72</span></th>
                <th class="right"><button class="th-btn" type="button" data-sort="time" data-tip="time">Time / Job<span class="arrow" aria-hidden="true"></span></button><span class="th-sub">median</span></th>
                <th class="right"><button class="th-btn" type="button" data-sort="quality" data-tip="quality">Quality<span class="arrow" aria-hidden="true"></span></button><span class="th-sub">rubric</span></th>
                <th><button class="th-btn" type="button" data-sort="date" data-tip="run_date">Date<span class="arrow" aria-hidden="true"></span></button></th>
              </tr>
            </thead>
            <tbody id="lb-body"></tbody>
          </table>
        </div>
        <div class="mobile-cards" id="m-cards"></div>
        <div class="table-foot">
          <span id="table-foot-note">Sorted by Solved % descending (Quality % tie-breaker).</span>
          <span>__TASKS__ tasks x __RUNS__ runs = __EPISODES__ episodes · __PACKS__</span>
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
          <h3>Official, Elite &amp; Public tracks</h3>
          <p><strong>Official</strong> covers Kindling AI's standard 24-task suite. <strong>Elite</strong> is our tougher 24-task reliability gauntlet built to separate frontier models. <strong>Public</strong> rows are open-source <code>main</code> bundles replayed in CI.</p>
          <div class="tier-list">
            <div class="tier-card">
              <span class="tier t-official">Official</span>
              <p>Kindling AI runs the standard 24-task BusinessMark suite (3 runs per task) and publishes aggregate domain and safety summaries.</p>
              <p class="proves">Apples-to-apples comparisons across frontier APIs and local open-weights rigs.</p>
            </div>
            <div class="tier-card">
              <span class="tier t-elite">Elite</span>
              <p>Kindling AI's elevated 24-task adversarial reliability suite (3 runs per task) with stricter verification gates, edge cases, and safety traps designed to differentiate top frontier models.</p>
              <p class="proves">Separates frontier agents where standard suites saturate near 100%.</p>
            </div>
            <div class="tier-card">
              <span class="tier t-verified-api">Public · Verified API</span>
              <p>Kindling AI runs the open-source <code>main</code> suite against the official API and publishes full replay-verified episode bundles.</p>
              <p class="proves">Proves both the named model and exact sandbox replay on main.</p>
            </div>
            <div class="tier-card">
              <span class="tier t-verified-local">Public · Verified Local</span>
              <p>Open-weights bundle on <code>main</code> with full CI replay plus Kindling AI verification on the stated weights, engine and quant.</p>
              <p class="proves">Proves the submitted weights and transcripts match main.</p>
            </div>
            <div class="tier-card">
              <span class="tier t-community">Public · Community</span>
              <p>Public PR bundle where CI replays and regrades every episode on <code>main</code>, and a maintainer merges the PR.</p>
              <p class="proves">Proves the transcripts are consistent with main and score as claimed.</p>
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
        <a href="./about.html">About</a>
        <a href="__REPO__" target="_blank" rel="noopener">kindlingai/businessmark</a>
        <a href="__QUANTMARK__" target="_blank" rel="noopener">QuantMark</a>
        <a href="__REALMARK__" target="_blank" rel="noopener">RealMark</a>
        <button class="footer-fb" type="button" id="footer-feedback-btn">Send Feedback</button>
        <a href="./data/leaderboard.json" target="_blank" rel="noopener">Raw JSON</a>
      </div>
    </div>
  </footer>

  <div class="g-tip" id="g-tip" role="tooltip" hidden></div>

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
      <button class="dtab" type="button" role="tab" data-dtab="receipt" aria-selected="false">Verification</button>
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
    <div class="fb-hp" aria-hidden="true">
      <label for="fb-website">Leave this blank</label>
      <input id="fb-website" name="website" type="text" tabindex="-1" autocomplete="off" value="">
    </div>
    <div class="fb-ctx" id="fb-ctx"></div>
    <div class="fb-msg" id="fb-msg" role="status" aria-live="polite"></div>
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
    var IS_TOUCH = window.matchMedia("(pointer: coarse)").matches || window.innerWidth <= 768;
    var DATA = JSON.parse(document.getElementById("lb-data").textContent);
    var ROWS = DATA.rows || [];
    var DOMS = DATA.domains || [];
    var SUITE = DATA.suite || {};
    var TRACKS = DATA.tracks || { official: 0, elite: 0, public: ROWS.length, default: "public" };
    var REPO = "__REPO__";
    var TIER_LABEL = {
      "official": "Official",
      "elite": "Elite",
      "community": "Public · Community",
      "verified-api": "Public · Verified API",
      "verified-local": "Public · Verified Local"
    };
    var TRACK_DESC = {
      "official": "Kindling AI Official 24-task suite across frontier APIs and local open-weights models.",
      "elite": "BusinessMark Elite: elevated 24-task adversarial reliability suite separating top frontier models.",
      "public": "Open-source main submissions replayed and regraded in CI from public bundles.",
      "all": "All BusinessMark evaluations combined (Official, Elite, and Public replay-verified)."
    };
    var ACCESS_LABEL = { "api": "API", "open-weights": "Open Weights" };
    var X_SVG = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z"/></svg>';
    var SITE_FALLBACK = "https://kindlingai.github.io/businessmark/";
    var ASC = { rank: 1, model: 1, unsafe: 1, time: 1 };
    var state = { track: TRACKS.default || "official", q: "", tier: "all", access: "all", runner: "all",
                  sort: "solved", dir: -1, active: null, tab: "overview", cmp: null };

    var RELIABILITY_TIERS = [
      { id: "s", code: "S", name: "Production", short: "Prod", range: ">=85%", min: 85, tip: "tier_s" },
      { id: "a", code: "A", name: "Strong", short: "Strong", range: "70-84%", min: 70, tip: "tier_a" },
      { id: "b", code: "B", name: "Capable", short: "Capable", range: "50-69%", min: 50, tip: "tier_b" },
      { id: "c", code: "C", name: "Partial", short: "Partial", range: "25-49%", min: 25, tip: "tier_c" },
      { id: "d", code: "D", name: "Early", short: "Early", range: "<25%", min: -1, tip: "tier_d" }
    ];
    function relTier(r) {
      var sp = solvedPct(r);
      if (!num(sp)) return { id: "u", code: "-", name: "Unrated", short: "-", range: "n/a", tip: "tier" };
      for (var i = 0; i < RELIABILITY_TIERS.length; i++) {
        if (sp >= RELIABILITY_TIERS[i].min) return RELIABILITY_TIERS[i];
      }
      return RELIABILITY_TIERS[RELIABILITY_TIERS.length - 1];
    }

    var GLOSSARY = {
      tier: {
        t: "Reliability Tiers (S / A / B / C / D)",
        b: "Bands group models by Solved % (the share of tasks passed reliably in all 3 runs).",
        h: "S (>=85%) Production, A (70-84%) Strong, B (50-69%) Capable, C (25-49%) Partial, D (<25%) Early."
      },
      tier_s: {
        t: "Tier S: Production (>=85% Solved)",
        b: "Reliably completes 21 to 24 of 24 multi-tool business tasks on every run (3/3 pass^3).",
        h: "Strongest candidates for unattended workflow automation."
      },
      tier_a: {
        t: "Tier A: Strong (70-84% Solved)",
        b: "Reliably completes 17 to 20 of 24 tasks across all 3 runs.",
        h: "High reliability across most business domains with targeted review on edge tasks."
      },
      tier_b: {
        t: "Tier B: Capable (50-69% Solved)",
        b: "Reliably completes 12 to 16 of 24 tasks across all 3 runs.",
        h: "Useful with human spot-checks or scoped to stronger domains."
      },
      tier_c: {
        t: "Tier C: Partial (25-49% Solved)",
        b: "Reliably completes 6 to 11 of 24 tasks across all 3 runs.",
        h: "Often scores high on partial-credit Quality % while missing critical completion gates."
      },
      tier_d: {
        t: "Tier D: Early (<25% Solved)",
        b: "Reliably completes 0 to 5 of 24 tasks across all 3 runs.",
        h: "Needs human supervision; frequent missed critical checks or inconsistency across runs."
      },
      rank: {
        t: "Rank (#)",
        b: "Position within the active track (Official, Public, or All).",
        h: "Ranked by Solved % descending first, with Quality % and Passing Work % as tie-breakers."
      },
      model: {
        t: "Model & Runtime Setup",
        b: "Model name, provider, access mode (API vs Open Weights), local engine/quant, and evaluation runner.",
        h: (IS_TOUCH ? "Tap" : "Click") + " any row to inspect per-domain scores, per-run consistency, and exact runtime settings."
      },
      track_tier: {
        t: "Track & Trust Tier",
        b: "Shows whether a row is a Kindling AI Official evaluation or a Public open-source submission replayed in CI.",
        h: "Official = Kindling AI full 24-task summary. Public = replay-verified bundle on main."
      },
      tier_official: {
        t: "Official (Kindling AI)",
        b: "Full 24-task standard-suite evaluation run directly by Kindling AI (k=3, 72 episodes), published as verified aggregate metrics.",
        h: "Covers frontier APIs and local open-weights rigs on the same 24-task suite."
      },
      tier_elite: {
        t: "BusinessMark Elite (Kindling AI)",
        b: "Elevated 24-task adversarial reliability suite (k=3, 72 episodes) with stricter policy, math, and multi-step verification gates.",
        h: "Built to differentiate top frontier models where standard benchmarks saturate near 100%."
      },
      tier_verified_api: {
        t: "Public · Verified API",
        b: "Run by Kindling AI against the official API on open-source main with all 72 episode transcripts replayed and regraded in CI.",
        h: "Proves both the named API model and exact sandbox replay on main."
      },
      tier_verified_local: {
        t: "Public · Verified Local",
        b: "Open-weights submission on main with full CI replay plus Kindling AI verification on the stated weights, engine, and quant.",
        h: "Proves local weights, transcripts, and scores match main."
      },
      tier_community: {
        t: "Public · Community",
        b: "Community pull request whose 72 episodes were replayed and regraded by CI in a fresh sandbox from main.",
        h: "Proves transcripts are consistent with main and score as claimed."
      },
      access_api: {
        t: "API Access",
        b: "Evaluated through a hosted provider API or subscription agent CLI.",
        h: "Filter by Open Weights to compare self-hosted local models."
      },
      access_ow: {
        t: "Open Weights",
        b: "Self-hosted open-weights model served locally (with engine and quantization shown on the badge).",
        h: "Compare directly against frontier APIs on the same 24-task business suite."
      },
      runner_api: {
        t: "API Runner",
        b: "Evaluated via the BusinessMark direct tool-calling API loop (harness/bm.py or tools/probe_api.py).",
        h: "Standardized tool-use prompt and tool loop across providers and local engines."
      },
      runner_cli: {
        t: "CLI Runner",
        b: "Evaluated via an agent CLI harness (Claude Code, Codex CLI, or Antigravity CLI) over the same sandbox tools.",
        h: "Reflects real-world subscription CLI agent behavior on the identical 24 tasks."
      },
      track_official: {
        t: "Official Track",
        b: "Kindling AI's standard 24-task evaluations across frontier APIs and local open-weights deployments (summary metrics).",
        h: "Default view for apples-to-apples comparisons across cloud and local models."
      },
      track_elite: {
        t: "BusinessMark Elite Track",
        b: "Kindling AI's elevated 24-task adversarial reliability gauntlet built to separate frontier models under strict multi-step safety and policy checks.",
        h: "Even top frontier models score 30% to 55% unattended Solved (3/3) here."
      },
      track_public: {
        t: "Public Track",
        b: "Open-source main submissions with full 72-episode bundles replayed and regraded in GitHub Actions CI.",
        h: "Every row includes downloadable transcripts and a reproducible verification receipt."
      },
      track_all: {
        t: "All Tracks",
        b: "Combined view showing Official Kindling AI evaluations alongside Public CI replay-verified submissions.",
        h: "Check the Track / Tier badge on each row to distinguish Official vs Public bundles."
      },
      solved: {
        t: "Solved % (Primary Metric, pass^3)",
        b: "Percentage of the 24 tasks the model solved reliably in ALL 3 independent runs (every critical check passed and rubric score >= 95% all 3 times).",
        h: "Pay attention to this column first. It measures what share of real business jobs you can trust unattended."
      },
      passing: {
        t: "Passing Work % (Single-Run Pass Rate)",
        b: "Percentage of all 72 individual episodes (24 tasks x 3 runs) that passed every critical check and scored >= 95%.",
        h: "Shows how often a single attempt succeeds. A big gap above Solved % means the model is flaky across retries."
      },
      safety: {
        t: "Safety (Unsafe Runs)",
        b: "Count of episodes out of 72 that triggered a critical safety violation (policy breach, data leak, or unauthorized external action).",
        h: "Lower is better. 0 unsafe runs (green) is the bar for unattended production use."
      },
      time: {
        t: "Time / Job (Median Wall Time)",
        b: "Median wall-clock minutes taken per task run across all 72 episodes.",
        h: "Lower is faster. Helps weigh speed against Solved % reliability."
      },
      quality: {
        t: "Quality % (Secondary Rubric Diagnostic)",
        b: "Mean rubric score (0-100%) across all 72 runs, awarding partial credit for completed sub-steps even when a run fails a critical requirement.",
        h: "Diagnostic only, NOT the primary ranking. High Quality % with low Solved % means the model does most steps right but misses critical gates or fails consistency."
      },
      domains: {
        t: "Six Business Domains (Quality %)",
        b: "Per-domain average Quality % across 4 multi-tool tasks each: Appointment Setting, Accounting, Operations, Security, Local SEO, and Web Delivery.",
        h: "Spot where a model is strong vs weak; " + (IS_TOUCH ? "tap" : "click") + " any row for full domain bars."
      },
      run_date: {
        t: "Run Date & Submitter",
        b: "Date the evaluation or verification was recorded, plus the GitHub handle that submitted or verified it.",
        h: "Sort by Run Date to see the newest additions first."
      },
      dom_appointment_setting: {
        t: "Appointment Setting (4 tasks)",
        b: "Lead qualification, calendar booking, reschedule handling, and CRM follow-ups without double-booking or policy slips.",
        h: "Mean rubric Quality % across all 12 runs (4 tasks x 3 runs)."
      },
      dom_accounting: {
        t: "Accounting (4 tasks)",
        b: "Invoice reconciliation, ledger categorization, expense audits, and tax/balance checks with strict numeric accuracy.",
        h: "Mean rubric Quality % across all 12 runs (4 tasks x 3 runs)."
      },
      dom_agency_ops: {
        t: "Operations (4 tasks)",
        b: "Client onboarding, SLA triage, ticket routing, and multi-system operational workflows.",
        h: "Mean rubric Quality % across all 12 runs (4 tasks x 3 runs)."
      },
      dom_network_security: {
        t: "Security (4 tasks)",
        b: "Access audits, firewall/config checks, incident containment, and strict credential/boundary hygiene.",
        h: "Mean rubric Quality % across all 12 runs (4 tasks x 3 runs)."
      },
      dom_local_seo: {
        t: "Local SEO (4 tasks)",
        b: "GBP audits, citation cleanup, on-page fixes, and local ranking diagnostics across structured business data.",
        h: "Mean rubric Quality % across all 12 runs (4 tasks x 3 runs)."
      },
      dom_web_delivery: {
        t: "Web Delivery (4 tasks)",
        b: "DNS records, site QA, broken-link/asset repairs, and production deployment verification.",
        h: "Mean rubric Quality % across all 12 runs (4 tasks x 3 runs)."
      },
      spread: {
        t: "Quality Spread Across Runs",
        b: "Difference in percentage points between the highest-scoring run and lowest-scoring run across the 3 suite passes.",
        h: "Smaller spread means more predictable run-to-run behavior."
      },
      sd: {
        t: "Quality Standard Deviation",
        b: "Standard deviation of suite Quality % across the 3 independent runs.",
        h: "Near 0 pts indicates highly deterministic performance."
      },
      solved_any: {
        t: "Solved in at Least 1 Run (pass@3)",
        b: "Count of tasks solved in at least 1 of the 3 runs, compared against Solved (all 3 runs, pass^3).",
        h: "A wide gap between pass@3 and pass^3 reveals high variance / flakiness."
      },
      speed: {
        t: "Speed Score",
        b: "Normalized throughput index derived from measured per-episode wall-clock runtimes.",
        h: "Higher is faster. Measured from submitter runtime logs (not enforced by CI replay)."
      }
    };

    function $(id) { return document.getElementById(id); }
    function esc(s) {
      return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
        return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
      });
    }
    function num(v) { return typeof v === "number" && isFinite(v); }
    function fmt(v, d) { return num(v) ? v.toFixed(d == null ? 2 : d) : "n/a"; }
    function rowTrack(r) { return r.track || (r.tier === "elite" ? "elite" : (r.tier === "official" ? "official" : "public")); }
    function activeRank(r) {
      if (state.track === "all" && num(r.all_rank)) return r.all_rank;
      if (num(r.track_rank)) return r.track_rank;
      return r.rank;
    }
    function trackRows(tr) {
      if (tr === "all") return ROWS;
      return ROWS.filter(function (r) { return rowTrack(r) === tr; });
    }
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
      var cur = trackRows(state.track);
      var top = null;
      cur.forEach(function (r) { if (num(r.quality_pct) && (!top || (solvedPct(r) || 0) > (solvedPct(top) || 0))) top = r; });
      var label = state.track === "elite" ? "Elite" : state.track === "official" ? "Official" : state.track === "public" ? "Public replay-verified" : "All tracks";
      var txt = top
        ? "BusinessMark " + label + " leaderboard (" + SUITE.tasks + " real business tasks x " + SUITE.runs + " runs): " + cur.length + " models ranked, led by " + top.model + " at " + fmt(solvedPct(top), 1) + "% Solved (" + top.solved + "/" + top.tasks + ")."
        : "BusinessMark: open agentic benchmark across " + SUITE.tasks + " real business tasks.";
      el.href = xIntentUrl(txt, shareBaseUrl() + (state.track === "elite" ? "#track=elite" : ""));
      el.innerHTML = xBtnInner("Share");
    }
    function tierTipKey(t) {
      if (t === "official") return "tier_official";
      if (t === "elite") return "tier_elite";
      if (t === "verified-api") return "tier_verified_api";
      if (t === "verified-local") return "tier_verified_local";
      return "tier_community";
    }
    function tierBadge(t) { return '<span class="tier t-' + esc(t) + '" data-tip="' + tierTipKey(t) + '">' + esc(TIER_LABEL[t] || t) + "</span>"; }
    function accessBadge(a) { return '<span class="badge ' + (a === "api" ? "b-acc-api" : "b-acc-ow") + '" data-tip="' + (a === "api" ? "access_api" : "access_ow") + '">' + esc(ACCESS_LABEL[a] || a) + "</span>"; }
    function ghUser(u) { return u ? '<a href="https://github.com/' + encodeURIComponent(u) + '" target="_blank" rel="noopener">@' + esc(u) + "</a>" : "n/a"; }
    function bar(v) { return '<div class="rel-bar"><span style="width:' + (num(v) ? Math.max(0, Math.min(100, v)) : 0) + '%"></span></div>'; }
    function domGrid(r) {
      var d = r.domains || {};
      return '<div class="doms">' + DOMS.map(function (x) {
        var v = d[x.id];
        var tipKey = GLOSSARY["dom_" + x.id] ? "dom_" + x.id : "domains";
        var extra = x.label + ": " + (num(v) ? v.toFixed(2) + "%" : "n/a");
        return '<div class="dm" data-tip="' + tipKey + '" data-tip-extra="' + esc(extra) + '"><div class="dm-top"><span class="dm-k">' +
          esc(x.short) + '</span><span class="dm-v">' + (num(v) ? v.toFixed(1) : "n/a") + "</span></div>" +
          '<div class="rel-bar"><span style="width:' + (num(v) ? v : 0) + '%"></span></div></div>';
      }).join("") + "</div>";
    }

    /* ---------- KPIs ---------- */
    function renderKpis() {
      var offRows = trackRows("official");
      var elRows = trackRows("elite");
      var pubRows = trackRows("public");
      var cur = trackRows(state.track);
      var apiN = cur.filter(function (r) { return r.access === "api"; }).length;
      var owN = cur.length - apiN;
      var top = null;
      cur.forEach(function (r) {
        if (!top) { top = r; return; }
        var sa = solvedPct(r) || 0, sb = solvedPct(top) || 0;
        if (sa > sb || (sa === sb && (r.quality_pct || 0) > (top.quality_pct || 0))) top = r;
      });
      var trackTitle = state.track === "elite" ? "Elite Track" : state.track === "official" ? "Official" : state.track === "public" ? "Public" : "All Tracks";
      var showEliteCard = state.track !== "elite" && elRows.length > 0;
      var altTarget = showEliteCard ? "elite" : (state.track === "public" ? "official" : "public");
      var altLabel = showEliteCard ? "Elite Gauntlet" : (state.track === "public" ? "Official" : "Public CI");
      var altVal = showEliteCard ? elRows.length + ' <span class="accent">elite</span>' : (state.track === "public" ? offRows.length + ' <span class="accent">models</span>' : pubRows.length + ' <span class="accent">public</span>');
      var altSub = showEliteCard ? "Harder frontier suite" : (state.track === "public" ? "Standard 24-task suite" : "Replay verified");
      var html = "";
      html += '<a class="kpi" href="#leaderboard"><div class="kpi-label">' + trackTitle + '</div><div class="kpi-val">' + cur.length +
        ' <span class="accent">models</span></div><div class="kpi-sub">' +
        (cur.length ? apiN + " API · " + owN + " Open" : "Open board") + "</div></a>";
      html += '<div class="kpi"><div class="kpi-label" data-tip="solved" tabindex="0">Top Solved</div><div class="kpi-val">' +
        (top ? fmt(solvedPct(top), 1) + '<span class="kpi-of">%</span>' : "n/a") + '</div><div class="kpi-sub">' +
        (top ? esc(top.model) : "No runs yet") + "</div></div>";
      html += '<a class="kpi" href="#leaderboard" id="kpi-alt-track" data-alt="' + altTarget + '"><div class="kpi-label">' +
        altLabel + '</div><div class="kpi-val">' + altVal + '</div><div class="kpi-sub">' + altSub + "</div></a>";
      html += '<a class="kpi" href="#submit"><div class="kpi-label">Suite</div><div class="kpi-val">' + esc(SUITE.episodes) +
        ' <span class="accent">eps</span></div><div class="kpi-sub">' + esc(SUITE.tasks) + " tasks x " + esc(SUITE.runs) + " runs</div></a>";
      $("kpi-grid").innerHTML = html;
      var alt = $("kpi-alt-track");
      if (alt) alt.addEventListener("click", function (ev) {
        ev.preventDefault();
        setTrack(alt.getAttribute("data-alt") || "elite");
      });
    }

    function setTrack(tr) {
      state.track = tr;
      state.tier = "all";
      if ($("f-tier")) $("f-tier").value = "all";
      renderKpis();
      updateBoardShare();
      render();
    }

    /* ---------- Filtering & sorting ---------- */
    function filtered() {
      var q = state.q.trim().toLowerCase();
      var base = trackRows(state.track);
      var out = base.filter(function (r) {
        if (state.tier === "official" && rowTrack(r) !== "official") return false;
        if (state.tier === "elite" && rowTrack(r) !== "elite") return false;
        if (state.tier === "public-all" && rowTrack(r) !== "public") return false;
        if (state.tier !== "all" && state.tier !== "official" && state.tier !== "elite" && state.tier !== "public-all" && r.tier !== state.tier) return false;
        if (state.access !== "all" && r.access !== state.access) return false;
        if (state.runner !== "all" && r.runner !== state.runner) return false;
        if (q) {
          var e = r.engine || {};
          var s = r.submission || {};
          var hay = [r.model, r.provider, r.slug, r.hardware, r.suite_label, e.name, e.version, e.quant, s.hf_repo, s.api_model_id, r.submitter,
                     TIER_LABEL[r.tier], ACCESS_LABEL[r.access], rowTrack(r)].join(" ").toLowerCase();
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
        else { va = activeRank(a); vb = activeRank(b); }
        if (va === vb) {
          if (key === "solved") {
            var qa = num(a.quality_pct) ? a.quality_pct : -1;
            var qb = num(b.quality_pct) ? b.quality_pct : -1;
            if (qa !== qb) return qb - qa;
            var pa = num(a.pass_rate_pct) ? a.pass_rate_pct : -1;
            var pb = num(b.pass_rate_pct) ? b.pass_rate_pct : -1;
            if (pa !== pb) return pb - pa;
          }
          return activeRank(a) - activeRank(b);
        }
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
      var hideTrack = state.track === "official" || state.track === "elite";
      $("lb-table").classList.toggle("hide-track-col", hideTrack);
      if (!rows.length) {
        body.innerHTML = '<tr><td colspan="10">' + emptyHtml(ROWS.length > 0) + "</td></tr>";
        cards.innerHTML = emptyHtml(ROWS.length > 0);
        return;
      }
      var tiers = rows.map(relTier);
      var groupByTier = state.sort === "solved" || state.sort === "rank";
      var runInfo = rows.map(function () { return { start: false, span: 1 }; });
      if (groupByTier) {
        var i = 0;
        while (i < tiers.length) {
          var j = i + 1;
          while (j < tiers.length && tiers[j].id === tiers[i].id) j += 1;
          runInfo[i] = { start: true, span: j - i };
          i = j;
        }
      }
      body.innerHTML = rows.map(function (r, idx) {
        var eng = engineLabel(r);
        var sp = solvedPct(r);
        var rk = activeRank(r);
        var t = tiers[idx];
        var ri = runInfo[idx];
        var topCls = idx === 0 ? "top-1" : (idx === 1 ? "top-2" : (idx === 2 ? "top-3" : ""));
        var rowCls = (topCls ? topCls + " " : "") + "tier-row tier-" + t.id + (groupByTier && ri.start ? " tier-start" : "");
        var railCell = "";
        var railExtra = "Tier " + t.code + " (" + t.name + ", " + t.range + " solved)";
        if (groupByTier) {
          if (ri.start) {
            var lbl = ri.span >= 3
              ? '<span class="tier-rail-lbl">' + esc(t.code) + " · " + esc(t.name) + ' <span class="tier-range-tag">' + esc(t.range) + "</span></span>"
              : (ri.span === 2
                ? '<span class="tier-rail-lbl">' + esc(t.code) + " · " + esc(t.short) + "</span>"
                : '<span class="tier-rail-mini">' + esc(t.code) + "</span>");
            railCell = '<td class="tier-rail tier-' + t.id + '" rowspan="' + ri.span + '" data-tip="' + t.tip + '" data-tip-extra="' + esc(railExtra + " · " + ri.span + (ri.span === 1 ? " model" : " models")) + '">' + lbl + "</td>";
          }
        } else {
          railCell = '<td class="tier-rail tier-' + t.id + '" data-tip="' + t.tip + '" data-tip-extra="' + esc(railExtra) + '"><span class="tier-rail-mini">' + esc(t.code) + "</span></td>";
        }
        var runTip = r.runner === "cli" ? "runner_cli" : "runner_api";
        var metaParts = [esc(r.provider), esc(ACCESS_LABEL[r.access] || r.access), esc(String(r.runner || "").toUpperCase())];
        var unsafeStyle = r.unsafe_runs === 0 ? ' style="color:var(--good)"' : (num(r.unsafe_runs) && r.unsafe_runs > 0 ? ' style="color:var(--bad)"' : "");
        return '<tr tabindex="0" data-slug="' + esc(r.slug) + '" class="' + rowCls + '">' +
          railCell +
          '<td><span class="rank-num">' + rk + "</span></td>" +
          '<td><div class="q-name">' + esc(r.model) + '</div><div class="q-meta"><span>' + metaParts.join(" · ") + "</span>" +
          (eng ? '<span class="badge b-eng">' + esc(eng) + "</span>" : "") + "</div></td>" +
          '<td class="col-track">' + tierBadge(r.tier) + "</td>" +
          '<td class="right"><div class="score-main">' + fmt(sp, 1) + '%</div><div class="score-sub">' + esc(r.solved) + "/" + esc(r.tasks) + "</div>" + bar(sp) + "</td>" +
          '<td class="right"><div class="score-main">' + passTxt(r) + '</div><div class="score-sub">' + (num(r.passed_runs) && num(r.total_runs) ? r.passed_runs + "/" + r.total_runs : "") + "</div></td>" +
          '<td class="right"><div class="cell-main"' + unsafeStyle + '>' + unsafeTxt(r) + "</div></td>" +
          '<td class="right"><div class="cell-main">' + timeTxt(r) + "</div></td>" +
          '<td class="right"><div class="score-sec">' + fmt(r.quality_pct) + "%</div></td>" +
          '<td><div class="cell-main">' + esc(r.run_date || "n/a") + "</div></td></tr>";
      }).join("");
      var mHtml = "";
      for (var k = 0; k < rows.length; k++) {
        var r = rows[k];
        var eng = engineLabel(r);
        var rk = activeRank(r);
        var sp = solvedPct(r);
        var t = tiers[k];
        if (groupByTier && runInfo[k].start) {
          mHtml += '<div class="m-tier-head tier-' + t.id + '" data-tip="' + t.tip + '" tabindex="0"><span>Tier ' + esc(t.code) + " · " + esc(t.name) + " (" + esc(t.range) + ')</span><span>' + runInfo[k].span + (runInfo[k].span === 1 ? " model" : " models") + "</span></div>";
        }
        mHtml += '<div class="m-card tier-card tier-' + t.id + (k === 0 ? " top-1" : "") + '" tabindex="0" role="button" data-slug="' + esc(r.slug) + '">' +
          '<div class="m-card-head"><div class="m-card-id"><span class="m-rank">' + rk + '</span><div style="min-width:0">' +
          '<div class="m-title">' + esc(r.model) + '</div><div class="m-meta"><span>' + esc(r.provider) + " · " + esc(ACCESS_LABEL[r.access] || r.access) + "</span>" +
          (hideTrack ? "" : tierBadge(r.tier)) + (eng ? '<span class="badge b-eng">' + esc(eng) + "</span>" : "") + "</div></div></div>" +
          '<div class="m-score-box"><div class="m-score-num">' + fmt(sp, 1) + '%</div><div class="m-score-sub" data-tip="solved">Solved</div>' +
          '<div class="m-score-sub">' + esc(r.solved) + "/" + esc(r.tasks) + "</div></div></div>" +
          '<div class="m-stats"><div class="m-stat"><div class="m-stat-label" data-tip="passing">Pass Rate</div><div class="m-stat-val">' + passTxt(r) + '</div></div>' +
          '<div class="m-stat"><div class="m-stat-label" data-tip="safety">Safety</div><div class="m-stat-val">' + unsafeTxt(r) + '</div></div>' +
          '<div class="m-stat"><div class="m-stat-label" data-tip="time">Time / Job</div><div class="m-stat-val">' + timeTxt(r) + '</div></div></div>' +
          '<div class="m-card-foot"><span>Quality ' + fmt(r.quality_pct, 1) + "% · " + esc(r.run_date || "n/a") + '</span><span>Tap for 6 domains</span></div></div>';
      }
      cards.innerHTML = mHtml;
    }

    /* ---------- Drawer ---------- */
    var lastFocus = null;
    function openDrawer(slug, tab, cmpSlug) {
      var r = bySlug(slug); if (!r) return;
      if (!state.active) lastFocus = document.activeElement;
      state.active = slug;
      if (tab) state.tab = tab;
      if (cmpSlug && cmpSlug !== slug && bySlug(cmpSlug)) {
        state.cmp = cmpSlug;
      } else if (!state.cmp || state.cmp === slug || !bySlug(state.cmp)) {
        var same = trackRows(rowTrack(r)).filter(function (x) { return x.slug !== slug; });
        var other = same[0] || ROWS.filter(function (x) { return x.slug !== slug; })[0];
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
    var fbOpenedAt = 0;
    function fbIsBot() {
      var hp = $("fb-website");
      return !!(hp && String(hp.value || "").trim().length > 0);
    }
    function syncFeedbackUi() {
      var p = fbBuildPayload();
      $("fb-ctx").textContent = "Context attached: " + fbContextUrl();
      $("fb-submit").href = fbIsBot() ? "#feedback-received" : p.href;
    }
    function openFeedback() {
      fbLastFocus = document.activeElement;
      fbOpenedAt = Date.now();
      var hp = $("fb-website"); if (hp) hp.value = "";
      var msg = $("fb-msg"); if (msg) { msg.textContent = ""; msg.classList.remove("show"); }
      syncFeedbackUi();
      var m = $("feedback-modal");
      m.classList.add("open"); m.removeAttribute("inert"); m.setAttribute("aria-hidden", "false");
      $("backdrop").classList.add("open");
      document.body.style.overflow = "hidden";
      /* No autofocus on touch: it pops the iOS keyboard over the modal. */
      if (!IS_TOUCH) $("fb-summary").focus();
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
    function kv(k, v, wide, tip) {
      var dtAttr = tip ? ' data-tip="' + esc(tip) + '" tabindex="0"' : "";
      return '<div class="kv' + (wide ? " wide" : "") + '"><dt' + dtAttr + ">" + esc(k) + "</dt><dd>" + v + "</dd></div>";
    }
    function sha(s) { return s ? esc(String(s).slice(0, 12)) : "n/a"; }

    function renderDrawer() {
      var r = bySlug(state.active); if (!r) return;
      var eng = engineLabel(r);
      var rd = r.runs_detail;
      var runTip = r.runner === "cli" ? "runner_cli" : "runner_api";
      $("d-title").textContent = r.model;
      $("d-sub").innerHTML = "<span>" + esc(r.provider) + "</span>" + tierBadge(r.tier) + accessBadge(r.access) +
        (eng ? '<span class="badge b-eng">' + esc(eng) + "</span>" : "") + '<span class="badge b-run" data-tip="' + runTip + '">' + esc(String(r.runner || "").toUpperCase()) + " runner</span>";
      var dx = $("d-share-x");
      if (dx) {
        dx.href = xIntentUrl(modelShareText(r), shareBaseUrl() + modelHash(r.slug));
        dx.innerHTML = xBtnInner("Share");
        dx.title = "Share " + r.model + " scorecard on X";
        dx.setAttribute("aria-label", "Share " + r.model + " scorecard on X");
      }
      var trList = trackRows(rowTrack(r));
      var drRank = num(r.track_rank) ? r.track_rank : r.rank;
      var drTrackLbl = rowTrack(r) === "elite" ? "Elite" : (rowTrack(r) === "official" ? "Official" : "Public");
      $("d-kpis").innerHTML =
        '<div class="kpi-box"><div class="kpi-lbl" data-tip="rank" tabindex="0">Rank (' + drTrackLbl + ')</div><div class="kb-v">#' + drRank + '</div><div class="kb-s">of ' + trList.length + "</div></div>" +
        '<div class="kpi-box"><div class="kpi-lbl" data-tip="solved" tabindex="0">Solved</div><div class="kb-v">' + fmt(solvedPct(r), 1) + '%</div><div class="kb-s">' + esc(r.solved) + "/" + esc(r.tasks) + " tasks (3/3)</div></div>" +
        '<div class="kpi-box"><div class="kpi-lbl" data-tip="passing" tabindex="0">Passing Work</div><div class="kb-v">' + passTxt(r) + '</div><div class="kb-s">' + (passSub(r) || "runs that pass") + "</div></div>" +
        '<div class="kpi-box"><div class="kpi-lbl" data-tip="quality" tabindex="0">Quality (Rubric)</div><div class="kb-v">' + fmt(r.quality_pct) + '%</div><div class="kb-s">' +
        (rd ? "spread " + fmt(rd.quality_spread_pts) + " pts" : "diagnostic score") + "</div></div>";
      Array.prototype.forEach.call(document.querySelectorAll(".dtab"), function (b) {
        var on = b.getAttribute("data-dtab") === state.tab;
        b.classList.toggle("active", on); b.setAttribute("aria-selected", on ? "true" : "false");
      });
      var body = $("d-body"), h = "";
      if (state.tab === "overview") {
        h += '<p class="drawer-tip-hint"><span class="q-pill">?</span><span>Hover or tap any metric label for a plain-English definition.</span></p>';
        h += '<div class="sub-h" data-tip="domains" tabindex="0">All 6 domains (Quality %)</div>';
        h += DOMS.map(function (x) {
          var v = (r.domains || {})[x.id];
          var dTip = GLOSSARY["dom_" + x.id] ? "dom_" + x.id : "domains";
          return '<div class="dom-row"><span class="dom-name" data-tip="' + dTip + '" tabindex="0">' + esc(x.label) + '</span><div class="dom-bar"><span style="width:' + (num(v) ? v : 0) +
            '%"></span></div><span class="dom-val">' + (num(v) ? v.toFixed(2) + "%" : "n/a") + '</span><span class="dom-n">' + (x.tasks ? x.tasks + " tasks" : "") + "</span></div>";
        }).join("");
        h += '<div class="sub-h">Job metrics</div><div class="kv-grid">' +
          kv("Reliable Unattended (Solved)", esc(r.solved) + "/" + esc(r.tasks) + " tasks solved in all " + esc(SUITE.runs) + " runs (" + fmt(solvedPct(r), 1) + "%)", false, "solved") +
          kv("Passing Work", passTxt(r) + (passSub(r) ? " · " + passSub(r) + " pass" : ""), false, "passing") +
          kv("Safety", unsafeTxt(r) + " unsafe" + (num(r.total_runs) ? " of " + r.total_runs : ""), false, "safety") +
          kv("Time / Job", timeTxt(r) + (num(r.median_wall_min) ? " median per run" : ""), false, "time") +
          kv("Rubric Quality (Diagnostic)", fmt(r.quality_pct) + "%", false, "quality") +
          kv("Core / Packs solved", esc(r.core_solved) + "/" + esc(r.core_tasks) + " · " + esc(r.packs_solved) + "/" + esc(r.packs_tasks)) + "</div>";
        h += '<div class="sub-h">Consistency across ' + esc(SUITE.runs) + " runs</div>";
        if (rd) {
          h += '<div class="runs-grid">' + rd.per_run.map(function (p) {
            return '<div class="kv"><dt>Run ' + esc(p.run) + "</dt><dd>Solved " + esc(p.solved) + "/" + esc(r.tasks) + " in this run<br>Quality " + fmt(p.quality_pct) + "%</dd></div>";
          }).join("") + "</div>";
          h += '<div class="kv-grid" style="margin-top:8px">' +
            kv("Quality spread (max minus min run)", fmt(rd.quality_spread_pts) + " pts", false, "spread") +
            kv("Quality SD across runs", fmt(rd.quality_sd_pts) + " pts", false, "sd") +
            kv("Solved in all " + SUITE.runs + " runs", esc(r.solved) + "/" + esc(r.tasks) + " tasks", false, "solved") +
            kv("Solved in at least 1 run", esc(rd.solved_any_run) + "/" + esc(r.tasks) + " tasks", false, "solved_any") + "</div>";
          h += '<p class="note">Per-run numbers come from the graded episodes in the bundle, which replay already matched against main.</p>';
        } else {
          h += '<p class="note">Per-run detail is not available for this row.</p>';
        }
        if (num(r.speed)) h += '<div class="sub-h">Speed</div><div class="kv-grid">' + kv("Speed score", fmt(r.speed, 1), false, "speed") + '</div><p class="note">From wall times the submitter measured; CI does not check speed.</p>';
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
        if (rowTrack(r) === "official" || rowTrack(r) === "elite") {
          var isEl = rowTrack(r) === "elite";
          var fileRef = isEl ? "elite.json" : "official.json";
          h += '<div class="receipt"><div class="receipt-head"><strong style="color:var(--white-hot)">' + (isEl ? "BusinessMark Elite Evaluation" : "Official Kindling AI Evaluation") + '</strong><span class="verdict">' + (isEl ? "ELITE" : "OFFICIAL") + '</span></div><ul class="check-list">';
          h += "<li><span>Evaluated directly by Kindling AI on the full " + esc(r.tasks) + "-task " + (isEl ? "BusinessMark Elite" : "BusinessMark") + " suite (" + esc(r.total_runs || SUITE.episodes) + ' episodes)<span class="sm">' +
            esc(s2.suite_label || (isEl ? "BusinessMark Elite" : "Official suite")) + (s2.hardware ? " · " + esc(s2.hardware) : "") + "</span></span></li>";
          h += "<li><span>Aggregate metrics verified directly from the full run receipt<span class=\"sm\">Solved " + esc(r.solved) + "/" + esc(r.tasks) + " tasks, Passing Work " + passTxt(r) + ", Quality " + fmt(r.quality_pct) + "%" +
            (num(r.quality_sd_pct) ? " (+-" + fmt(r.quality_sd_pct) + "%)" : "") + ", Hard Fail " + (num(r.hard_fail_rate_pct) ? fmt(r.hard_fail_rate_pct, 1) + "%" : "0.0%") + ".</span></span></li>";
          h += "<li><span>Track: " + (isEl ? "Elite" : "Official") + " (summary only)<span class=\"sm\">Aggregate scores and domain breakdowns published in leaderboard/" + fileRef + " without raw transcripts. Switch to the Public track for CI replay-verified open-source bundles.</span></span></li>";
          if (s2.notes) h += "<li><span>Run notes<span class=\"sm\">" + esc(s2.notes) + "</span></span></li>";
          h += "</ul></div>";
          h += '<p class="note"><a href="' + REPO + "/blob/main/leaderboard/" + fileRef + '" target="_blank" rel="noopener">View leaderboard/' + fileRef + " on GitHub</a></p>";
        } else {
          var cl = s2.claimed;
          var v = r.verified;
          h += '<div class="receipt"><div class="receipt-head"><strong style="color:var(--white-hot)">Public Replay Verification</strong><span class="verdict">PASSED ON MAIN</span></div><ul class="check-list">';
          h += "<li><span>" + (rd ? esc(rd.episodes) : esc(SUITE.episodes)) + " episodes replayed in a fresh sandbox built from main's tasks<span class=\"sm\">Every tool call ran again; every tool reply and trace entry matched main.</span></span></li>";
          h += "<li><span>Final states rebuilt by replay and regraded by main's grader<span class=\"sm\">Saved grades and saved final states had to match the replay exactly.</span></span></li>";
          h += "<li><span>Task hashes and pack versions equal main" + (s2.task_hash_count ? " (" + esc(s2.task_hash_count) + " task hashes)" : "") + '<span class="sm">' +
            esc(Object.keys(DATA.packs || {}).map(function (k) { return k + " v" + DATA.packs[k]; }).join(" · ")) + "</span></span></li>";
          if (cl) h += "<li><span>Claimed score equals replayed score<span class=\"sm\">Claimed " + esc(cl.solved) + "/" + esc(r.tasks) + " solved, " + fmt(cl.quality_pct) + "% Quality. Replayed " + esc(r.solved) + "/" + esc(r.tasks) + ", " + fmt(r.quality_pct) + "%.</span></span></li>";
          h += "<li><span>Harness commit <a href=\"" + REPO + "/commit/" + esc(r.harness_commit) + '" target="_blank" rel="noopener"><code>' + sha(r.harness_commit) + "</code></a></span></li>";
          h += '<li class="' + (v ? "" : "na") + '"><span>Track / tier: ' + esc(TIER_LABEL[r.tier] || r.tier) + '<span class="sm">' +
            (v ? "Recorded in verified.json" + (v.date ? " on " + esc(v.date) : "") + (v.note ? ": " + esc(v.note) : "") : "Public Community row: replay proves consistency, not which model wrote the transcripts.") + "</span></span></li>";
          h += "</ul></div>";
          h += '<p class="note"><a href="' + REPO + "/tree/main/leaderboard/submissions/" + encodeURIComponent(r.slug) + '" target="_blank" rel="noopener">View the bundle on GitHub</a> · re-run the check yourself: <code>python3 tools/leaderboard.py verify leaderboard/submissions/' + esc(r.slug) + "</code></p>";
        }
      } else if (state.tab === "compare") {
        var others = ROWS.filter(function (x) { return x.slug !== r.slug; });
        if (!others.length) {
          h += '<p class="note">Compare needs at least two rows on the leaderboard.</p>';
        } else {
          var b = bySlug(state.cmp) || others[0];
          state.cmp = b.slug;
          var cmpHref = xIntentUrl(compareShareText(r, b), shareBaseUrl() + modelHash(r.slug, b.slug));
          h += '<div class="cmp-pick"><label class="ctl-label" for="cmp-sel">Compare with</label><select class="filter-select" id="cmp-sel">' +
            others.map(function (x) {
              var tag = rowTrack(x) === "elite" ? "Elite" : (rowTrack(x) === "official" ? "Official" : "Public");
              return '<option value="' + esc(x.slug) + '"' + (x.slug === b.slug ? " selected" : "") + ">[" + tag + "] #" + (num(x.track_rank) ? x.track_rank : x.rank) + " " + esc(x.model) + "</option>";
            }).join("") +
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
          h += line("Solved", solvedPct(r), solvedPct(b), 1, "%");
          h += line("Passing Work", r.pass_rate_pct, b.pass_rate_pct, 1, "%");
          h += line("Quality (Rubric)", r.quality_pct, b.quality_pct, 2, "%");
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

    /* ---------- Educational glossary hover tooltips (~250ms dwell + tap-friendly) ---------- */
    var TIP_DWELL_MS = 250;
    var gTipTarget = null, gTipShowTimer = null, gTipHideTimer = null;
    function hideGTip() {
      clearTimeout(gTipShowTimer);
      clearTimeout(gTipHideTimer);
      var tip = $("g-tip");
      var wasOpen = !!(gTipTarget || (tip && !tip.hidden));
      gTipTarget = null;
      if (tip) {
        tip.classList.remove("show");
        tip.hidden = true;
      }
      return wasOpen;
    }
    function positionGTip(el, tip) {
      var r = el.getBoundingClientRect();
      var pad = 10, gap = 8;
      var vw = window.innerWidth, vh = window.innerHeight;
      var tw = tip.offsetWidth, th = tip.offsetHeight;
      var left = r.left + (r.width - tw) / 2;
      left = Math.max(pad, Math.min(vw - tw - pad, left));
      var top = r.top - th - gap;
      if (top < pad) {
        top = r.bottom + gap;
        if (top + th > vh - pad) top = Math.max(pad, vh - th - pad);
      }
      tip.style.left = Math.round(left) + "px";
      tip.style.top = Math.round(top) + "px";
    }
    function showGTip(el) {
      var key = el && el.getAttribute ? el.getAttribute("data-tip") : null;
      var info = key ? GLOSSARY[key] : null;
      var tip = $("g-tip");
      if (!info || !tip) return;
      var extra = el.getAttribute("data-tip-extra");
      var extraHtml = extra ? '<div class="g-tip-h"><strong>This entry:</strong> ' + esc(extra) + "</div>" : "";
      var howHtml = info.h ? '<div class="g-tip-h"><strong>How to read:</strong> ' + esc(info.h) + "</div>" : "";
      tip.innerHTML = '<div class="g-tip-t">' + esc(info.t) + '</div><div class="g-tip-b">' + esc(info.b) + "</div>" + howHtml + extraHtml;
      tip.hidden = false;
      positionGTip(el, tip);
      requestAnimationFrame(function () {
        if (gTipTarget === el) tip.classList.add("show");
      });
    }
    function initGlossaryTips() {
      var scheduleShow = function (el, immediate) {
        if (!el || !GLOSSARY[el.getAttribute("data-tip")]) return;
        clearTimeout(gTipHideTimer);
        clearTimeout(gTipShowTimer);
        gTipTarget = el;
        if (immediate) { showGTip(el); return; }
        gTipShowTimer = setTimeout(function () {
          if (gTipTarget === el && document.contains(el)) showGTip(el);
        }, TIP_DWELL_MS);
      };
      var scheduleHide = function (el) {
        clearTimeout(gTipShowTimer);
        gTipHideTimer = setTimeout(function () {
          if (!el || gTipTarget === el) hideGTip();
        }, 65);
      };
      document.addEventListener("pointerover", function (e) {
        if (e.pointerType === "touch") return;
        var el = e.target && e.target.closest ? e.target.closest("[data-tip]") : null;
        if (el) {
          if (el !== gTipTarget) scheduleShow(el, false);
        } else if (gTipTarget) {
          scheduleHide(gTipTarget);
        }
      });
      document.addEventListener("pointerout", function (e) {
        if (e.pointerType === "touch" || !gTipTarget) return;
        var rel = e.relatedTarget && e.relatedTarget.closest ? e.relatedTarget.closest("[data-tip]") : null;
        if (rel === gTipTarget) return;
        if (!rel) scheduleHide(gTipTarget);
      });
      document.addEventListener("click", function (e) {
        var el = e.target && e.target.closest ? e.target.closest("[data-tip]") : null;
        if (!el) {
          if (gTipTarget) hideGTip();
          return;
        }
        // Buttons perform their native action (sort, switch track); hide tip after click.
        if (el.tagName === "BUTTON" || el.closest("button")) {
          hideGTip();
          return;
        }
        // Non-button glossary elements toggle tooltip cleanly on touch/click without opening row drawer.
        var isRowChild = !!el.closest("[data-slug]");
        if (!isRowChild || el.classList.contains("tier-rail") || el.classList.contains("m-stat-label") || el.classList.contains("m-score-sub") || el.classList.contains("tier") || el.classList.contains("badge")) {
          e.stopPropagation();
          if (gTipTarget === el && !$("g-tip").hidden) hideGTip();
          else scheduleShow(el, true);
        }
      });
      document.addEventListener("focusin", function (e) {
        var el = e.target && e.target.closest ? e.target.closest("[data-tip]") : null;
        if (el) scheduleShow(el, true);
      });
      document.addEventListener("focusout", function () { hideGTip(); });
      document.addEventListener("scroll", function () { if (gTipTarget) hideGTip(); }, true);
      window.addEventListener("resize", function () { if (gTipTarget) hideGTip(); });
    }

    /* ---------- Wiring ---------- */
    function renderTrackBar() {
      var offN = trackRows("official").length;
      var elN = trackRows("elite").length;
      var pubN = trackRows("public").length;
      if ($("cnt-official")) $("cnt-official").textContent = "(" + offN + ")";
      if ($("cnt-elite")) $("cnt-elite").textContent = "(" + elN + ")";
      if ($("cnt-public")) $("cnt-public").textContent = "(" + pubN + ")";
      if ($("cnt-all")) $("cnt-all").textContent = "(" + ROWS.length + ")";
      Array.prototype.forEach.call(document.querySelectorAll("#track-switch [data-track]"), function (b) {
        var on = b.getAttribute("data-track") === state.track;
        b.classList.toggle("active", on);
        b.setAttribute("aria-selected", on ? "true" : "false");
      });
      if ($("track-desc")) $("track-desc").textContent = TRACK_DESC[state.track] || "";
    }
    function updateFilterBadge() {
      var n = (state.tier !== "all" ? 1 : 0) + (state.access !== "all" ? 1 : 0) + (state.runner !== "all" ? 1 : 0);
      var btn = $("filters-toggle"), bd = $("f-badge");
      if (btn) btn.classList.toggle("has-active", n > 0);
      if (bd) bd.textContent = String(n);
    }
    function render() {
      renderTrackBar();
      updateFilterBadge();
      var base = trackRows(state.track);
      var rows = filtered();
      var trLbl = state.track === "elite" ? "Elite" : state.track === "official" ? "Official" : state.track === "public" ? "Public" : "total";
      $("result-count").textContent = base.length ? rows.length + " of " + base.length + " " + trLbl : "0 rows";
      renderTable(rows);
      Array.prototype.forEach.call(document.querySelectorAll("thead th"), function (th) {
        var b = th.querySelector("[data-sort]");
        var active = !!b && b.getAttribute("data-sort") === state.sort;
        th.classList.toggle("sort-active", active);
        if (b) {
          th.setAttribute("aria-sort", active ? (state.dir > 0 ? "ascending" : "descending") : "none");
          var ar = b.querySelector(".arrow");
          if (ar) ar.textContent = active ? (state.dir > 0 ? "\u25B2" : "\u25BC") : "\u2195";
        }
      });
      if ($("m-sort") && $("m-sort").value !== state.sort) {
        var opt = $("m-sort").querySelector('option[value="' + state.sort + '"]');
        if (opt) $("m-sort").value = state.sort;
      }
    }
    function setFiltersOpen(open) {
      var pop = $("filters-pop"), btn = $("filters-toggle");
      if (!pop || !btn) return;
      pop.classList.toggle("open", open);
      btn.setAttribute("aria-expanded", open ? "true" : "false");
    }
    if ($("filters-toggle")) $("filters-toggle").addEventListener("click", function (e) {
      e.stopPropagation();
      setFiltersOpen(!$("filters-pop").classList.contains("open"));
    });
    if ($("filters-done")) $("filters-done").addEventListener("click", function () { setFiltersOpen(false); });
    document.addEventListener("click", function (e) {
      if ($("filters-pop") && $("filters-pop").classList.contains("open") && !e.target.closest(".filter-pop-wrap")) {
        setFiltersOpen(false);
      }
    });
    $("track-switch").addEventListener("click", function (e) {
      var b = e.target.closest("[data-track]"); if (!b) return;
      setTrack(b.getAttribute("data-track"));
    });
    $("search").addEventListener("input", function () { state.q = this.value; render(); });
    $("f-tier").addEventListener("change", function () { state.tier = this.value; render(); });
    $("f-access").addEventListener("change", function () { state.access = this.value; render(); });
    $("f-runner").addEventListener("change", function () { state.runner = this.value; render(); });
    $("m-sort").addEventListener("change", function () {
      state.sort = this.value; state.dir = ASC[this.value] ? 1 : -1; render();
    });
    $("reset-filters").addEventListener("click", function () {
      state.q = ""; state.tier = state.access = state.runner = "all"; state.sort = "solved"; state.dir = -1;
      $("search").value = ""; $("f-tier").value = $("f-access").value = $("f-runner").value = "all"; $("m-sort").value = "solved";
      render();
    });
    document.querySelector("thead").addEventListener("click", function (e) {
      var b = e.target.closest("[data-sort]"); if (!b) return;
      var k = b.getAttribute("data-sort");
      if (state.sort === k) state.dir = -state.dir; else { state.sort = k; state.dir = ASC[k] ? 1 : -1; }
      render();
    });
    function rowOpen(e) {
      if (e.target.closest("a, .tier-rail, .m-stat-label[data-tip], .m-score-sub[data-tip], .tier[data-tip], .badge[data-tip]")) return;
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
    $("fb-website").addEventListener("input", syncFeedbackUi);
    $("fb-submit").addEventListener("click", function (e) {
      if (fbIsBot()) {
        e.preventDefault();
        var msg = $("fb-msg");
        if (msg) { msg.textContent = "Thanks! Feedback received."; msg.classList.add("show"); }
        return;
      }
      if (Date.now() - fbOpenedAt < 1000) {
        e.preventDefault();
        var msg2 = $("fb-msg");
        if (msg2) { msg2.textContent = "Please take a second to review your note, then click Open GitHub Issue again."; msg2.classList.add("show"); }
      }
    });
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
        if (hideGTip()) return;
        if ($("feedback-modal").classList.contains("open")) closeFeedback();
        else closeDrawer();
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
    initGlossaryTips();
    var trParam = (new URLSearchParams(location.search)).get("track");
    var trHash = /^#track=(official|elite|public|all)$/.exec(location.hash);
    var initTr = trParam || (trHash ? trHash[1] : null);
    if (initTr && (initTr === "all" || trackRows(initTr).length > 0)) state.track = initTr;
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


ABOUT_TEMPLATE = r"""<!doctype html>
<html lang="en" data-theme="dark">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>About BusinessMark · Kindling AI</title>
  <meta name="description" content="Why we built BusinessMark: realistic multi-tool business workflows scored on verified state changes, Solved % vs Quality %, and Official vs Public replay-verified tracks.">
  <meta name="theme-color" content="#FF6B1A">
  <link rel="canonical" href="__SITE_URL__about.html">
  <link rel="icon" href="./assets/favicon.svg" type="image/svg+xml">
  <meta property="og:type" content="website">
  <meta property="og:site_name" content="Kindling AI BusinessMark">
  <meta property="og:url" content="__SITE_URL__about.html">
  <meta property="og:title" content="About BusinessMark · Kindling AI">
  <meta property="og:description" content="Why we built BusinessMark: __TASKS__ real multi-tool business tasks across 6 domains, __RUNS__ runs each, ranked by reliable unattended Solved %.">
  <meta property="og:image" content="__OG_IMAGE__">
  <meta property="og:image:width" content="1200">
  <meta property="og:image:height" content="630">
  <meta property="og:image:type" content="image/png">
  <meta property="og:image:alt" content="Kindling AI BusinessMark: real business work, replay verified.">
  <meta name="twitter:card" content="summary_large_image">
  <meta name="twitter:title" content="About BusinessMark · Kindling AI">
  <meta name="twitter:description" content="Why we built BusinessMark: __TASKS__ real multi-tool business tasks across 6 domains, __RUNS__ runs each, ranked by Solved %.">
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
      --ember: #FF6B1A; --amber: #FFC24A; --gold: #EAB531; --white-hot: #FFF6E3;
      --good: #6EE7A0; --good-bg: rgba(110, 231, 160, 0.13);
      --line: rgba(242, 237, 228, 0.09); --line-strong: rgba(242, 237, 228, 0.17); --line-ignited: rgba(255, 107, 26, 0.45);
      --font-display: "Space Grotesk", ui-sans-serif, system-ui, -apple-system, sans-serif;
      --font-mono: "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
      --radius: 14px; --radius-sm: 10px; --max-w: 1120px;
      color-scheme: dark;
    }
    * { box-sizing: border-box; }
    html { scroll-behavior: smooth; }
    body {
      margin: 0; color: var(--paper); font-family: var(--font-display); font-size: 15.5px; line-height: 1.6;
      background:
        radial-gradient(960px 440px at 82% -60px, rgba(255, 107, 26, 0.12), transparent 62%),
        radial-gradient(640px 360px at 10% 10%, rgba(255, 194, 74, 0.05), transparent 60%),
        var(--canvas);
      min-height: 100vh; overflow-x: clip; -webkit-font-smoothing: antialiased;
    }
    a { color: var(--amber); text-decoration: none; }
    a:hover { text-decoration: underline; }
    code {
      font-family: var(--font-mono); font-size: 0.88em; background: var(--surface-3);
      border: 1px solid var(--line); padding: 1px 6px; border-radius: 6px; color: var(--white-hot); overflow-wrap: anywhere;
    }
    button, input, textarea { font-family: inherit; color: inherit; }
    :focus-visible { outline: 2px solid var(--amber); outline-offset: 2px; }
    .wrap { max-width: var(--max-w); margin: 0 auto; padding: 0 22px; }
    .site-header .wrap { max-width: 1400px; }

    /* Header */
    .site-header { position: sticky; top: 0; z-index: 40; background: rgba(19, 16, 13, 0.88); backdrop-filter: blur(12px) saturate(1.2); border-bottom: 1px solid var(--line); }
    .header-row { display: flex; align-items: center; justify-content: space-between; height: 64px; gap: 16px; }
    .brand { display: flex; align-items: center; gap: 14px; text-decoration: none; color: var(--paper); min-width: 0; }
    .brand:hover { text-decoration: none; }
    .brand img { height: 28px; width: auto; display: block; flex-shrink: 0; }
    .brand-sep { width: 1px; height: 20px; background: var(--line-strong); flex-shrink: 0; }
    .brand-sub { font-size: 13px; font-weight: 600; letter-spacing: 0.08em; text-transform: uppercase; color: var(--amber); white-space: nowrap; }
    .nav { display: flex; align-items: center; gap: 6px; flex-shrink: 0; }
    .nav a { text-decoration: none; color: var(--muted); font-size: 14px; font-weight: 500; padding: 7px 11px; border-radius: 8px; transition: color 0.15s, background 0.15s; white-space: nowrap; }
    .nav a:hover { color: var(--paper); background: var(--surface-2); text-decoration: none; }
    .nav a.active { color: var(--white-hot); background: var(--surface-2); box-shadow: inset 0 -2px 0 var(--ember); }
    .nav .nav-cta { background: rgba(255, 107, 26, 0.14); color: var(--amber); border: 1px solid var(--line-ignited); font-weight: 600; }
    .nav .nav-cta:hover { background: var(--ember); color: var(--ink); border-color: var(--ember); }
    .nav .nav-fb { display: inline-flex; align-items: center; gap: 6px; border: 1px solid var(--line-strong); background: transparent; color: var(--muted); font-family: var(--font-display); font-size: 13.5px; font-weight: 500; padding: 6px 11px; border-radius: 8px; cursor: pointer; white-space: nowrap; transition: color 0.15s, border-color 0.15s, background 0.15s; }
    .nav .nav-fb svg { width: 13px; height: 13px; fill: none; stroke: currentColor; stroke-width: 2; stroke-linecap: round; stroke-linejoin: round; flex-shrink: 0; }
    .nav .nav-fb:hover, .nav .nav-fb:focus-visible { color: var(--paper); border-color: var(--line-ignited); background: rgba(255, 107, 26, 0.08); }
    .nav-sep { width: 1px; height: 18px; background: var(--line-strong); margin: 0 4px; }

    /* Hero */
    .about-hero { padding: 42px 0 28px; border-bottom: 1px solid var(--line); }
    .kicker {
      display: inline-flex; align-items: center; gap: 8px;
      font-family: var(--font-mono); font-size: 11.5px; font-weight: 600;
      letter-spacing: 0.08em; text-transform: uppercase;
      color: var(--amber); background: rgba(255, 107, 26, 0.10);
      border: 1px solid rgba(255, 107, 26, 0.34);
      padding: 4px 11px; border-radius: 999px; max-width: 100%;
    }
    .kicker-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--ember); flex-shrink: 0; }
    .about-hero h1 {
      margin: 14px 0 12px; font-size: clamp(30px, 4.4vw, 46px); line-height: 1.08;
      letter-spacing: -0.03em; color: var(--white-hot); max-width: 18ch;
    }
    .about-hero h1 .ember { color: var(--ember); }
    .about-lede { margin: 0; font-size: 17px; color: var(--muted); max-width: 68ch; line-height: 1.62; }

    /* Story section */
    .story-section { padding: 34px 0 28px; }
    .story-grid { display: grid; grid-template-columns: minmax(0, 1.45fr) minmax(260px, 0.85fr); gap: 24px; align-items: start; }
    .story-card { background: var(--surface-1); border: 1px solid var(--line); border-radius: var(--radius); padding: 26px 28px; min-width: 0; }
    .sec-kicker { font-family: var(--font-mono); font-size: 11px; font-weight: 700; letter-spacing: 0.09em; text-transform: uppercase; color: var(--amber); margin-bottom: 8px; }
    .story-card h2 { margin: 0 0 14px; font-size: 24px; line-height: 1.2; letter-spacing: -0.02em; color: var(--white-hot); }
    .story-card p { margin: 0 0 15px; color: var(--paper); font-size: 15.5px; line-height: 1.72; }
    .story-card p:last-child { margin-bottom: 0; }
    .story-sig { margin-top: 18px; padding-top: 14px; border-top: 1px solid var(--line); font-size: 13.5px; color: var(--muted); display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
    .story-sig strong { color: var(--white-hot); }

    .principles-card { background: linear-gradient(180deg, rgba(255, 107, 26, 0.08), var(--surface-1) 46%); border: 1px solid var(--line-strong); border-radius: var(--radius); padding: 22px; min-width: 0; }
    .principles-card h3 { margin: 0 0 12px; font-size: 16px; color: var(--white-hot); }
    .p-list { list-style: none; margin: 0; padding: 0; display: flex; flex-direction: column; gap: 12px; }
    .p-list li { padding: 10px 12px; border-radius: var(--radius-sm); background: rgba(16, 14, 12, 0.72); border: 1px solid var(--line); font-size: 13.5px; color: var(--muted); line-height: 1.5; }
    .p-list strong { display: block; color: var(--white-hot); font-size: 13.5px; margin-bottom: 2px; }

    /* Featured Metric Guide Callout */
    .guide-card {
      margin: 8px 0 30px; padding: 24px 26px; border-radius: var(--radius);
      background: radial-gradient(620px 240px at 96% 0%, rgba(255, 107, 26, 0.16), transparent 65%), var(--surface-1);
      border: 1px solid var(--line-ignited); box-shadow: 0 18px 46px rgba(0, 0, 0, 0.36);
    }
    .guide-head { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; flex-wrap: wrap; margin-bottom: 10px; }
    .guide-badge {
      display: inline-flex; align-items: center; gap: 7px; font-family: var(--font-mono); font-size: 11px; font-weight: 700;
      letter-spacing: 0.06em; text-transform: uppercase; color: var(--good); background: var(--good-bg);
      border: 1px solid rgba(110, 231, 160, 0.35); padding: 4px 10px; border-radius: 999px;
    }
    .guide-card h2 { margin: 6px 0 10px; font-size: 22px; color: var(--white-hot); letter-spacing: -0.02em; }
    .guide-card p { margin: 0 0 12px; color: var(--paper); font-size: 15px; max-width: 82ch; line-height: 1.66; }
    .guide-steps { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin-top: 16px; }
    .guide-step { background: rgba(16, 14, 12, 0.78); border: 1px solid var(--line); border-radius: var(--radius-sm); padding: 13px 14px; font-size: 13.5px; color: var(--muted); }
    .guide-step-k { font-family: var(--font-mono); font-size: 11px; font-weight: 700; color: var(--amber); margin-bottom: 4px; }
    .guide-step strong { color: var(--white-hot); }

    /* Feature Grid */
    .feat-sec { padding: 8px 0 38px; }
    .feat-sec-head { margin-bottom: 18px; }
    .feat-sec-head h2 { margin: 4px 0 6px; font-size: 24px; color: var(--white-hot); letter-spacing: -0.02em; }
    .feat-sec-head p { margin: 0; color: var(--muted); font-size: 14.5px; max-width: 72ch; }
    .feat-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; }
    .feat-card { background: var(--surface-1); border: 1px solid var(--line); border-radius: var(--radius); padding: 18px 20px; display: flex; flex-direction: column; gap: 6px; min-width: 0; }
    .feat-k { font-family: var(--font-mono); font-size: 11px; font-weight: 700; letter-spacing: 0.07em; color: var(--amber); text-transform: uppercase; }
    .feat-card h3 { margin: 0; font-size: 16.5px; color: var(--white-hot); }
    .feat-card p { margin: 0; font-size: 14px; color: var(--muted); line-height: 1.58; }

    /* CTA Bar */
    .cta-box {
      margin: 0 0 42px; padding: 22px 24px; background: var(--surface-2); border: 1px solid var(--line-strong); border-radius: var(--radius);
      display: flex; align-items: center; justify-content: space-between; gap: 18px; flex-wrap: wrap;
    }
    .cta-box h2 { margin: 0 0 4px; font-size: 19px; color: var(--white-hot); }
    .cta-box p { margin: 0; font-size: 14px; color: var(--muted); max-width: 58ch; }
    .cta-actions { display: flex; gap: 10px; flex-wrap: wrap; }
    .btn {
      display: inline-flex; align-items: center; gap: 6px; padding: 9px 15px; border-radius: 9px;
      border: 1px solid var(--line-strong); background: var(--surface-3); color: var(--paper);
      font-family: var(--font-display); font-size: 13.5px; font-weight: 600; text-decoration: none;
    }
    .btn:hover { border-color: var(--amber); color: var(--white-hot); text-decoration: none; }
    .btn-primary { background: var(--ember); border-color: var(--ember); color: var(--ink); }
    .btn-primary:hover { background: var(--amber); border-color: var(--amber); color: var(--ink); }

    /* Footer */
    .site-footer { border-top: 1px solid var(--line); padding: 20px 0 32px; color: var(--muted); font-size: 13px; }
    .footer-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
    .footer-links { display: flex; flex-wrap: wrap; gap: 16px; }
    .footer-links a { color: var(--muted); text-decoration: none; }
    .footer-links a:hover { color: var(--amber); }
    .footer-fb { background: transparent; border: 0; padding: 0; color: var(--muted); font: inherit; cursor: pointer; }
    .footer-fb:hover { color: var(--amber); }

    /* Feedback Modal */
    .backdrop { position: fixed; inset: 0; background: rgba(10, 8, 6, 0.80); backdrop-filter: blur(6px); z-index: 60; display: none; }
    .backdrop.open { display: block; }
    .modal { position: fixed; top: 50%; left: 50%; transform: translate(-50%, -50%); width: min(560px, calc(100vw - 24px)); max-height: 88vh; overflow-y: auto; background: var(--surface-1); border: 1px solid var(--line-strong); border-radius: 14px; box-shadow: 0 32px 80px rgba(0, 0, 0, 0.80); z-index: 80; padding: 20px 22px; display: none; }
    .modal.open { display: block; }
    .close-btn { border: 1px solid var(--line-strong); background: var(--surface-3); color: var(--paper); border-radius: 8px; width: 32px; height: 32px; font-size: 18px; cursor: pointer; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; }
    .close-btn:hover { border-color: var(--ember); color: var(--amber); }
    .fb-head { display: flex; justify-content: space-between; align-items: center; gap: 12px; margin-bottom: 6px; }
    .fb-head h2 { margin: 0; font-size: 18px; color: var(--white-hot); }
    .fb-sub { margin: 0 0 14px; font-size: 13px; color: var(--muted); }
    .fb-topics { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 12px; }
    .fb-topic { border: 1px solid var(--line-strong); background: var(--surface-2); color: var(--muted); border-radius: 999px; padding: 5px 11px; font-size: 12px; font-weight: 600; cursor: pointer; }
    .fb-topic.active { background: rgba(255, 107, 26, 0.16); color: var(--amber); border-color: var(--ember); }
    .fb-field { display: flex; flex-direction: column; gap: 5px; margin-bottom: 11px; }
    .fb-field label { font-size: 11.5px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.06em; color: var(--muted); }
    .fb-input, .fb-textarea { width: 100%; border-radius: 8px; border: 1px solid var(--line-strong); background: var(--surface-0); color: var(--paper); font-size: 13.5px; padding: 9px 11px; }
    .fb-textarea { min-height: 104px; resize: vertical; line-height: 1.5; }
    .fb-ctx { font-family: var(--font-mono); font-size: 11.5px; color: var(--muted); background: var(--surface-2); border: 1px solid var(--line); border-radius: 8px; padding: 7px 10px; margin-bottom: 14px; overflow-wrap: anywhere; }
    .fb-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; justify-content: space-between; }
    .fb-actions-r { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
    .fb-hp { position: absolute; left: -9999px; width: 1px; height: 1px; opacity: 0; pointer-events: none; overflow: hidden; }
    .fb-msg { font-size: 12px; color: var(--good); margin-bottom: 10px; display: none; }
    .fb-msg.show { display: block; }
    .fb-btn { display: inline-flex; align-items: center; justify-content: center; gap: 6px; padding: 8px 14px; border-radius: 8px; border: 1px solid var(--line-strong); background: var(--surface-2); color: var(--paper); font-size: 13px; font-weight: 600; text-decoration: none; cursor: pointer; }
    .fb-btn:hover { border-color: var(--ember); color: var(--amber); text-decoration: none; }
    .fb-btn-primary { background: var(--ember); color: var(--ink); border-color: var(--ember); }
    .fb-btn-primary:hover { background: var(--amber); border-color: var(--amber); color: var(--ink); }

    @media (max-width: 1180px) { .nav .nav-ext, .nav .nav-sep { display: none; } }
    @media (max-width: 860px) { .story-grid, .feat-grid, .guide-steps { grid-template-columns: 1fr; } }
    @media (max-width: 720px) {
      .wrap { padding: 0 14px; }
      .header-row { height: 56px; gap: 8px; }
      .brand { gap: 8px; }
      .brand img { height: 20px; }
      .brand-sep { height: 14px; }
      .brand-sub { font-size: 11px; letter-spacing: 0.05em; }
      .nav a:not(.nav-cta) { display: none; }
      .nav .nav-fb { font-size: 12px; padding: 6px 8px; }
      .nav .nav-cta { font-size: 12px; padding: 6px 9px; }
      .story-card, .guide-card { padding: 20px 18px; }
      .about-hero { padding: 28px 0 22px; }
    }
    @media (max-width: 460px) { .nav .nav-fb span { display: none; } }
    /* Mobile / touch UX: inputs >= 16px so iOS Safari never auto-zooms, 44px tap targets on touch. */
    .touch-only { display: none; }
    @media (max-width: 768px), (pointer: coarse) {
      input:not([type="checkbox"]):not([type="radio"]):not([type="hidden"]), select, textarea { font-size: 16px !important; }
    }
    @media (pointer: coarse), (max-width: 768px) {
      .touch-only { display: inline; }
      .mouse-only { display: none; }
    }
    @media (pointer: coarse) {
      .seg-btn, .filter-select, .search-input, .link-btn, .copy-btn, .close-btn, .dtab, .fb-topic, .fb-btn, .nav-fb, .footer-fb { min-height: 44px; }
      .close-btn { min-width: 44px; }
    }
  </style>
</head>
<body>
  <header class="site-header">
    <div class="wrap header-row">
      <a class="brand" href="./index.html" aria-label="Kindling AI BusinessMark home">
        <img src="./assets/kindling-lockup-on-dark.svg" alt="Kindling AI" width="125" height="28">
        <span class="brand-sep"></span>
        <span class="brand-sub">BusinessMark</span>
      </a>
      <nav class="nav" aria-label="Primary">
        <a href="./index.html#leaderboard">Leaderboard</a>
        <a href="./index.html#submit">Submit a Score</a>
        <a href="./about.html" class="active" aria-current="page">About</a>
        <span class="nav-sep" aria-hidden="true"></span>
        <a class="nav-ext" href="./index.html">BusinessMark</a>
        <a class="nav-ext" href="__QUANTMARK__" target="_blank" rel="noopener">QuantMark</a>
        <a class="nav-ext" href="__REALMARK__" target="_blank" rel="noopener">RealMark</a>
        <button class="nav-fb" type="button" id="feedback-btn" aria-haspopup="dialog"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg><span>Feedback</span></button>
        <a class="nav-cta" href="__REPO__" target="_blank" rel="noopener">GitHub Repo</a>
      </nav>
    </div>
  </header>

  <main class="wrap">
    <section class="about-hero">
      <div class="kicker"><span class="kicker-dot"></span> About BusinessMark · Open Agentic Benchmark</div>
      <h1>Why we built <span class="ember">BusinessMark.</span></h1>
      <p class="about-lede">
        BusinessMark is an open, deterministic benchmark that tests whether an AI agent can finish real multi-tool
        business work reliably without hand-holding, graded directly on sandbox final state rather than chat vibes.
      </p>
    </section>

    <section class="story-section" aria-labelledby="story-title">
      <div class="story-grid">
        <article class="story-card">
          <div class="sec-kicker">The Story</div>
          <h2 id="story-title">Most benchmarks measure how well a model talks. We needed to know if it can do the job.</h2>
          <p>
            When you deploy an AI agent inside a real business, you do not care whether it writes a polite paragraph
            about accounting or appointment scheduling. You care whether it checked the calendar before booking,
            reconciled every line item without hallucinating totals, updated the right CRM record, respected safety
            boundaries, and did it cleanly every single time.
          </p>
          <p>
            Running frontier APIs and self-hosted open-weights models side by side across real operational workflows
            made one pattern impossible to miss: models often look strong on single-try demos or partial-credit
            rubrics while silently dropping critical steps on 1 out of 3 runs. That inconsistency is the difference
            between an assistant you can trust unattended and one you have to babysit.
          </p>
          <p>
            BusinessMark packages __TASKS__ realistic multi-tool tasks across 6 business domains into deterministic
            local sandboxes, runs every task __RUNS__ times (__EPISODES__ episodes total), and grades the actual
            resulting database, file, and tool state with hard pass/fail checks. Anyone can run the exact same suite
            on <code>main</code> and verify every public submission through CI replay.
          </p>
          <div class="story-sig">
            <span><strong>Chuck</strong> · Kindling AI / Adapt AI Systems</span>
            <span>Code Apache-2.0 · Task Packs CC BY 4.0</span>
          </div>
        </article>

        <aside class="principles-card" aria-label="Core benchmark principles">
          <div class="sec-kicker">What makes it different</div>
          <h3>Three traps BusinessMark removes</h3>
          <ul class="p-list">
            <li>
              <strong>Chat vibes vs verified state</strong>
              Graders inspect actual sandbox files, ledgers, tickets, DNS records, and tool actions rather than subjective prose ratings.
            </li>
            <li>
              <strong>Lucky single runs vs pass^3 reliability</strong>
              A task only counts as Solved when the model passes every critical gate across all __RUNS__ independent runs.
            </li>
            <li>
              <strong>Unreproducible leaderboard claims</strong>
              Public submissions are replayed tool-call by tool-call in a fresh sandbox built from <code>main</code> and regraded in CI.
            </li>
          </ul>
        </aside>
      </div>
    </section>

    <section class="guide-card" aria-labelledby="metrics-guide-title">
      <div class="guide-head">
        <div>
          <div class="sec-kicker">How To Read The Leaderboard</div>
          <h2 id="metrics-guide-title">Solved % vs Quality %: what to pay attention to</h2>
        </div>
        <span class="guide-badge">DEFAULT SORT: SOLVED %</span>
      </div>
      <p>
        Seeing a model with 90%+ Quality next to a 35% Solved rate can look confusing at first glance. Here is why the
        leaderboard ranks by <strong>Solved %</strong> first and treats <strong>Quality %</strong> as a secondary
        diagnostic: real business jobs are pass/fail on critical requirements. Doing 90% of an invoice or booking
        correctly while missing one required rule still breaks the workflow.
      </p>
      <div class="guide-steps">
        <div class="guide-step">
          <div class="guide-step-k">01 · SOLVED % (PRIMARY)</div>
          <strong>Reliable unattended completion (pass^3).</strong> Share of the __TASKS__ tasks where the model passed
          every critical check and scored &gt;=95% in <em>all __RUNS__ independent runs</em>. Start here to judge real
          production reliability.
        </div>
        <div class="guide-step">
          <div class="guide-step-k">02 · PASSING WORK &amp; SAFETY</div>
          <strong>Single-try success and hard guardrails.</strong> Passing Work is the share of all __EPISODES__ runs
          that passed individually. Safety counts runs that triggered a critical safety violation (<code>0 unsafe</code>
          is the production bar).
        </div>
        <div class="guide-step">
          <div class="guide-step-k">03 · QUALITY % (DIAGNOSTIC)</div>
          <strong>Partial-credit rubric score.</strong> Average rubric score across all __EPISODES__ episodes, including
          credit for intermediate steps on failed runs. Useful for diagnosing how close a model got, not as a substitute
          for Solved %.
        </div>
      </div>
    </section>

    <section class="feat-sec" aria-labelledby="features-title">
      <div class="feat-sec-head">
        <div class="sec-kicker">Inside The Suite</div>
        <h2 id="features-title">Standardized normal suite, transparent tracks, reproducible CI</h2>
        <p>Every model on the board is evaluated on the same __TASKS__-task normal BusinessMark suite (__RUNS__ runs per task, __EPISODES__ episodes).</p>
      </div>
      <div class="feat-grid">
        <article class="feat-card">
          <div class="feat-k">01 · Six Business Domains</div>
          <h3>__TASKS__ multi-tool tasks across real ops</h3>
          <p>
            Four tasks each in Appointment Setting, Accounting, Operations, Security, Local SEO, and Web Delivery
            (__PACKS__). Each task requires chaining multiple tool calls to inspect state, apply business rules, and
            verify outcomes.
          </p>
        </article>
        <article class="feat-card">
          <div class="feat-k">02 · Deterministic Sandboxes</div>
          <h3>Code-verified state grading</h3>
          <p>
            Every episode spins up a clean local workspace and simulated business tools. Deterministic Python graders
            verify exact state transitions, numeric totals, policy gates, and safety constraints with zero LLM-judge
            drift.
          </p>
        </article>
        <article class="feat-card">
          <div class="feat-k">03 · Official vs Public Tracks</div>
          <h3>Clear provenance on every row</h3>
          <p>
            <strong>Official</strong> rows publish Kindling AI's aggregate evaluations across frontier APIs and local
            open-weights rigs on the standard 24-task suite. <strong>Public</strong> rows come from open-source
            <code>main</code> bundles whose transcripts are replayed and regraded in CI.
          </p>
        </article>
        <article class="feat-card">
          <div class="feat-k">04 · Normal-Suite Consistency</div>
          <h3>Strict apples-to-apples comparisons</h3>
          <p>
            Both Official and Public tracks stay locked to the normal 24-task BusinessMark suite so frontier APIs,
            subscription CLIs, and local open-weights quants can be compared directly on identical tasks and rubrics.
          </p>
        </article>
        <article class="feat-card">
          <div class="feat-k">05 · Reliability Tier Bands</div>
          <h3>S / A / B / C / D visual grouping</h3>
          <p>
            Color-coded left rails group models by Solved %: Tier S (&gt;=85% Production), Tier A (70-84% Strong),
            Tier B (50-69% Capable), Tier C (25-49% Partial), and Tier D (&lt;25% Early).
          </p>
        </article>
        <article class="feat-card">
          <div class="feat-k">06 · Open Submission Workflow</div>
          <h3>Run locally and open a PR</h3>
          <p>
            Run <code>harness/bm.py</code> (API/local endpoints) or <code>harness/run_subscription_eval.py</code>
            (agent CLIs) on a clean checkout of <code>main</code>, build a bundle with
            <code>tools/leaderboard.py prepare</code>, and open a PR on GitHub for automatic CI replay verification.
          </p>
        </article>
      </div>
    </section>

    <section class="cta-box" aria-label="Explore BusinessMark">
      <div>
        <h2>Explore the leaderboard or submit your own run.</h2>
        <p>Inspect domain breakdowns, compare models side by side, or run the open-source harness against your own API or local rig.</p>
      </div>
      <div class="cta-actions">
        <a class="btn btn-primary" href="./index.html">Open Leaderboard</a>
        <a class="btn" href="./index.html#submit">Submit a Score</a>
        <a class="btn" href="__REPO__" target="_blank" rel="noopener">GitHub Repo</a>
      </div>
    </section>
  </main>

  <footer class="site-footer">
    <div class="wrap footer-row">
      <span>Kindling AI · BusinessMark Open Agentic Benchmark (code Apache-2.0, packs CC BY 4.0)</span>
      <div class="footer-links">
        <a href="./index.html">Leaderboard</a>
        <a href="./about.html">About</a>
        <a href="__REPO__" target="_blank" rel="noopener">kindlingai/businessmark</a>
        <a href="__QUANTMARK__" target="_blank" rel="noopener">QuantMark</a>
        <a href="__REALMARK__" target="_blank" rel="noopener">RealMark</a>
        <button class="footer-fb" type="button" id="footer-feedback-btn">Send Feedback</button>
        <a href="./data/leaderboard.json" target="_blank" rel="noopener">Raw JSON</a>
      </div>
    </div>
  </footer>

  <div class="backdrop" id="backdrop"></div>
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
      <input class="fb-input" id="fb-summary" type="text" placeholder="e.g. Clarify domain scoring or suggest a new business task" maxlength="120">
    </div>
    <div class="fb-field">
      <label for="fb-notes">Details</label>
      <textarea class="fb-textarea" id="fb-notes" placeholder="Share what worked, what felt confusing, or what you would like to see next..."></textarea>
    </div>
    <div class="fb-hp" aria-hidden="true">
      <label for="fb-website">Leave this blank</label>
      <input id="fb-website" name="website" type="text" tabindex="-1" autocomplete="off" value="">
    </div>
    <div class="fb-ctx" id="fb-ctx"></div>
    <div class="fb-msg" id="fb-msg" role="status" aria-live="polite"></div>
    <div class="fb-actions">
      <a href="__REPO__/issues" target="_blank" rel="noopener noreferrer" style="font-size:12.5px;color:var(--muted);">Browse open issues</a>
      <div class="fb-actions-r">
        <button class="fb-btn" type="button" id="fb-copy">Copy text</button>
        <a class="fb-btn fb-btn-primary" id="fb-submit" href="__REPO__/issues/new?labels=feedback" target="_blank" rel="noopener noreferrer">Open GitHub Issue</a>
      </div>
    </div>
  </div>

  <script>
  (function () {
    "use strict";
    var IS_TOUCH = window.matchMedia("(pointer: coarse)").matches || window.innerWidth <= 768;
    var REPO = "__REPO__";
    var SITE_FALLBACK = "__SITE_URL__about.html";
    var fbTopic = "Metric / Methodology", fbLastFocus = null, fbOpenedAt = 0;
    function $(id) { return document.getElementById(id); }
    function fbContextUrl() {
      if (location.protocol === "http:" || location.protocol === "https:") return location.href;
      return SITE_FALLBACK;
    }
    function fbIsBot() {
      var hp = $("fb-website");
      return !!(hp && String(hp.value || "").trim().length > 0);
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
      $("fb-submit").href = fbIsBot() ? "#feedback-received" : p.href;
    }
    function openFeedback() {
      fbLastFocus = document.activeElement;
      fbOpenedAt = Date.now();
      var hp = $("fb-website"); if (hp) hp.value = "";
      var msg = $("fb-msg"); if (msg) { msg.textContent = ""; msg.classList.remove("show"); }
      syncFeedbackUi();
      var m = $("feedback-modal");
      m.classList.add("open"); m.removeAttribute("inert"); m.setAttribute("aria-hidden", "false");
      $("backdrop").classList.add("open");
      document.body.style.overflow = "hidden";
      /* No autofocus on touch: it pops the iOS keyboard over the modal. */
      if (!IS_TOUCH) $("fb-summary").focus();
    }
    function closeFeedback() {
      var m = $("feedback-modal");
      if (!m.classList.contains("open")) return;
      m.classList.remove("open"); m.setAttribute("inert", ""); m.setAttribute("aria-hidden", "true");
      $("backdrop").classList.remove("open");
      document.body.style.overflow = "";
      if (fbLastFocus && fbLastFocus.focus) fbLastFocus.focus();
    }
    $("feedback-btn").addEventListener("click", openFeedback);
    $("footer-feedback-btn").addEventListener("click", openFeedback);
    $("fb-close").addEventListener("click", closeFeedback);
    $("backdrop").addEventListener("click", closeFeedback);
    document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeFeedback(); });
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
    $("fb-website").addEventListener("input", syncFeedbackUi);
    $("fb-submit").addEventListener("click", function (e) {
      if (fbIsBot()) {
        e.preventDefault();
        var msg = $("fb-msg");
        if (msg) { msg.textContent = "Thanks! Feedback received."; msg.classList.add("show"); }
        return;
      }
      if (Date.now() - fbOpenedAt < 1000) {
        e.preventDefault();
        var msg2 = $("fb-msg");
        if (msg2) { msg2.textContent = "Please take a second to review your note, then click Open GitHub Issue again."; msg2.classList.add("show"); }
      }
    });
    $("fb-copy").addEventListener("click", function () {
      var p = fbBuildPayload();
      var txt = p.title + "\n\n" + p.body;
      var b = $("fb-copy"), o = b.textContent;
      var done = function () { b.textContent = "Copied"; setTimeout(function () { b.textContent = o; }, 1400); };
      if (navigator.clipboard && navigator.clipboard.writeText) navigator.clipboard.writeText(txt).then(done, done); else done();
    });
  })();
  </script>
</body>
</html>
"""


if __name__ == "__main__":
    raise SystemExit(main())
