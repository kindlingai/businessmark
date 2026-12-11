"""How well does a k=1 subset predict the full 72-ep result? Ceiling + random + cross-run-validated selection."""
import json, itertools, sys, statistics as st, random
import numpy as np
from scipy.stats import spearmanr
M = json.load(open(sys.argv[1])); models = list(M); tasks = sorted(M[models[0]]['tasks']); T = len(tasks)
S = np.zeros((3, len(models), T)); W = np.zeros((len(models), T))
for i, m in enumerate(models):
    for j, t in enumerate(tasks):
        rs = sorted(M[m]['tasks'][t], key=lambda r: r['run'])
        for k, r in enumerate(rs[:3]): S[k, i, j] = 0.0 if r['crit'] else r['score']
        W[i, j] = st.median(r['wall'] for r in rs)
Q = np.array([M[m]['headline']['businessmark_score_pct'] for m in models])
LB = np.array([M[m]['headline']['solved_pow_k_tasks'] for m in models]) * 1000 + Q
wm = np.median(W, axis=0)
def rho(idx, r, tgt): return spearmanr(S[r][:, idx].mean(1), tgt)[0]
print('ceiling all 24 tasks k=1: rhoQ', [round(rho(list(range(T)), r, Q), 3) for r in range(3)], 'rhoLB', [round(rho(list(range(T)), r, LB), 3) for r in range(3)])
random.seed(1)
for n in (4, 6, 8, 10, 12):
    vals = [np.mean([min(rho(idx, r, Q), rho(idx, r, LB)) for r in range(3)]) for idx in (random.sample(range(T), n) for _ in range(400))]
    print(f'random n={n}: mean min-rho {np.mean(vals):.3f}  p10 {np.percentile(vals,10):.3f}')
# cross-run validated greedy forward selection: select on 2 runs, test on the 3rd
def obj(idx, runs): return np.mean([min(rho(idx, r, Q), rho(idx, r, LB)) for r in runs])
for n in (4, 5, 6, 7, 8, 10, 12):
    tests = []
    for held in range(3):
        sel = [r for r in range(3) if r != held]
        best = None
        for idx in itertools.combinations(range(T), n) if n <= 5 else [None]:
            pass
        # greedy (exhaustive for n<=5 too slow across folds; use greedy + swap refinement)
        cur = []
        while len(cur) < n:
            j = max((j for j in range(T) if j not in cur), key=lambda j: obj(cur + [j], sel))
            cur.append(j)
        improved = True
        while improved:
            improved = False
            for a in list(cur):
                for b in range(T):
                    if b in cur: continue
                    c2 = [x for x in cur if x != a] + [b]
                    if obj(c2, sel) > obj(cur, sel) + 1e-9: cur, improved = c2, True; break
                if improved: break
        tests.append((obj(cur, [held]), sorted(tasks[j] for j in cur), wm[cur].sum() / 60))
    print(f'greedy n={n}: held-out min-rho per fold {[round(t[0],3) for t in tests]} mean {np.mean([t[0] for t in tests]):.3f}; wall~{np.mean([t[2] for t in tests]):.1f} m')
    for t in tests: print('   ', t[1])
