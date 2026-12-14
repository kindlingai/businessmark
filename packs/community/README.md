# Community packs

Packs in this folder are written by the community. They are **not** part of the official
BusinessMark score. `--packs all` and the leaderboard use only the official packs in `packs/`.
You can run a community pack yourself:

```bash
python3 harness/bm.py run --pack packs/community/<pack-id> -- \
  --endpoint http://127.0.0.1:8000/v1 --model MODEL --runs 3 --out runs/MODEL-<pack-id>.json
```

To add a pack, copy `_template/` and follow [CONTRIBUTING.md](../../CONTRIBUTING.md).
If you have a scenario idea but do not want to write the JSON, open a
"Test scenario" issue instead.

Rules that CI checks on every pack PR:
- The PR changes files in one `packs/community/<pack-id>/` folder only.
- `pack.toml` has `license = "CC-BY-4.0"` and `id` equals the folder name. The id is not an
  official pack id.
- Every `task_id` starts with `<pack-id>-` and is not an official task id.
- Data files only: `.json`, `.md`, `.toml`, `.csv`, `.txt`. No code, no license files, no symlinks.
  At most 2 MB per file and 10 MB per pack.
- `python3 harness/bm.py pack check packs/community/<pack-id>` passes (schema, PII scan, lints,
  oracle and broken-baseline trajectories).

All packs in this folder are licensed under CC BY 4.0 (see `LICENSES/`).
