"""Absolute accuracy of k=1 proxies: Pearson r vs full Quality, and leave-one-model-out MAE of predicted Quality (linear calibration)."""
import json, sys, statistics as st
import numpy as np
from scipy.stats import pearsonr, spearmanr
M = json.load(open(sys.argv[1])); models = list(M); tasks = sorted(M[models[0]]['tasks']); T = len(tasks)
S = np.zeros((3, len(models), T)); W = np.zeros((len(models), T))
for i, m in enumerate(models):
    for j, t in enumerate(tasks):
        rs = sorted(M[m]['tasks'][t], key=lambda r: r['run'])
        for k, r in enumerate(rs[:3]): S[k, i, j] = 0.0 if r['crit'] else r['score']
        W[i, j] = st.median(r['wall'] for r in rs)
Q = np.array([M[m]['headline']['businessmark_score_pct'] for m in models])
def report(name, idx):
    rs, maes, mx, sp = [], [], [], []
    for r in range(3):
        p = S[r][:, idx].mean(1) * 100
        rs.append(pearsonr(p, Q)[0]); sp.append(spearmanr(p, Q)[0])
        err = []
        for i in range(len(models)):
            keep = [k for k in range(len(models)) if k != i]
            a, b = np.polyfit(p[keep], Q[keep], 1)
            err.append(abs(a * p[i] + b - Q[i]))
        maes.append(np.mean(err)); mx.append(np.max(err))
    w = W[:, idx].sum(1) / 60
    print(f"{name:28s} n={len(idx):2d} Pearson {np.mean(rs):.3f} (min {min(rs):.3f}) Spearman {np.mean(sp):.3f} (min {min(sp):.3f}) LOO-MAE {np.mean(maes):.2f} pts (worst model {np.mean(mx):.2f}) | C=1 wall median {np.median(w):.1f} m, max {w.max():.1f} m")
ix = {t: i for i, t in enumerate(tasks)}
report('all 24, k=1', list(range(T)))
for name, sel in [
    ('A greedy n=4', ['bm-acct-01','bm-appt-03','bm-ops-02','bm-web-01']),
    ('B r1-exhaustive n=5', ['bm-appt-03','bm-appt-04','bm-ops-04','bm-web-01','bm-web-03']),
    ('C greedy n=7', ['bm-acct-03','bm-appt-03','bm-ops-01','bm-ops-02','bm-ops-03','bm-sec-03','bm-web-01']),
    ('D discrim top-8 (sd_between)', ['bm-appt-02','bm-appt-01','bm-appt-04','bm-sec-04','bm-ops-02','bm-web-03','bm-appt-03','bm-sec-02']),
    ('E one per domain x2 (12)', ['bm-acct-02','bm-acct-04','bm-appt-01','bm-appt-04','bm-ops-02','bm-ops-04','bm-sec-02','bm-sec-04','bm-seo-03','bm-seo-02','bm-web-01','bm-web-03']),
    ('G consensus n=6', ['bm-acct-03','bm-appt-03','bm-ops-02','bm-sec-03','bm-web-01','bm-web-03']),
    ('H consensus n=7 (+sec-04)', ['bm-acct-03','bm-appt-03','bm-ops-02','bm-sec-03','bm-sec-04','bm-web-01','bm-web-03']),
    ('I consensus n=6 (+acct-01)', ['bm-acct-01','bm-acct-03','bm-appt-03','bm-ops-02','bm-web-01','bm-web-03']),
    ('J n=6 domain-balanced', ['bm-acct-03','bm-appt-03','bm-ops-02','bm-sec-04','bm-seo-02','bm-web-01']),
    ('F core 16, k=1', [t for t in tasks if t.split('-')[1] in ('acct','appt','ops','sec')]),
]:
    report(name, [ix[t] for t in sel])
