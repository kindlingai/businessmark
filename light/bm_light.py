#!/usr/bin/env python3
"""BusinessMark Light: 6 high-signal tasks x 1 run, a fast screen before the full 24-task x 3-run benchmark.

Run (same targets as tools/probe_api.py, or a subscription CLI):
  light/bm_light.py run "local:http://HOST:PORT/v1|MODEL" --out runs/light/NAME.json [--concurrency 1] [-- extra businessmark.py args]
  light/bm_light.py run --cli claude --model claude-haiku-5-5 --out runs/light/NAME.json [--effort high]
Score an existing result (any BusinessMark result JSON that holds the 6 Light tasks; uses run 1 of each):
  light/bm_light.py score RESULT.json [RESULT.json ...] [--json]
A run also writes OUT.light.json (schema bm-light-v1): light_pct, predicted_quality, bound_typ, bound_max,
serial_wall_min, run_wall_min, api_errors, tasks, file, cmd.

Use the model's optimal settings (recipe/model defaults). Do not force low effort to save time.
Output: Light % (mean task score, failed critical = 0), predicted full Quality with error bounds,
wall time, and where the model would sit on the current leaderboard.
"""
import json, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CAL = json.loads((HERE / 'calibration.json').read_text())
TASKS = CAL['light_tasks']


def light_score(result_path: Path) -> dict:
    d = json.loads(Path(result_path).read_text())
    eps = {}
    for e in d['episodes']:
        if e['task_id'] in TASKS and e['task_id'] not in eps:   # first run of each task
            eps[e['task_id']] = e
    missing = [t for t in TASKS if t not in eps]
    if missing:
        raise SystemExit(f'{result_path}: missing Light tasks {missing}')
    errs = [t for t, e in eps.items() if e['metrics'].get('stop_reason') == 'api_error']
    s = {t: 0.0 if (e['grade'].get('critical_failed') or e['grade'].get('hard_failed')) else e['grade']['score'] for t, e in eps.items()}
    light = 100 * sum(s.values()) / len(s)
    p = CAL['predict_quality']
    pred = p['slope'] * light + p['intercept']
    wall = sum(e['metrics']['wall_ms'] for e in eps.values()) / 60000
    return dict(file=str(result_path), light_pct=round(light, 2), predicted_quality=round(pred, 2),
                bound_typ=CAL['loo_abs_error_pts']['p90'], bound_max=CAL['loo_abs_error_pts']['max'],
                serial_wall_min=round(wall, 1), api_errors=errs, tasks={t: round(v, 3) for t, v in s.items()})


def neighbors(light: float) -> str:
    """Place the Light score among reference models by their mean single-run Light score (same scale, no regression)."""
    rows = sorted(CAL['per_model'], key=lambda r: -sum(r['light_runs']) / 3)
    lm = lambda r: sum(r['light_runs']) / 3
    above = [r for r in rows if lm(r) >= light][-1:]
    below = [r for r in rows if lm(r) < light][:1]
    f = lambda r: f"{r['model'].split('_', 1)[1]} (Light {lm(r):.1f}%, full {r['full_quality']:.2f}%, {r['solved']}/24)"
    return ' | '.join(['above: ' + f(r) for r in above] + ['below: ' + f(r) for r in below]) or 'n/a'


def show(r: dict) -> None:
    print(f"\nBusinessMark Light  {r['file']}")
    print(f"  Light score       {r['light_pct']:.2f}%  (6 tasks x 1 run)")
    print(f"  Predicted Quality {r['predicted_quality']:.2f}%  (+/- {r['bound_typ']} pts for 9 in 10 runs; worst seen {r['bound_max']} pts)")
    print(f"  Leaderboard spot  {neighbors(r['light_pct'])}")
    print(f"  Serial wall       {r['serial_wall_min']} min")
    print('  Tasks             ' + ', '.join(f'{t[3:]}={v}' for t, v in r['tasks'].items()))
    if r['api_errors']:
        print(f"  WARNING: api_error episodes {r['api_errors']} - rerun with --resume before trusting the score")


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ('-h', '--help'):
        print(__doc__); return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == 'score':
        as_json = '--json' in rest
        res = [dict(light_score(Path(f)), schema='bm-light-v1') for f in rest if f != '--json']
        if as_json:
            print(json.dumps(res if len(res) > 1 else res[0], indent=1))
        else:
            for r in res:
                show(r)
        return 0
    if cmd != 'run':
        print(__doc__); return 2
    extra = []
    if '--' in rest:
        i = rest.index('--'); rest, extra = rest[:i], rest[i + 1:]
    opt = {}
    pos = []
    it = iter(rest)
    for a in it:
        if a in ('--out', '--cli', '--model', '--effort', '--concurrency'):
            opt[a] = next(it)
        elif a == '--resume':
            opt[a] = True
        else:
            pos.append(a)
    out = Path(opt['--out']).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    conc = opt.get('--concurrency', '1')
    ckpt = out.with_suffix('.episodes.jsonl')
    if '--cli' in opt:
        c = [sys.executable, str(ROOT / 'harness/run_subscription_eval.py'), '--cli', opt['--cli'], '--model', opt['--model'],
             '--tasks', str(HERE / 'tasks'), '--out', str(out), '--runs', '1', '--concurrency', conc]
        if '--effort' in opt:
            c += ['--effort', opt['--effort']]
        c += extra
    else:
        if len(pos) != 1:
            print('run needs exactly one target (local:<base>|<model> or zai:<model>) or --cli'); return 2
        c = [sys.executable, str(ROOT / 'tools/probe_api.py'), pos[0], str(HERE / 'tasks'), str(out),
             '--runs', '1', '--concurrency', conc, '--checkpoint', str(ckpt)] + (['--resume'] if opt.get('--resume') else []) + extra
    print('[bm-light] ' + ' '.join(c), flush=True)
    t0 = time.time()
    rc = subprocess.call(c, cwd=ROOT)
    print(f'[bm-light] exit {rc}, wall {(time.time() - t0) / 60:.1f} min', flush=True)
    if rc == 0 and out.exists():
        r = light_score(out)
        r['schema'] = 'bm-light-v1'
        r['cmd'] = c
        r['run_wall_min'] = round((time.time() - t0) / 60, 1)
        out.with_suffix('.light.json').write_text(json.dumps(r, indent=1))
        show(r)
        print(f"[bm-light] summary -> {out.with_suffix('.light.json')}")
    return rc


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
