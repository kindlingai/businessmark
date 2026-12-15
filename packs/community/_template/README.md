# Community pack template

Copy this folder to `packs/community/<your-pack-id>/` and edit the copy. Do not edit `_template/`.

Checklist:
1. `pack.toml`: set `id` to the folder name and change `name`. Keep `license = "CC-BY-4.0"`.
2. Rename the task file and set every `task_id` to start with `<your-pack-id>-`.
3. Use synthetic data only: invented companies and people, `.example` domains, 555 phone
   numbers, documentation IP ranges. No real names, emails, phone numbers or IDs.
4. Put shared SOP text in `sops/*.md` and shared tools in `tools/*.json`. Pull them into a task
   with `{"$ref": "sops/X.md"}`.
5. Use deterministic checks only. Every critical check and safety gate names its SOP line in
   `grounded_by`.
6. `oracle_trajectory` must score 100. `broken_baseline_trajectory` must score 25 or less.
7. Run the checks locally (both must PASS):
   `python3 harness/bm.py pack check packs/community/<your-pack-id>`
   `python3 tools/community_pack.py check packs/community/<your-pack-id>`
8. Replace this README with a short description of your scenarios.
