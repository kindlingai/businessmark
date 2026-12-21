"""Tests for tools/build_site.py: empty and populated builds, OG meta, banned strings, valid JS."""
from __future__ import annotations

import gzip
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import build_site as bs  # noqa: E402

DASHES = ("–", "—")
BANNED = ("/home/", "reggie", "tailnet", "127.0.0.1", "localhost", "DO NOT PUBLISH", "PRIVATE", "TODO", "lorem")


def _row(slug, tier, model, access="api", engine=None, runner="api", **kw):
    r = {"slug": slug, "tier": tier, "model": model, "provider": "Example Labs", "access": access, "engine": engine,
         "sampling": {"temperature": 0.6}, "runner": runner, "harness_commit": "a" * 40, "submitter": "example-user",
         "verified": None, "solved": 1, "tasks": 2, "core_solved": 1, "core_tasks": 1, "packs_solved": 0,
         "packs_tasks": 1, "quality_pct": 90.0, "speed": 50.0,
         "domains": {"appointment_setting": 95.0, "accounting": 85.0}}
    r.update(kw)
    return r


def _write_episode(d: Path, task: str, run: int, score: float, passed: bool):
    d.mkdir(parents=True, exist_ok=True)
    with gzip.open(d / f"{task}.r{run}.json.gz", "wt", encoding="utf-8") as fh:
        json.dump({"task_id": task, "run_index": run, "grade": {"score": score, "passed": passed}}, fh)


def _build(tmp: Path, rows: list, subs: Path | None = None, verified: dict | None = None) -> tuple[Path, dict]:
    lbj = tmp / "leaderboard.json"
    lbj.write_text(json.dumps({"schema_version": 1, "packs": {"core": "1.0", "local-seo": "1.0", "web-delivery": "1.0"},
                               "rows": rows, "rejected": []}))
    vj = tmp / "verified.json"
    vj.write_text(json.dumps({"submissions": verified or {}}))
    out = tmp / "site"
    subs = subs or (tmp / "subs")
    subs.mkdir(exist_ok=True)
    data = bs.build_site(lbj, out, subs, vj, ROOT / "packs", ROOT / "assets" / "og" / "businessmark.png",
                         ROOT / "assets" / "brand", use_git=False)
    return out, data


@pytest.fixture()
def populated(tmp_path):
    subs = tmp_path / "subs"
    # Verified API row with a full bundle: 2 tasks x 3 runs.
    b = subs / "example-api-model"
    (b / "episodes").mkdir(parents=True)
    (b / "submission.json").write_text(json.dumps({
        "model": {"name": "Example API Model", "provider": "Example Labs", "access": "api", "api_model_id": "ex-1"},
        "notes": "Example note.", "claimed": {"solved": 1, "quality_pct": 90.0}, "config": "base",
        "task_hashes": {"t-a": "0" * 64, "t-b": "1" * 64}}))
    for run, (sa, sb) in enumerate([(1.0, 0.8), (1.0, 0.7), (0.96, 0.96)], 1):
        _write_episode(b / "episodes", "t-a", run, sa, True)
        _write_episode(b / "episodes", "t-b", run, sb, sb >= 0.95)
    rows = [
        _row("example-api-model", "verified-api", "Example API Model", quality_pct=89.33, pass_rate_pct=83.33,
             passed_runs=5, total_runs=6, unsafe_runs=0, median_wall_min=3.5,
             verified={"tier": "verified-api", "date": "2026-12-01", "note": "example"}),
        _row("example-open-model", "verified-local", "Example Open Model", access="open-weights",
             engine={"name": "vllm", "version": "0.1.0", "quant": "fp8"}, unsafe_runs=2,
             verified={"tier": "verified-local", "date": "2026-12-02"}),
        # Community row with an HTML-looking name and none of the optional replay fields.
        _row("example-community", "community", "Bad </script><script>alert(1)</script> Name", runner="cli", tasks=2),
    ]
    return _build(tmp_path, rows, subs)


def _js(html: str) -> str:
    return "\n".join(re.findall(r"<script>([\s\S]*?)</script>", html))


