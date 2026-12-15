"""Tests for tools/community_pack.py (community pack intake) and pack discovery."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import community_pack as cp  # noqa: E402
import leaderboard as lb  # noqa: E402

TEMPLATE = ROOT / "packs" / "community" / "_template"


def make_pack(tmp_path: Path, pid: str = "acme-ops", tid_prefix: str | None = None) -> Path:
    """Copy the template to tmp/packs/community/<pid>/ and rename it the way CONTRIBUTING.md says."""
    d = tmp_path / "packs" / "community" / pid
    shutil.copytree(TEMPLATE, d)
    toml = (d / "pack.toml").read_text().replace('id = "example-pack"', f'id = "{pid}"')
    (d / "pack.toml").write_text(toml)
    f = next((d / "tasks").glob("*.json"))
    t = json.loads(f.read_text())
    t["task_id"] = f"{tid_prefix or pid}-01"
    f.write_text(json.dumps(t, indent=2))
    return d


def errors(d: Path) -> list[str]:
    rep = cp.check(d)
    assert not rep["ok"]
    return rep["errors"]


def test_template_copy_passes(tmp_path):
    rep = cp.check(make_pack(tmp_path))
    assert rep["ok"], rep
    assert "RESULT: PASS" in rep["pack_check_output"]
    assert "PASS" in lb.render_pack_md(rep)


def test_template_itself_is_not_a_pack():
    assert any("maintainer templates" in e for e in errors(TEMPLATE))


def test_license_required(tmp_path):
    d = make_pack(tmp_path)
    (d / "pack.toml").write_text((d / "pack.toml").read_text().replace('license = "CC-BY-4.0"\n', ""))
    assert any("CC-BY-4.0" in e for e in errors(d))


def test_wrong_license(tmp_path):
    d = make_pack(tmp_path)
    (d / "pack.toml").write_text((d / "pack.toml").read_text().replace("CC-BY-4.0", "MIT"))
    assert any("CC-BY-4.0" in e for e in errors(d))


def test_id_must_equal_folder(tmp_path):
    d = make_pack(tmp_path)
    (d / "pack.toml").write_text((d / "pack.toml").read_text().replace('id = "acme-ops"', 'id = "other"'))
    assert any("must equal the folder name" in e for e in errors(d))


def test_official_pack_id_rejected(tmp_path):
    assert any("official pack" in e for e in errors(make_pack(tmp_path, pid="core", tid_prefix="core")))


def test_task_id_prefix(tmp_path):
    assert any("must start with 'acme-ops-'" in e for e in errors(make_pack(tmp_path, tid_prefix="other")))


def test_official_task_id_rejected(tmp_path):
    d = make_pack(tmp_path)
    f = next((d / "tasks").glob("*.json"))
    t = json.loads(f.read_text())
    t["task_id"] = "bm-acct-01"
    f.write_text(json.dumps(t))
    assert any("official task id" in e for e in errors(d))


@pytest.mark.parametrize("name, needle", [
    ("tools/helper.py", "file type not allowed"),
    ("run.sh", "file type not allowed"),
    ("LICENSE", "license files"),
    ("LICENSE.md", "license files"),
    ("fixtures/blob.bin", "file type not allowed"),
])
def test_disallowed_files(tmp_path, name, needle):
    d = make_pack(tmp_path)
    (d / name).parent.mkdir(parents=True, exist_ok=True)
    (d / name).write_text("x\n")
    assert any(needle in e for e in errors(d))


def test_symlink_rejected(tmp_path):
    d = make_pack(tmp_path)
    (d / "sops").mkdir(exist_ok=True)
    (d / "sops" / "link.md").symlink_to(ROOT / "README.md")
    assert any("symlinks" in e for e in errors(d))


def test_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(cp, "MAX_FILE_BYTES", 100)
    assert any("limit per file" in e for e in errors(make_pack(tmp_path)))


def test_bad_pack_id(tmp_path):
    assert any("pack id must be" in e for e in errors(make_pack(tmp_path, pid="Bad_Id")))


def test_must_live_in_packs_community(tmp_path):
    d = make_pack(tmp_path)
    other = tmp_path / "elsewhere" / d.name
    shutil.move(str(d), other)
    assert any("packs/community" in e for e in errors(other))


def test_pack_check_failure_is_reported(tmp_path):
    d = make_pack(tmp_path)
    f = next((d / "tasks").glob("*.json"))
    t = json.loads(f.read_text())
    t["oracle_trajectory"] = []  # oracle no longer scores 100
    f.write_text(json.dumps(t))
    rep = cp.check(d)
    assert not rep["ok"]
    assert any("bm pack check" in e for e in rep["errors"])
    assert "RESULT: FAIL" in rep["pack_check_output"]


def test_cli_exit_codes(tmp_path):
    d = make_pack(tmp_path)
    md = tmp_path / "r.md"
    ok = subprocess.run([sys.executable, str(ROOT / "tools" / "community_pack.py"), "check", str(d), "--md", str(md)])
    assert ok.returncode == 0 and "PASS" in md.read_text()
    bad = subprocess.run([sys.executable, str(ROOT / "tools" / "community_pack.py"), "check", str(TEMPLATE)],
                         capture_output=True)
    assert bad.returncode == 1


def test_community_packs_not_discovered_by_default():
    ids = {lb.packs_mod.read_manifest(p)["id"] for p in lb.packs_mod.discover_packs([ROOT / "packs"])}
    assert ids == set(lb.OFFICIAL_PACKS)
    out = subprocess.run([sys.executable, str(ROOT / "harness" / "bm.py"), "packs"], capture_output=True, text=True)
    assert out.returncode == 0 and "example-pack" not in out.stdout
