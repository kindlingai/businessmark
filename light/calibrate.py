"""Build light/calibration.json: map a BusinessMark Light score (6 tasks, 1 run) to predicted full Quality.
Inputs: light/matrix.json (from extract_matrix.py over the full 72-episode result JSONs).
Every single run (r1, r2, r3) of every model is one calibration point, so run-to-run noise is inside the error bounds."""
import json, sys, statistics as st
from pathlib import Path
import numpy as np
from scipy.stats import pearsonr, spearmanr
HERE = Path(__file__).parent
M = json.load(open(sys.argv[1] if len(sys.argv) > 1 else HERE / 'matrix.json'))
light = sorted('bm-' + p.stem[3:].replace('_', '-') for p in (HERE / 'tasks').glob('bm_*.json'))
models = list(M)
L = np.array([[np.mean([0.0 if r['crit'] else r['score'] for t in light for r in M[m]['tasks'][t] if r['run'] == k]) * 100
               for k in (1, 2, 3)] for m in models])           # models x runs, Light % per single run
Q = np.array([M[m]['headline']['businessmark_score_pct'] for m in models])
SOL = np.array([M[m]['headline']['solved_pow_k_tasks'] for m in models])
wall = {m: sum(st.median(r['wall'] for r in M[m]['tasks'][t]) for t in light) / 60 for m in models}
x = L.ravel(); y = np.repeat(Q, 3)
a, b = np.polyfit(x, y, 1)
loo = []
for i in range(len(models)):
    keep = np.array([j != i for j in range(len(models))])
    ai, bi = np.polyfit(L[keep].ravel(), np.repeat(Q[keep], 3), 1)
    loo += [abs(ai * v + bi - Q[i]) for v in L[i]]
per_run = [dict(run=k + 1, pearson_quality=round(pearsonr(L[:, k], Q)[0], 3),
                spearman_quality=round(spearmanr(L[:, k], Q)[0], 3),
                spearman_leaderboard=round(spearmanr(L[:, k], SOL * 1000 + Q)[0], 3)) for k in range(3)]
cal = dict(
    light_tasks=light, runs=1, models=len(models), source_runs='full BusinessMark runs (72 episodes each; not included)',
    predict_quality=dict(slope=round(a, 4), intercept=round(b, 3)),
    loo_abs_error_pts=dict(mean=round(float(np.mean(loo)), 2), p90=round(float(np.percentile(loo, 90)), 2), max=round(float(np.max(loo)), 2)),
    per_run=per_run,
    held_out_note='Subset chosen with all 3 runs in view; cross-run held-out selection (pick on 2 runs, test on 3rd) gave Spearman 0.70-0.79 for 4-7 task subsets. Treat 0.75 as the honest rank-correlation floor.',
    c1_wall_minutes={m.split('_', 1)[1]: round(w, 1) for m, w in sorted(wall.items(), key=lambda kv: kv[1])},
    per_model=[dict(model=m, full_quality=float(Q[i]), solved=int(SOL[i]), light_runs=[round(float(v), 2) for v in L[i]]) for i, m in enumerate(models)],
)
(HERE / 'calibration.json').write_text(json.dumps(cal, indent=1))
print(json.dumps({k: cal[k] for k in ('light_tasks', 'predict_quality', 'loo_abs_error_pts', 'per_run')}, indent=1))
print('C=1 wall (min):', cal['c1_wall_minutes'])
