# BusinessMark leaderboard submissions

The leaderboard is [LEADERBOARD.md](LEADERBOARD.md) (data: `leaderboard.json`). CI rebuilds both
from `submissions/` on every push to `main`. Do not edit them by hand.

## What a submission is

One folder, `leaderboard/submissions/<slug>/`:

```
submission.json                   metadata (schema: submission.schema.json)
README.md                         optional: a few lines about the run
episodes/<task_id>.r<N>.json.gz   one file per episode: 24 tasks x 3 runs = 72 files
```

Only full runs count: all 24 tasks of the official packs (`core`, `local-seo`, `web-delivery`),
3 runs each, base config, on the current `main`. Episodes that ended in `api_error` are not
accepted; rerun those episodes first (the API harness can do this with `--checkpoint` and `--resume`).

## How to submit

1. Run the full benchmark on a clean checkout of `main` (see the main README):

   ```bash
   python3 harness/bm.py run --packs all -- \
     --endpoint URL --api-format openai --model MODEL --runs 3 --out runs/MODEL.json \
     --checkpoint runs/MODEL.episodes.jsonl
   ```

   Agent CLIs: `harness/run_subscription_eval.py --cli ... --tasks packs --runs 3` (set `runner` to `cli`).

2. Write a metadata file, for example `meta.json`:

   ```json
   {
     "model": {"name": "Example Model 1", "provider": "Example Labs", "access": "api",
               "api_model_id": "example-model-1"},
     "sampling": {"temperature": 0.6, "top_p": 0.95},
     "extra_body": {},
     "runner": "api",
     "harness_commit": "<full 40-character commit of main you ran>",
     "submitter": {"github": "your-github-handle"},
     "trust_tier_requested": "community",
     "notes": "optional, max 2000 characters"
   }
   ```

   Open-weights models use `"access": "open-weights"` with `hf_repo` (`org/name`) and
   `hf_commit` (40 characters) instead of `api_model_id`, and an `engine` object:
   `{"name": "vllm", "version": "0.x.y", "quant": "fp8"}`.

3. Build the bundle. `prepare` fills in the slug, packs, task hashes, credit and claimed score,
   then runs the same check as CI:

   ```bash
   python3 tools/leaderboard.py prepare runs/MODEL.json --meta meta.json \
     --out leaderboard/submissions/<slug>
   ```

4. Open a pull request that adds only that folder. CI replays every episode and comments PASS or
   FAIL on the PR. A maintainer merges it. Submissions are immutable: to change one, add a new
   slug (for example `<slug>-v2`).

## What CI checks

CI runs only `main`'s code. Files in the PR are read as data and are never executed.

- The PR adds files under one `leaderboard/submissions/<slug>/` folder and changes nothing else.
- `submission.json` matches the schema. Only a GitHub handle identifies the submitter.
- All 72 episodes are present, with no duplicates, no extra files and no symlinks.
- `task_hashes` (SHA-256 of each task) and `packs` versions equal `main`'s.
- Every episode is **replayed**: a fresh sandbox is built from `main`'s task, every tool call in
  the transcript runs again, and every tool reply and tool trace entry must equal what `main`
  returns. Every user message must come from the task's scripted user simulator or the harness.
  The final state is the replayed state, and `main`'s grader scores it. Saved scores and saved
  final states are never trusted; they must match the replay exactly.
- The claimed Solved and Quality equal the replayed result.

## Trust tiers

| tier | how a row gets it | what it proves |
|---|---|---|
| **Community** | CI replay and regrade pass, and a maintainer merges the PR. | The transcripts are consistent with `main` and score as claimed. |
| **Verified API** | Kindling AI runs the full benchmark itself against the official API of the model. | The score comes from the named model. |
| **Verified Local** | Kindling AI runs BusinessMark Light (6 tasks x 1 run) on the stated open weights, engine and quant. The Light prediction must be within Light's calibrated error bound (the worst leave-one-model-out error, `loo_abs_error_pts.max` in `light/calibration.json`) of the submission's Quality. | The submitted weights behave like the submitted run. |

Maintainers record Verified tiers in `verified.json`:

```json
{"submissions": {"<slug>": {"tier": "verified-api", "date": "YYYY-MM-DD", "note": "..."}}}
```

The Verified Local spot check is:

```bash
python3 tools/leaderboard.py light-check leaderboard/submissions/<slug> runs/<light-run>.json
```

`LEADERBOARD.md` lists Verified rows first. Community rows are in a separate table.

## Limits

- Replay proves that a transcript is consistent and scores as claimed. It cannot prove which
  model wrote it. A person could write a transcript by hand. That is why Community rows are
  separate from Verified rows.
- Speed comes from the wall times in the episodes, which the submitter measured. CI does not
  check it.
- When `main` changes a task, older bundles no longer match the task hashes. They move to the
  "Not listed" section of `LEADERBOARD.md` until a new run is submitted.
