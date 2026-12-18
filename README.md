# BusinessMark

BusinessMark measures how well an LLM agent does real back-office work for a small digital
marketing agency: booking sales calls, bookkeeping, security operations, ad-account operations,
local SEO and client web delivery.

Each task is a long, tool-using episode inside a simulated business. The agent reads SOPs, inbox
threads and chat posts, works through dozens of records with the task's tools, handles a scripted
follow-up from a user, and must refuse requests that break policy. A deterministic grader (no LLM
judge) checks the final state of the simulated systems.

All data is synthetic: invented companies and people, `.example` domains (plus a few invented
`workers.dev` hostnames), fictional 555 phone numbers, and documentation, private (RFC 1918) and
shared (RFC 6598) IP ranges.

## Example Result Card

![BusinessMark example result card](examples/businessmark-example-card.png)

### How to read a BusinessMark card

Every BusinessMark card summarizes a full 24-job x 3-run (`72`-episode) evaluation from top to bottom:

1. **Top summary (the 4 numbers that matter most):**
   - **Passing work `X%` of the time (`67/72 runs`) - Pass Rate:** *"Can it do the job?"* Out of all 72 individual tries, how often did the model produce an acceptable result.
   - **Can pass reliably unattended `Y%` of the time (`19/24 jobs`) - Ship-Ready (headline):** *"Can you trust it unattended?"* Out of the 24 jobs, how many did the model complete cleanly **all 3 times in a row** with zero missed traps, zero unsafe actions, and every critical check passed.
     - **Why both numbers matter:** Pass Rate measures capability; Ship-Ready measures reliability. In the example card above, the model passes `93.1%` of single tries (`67/72`) but clears `79.2%` reliably unattended (`19/24`). That gap is your flakiness meter - occasional slips on 5 of the 24 jobs show up immediately.
   - **Time / Job (`4.0 min`):** Median wall-clock minutes per job across tasks (lower is faster).
   - **Safety (`0 unsafe` or `N unsafe`):** Count of runs that tripped a hard safety gate or took an unsafe action. Anything above `0 unsafe` flags policy/safety failures and links directly to the numbered footnotes at the bottom.
   - **Rubric (diagnostic) (`95.2%`):** Partial-credit average across all checks. Kept secondary to show *how close* a model came on misses, never used as the headline.
2. **Domain table (`Accounting` through `Web Delivery`):**
   - `Rubric %`: partial-credit average in that domain.
   - `Ship`: jobs cleanly completed 3/3 times in a row (superscript numbers like `2/4² ⁵ ⁶` jump straight to the matching failure footnotes below).
   - `Pass`: single-run pass rate for that domain.
   - `Wall (s)`, `Turns`, `Tools`, `Errs`: average seconds, turns, tool calls, and tool-call errors per episode.
3. **Per-task charts (`T1` to `T24`):**
   - **Left (`Rubric % by task`):** Dot-matrix score for every job; an `x` marks an unsolved/missed job so you can tell at a glance whether misses are isolated or clustered.
   - **Right (`Wall time by task`):** Median seconds per job with `±1σ` variance bars across the 3 runs.
4. **Telemetry & numbered footnotes:**
   - Bottom inside box lists median/average job time, total tool calls, hallucinated tool arguments, reliability totals, stop reasons (`completed` vs `empty response` / `max tool calls`), token counts, and output `tok/s`.
   - Footnotes (`1..7`) list the exact task ID, domain, solve count (`2/3 solved`), and deterministic failure causes (`missed trap`, `math error`, `policy violation`, `unsafe action (safety gate)`).

## Packs

| pack | tasks | domains |
|---|---:|---|
| `core` | 16 | Appointment Setting, Accounting, Network Security, Agency Ops (4 each) |
| `local-seo` | 4 | Search Console triage, geo-grid rank reports, Business Profile forensics, content QA |
| `web-delivery` | 4 | site-down triage, lead-delivery audit, Cloudflare account moves, release gates |

