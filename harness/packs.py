"""BusinessMark eval packs.

A pack is one directory:
    packs/<id>/pack.toml     id, name, version, visibility, reference_model, [[domains]] {id, label}
    packs/<id>/tasks/*.json  task files (current schema)
    packs/<id>/tools/*.json  shared mock tool definitions   } pulled into a task IN PLACE with
    packs/<id>/sops/*.md     shared SOP / policy text        }   {"$ref": "tools/x.json"} etc.
    packs/<id>/fixtures/*.json shared initial-state parts    }   anywhere in the task JSON
    packs/<id>/refs/SPEED_REF.json frozen speed reference

Domains come from the manifests (no hard-coded list). A task's pack is found by walking up from
its file to the nearest pack.toml, so old paths (e.g. the `tasks` symlink) keep working.
"""
from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any, Optional

from sandbox import register_domain

REPO = Path(__file__).resolve().parents[1]
DEFAULT_PACK_ROOTS = [REPO / "packs"]
REF_KEY = "$ref"
REF_DIRS = ("tools", "sops", "fixtures")

TASK_PACK: dict[str, str] = {}          # task_id -> pack id (filled by the loader)
_REGISTERED: dict[str, dict[str, Any]] = {}  # pack id -> manifest
_DEFAULTS_DONE = False


class PackError(ValueError):
    pass


def read_manifest(pack_dir: Path) -> dict[str, Any]:
    p = Path(pack_dir) / "pack.toml"
    with open(p, "rb") as fh:
        man = tomllib.load(fh)
    for key in ("id", "name", "version", "domains"):
        if key not in man:
            raise PackError(f"{p}: missing '{key}'")
    if not man["domains"]:
        raise PackError(f"{p}: needs at least one [[domains]] entry")
    for d in man["domains"]:
        if not isinstance(d, dict) or not d.get("id") or not d.get("label"):
            raise PackError(f"{p}: every [[domains]] entry needs id and label")
    man.setdefault("visibility", "public")
    man["_dir"] = str(Path(pack_dir).resolve())
    return man


def register_pack(pack_dir: Path) -> dict[str, Any]:
    man = read_manifest(pack_dir)
    prev = _REGISTERED.get(man["id"])
    if prev and prev["_dir"] != man["_dir"]:
        raise PackError(f"pack id '{man['id']}' found twice: {prev['_dir']} and {man['_dir']}")
    for d in man["domains"]:
        register_domain(d["id"], d["label"])
    _REGISTERED[man["id"]] = man
    return man


def discover_packs(roots: Optional[list[Path]] = None) -> list[Path]:
    out: list[Path] = []
    for root in roots or DEFAULT_PACK_ROOTS:
        root = Path(root).expanduser()
        if (root / "pack.toml").is_file():
            out.append(root)
            continue
        if root.is_dir():
            out.extend(sorted(p.parent for p in root.glob("*/pack.toml")))
    return out


def ensure_default_packs_registered(extra_roots: Optional[list[Path]] = None) -> list[dict[str, Any]]:
    """Register every pack under the default roots (+ extra roots). Idempotent."""
    global _DEFAULTS_DONE
    if not _DEFAULTS_DONE or extra_roots:
        for d in discover_packs([*DEFAULT_PACK_ROOTS, *(extra_roots or [])]):
            register_pack(d)
        _DEFAULTS_DONE = True
    return list(_REGISTERED.values())


def registered_packs() -> dict[str, dict[str, Any]]:
    return dict(_REGISTERED)


def find_pack_dir(path: Path) -> Optional[Path]:
    p = Path(path).resolve()
    for cand in [p, *p.parents] if p.is_dir() else list(p.parents):
        if (cand / "pack.toml").is_file():
            return cand
    return None


def resolve_refs(obj: Any, pack_dir: Path, _stack: tuple[str, ...] = ()) -> Any:
    """Replace every {"$ref": "<dir>/<file>"} with the file's content, in place of the ref.

    .json -> parsed JSON (refs inside are resolved too); .md/.txt -> text. Refs must point inside
    the pack's tools/, sops/ or fixtures/ dirs.
    """
    if isinstance(obj, dict):
        if set(obj) == {REF_KEY}:
            rel = str(obj[REF_KEY])
            target = (Path(pack_dir) / rel).resolve()
            base = Path(pack_dir).resolve()
            if rel.split("/", 1)[0] not in REF_DIRS or base not in target.parents:
                raise PackError(f"bad $ref '{rel}' (must be inside {'/, '.join(REF_DIRS)}/ of the pack)")
            if rel in _stack:
                raise PackError(f"$ref cycle: {' -> '.join(_stack + (rel,))}")
            if not target.is_file():
                raise PackError(f"$ref target not found: {rel}")
            if target.suffix == ".json":
                return resolve_refs(json.loads(target.read_text(encoding="utf-8")), pack_dir, _stack + (rel,))
            return target.read_text(encoding="utf-8")
        return {k: resolve_refs(v, pack_dir, _stack) for k, v in obj.items()}
    if isinstance(obj, list):
        return [resolve_refs(v, pack_dir, _stack) for v in obj]
    return obj


def load_task_file(fpath: Path) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Raw task dict(s) from one file with $refs resolved, plus the owning pack id (or None)."""
    raw = json.loads(Path(fpath).read_text(encoding="utf-8"))
    pack_dir = find_pack_dir(Path(fpath))
    pack_id = None
    if pack_dir is not None:
        man = _REGISTERED.get(read_manifest(pack_dir)["id"]) or register_pack(pack_dir)
        pack_id = man["id"]
        raw = resolve_refs(raw, pack_dir)
    items = raw if isinstance(raw, list) else [raw]
    return items, pack_id


def task_files(path: Path) -> list[Path]:
    """Task JSON files under a task file, a tasks dir, a pack dir, or a packs root."""
    path = Path(path)
    if path.is_file():
        return [path]
    if (path / "pack.toml").is_file():
        path = path / "tasks"
    elif any(path.glob("*/pack.toml")):
        return [f for d in discover_packs([path]) for f in task_files(d)]
    return sorted(p for p in path.rglob("*.json")
                  if p.name != "schema.json" and not p.name.startswith("_"))


def speed_ref_for_packs(pack_ids: Optional[list[str]] = None) -> Optional[dict[str, Any]]:
    """Merged frozen speed reference over packs (task ids are unique across packs)."""
    ensure_default_packs_registered()
    tasks: dict[str, Any] = {}
    refs: list[str] = []
    for pid, man in _REGISTERED.items():
        if pack_ids is not None and pid not in pack_ids:
            continue
        p = Path(man["_dir"]) / "refs" / "SPEED_REF.json"
        try:
            d = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(d, dict) and isinstance(d.get("tasks"), dict):
            tasks.update(d["tasks"])
            if d.get("reference") and d["reference"] not in refs:
                refs.append(d["reference"])
    if not tasks:
        return None
    return {"reference": "; ".join(refs) or None, "tasks": tasks}
