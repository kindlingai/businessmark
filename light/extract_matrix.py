"""Extract per-model, per-task, per-run (score, wall_s, critical_failed, api_error) from full BusinessMark result JSONs."""
import json, sys
from pathlib import Path
out = {}
for f in sys.argv[2:]:
    d = json.loads(Path(f).read_text())
    m = {}
    for e in d['episodes']:
        g = e['grade']; mt = e['metrics']
        m.setdefault(e['task_id'], []).append(dict(
            run=e['run_index'], score=g['score'], crit=bool(g.get('critical_failed') or g.get('hard_failed')),
            wall=mt['wall_ms'] / 1000, api_error=mt.get('stop_reason') == 'api_error'))
    out[Path(f).stem] = dict(headline=d['headline'], tasks=m)
Path(sys.argv[1]).write_text(json.dumps(out, indent=1))
print(len(out), 'models')
