"""Pick a BusinessMark Light task subset.
Select on run 1 only, validate on runs 2 and 3 (independent episodes).
Proxy = mean task score over the subset, one run per task.
Targets: full Quality (businessmark_score_pct) and leaderboard order (Solved pass^3, then Quality)."""
import json, itertools, sys, statistics as st
import numpy as np
from scipy.stats import spearmanr, pearsonr
M = json.load(open(sys.argv[1]))
BUDGET_MIN = float(sys.argv[2]) if len(sys.argv) > 2 else 18.0
models = list(M); tasks = sorted(M[models[0]]['tasks'])
T = len(tasks); n_m = len(models)
S = np.zeros((3, n_m, T)); W = np.zeros((n_m, T))
for i, m in enumerate(models):
    for j, t in enumerate(tasks):
        rs = sorted(M[m]['tasks'][t], key=lambda r: r['run'])
        for k, r in enumerate(rs[:3]):
            S[k, i, j] = 0.0 if r['crit'] else r['score']
        W[i, j] = st.median(r['wall'] for r in rs)
Q = np.array([M[m]['headline']['businessmark_score_pct'] for m in models])
SOL = np.array([M[m]['headline']['solved_pow_k_tasks'] for m in models])
LB = SOL * 1000 + Q                      # leaderboard order key
wall_med = np.median(W, axis=0)          # per-task median wall across models (s, C=1)

def score(idx, run):
    p = S[run][:, idx].mean(axis=1)
    return spearmanr(p, Q)[0], spearmanr(p, LB)[0], pearsonr(p, Q)[0]

best = []
for n in range(4, 11):
    for idx in itertools.combinations(range(T), n):
        idx = list(idx)
        if wall_med[idx].sum() / 60 > BUDGET_MIN:
            continue
        sq, sl, pq = score(idx, 0)
        best.append((min(sq, sl), sq, sl, pq, n, idx))
best.sort(key=lambda x: -x[0])
print(f"{len(best)} subsets within {BUDGET_MIN} min (C=1, median-model wall)")
print("top 12 by min(Spearman vs Quality, vs leaderboard) on run 1 -> validated on runs 2, 3:")
for obj, sq, sl, pq, n, idx in best[:12]:
    v = [score(idx, r) for r in (1, 2)]
    print(f"n={n} sel r1: rhoQ={sq:.3f} rhoLB={sl:.3f} rQ={pq:.3f} | val r2: {v[0][0]:.3f}/{v[0][1]:.3f}/{v[0][2]:.3f} r3: {v[1][0]:.3f}/{v[1][1]:.3f}/{v[1][2]:.3f} | wall~{wall_med[idx].sum()/60:.1f}m | {[tasks[i] for i in idx]}")