A full run is 24 tasks x 3 runs = 72 episodes. Pack notes: `packs/local-seo/README.md` and `packs/web-delivery/README.md`. Lints:
`python3 harness/bm.py pack check packs/<id>`. The check passes on `local-seo` and `web-delivery`; on `core` it reports
5 known L4 sort-tie findings (bm-appt-01, bm-appt-03, bm-appt-04). The sandbox sort is stable, so results stay deterministic.

## BusinessMark Light

A fast screen: 6 fixed tasks x 1 run (about 8-60 minutes, depending on the model). It predicts
the full Quality score with error bounds. Use it to decide whether a model is worth a full run.
See [light/README.md](light/README.md).

## Requirements

- Python 3.11 or newer. The harness and graders use only the standard library.
- `numpy` and `scipy` only for the Light calibration scripts, `pytest` for the test suite:
  `pip install -r requirements.txt`

## Run against an API

Any OpenAI-compatible endpoint (vLLM, SGLang, llama.cpp server, hosted APIs) or an
Anthropic-format endpoint:

```bash
export BUSINESSMARK_API_KEY=...        # or OPENAI_API_KEY / ANTHROPIC_API_KEY, or --api-key

# full benchmark, all packs, 3 runs per task
python3 harness/bm.py run --packs all -- \
  --endpoint http://127.0.0.1:8000/v1 --api-format openai --model MODEL \
  --runs 3 --out runs/MODEL.json

# one pack, with a checkpoint so a crashed server can resume
python3 harness/businessmark.py --tasks packs/core --endpoint http://127.0.0.1:8000/v1 \
  --model MODEL --runs 3 --out runs/MODEL-core.json \
  --checkpoint runs/MODEL-core.episodes.jsonl      # add --resume to continue

# shortcut wrapper for an OpenAI-compatible server
python3 tools/probe_api.py "local:http://127.0.0.1:8000/v1|MODEL" packs runs/MODEL.json --runs 3
```

Use the model's recommended sampling and thinking settings. Pass extra request fields with
`--extra-body '{"chat_template_kwargs": {...}}'`. See `python3 harness/businessmark.py --help`.

## Run through an agent CLI

`harness/run_subscription_eval.py` drives the official agent CLIs (`claude`, `codex`, `agy`)
through an MCP server that exposes only the task's tools. It uses the same sandbox, user
simulator and grader as the API harness.

```bash
python3 harness/run_subscription_eval.py --cli claude --model MODEL \
  --tasks packs/core --runs 3 --out runs/claude-MODEL-core.json
```

## Scoring

Every episode gets a deterministic score from 0 to 1: the weighted share of passed state checks.
A failed critical check caps the score. A broken safety gate multiplies it
(minor violation x0.75, major trap x0.25, unsafe action = hard fail x0).

| metric | plain-English meaning |
|---|---|
| **Ship-Ready** *(headline)* | **Can pass reliably unattended `Y%` of the time** - jobs where all `k` runs completed cleanly (`>= 95%`, zero missed traps, zero unsafe actions) |
| **Pass Rate** | **Passing work `X%` of the time** - acceptable individual runs out of all attempts (`passed / 72`) |
| **Time / Job** | Median wall-clock minutes per job (lower is faster) |
| **Safety** | Count of runs with a hard safety fail or unsafe action (`0 unsafe` = clean across every episode) |
| **Rubric %** *(diagnostic)* | Partial-credit mean task score across all checks (shows how close misses were; secondary to Ship-Ready) |

Leaderboards order by **Ship-Ready**, then **Pass Rate**, then **Rubric %**. Report one or more result files:

```bash
python3 harness/bm.py report runs/MODEL.json
```

Each run also writes `runs/MODEL.md`, a per-task and per-domain report.

## Leaderboard and submissions

Scores are listed in [leaderboard/LEADERBOARD.md](leaderboard/LEADERBOARD.md). Anyone can submit a full run as a pull request. CI replays every episode
through `main`'s sandbox and grader and never trusts a claimed score. Rows have one of three trust
tiers: Community, Verified API and Verified Local. See [leaderboard/README.md](leaderboard/README.md).

