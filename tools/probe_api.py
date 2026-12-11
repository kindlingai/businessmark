#!/usr/bin/env python3
"""Run BusinessMark tasks against an API endpoint (wraps harness/businessmark.py).

Usage: probe_api.py <target> <tasks_path> <out.json> [extra businessmark.py args]
Targets:
  zai:<model>                 Z.ai Anthropic-compatible API (key from ZAI_API_KEY)
  local:<base_url>|<model>    any OpenAI-compatible endpoint, local or hosted
                              (key from BM_LOCAL_KEY or BUSINESSMARK_API_KEY; default "local")
"""
import json, os, pathlib, subprocess, sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
HARNESS = ROOT / "harness" / "businessmark.py"

def main() -> int:
    if len(sys.argv) < 4:
        print(__doc__); return 2
    target, tasks, out, *extra = sys.argv[1:]
    env = dict(os.environ)
    kind, _, rest = target.partition(":")
    if kind == "zai":
        key = os.environ.get("ZAI_API_KEY") or os.environ.get("BUSINESSMARK_API_KEY")
        if not key:
            print("set ZAI_API_KEY"); return 2
        args = ["--endpoint", "https://api.z.ai/api/anthropic", "--api-format", "anthropic", "--model", rest, "--timeout", "1800"]
    elif kind == "local":
        base, _, model = rest.partition("|")
        key = os.environ.get("BM_LOCAL_KEY") or os.environ.get("BUSINESSMARK_API_KEY") or "local"
        args = ["--endpoint", base, "--api-format", "openai", "--model", model]
    else:
        print(__doc__); return 2
    env["BUSINESSMARK_API_KEY"] = key
    if kind == "local" and "--timeout" not in extra:
        # Local models are judged on capability, not on serving speed.
        extra = [*extra, "--timeout", "5400"]
    if kind == "zai" and "--max-retries" not in extra:
        extra = [*extra, "--max-retries", "8"]
    cmd = [sys.executable, str(HARNESS), *args, "--tasks", tasks, "--out", out, *extra]
    if kind == "zai":
        # Z.ai subscription rate-limits concurrent use (HTTP 429 code 1302). Cap concurrent probes per key.
        import fcntl, time
        slots = int(os.environ.get("BM_ZAI_SLOTS", "3"))
        fh, t0 = None, time.time()
        print(f"[probe_api] waiting for one of {slots} Z.ai slots ...", flush=True)
        while fh is None:
            for i in range(slots):
                f = open(f"/tmp/bm-zai-slot{i}.lock", "w")
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); fh = f; break
                except OSError:
                    f.close()
            if fh is None:
                time.sleep(5)
        print(f"[probe_api] Z.ai slot acquired after {time.time()-t0:.0f}s", flush=True)
        try:
            return subprocess.call(cmd, env=env)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    if kind == "local":
        # One episode at a time per local server: concurrent long-context agents can slow a local server so much
        # that turns hit the HTTP timeout (api_error) - an infra failure, not a model score.
        import fcntl, hashlib, time
        base = rest.partition("|")[0]
        lock_path = f"/tmp/bm-local-{hashlib.sha1(base.encode()).hexdigest()[:10]}.lock"
        fh = open(lock_path, "w")
        t0 = time.time()
        print(f"[probe_api] waiting for local-server lock {lock_path} ...", flush=True)
        fcntl.flock(fh, fcntl.LOCK_EX)
        print(f"[probe_api] lock acquired after {time.time()-t0:.0f}s", flush=True)
        try:
            return subprocess.call(cmd, env=env)
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
    return subprocess.call(cmd, env=env)

if __name__ == "__main__":
    raise SystemExit(main())
