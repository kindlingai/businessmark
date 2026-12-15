#!/usr/bin/env python3
"""BusinessMark community pack intake check.

  community_pack.py check packs/community/<pack-id> [--json OUT.json] [--md OUT.md] [--skip-oracle]
        Exit 0 = PASS, 1 = FAIL.

Checks, in order:
  1. Folder layout: the folder is packs/community/<pack-id>/, no symlinks, only data files
     (.json .md .toml .csv .txt, plus .gitkeep), no LICENSE/COPYING files, size limits.
  2. pack.toml: id equals the folder name, `license = "CC-BY-4.0"`, the id is not an official
     pack id and does not start with '_'.
  3. Task ids: every task_id starts with "<pack-id>-" and does not reuse an official task id.
  4. main's quality gate: `python3 harness/bm.py pack check <dir>` (schema, PII scan, lints,
     oracle trajectory = 100, broken baseline <= 25). It runs in a subprocess with a time limit.
In CI this file and harness/ come from main. The pack folder is read as data only.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import leaderboard as lb  # noqa: E402

LICENSE_ID = "CC-BY-4.0"
PACK_ID_RE = re.compile(r"^[a-z][a-z0-9-]{2,40}$")
ALLOWED_SUFFIXES = {".json", ".md", ".toml", ".csv", ".txt"}
ALLOWED_NAMES = {".gitkeep"}
BANNED_STEMS = {"license", "licence", "copying", "unlicense"}
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_PACK_BYTES = 10 * 1024 * 1024
MAX_FILES = 300
PACK_CHECK_TIMEOUT_S = 900


def _layout_errors(d: Path) -> list[str]:
    errs: list[str] = []
    total = n = 0
    for dirpath, dirnames, filenames in os.walk(d, followlinks=False):
        for name in sorted(dirnames + filenames):
            p = Path(dirpath) / name
            rel = p.relative_to(d).as_posix()
            if p.is_symlink():
                errs.append(f"{rel}: symlinks are not allowed")
                continue
            if p.is_dir():
                continue
            n += 1
            size = p.stat().st_size
            total += size
            stem = name.split(".")[0].lower()
            if stem in BANNED_STEMS:
                errs.append(f"{rel}: license files are not allowed; packs are CC BY 4.0 (set `license` in pack.toml)")
            elif name not in ALLOWED_NAMES and p.suffix.lower() not in ALLOWED_SUFFIXES:
                errs.append(f"{rel}: file type not allowed (allowed: {', '.join(sorted(ALLOWED_SUFFIXES))}); "
                            "packs are data only, no code or binaries")
            if size > MAX_FILE_BYTES:
                errs.append(f"{rel}: {size / 1e6:.1f} MB; the limit per file is {MAX_FILE_BYTES / 1e6:.0f} MB")
    if n > MAX_FILES:
        errs.append(f"{n} files; the limit is {MAX_FILES}")
    if total > MAX_PACK_BYTES:
        errs.append(f"pack is {total / 1e6:.1f} MB; the limit is {MAX_PACK_BYTES / 1e6:.0f} MB")
    return errs


def _task_ids(d: Path) -> tuple[list[str], list[str]]:
    ids: list[str] = []
    errs: list[str] = []
    tdir = d / "tasks"
    files = sorted(tdir.glob("*.json")) if tdir.is_dir() else []
    if not files:
        errs.append("tasks/: no task files (*.json)")
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            errs.append(f"tasks/{f.name}: not valid UTF-8 JSON ({exc})")
            continue
        for item in data if isinstance(data, list) else [data]:
            tid = item.get("task_id") if isinstance(item, dict) else None
            if not isinstance(tid, str):
                errs.append(f"tasks/{f.name}: every task needs a string task_id")
            else:
                ids.append(tid)
    return ids, errs


def check(pack_dir: Path, skip_oracle: bool = False) -> dict[str, Any]:
    d = Path(pack_dir)
    rep: dict[str, Any] = {"kind": "pack", "slug": d.name, "ok": False, "errors": [], "pack_check_output": ""}
    errs: list[str] = rep["errors"]
    if d.is_symlink() or not d.is_dir():
        errs.append(f"{d}: pack folder not found")
        return rep
    if d.parent.name != "community" or d.parent.parent.name != "packs":
        errs.append(f"{d}: community packs live in packs/community/<pack-id>/")
    pid = d.name
    if pid.startswith("_"):
        errs.append(f"{pid}: folders starting with '_' are maintainer templates")
    elif not PACK_ID_RE.match(pid):
        errs.append(f"{pid}: pack id must be 3-41 chars: lowercase letters, digits, '-', starting with a letter")
    errs += _layout_errors(d)

    man: dict[str, Any] = {}
    try:
        with open(d / "pack.toml", "rb") as fh:
            man = tomllib.load(fh)
    except FileNotFoundError:
        errs.append("pack.toml is missing")
    except tomllib.TOMLDecodeError as exc:
        errs.append(f"pack.toml: not valid TOML ({exc})")
    if man:
        if man.get("id") != pid:
            errs.append(f"pack.toml: id {man.get('id')!r} must equal the folder name {pid!r}")
        if man.get("license") != LICENSE_ID:
            errs.append(f'pack.toml: add `license = "{LICENSE_ID}"` (community packs are CC BY 4.0)')
    official_ids = {lb.packs_mod.read_manifest(p)["id"] for p in lb.packs_mod.discover_packs([ROOT / "packs"])}
    if pid in official_ids or man.get("id") in official_ids:
        errs.append(f"{pid}: this id belongs to an official pack")

    ids, terrs = _task_ids(d)
    errs += terrs
    official_tasks = set(lb.official_tasks())
    for tid in ids:
        if not tid.startswith(pid + "-"):
            errs.append(f"task_id {tid!r} must start with '{pid}-'")
        if tid in official_tasks:
            errs.append(f"task_id {tid!r} is an official task id")
    if errs:  # do not run the quality gate on a folder that already failed the intake rules
        return rep

    cmd = [sys.executable, str(ROOT / "harness" / "bm.py"), "pack", "check", str(d.resolve())]
    if skip_oracle:
        cmd.append("--skip-oracle")
    try:
        cp = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=PACK_CHECK_TIMEOUT_S)
        out = (cp.stdout or "") + (cp.stderr or "")
        rep["pack_check_output"] = out
        passed = cp.returncode == 0 and "RESULT: PASS" in out
    except subprocess.TimeoutExpired:
        passed = False
        errs.append(f"`bm pack check` took longer than {PACK_CHECK_TIMEOUT_S} s")
    if not passed and not errs:
        errs.append("`bm pack check` did not pass; see its output below")
    rep["ok"] = passed and not errs
    return rep


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="community_pack.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("check")
    p.add_argument("dir", type=Path)
    p.add_argument("--json")
    p.add_argument("--md")
    p.add_argument("--skip-oracle", action="store_true")
    a = ap.parse_args(argv)
    rep = check(a.dir, skip_oracle=a.skip_oracle)
    md = lb.render_pack_md(rep)
    if a.json:
        Path(a.json).write_text(json.dumps(rep, indent=2) + "\n")
    if a.md:
        Path(a.md).write_text(md)
    print(md)
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