def test_empty_build(tmp_path):
    out, data = _build(tmp_path, [])
    html = (out / "index.html").read_text()
    assert data["rows"] == []
    assert json.loads((out / "data" / "leaderboard.json").read_text())["rows"] == []
    assert (out / ".nojekyll").is_file()
    assert (out / "assets" / "og-businessmark.png").stat().st_size > 10_000
    assert (out / "assets" / "kindling-lockup-on-dark.svg").is_file()
    assert "No scores on the board yet" in html
    assert data["suite"] == {"tasks": 24, "runs": 3, "episodes": 72,
                             "per_pack": {"core": 16, "local-seo": 4, "web-delivery": 4},
                             "per_domain": {d: 4 for d, _, _ in bs.DOMAINS}}


def test_populated_build(populated):
    out, data = populated
    rows = {r["slug"]: r for r in data["rows"]}
    assert [r["rank"] for r in data["rows"]] == [1, 2, 3]
    a = rows["example-api-model"]
    assert a["run_date"] == "2026-12-01" and a["run_date_source"] == "verified.json"
    assert a["submission"]["api_model_id"] == "ex-1" and a["submission"]["task_hash_count"] == 2
    rd = a["runs_detail"]
    assert rd["episodes"] == 6
    assert [p["quality_pct"] for p in rd["per_run"]] == [90.0, 85.0, 96.0]
    assert [p["solved"] for p in rd["per_run"]] == [1, 1, 2]  # t-b solved only in run 3
    assert rd["quality_spread_pts"] == 11.0 and rd["solved_any_run"] == 2
    assert rows["example-open-model"]["runs_detail"] is None
    assert rows["example-community"]["run_date"] is None
    assert [d["id"] for d in data["domains"]] == [d for d, _, _ in bs.DOMAINS]
    html = (out / "index.html").read_text()
    # The row data is embedded once, as JSON, and an HTML-looking name cannot close the script tag.
    assert html.count("</script>") == 2
    embedded = re.search(r'<script type="application/json" id="lb-data">(.*?)</script>', html, re.S).group(1)
    assert json.loads(embedded)["rows"][2]["model"].startswith("Bad </script>")
    for field in ("pass_rate_pct", "unsafe_runs", "median_wall_min"):
        assert field in _js(html)


def test_og_and_twitter_meta(populated):
    html = (populated[0] / "index.html").read_text()
    want = {
        'name="theme-color" content="#FF6B1A"',
        'property="og:url" content="https://kindlingai.github.io/businessmark/"',
        'property="og:image" content="https://kindlingai.github.io/businessmark/assets/og-businessmark.png"',
        'property="og:image:width" content="1200"',
        'property="og:image:height" content="630"',
        'name="twitter:card" content="summary_large_image"',
        'name="twitter:image" content="https://kindlingai.github.io/businessmark/assets/og-businessmark.png"',
    }
    for w in want:
        assert w in html, w
    for k in ("og:title", "og:description", "twitter:title", "twitter:description"):
        assert re.search(rf'(property|name)="{k}" content="[^"]+"', html), k
    for href in ("https://kindlingai.github.io/quantmark/", "https://github.com/kindlingai/realmark",
                 "https://github.com/kindlingai/businessmark", 'href="#submit"'):
        assert href in html


def test_og_card_png_is_1200x630():
    png = (ROOT / "assets" / "og" / "businessmark.png").read_bytes()
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert int.from_bytes(png[16:20], "big") == 1200 and int.from_bytes(png[20:24], "big") == 630


@pytest.mark.parametrize("which", ["empty", "populated"])
def test_no_dashes_or_banned_strings(tmp_path, populated, which):
    out = _build(tmp_path, [])[0] if which == "empty" else populated[0]
    texts = [(out / "index.html").read_text(), (out / "about.html").read_text(),
             (out / "data" / "leaderboard.json").read_text(),
             (ROOT / "assets" / "og" / "businessmark.html").read_text(), (ROOT / "tools" / "build_site.py").read_text()]
    for t in texts:
        for d in DASHES:
            assert d not in t
        for b in BANNED:
            assert b.lower() not in t.lower(), b


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
@pytest.mark.parametrize("which", ["empty", "populated"])
def test_page_js_is_valid(tmp_path, populated, which):
    out = _build(tmp_path, [])[0] if which == "empty" else populated[0]
    for page in ("index.html", "about.html"):
        js = tmp_path / f"{page}.js"
        js.write_text(_js((out / page).read_text()))
        r = subprocess.run(["node", "--check", str(js)], capture_output=True, text=True)
        assert r.returncode == 0, f"{page}: {r.stderr}"