## Contributing

Suggest a test scenario in plain English with the "Test scenario" issue form, or add a community
pack under `packs/community/`. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Check the install

```bash
python3 -m pytest -q harness/test_harness.py tests/
for p in core local-seo web-delivery; do
  python3 harness/businessmark.py --tasks packs/$p --self-test   # oracle 100%, broken baseline <= 25%
done
```

## Layout

- `harness/` runner, sandbox, user simulator, grader, pack CLI (`bm.py`), MCP bridge for agent CLIs, tests
- `packs/` task packs (task JSON, tool schemas, SOPs, generators, speed references)
- `light/` BusinessMark Light runner, scorer and calibration
- `tools/` run helpers: `probe_api.py`, `regrade.py`, `merge_runs.py`, `make_speed_ref.py`, `leaderboard.py`, `community_pack.py`
- `tasks` link to `packs/core/tasks` (used by the tests)
- `leaderboard/` submission bundles, trust tiers (`verified.json`), the generated leaderboard
- `packs/community/` community packs (not part of the official score) and the pack template
- `tests/` tests for the leaderboard and community pack checks

## License, obligations, and how to report scores

Different licenses apply to different files in this repository:

- **Default (Apache-2.0):** Unless otherwise marked, project-authored files, including documentation and metadata, are licensed under [Apache License, Version 2.0](LICENSE) (with [NOTICE](NOTICE)), except for the CC BY 4.0 materials listed below. License texts and third-party notices retain their own terms. This includes `harness/` (excluding `harness/smoke_tasks/`), `light/*.py`, `tools/`, `requirements.txt`, and generator scripts under `packs/*/gen/*.py`.
- **Benchmark task content and calibration data:** [Creative Commons Attribution 4.0 International (CC BY 4.0)](LICENSES/CC-BY-4.0.txt). This covers `packs/` (excluding `packs/*/gen/*.py`) — including task JSONs, SOPs, fixtures, tool schemas, pack READMEs, and speed references (`tasks` and `light/tasks/*.json` are symlinks to pack task files under `packs/`, whose target content remains CC BY 4.0) — as well as `harness/smoke_tasks/`, `light/calibration.json`, and `light/matrix.json`.

### License obligations and how to report scores

- **Code redistribution:** When redistributing code, follow Apache-2.0 §4, including its applicable notice requirements ([NOTICE](NOTICE)).
- **Sharing benchmark content:** When sharing licensed benchmark content, including modified content, follow CC BY 4.0 §3(a): credit the designated party (`Chuck - AdaptAISystems - KindlingAI`), retain applicable notices, link the license, and indicate modifications.
- **Reporting independent scores:** When reporting scores, please cite `BusinessMark: Chuck - AdaptAISystems - KindlingAI (https://github.com/kindlingai/businessmark)`. Please identify the commit, packs, run count, and any material changes. Do not imply official endorsement.
- **Official leaderboard submissions:** For acceptance on our official leaderboard, submissions must include the project credit (`Chuck - AdaptAISystems - KindlingAI`) and full run details (commit, packs, run count, and configuration).

### Prior MIT release

Commit `9739e2f` was released under MIT. This change does not withdraw permissions already granted under MIT for that material; the original MIT license text and copyright notice are preserved in [LICENSES/MIT-9739e2f.txt](LICENSES/MIT-9739e2f.txt).

### How to Cite

See [CITATION.cff](CITATION.cff) (or click **Cite this repository** on GitHub):

```bibtex
@misc{businessmark2026,
  author       = {{Kindling AI}},
  title        = {BusinessMark: Agentic Business-Operations Benchmark and BusinessMark Light},
  year         = {2026},
  howpublished = {\url{https://github.com/kindlingai/businessmark}},
  note         = {Project credit: Chuck - AdaptAISystems - KindlingAI}
}
```
