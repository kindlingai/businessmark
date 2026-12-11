# BusinessMark Light

A fast screen: 6 tasks x 1 run. Use it to decide whether a new model, quant or recipe is worth a full
BusinessMark run (24 tasks x 3 runs, 8-16 h for slow thinking models on local hardware). It is not a
leaderboard entry. Published numbers still come from the full run.

## Tasks (fixed)

| task | pack | why |
|---|---|---|
| bm-acct-03 | core | separates mid models; low run-to-run noise |
| bm-appt-03 | core | strong spread between tiers |
| bm-ops-02 | core | picked in every cross-run fold |
| bm-sec-03 | core | catches weak tool use (Qwen4 0.21) |
| bm-web-01 | web-delivery | picked in every fold |
| bm-web-03 | web-delivery | hard fail for weak models |

The files in `light/tasks/` are symlinks to the pack task files, so the graders, fixtures and
critical checks are exactly those of the full benchmark.

## Run

Always use the model's optimal settings (recipe or model defaults). Do not force low effort to save time.

    # from the repo root
    # local OpenAI-compatible server (same targets as tools/probe_api.py)
    python3 light/bm_light.py run "local:http://HOST:PORT/v1|MODEL" --out runs/light/NAME.json
    # subscription CLI
    python3 light/bm_light.py run --cli claude --model claude-haiku-5-5 --out runs/light/NAME.json
    # score any existing result that holds the 6 tasks (uses run 1)
    python3 light/bm_light.py score runs/full/claude_opus-5-5.json

Extra harness args go after `--` (for example `-- --extra-body '{...}'` only when that IS the model's
recommended setting). Local runs write `NAME.episodes.jsonl`; after a server failure, repeat the same
command with `--resume`.

Output: Light % (mean task score; failed critical check = 0), predicted full Quality with error
bounds, the neighbor models on the same Light scale, serial wall time, per-task scores, and a warning
if any episode hit an api_error.

## Accuracy (13 models, each with a full 72-episode run; `calibration.json`)

Every single run (r1, r2, r3) of every model counts, so run-to-run noise is inside these numbers.

| measure | Light (6 tasks, 1 run) | all 24 tasks, 1 run (for scale) |
|---|---|---|
| Pearson vs full Quality | 0.76-0.96 per run (mean 0.87) | 0.94 |
| Spearman vs full Quality | 0.83-0.95 | 0.82-0.91 |
| Spearman vs leaderboard order (Solved, then Quality) | 0.85-0.89 | 0.84-0.92 |
| Predicted Quality error (leave-one-model-out) | mean 2.4 pts, 9 in 10 within 3.4 pts, worst 13.4 pts | mean 2.1 pts |

Honest floor: the task set was chosen with all 3 runs in view. When we chose subsets on 2 runs and
tested on the 3rd, 4-7 task subsets held Spearman 0.70-0.79. Use 0.75 as the expected rank
correlation on a truly new model.

What Light can and cannot tell you:

- It separates tiers well: frontier (full >= 95%) scores 99.7-100% on Light every run; Haiku 94-99%;
  GLM-5.3-Flash / GPT-6-Luna 76-97%; Qwen4-35B and GLM-5.3 low effort 49-96%.
- It cannot order models inside the frontier tier. Opus, Neon, Astra, Sonnet, Sol, Carbon, Terra and
  Hydrogen all score about 100% on Light, so a perfect Light score means "run the full benchmark",
  not "ties with Opus". The prediction for 100% Light is 96.9%, the middle of that tier.
- Weak models are noisy on single runs (Qwen4: 67, 96, 63). A Light score below 99% is a reliable
  "not frontier" signal, but the exact value moves +/- 15 pts between runs for weak models.
- It does not estimate Solved pass^3; that needs 3 runs per task.

## Wall time (serial, concurrency 1, from the full runs)

Median model 15.9 min. Qwen4-35B 8.0, Sonnet 10.2, Terra 10.8, Haiku 13.7, Astra 13.8, Opus 15.8,
GLM-5.3 low effort 15.9, Hydrogen 18.3, Sol 19.6, Luna 22.5, GLM-5.3-Flash 32.5, Neon 32.8, Carbon 60.7.
Slow thinking models (GLM-5.3 at default thinking: 209-1421 s per task) need `--concurrency 6`
on a server with 6+ slots to stay near 20 min; per-request speed drops under load, so measure first.

## Files

- `bm_light.py` runner and scorer
- `calibration.json` fit, error bounds, per-model reference Light scores and wall times
- `extract_matrix.py` -> `matrix.json` (per model, task, run: score, wall, critical) from the full results
- `select_subset.py`, `robustness.py`, `accuracy.py` the selection and validation analysis
- `calibrate.py` rebuilds `calibration.json`; rerun it when a new full 72-episode run lands
  (`python3 light/extract_matrix.py light/matrix.json runs/full/*.json && python3 light/calibrate.py`)

## Live validation

| run | Light | predicted Quality | full Quality | error | wall |
|---|---|---|---|---|---|
| Haiku 5.5, claude CLI, 2026-12-11 (new run, not in the fit) | 100.00% | 96.87% | 94.16% | 2.7 pts | 12.9 min serial |
| GLM-5.3 int4 low effort (run 1 of its full run, in the fit) | 76.80% | 87.50% | 79.43% | 8.1 pts | 15.9 min serial |

Haiku shows the top-tier limit: a perfect Light score, but its full Quality is 94%. GLM low effort shows
the weak-model noise: web-01 scored 0.0 on run 1, and the miss is outside the typical 3.4-pt band.

## Machine-readable output

`run` writes three files next to `--out NAME.json`:
- `NAME.json` and `NAME.md`: the standard BusinessMark result and report (same schema as a full run, 6 episodes).
- `NAME.light.json` (schema `bm-light-v1`): `light_pct`, `predicted_quality`, `bound_typ` (p90 error, pts),
  `bound_max`, `serial_wall_min` (sum of episode walls), `run_wall_min` (real elapsed), `api_errors`
  (task ids; must be empty to accept), `tasks` (task -> score), `file`, `cmd`.
`score RESULT.json --json` prints the same object for an existing result.