def test_cli_builds_repo_leaderboard(tmp_path):
    out = tmp_path / "site"
    assert bs.main(["--out", str(out), "--no-git"]) == 0
    lb = json.loads((ROOT / "leaderboard" / "leaderboard.json").read_text())
    off = json.loads((ROOT / "leaderboard" / "official.json").read_text())
    el = json.loads((ROOT / "leaderboard" / "elite.json").read_text())
    built = json.loads((out / "data" / "leaderboard.json").read_text())
    assert built["tracks"]["official"] == len(off["rows"])
    assert built["tracks"]["elite"] == len(el["rows"])
    assert built["tracks"]["public"] == len(lb["rows"])
    assert built["tracks"]["default"] == "official"
    assert len(built["rows"]) == len(off["rows"]) + len(el["rows"]) + len(lb["rows"])
    slugs = [r["slug"] for r in built["rows"]]
    assert len(slugs) == len(set(slugs))


def test_official_json_integrity_and_tracks(tmp_path):
    off_path = ROOT / "leaderboard" / "official.json"
    off_text = off_path.read_text(encoding="utf-8")
    el_path = ROOT / "leaderboard" / "elite.json"
    el_text = el_path.read_text(encoding="utf-8")
    for txt in (off_text, el_text):
        for d in DASHES:
            assert d not in txt
        for b in BANNED:
            assert b.lower() not in txt.lower(), b
        assert "hardened" not in txt.lower()
    off = json.loads(off_text)
    rows = off["rows"]
    assert len(rows) >= 20
    models = {r["model"] for r in rows}
    assert "Claude Opus 5.5 (default)" in models
    assert "GPT-6.3-Astra (high)" in models
    assert "official-mistral-5-nano-v2-tp2" not in {r["slug"] for r in rows}
    for r in rows:
        assert r["track"] == "official"
        assert r["tier"] == "official"
        assert "transcript" not in r and "episodes" not in r and "tool_trace" not in r
        assert r["tasks"] == 24 and r["total_runs"] == 72
        assert set(r["domains"]) == {d for d, _, _ in bs.DOMAINS}

    el = json.loads(el_text)
    el_rows = el["rows"]
    assert len(el_rows) >= 6
    el_models = {r["model"] for r in el_rows}
    assert "Claude Opus 5.6 (high)" in el_models
    assert "GPT-6.3 Astra (high)" in el_models
    for r in el_rows:
        assert r["track"] == "elite"
        assert r["tier"] == "elite"
        assert "transcript" not in r and "episodes" not in r and "tool_trace" not in r
        assert r["tasks"] == 24 and r["total_runs"] == 72
        assert set(r["domains"]) == {d for d, _, _ in bs.DOMAINS}

    out = tmp_path / "site"
    assert bs.main(["--out", str(out), "--no-git"]) == 0
    html = (out / "index.html").read_text(encoding="utf-8")
    about_html = (out / "about.html").read_text(encoding="utf-8")
    for needle in ('id="track-switch"', 'data-track="official"', 'data-track="elite"', 'data-track="public"', 'data-track="all"',
                   'id="fb-website"', 'id="g-tip"', 'data-tip="solved"', 'data-tip="quality"',
                   'href="./about.html"', 'class="tier-key"', 'sort: "solved", dir: -1',
                   "Public · Verified API", "Official", "Elite"):
        assert needle in html, needle
    assert "scatter" not in html.lower()
    for needle in ("About BusinessMark", "Solved % vs Quality %", 'id="fb-website"',
                   'property="og:image"', 'name="twitter:card"', 'href="./index.html"'):
        assert needle in about_html, needle
