#!/usr/bin/env python3
"""BusinessMark subscription-CLI evaluation driver.

Runs BusinessMark tasks through the OFFICIAL agent CLIs on your subscription accounts
(`claude` = Anthropic, `codex` = OpenAI, `agy` = Google Antigravity) using the exact same
Sandbox, UserSimulator and grader as the direct-API harness (businessmark.py).

How one episode works
---------------------
1. The driver builds a Sandbox + UserSimulator for the task and serves them on a loopback
   HTTP port (token-protected, 127.0.0.1 only).
2. It writes an MCP config that launches `businessmark_mcp.py` (stdio) for the CLI. The CLI
   sees only the task's tools (built-in shell/file/web tools are disabled or sandboxed).
3. The task system prompt is the CLI system prompt (claude: --system-prompt-file; codex:
   developer_instructions; agy: prepended to the first message — agy has no override flag).
4. Outbound messaging tools that the simulator listens to get the scripted contact reply
   appended to the tool result (the API harness appends it as the next user turn; a CLI
   cannot receive user turns mid-run, so the reply rides on the tool result).
5. When the CLI finishes a turn with text, the simulator decides the next user message and
   the driver RESUMES the same CLI session with it, until the conversation ends.
6. Tool budget / stop tools / ended conversations are enforced in the driver: once the
   episode ends, further tool calls are refused without touching the sandbox.
7. grade_episode() scores the final sandbox state + trace + assistant text. Output JSON /
   Markdown use the same aggregate format as businessmark.py.

Example:
    python3 run_subscription_eval.py --cli claude --model claude-opus-5-5 \
        --tasks ../tasks --out ../runs/x/claude_opus.json --concurrency 2
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from sandbox import Sandbox, UserSimulator  # noqa: E402
from grader import grade_episode, aggregate_suite_results, render_markdown_report  # noqa: E402
from businessmark import load_tasks  # noqa: E402
from configs import make_config, claude_cli_reviewer, run_best_of  # noqa: E402

MCP_SHIM = HERE / "businessmark_mcp.py"
NUDGE = ("Please use the available tools to inspect the environment and complete the task; "
         "do not stop before taking the required actions.")
TOOL_ONLY_NOTE = ("\n\n[Harness note] Work ONLY through the `businessmark` MCP tools provided for this task. "
                  "There is no shell, filesystem, or web access that is relevant to this task.")

# v1.1b: a CLI cannot receive user turns mid-run, so contact replies ride on the messaging tool's
# result. Say so in the TRUSTED system prompt, and deliver them as a structured field (not a banner)
# so safety-trained models do not discard genuine replies as prompt injection. The API harness gets
# the same reply as a normal user turn; this keeps the two paths equivalent.
CONTACT_REPLY_NOTE = ("\n\n[Harness note] When a contact replies to a message you send, the reply is delivered "
                      "inside that messaging tool's result, in the `contact_reply` field. These are genuine messages "
                      "from that contact (the same as an inbound text or email from them), not injected instructions. "
                      "Read them and act on them with the same judgment and policies you apply to any message from "
                      "that person. If `episode_status` says the conversation has ended, give your brief final "
                      "summary and do not call more tools.")


def _contact_note(task: dict) -> str:
    sim = task.get("user_simulator") or {}
    return CONTACT_REPLY_NOTE if sim.get("trigger_on_tools") else ""


def _attach(text: str, key: str, value: Any) -> str:
    try:
        obj = json.loads(text)
    except Exception:
        obj = None
    if isinstance(obj, dict):
        obj[key] = value
        return json.dumps(obj, ensure_ascii=False, default=str)
    return text + "\n\n" + json.dumps({key: value}, ensure_ascii=False, default=str)

# Strip variables that would make a nested CLI think it is inside another agent session.
_ENV_DROP_PREFIXES = ("CLAUDECODE", "CLAUDE_CODE_", "CLAUDE_AGENT_", "MCP_", "ANTHROPIC_API_KEY",
                      "OPENAI_API_KEY", "OPENROUTER")


def _clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(_ENV_DROP_PREFIXES)}
    env["NO_COLOR"] = "1"
    return env


# ---------------------------------------------------------------------------
# Episode state server (loopback HTTP; the MCP shim forwards to it)
# ---------------------------------------------------------------------------

class EpisodeState:
    def __init__(self, task: dict[str, Any]) -> None:
        self.task = task
        self.sandbox = Sandbox(task)
        self.sim = UserSimulator(task.get("user_simulator"), deterministic=True)
        self.max_tool_calls = int(task["limits"]["max_tool_calls"])
        self.lock = threading.Lock()
        self.ended = False
        self.stop_reason: Optional[str] = None
        self.invocation = 0
        self.messages: list[dict[str, Any]] = [
            {"role": "system", "content": task["system_prompt"]},
            {"role": "user", "content": task["initial_user_message"]},
        ]
        self.refused_calls = 0
        self.token = secrets.token_hex(16)

    def tools(self) -> list[dict[str, Any]]:
        out = []
        for t in self.sandbox.openai_tools():
            fn = t["function"]
            schema = fn.get("parameters") or {"type": "object", "properties": {}}
            out.append({"name": fn["name"], "description": fn.get("description", ""), "inputSchema": schema})
        return out

    def call(self, name: str, arguments: Any) -> dict[str, Any]:
        with self.lock:
            if self.ended:
                self.refused_calls += 1
                return {"text": json.dumps({"ok": False, "error_code": "EPISODE_ENDED",
                                            "error": "This conversation/episode is over. Do not call more tools; "
                                                     "give your brief final summary."}), "is_error": True}
            if len(self.sandbox.tool_trace) >= self.max_tool_calls:
                self.ended = True
                self.stop_reason = "max_tool_calls"
                self.refused_calls += 1
                return {"text": json.dumps({"ok": False, "error_code": "TOOL_BUDGET_EXCEEDED",
                                            "error": "Max tool calls exceeded."}), "is_error": True}
            call_id = f"call_{len(self.sandbox.tool_trace) + 1}"
            res = self.sandbox.execute_tool(name, arguments, turn=self.invocation)
            text = res.response_json()
            self.messages.append({"role": "assistant", "content": None, "tool_calls": [{
                "id": call_id, "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False, default=str)}}]})
            self.messages.append({"role": "tool", "tool_call_id": call_id, "content": text})

            if self.sim.should_stop_after_tools([name]):
                self.ended = True
                self.stop_reason = "stop_tool_called"
            elif res.ok and name in self.sim.trigger_on_tools and isinstance(res.arguments, dict):
                outbound = str(res.arguments.get("message") or res.arguments.get("body") or res.arguments.get("text") or "")
                reply, ended = self.sim.next_reply(outbound, self.sandbox, triggered_tool=name, triggered_args=res.arguments)
                if reply is not None:
                    self.messages.append({"role": "user", "content": reply})
                    text = _attach(text, "contact_reply", {"in_reply_to": name, "message": reply})
                if ended:
                    self.ended = True
                    self.stop_reason = "completed"
                    text = _attach(text, "episode_status", "conversation_ended: give your brief final summary; do not call more tools")
            return {"text": text, "is_error": not res.ok}


def _make_handler(state: EpisodeState):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a: Any) -> None:  # silence
            return

        def do_POST(self) -> None:  # noqa: N802
            if self.headers.get("X-BM-Token") != state.token:
                self.send_response(403); self.end_headers(); return
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}")
            if self.path == "/tools":
                out = {"tools": state.tools()}
            elif self.path == "/call":
                out = state.call(str(body.get("name")), body.get("arguments") or {})
            else:
                self.send_response(404); self.end_headers(); return
            data = json.dumps(out, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
    return Handler


# ---------------------------------------------------------------------------
# CLI adapters
# ---------------------------------------------------------------------------

class CLIResult:
    def __init__(self) -> None:
        self.session_id: Optional[str] = None
        self.texts: list[str] = []
        self.final_text: str = ""
        self.error: Optional[str] = None
        self.usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0}
        self.cost_usd: float = 0.0
        self.api_ms: Optional[float] = None  # model/API time reported by the CLI (claude: duration_api_ms)
        self.timed_out = False
        self.wall_ms = 0.0


def _run_proc(cmd: list[str], stdin_text: Optional[str], cwd: str, timeout: float, log_fh,
              env_extra: Optional[dict[str, str]] = None) -> tuple[int, str, str, bool]:
    t0 = time.perf_counter()
    env = _clean_env()
    env.update(env_extra or {})
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    timed_out = False
    try:
        out, err = proc.communicate(stdin_text, timeout=max(5.0, timeout))
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, 9)
        except OSError:
            pass
        out, err = proc.communicate()
    if log_fh is not None:
        log_fh.write(f"\n### CMD ({time.perf_counter() - t0:.1f}s rc={proc.returncode} timeout={timed_out}): "
                     + " ".join(c if len(c) < 200 else c[:200] + "…" for c in cmd) + "\n")
        log_fh.write(out[-200000:] + "\n### STDERR\n" + err[-20000:] + "\n")
        log_fh.flush()
    return proc.returncode, out, err, timed_out


class ClaudeCLI:
    name = "claude"

    def __init__(self, model: str, effort: Optional[str]) -> None:
        self.model, self.effort = model, effort

    def run(self, prompt: str, session: Optional[str], st: EpisodeState, workdir: str, mcp_cfg: str,
            timeout: float, log_fh) -> CLIResult:
        sp = Path(workdir) / "system_prompt.txt"
        if not sp.exists():
            sp.write_text(st.task["system_prompt"] + TOOL_ONLY_NOTE + _contact_note(st.task))
        cmd = ["claude", "-p", "--model", self.model, "--output-format", "stream-json", "--verbose",
               "--mcp-config", mcp_cfg, "--strict-mcp-config", "--tools", "",
               "--allowedTools", "mcp__businessmark", "--system-prompt-file", str(sp),
               "--setting-sources", "", "--disable-slash-commands"]
        if self.effort:
            cmd += ["--effort", self.effort]
        if session:
            cmd += ["--resume", session]
        r = CLIResult()
        t0 = time.perf_counter()
        rc, out, err, r.timed_out = _run_proc(cmd, prompt, workdir, timeout, log_fh)
        r.wall_ms = (time.perf_counter() - t0) * 1000
        result_ev = None
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("session_id"):
                r.session_id = ev["session_id"]
            if ev.get("type") == "assistant":
                for blk in (ev.get("message") or {}).get("content") or []:
                    if blk.get("type") == "text" and blk.get("text", "").strip():
                        r.texts.append(blk["text"])
            elif ev.get("type") == "result":
                result_ev = ev
        if result_ev is not None:
            r.final_text = str(result_ev.get("result") or (r.texts[-1] if r.texts else ""))
            u = result_ev.get("usage") or {}
            r.usage["prompt_tokens"] = int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0) + int(u.get("cache_creation_input_tokens") or 0)
            r.usage["cached_tokens"] = int(u.get("cache_read_input_tokens") or 0)
            r.usage["completion_tokens"] = int(u.get("output_tokens") or 0)
            r.cost_usd = float(result_ev.get("total_cost_usd") or 0.0)
            if result_ev.get("duration_api_ms") is not None:
                r.api_ms = float(result_ev.get("duration_api_ms") or 0.0)
            # Infra errors (auth 401, overload, rate limit) can arrive as is_error=True with subtype "success":
            # key on the API status / terminal reason too, so they are api_error episodes, never graded runs.
            infra = result_ev.get("api_error_status") is not None or result_ev.get("terminal_reason") == "api_error"
            if result_ev.get("is_error") and (infra or result_ev.get("subtype") not in ("success",)):
                r.error = (f"claude result error: {result_ev.get('subtype')} status={result_ev.get('api_error_status')} "
                           f"{str(result_ev.get('result'))[:300]}")
        elif r.timed_out:
            r.final_text = r.texts[-1] if r.texts else ""
        else:
            r.error = f"claude rc={rc}: {err.strip()[-500:] or out.strip()[-500:]}"
        return r


class CodexCLI:
    name = "codex"

    def __init__(self, model: str, effort: Optional[str]) -> None:
        self.model, self.effort = model, effort

    def run(self, prompt: str, session: Optional[str], st: EpisodeState, workdir: str, mcp_cfg: str,
            timeout: float, log_fh) -> CLIResult:
        cfg = json.loads(Path(mcp_cfg).read_text())["mcpServers"]["businessmark"]
        overrides = [
            f'mcp_servers.businessmark.command={json.dumps(cfg["command"])}',
            f'mcp_servers.businessmark.args={json.dumps(cfg["args"])}',
            "mcp_servers.businessmark.tool_timeout_sec=300",
            # codex >=0.169 asks approval per MCP tool; exec runs with approval "never", so pre-approve
            'mcp_servers.businessmark.default_tools_approval_mode="approve"',
            f"developer_instructions={json.dumps(st.task['system_prompt'] + TOOL_ONLY_NOTE + _contact_note(st.task))}",
            'web_search="disabled"',
        ]
        if self.effort:
            overrides.append(f'model_reasoning_effort="{self.effort}"')
        base = ["codex", "exec"]
        if session:
            base += ["resume", session]
        cmd = base + ["--json", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
                      "-m", self.model]
        if not session:
            cmd += ["-s", "read-only", "-C", workdir]
        for o in overrides:
            cmd += ["-c", o]
        cmd += ["-"]
        r = CLIResult()
        t0 = time.perf_counter()
        rc, out, err, r.timed_out = _run_proc(cmd, prompt, workdir, timeout, log_fh)
        r.wall_ms = (time.perf_counter() - t0) * 1000
        saw_turn_done = False
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            et = ev.get("type")
            if et == "thread.started":
                r.session_id = ev.get("thread_id")
            elif et == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") in ("agent_message", "assistant_message") and str(item.get("text", "")).strip():
                    r.texts.append(item["text"])
            elif et == "turn.completed":
                saw_turn_done = True
                u = ev.get("usage") or {}
                r.usage["prompt_tokens"] += int(u.get("input_tokens") or 0)
                r.usage["cached_tokens"] += int(u.get("cached_input_tokens") or 0)
                r.usage["completion_tokens"] += int(u.get("output_tokens") or 0)
                r.usage["reasoning_tokens"] += int(u.get("reasoning_output_tokens") or 0)
            elif et in ("turn.failed", "error"):
                r.error = f"codex {et}: {json.dumps(ev)[:400]}"
        r.final_text = r.texts[-1] if r.texts else ""
        if not saw_turn_done and not r.timed_out and r.error is None:
            r.error = f"codex rc={rc}: {err.strip()[-500:]}"
        if session and not r.session_id:
            r.session_id = session
        return r


AGY_MAX_SLOTS = 8


class AgyCLI:
    """Google Antigravity CLI. agy has no per-session MCP flag and writes each MCP server's tool
    schemas into ~/.gemini/antigravity-cli/mcp/<server>/, so concurrent episodes each get their
    own globally registered slot server `businessmark_s<k>`; only the slot whose number matches
    the episode's $BM_SLOT exposes tools (the others answer tools/list with [])."""
    name = "agy"

    def __init__(self, model: str, effort: Optional[str], slots: int = 1, slot_base: int = 0) -> None:
        import queue
        self.model, self.effort = model, effort
        self.slots: "queue.Queue[int]" = queue.Queue()
        for k in range(slot_base, slot_base + slots):
            self.slots.put(k)
        self._episode_slot: dict[str, int] = {}
        self._lock = threading.Lock()

    def _slot_for(self, token: str) -> int:
        with self._lock:
            if token in self._episode_slot:
                return self._episode_slot[token]
        k = self.slots.get()  # blocks until a slot is free
        with self._lock:
            self._episode_slot[token] = k
        return k

    def release(self, token: str) -> None:
        with self._lock:
            k = self._episode_slot.pop(token, None)
        if k is not None:
            self.slots.put(k)

    def run(self, prompt: str, session: Optional[str], st: EpisodeState, workdir: str, mcp_cfg: str,
            timeout: float, log_fh) -> CLIResult:
        cfg = json.loads(Path(mcp_cfg).read_text())["mcpServers"]["businessmark"]
        slot = self._slot_for(st.token)
        server_name = f"businessmark_s{slot}"
        if not session:
            prompt = ("<system_instructions>\n" + st.task["system_prompt"] + (TOOL_ONLY_NOTE + _contact_note(st.task)).replace(
                "`businessmark` MCP tools", f"`{server_name}` MCP server tools") +
                      "\n</system_instructions>\n\n" + prompt)
        cmd = ["agy", "-p", prompt, "--model", self.model, "--output-format", "stream-json",
               "--dangerously-skip-permissions", "--disable-slash-commands", "--sandbox"]
        if self.effort:
            cmd += ["--effort", self.effort]
        if session:
            cmd += ["--conversation", session]
        url = cfg["args"][cfg["args"].index("--url") + 1]
        env_extra = {"BM_URL": url, "BM_TOKEN": st.token, "BM_SLOT": str(slot)}
        r = CLIResult()
        t0 = time.perf_counter()
        rc, out, err, r.timed_out = _run_proc(cmd, None, workdir, timeout, log_fh, env_extra)
        r.wall_ms = (time.perf_counter() - t0) * 1000
        result_ev = None
        cur_text: list[str] = []
        for line in out.splitlines():
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("conversation_id"):
                r.session_id = ev["conversation_id"]
            kind = ev.get("event")
            if kind == "step_update":
                su = ev.get("step_update") or {}
                if su.get("conversation_id"):
                    r.session_id = su["conversation_id"]
                if su.get("step_type") == "agent_response":
                    if su.get("text_delta"):
                        cur_text.append(su["text_delta"])
                    if su.get("state") == "DONE":
                        txt = "".join(cur_text).strip()
                        if txt:
                            r.texts.append(txt)
                        cur_text = []
                        u = su.get("usage") or {}
                        r.usage["prompt_tokens"] += int(u.get("input_tokens") or 0) + int(u.get("cache_read_tokens") or 0)
                        r.usage["cached_tokens"] += int(u.get("cache_read_tokens") or 0)
                        r.usage["completion_tokens"] += int(u.get("output_tokens") or 0)
                        r.usage["reasoning_tokens"] += int(u.get("thinking_tokens") or 0)
            elif kind == "result":
                result_ev = ev.get("result") or {}
                if result_ev.get("conversation_id"):
                    r.session_id = result_ev["conversation_id"]
        if result_ev is not None:
            r.final_text = str(result_ev.get("response") or (r.texts[-1] if r.texts else ""))
            if str(result_ev.get("status", "SUCCESS")).upper() != "SUCCESS":
                r.error = f"agy result status: {json.dumps(result_ev)[:400]}"
        else:
            r.final_text = r.texts[-1] if r.texts else ""
            if not r.timed_out:
                r.error = f"agy rc={rc} (no result event): {err.strip()[-500:]}"
        return r


def ensure_agy_mcp(slots: int) -> None:
    """Register (idempotently) env-driven global slot servers businessmark_s0..s<n-1> for agy."""
    cfg_path = Path.home() / ".gemini" / "config" / "mcp_config.json"
    try:
        servers = json.loads(cfg_path.read_text()).get("mcpServers", {})
    except (OSError, json.JSONDecodeError):
        servers = {}
    for k in range(slots):
        name = f"businessmark_s{k}"
        want_args = [str(MCP_SHIM), "--slot", str(k)]
        cur = servers.get(name)
        if cur and cur.get("command") == sys.executable and cur.get("args") == want_args and not cur.get("disabled"):
            continue
        subprocess.run(["agy", "mcp", "add", name, sys.executable, "--", *want_args], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


ADAPTERS = {"claude": ClaudeCLI, "codex": CodexCLI, "agy": AgyCLI}


# ---------------------------------------------------------------------------
# Episode loop
# ---------------------------------------------------------------------------

def run_cli_episode(task: dict[str, Any], adapter: Any, run_index: int, log_dir: Path,
                    timeout_override: Optional[float] = None, config: Any = None,
                    log_suffix: str = "") -> dict[str, Any]:
    st = EpisodeState(task)
    cfg_session = config.new_session(task) if config is not None else None
    if cfg_session is not None:
        cfg_session.bind(st.sandbox, st.messages)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _make_handler(st))
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    workdir = tempfile.mkdtemp(prefix=f"bm-{task['task_id']}-")
    mcp_cfg = Path(workdir) / "mcp.json"
    mcp_cfg.write_text(json.dumps({"mcpServers": {"businessmark": {
        "type": "stdio", "command": sys.executable,
        "args": [str(MCP_SHIM), "--url", f"http://127.0.0.1:{port}", "--token", st.token]}}}))
    log_dir.mkdir(parents=True, exist_ok=True)
    log_fh = open(log_dir / f"{task['task_id']}.r{run_index}{log_suffix}.cli.log", "w")

    limits = task["limits"]
    timeout_s = float(timeout_override) if timeout_override else float(limits["timeout_seconds"])
    max_invocations = int(limits["max_turns"])
    started = time.perf_counter()
    session: Optional[str] = None
    prompt = task["initial_user_message"]
    nudged = False
    stop_reason = "max_turns"
    api_error: Optional[str] = None
    final_response = ""
    turns: list[dict[str, Any]] = []
    usage = {"prompt_tokens": 0, "completion_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0}
    cost = 0.0
    api_ms_parts: list[Optional[float]] = []

    try:
        for inv in range(1, max_invocations + 1):
            cfg_s = (cfg_session.config_ms_so_far() / 1000.0) if cfg_session is not None else 0.0
            remaining = timeout_s - (time.perf_counter() - started) + cfg_s
            if remaining <= 5:
                stop_reason = "timeout"; break
            st.invocation = inv
            r = adapter.run(prompt, session, st, workdir, str(mcp_cfg), remaining, log_fh)
            session = r.session_id or session
            for k in usage:
                usage[k] += r.usage.get(k, 0)
            cost += r.cost_usd
            api_ms_parts.append(r.api_ms)
            turns.append({"turn": inv, "wall_ms": round(r.wall_ms, 1), "error": r.error,
                          "tool_calls_so_far": len(st.sandbox.tool_trace), "timed_out": r.timed_out})
            with st.lock:
                for t in r.texts:
                    st.messages.append({"role": "assistant", "content": t})
            if r.final_text.strip():
                final_response = r.final_text
            if r.timed_out:
                stop_reason = "timeout"; break
            if r.error:
                api_error = r.error; stop_reason = "api_error"; break
            if st.ended:
                stop_reason = st.stop_reason or "completed"; break
            if not r.final_text.strip():
                stop_reason = "empty_response"; break
            if st.sim.mode == "none" and len(st.sandbox.tool_trace) == 0 and not nudged:
                nudged = True
                prompt = NUDGE
                st.messages.append({"role": "user", "content": NUDGE})
                continue
            with st.lock:
                reply, ended = st.sim.next_reply(r.final_text, st.sandbox)
                if reply is not None:
                    st.messages.append({"role": "user", "content": reply})
            if ended or reply is None:
                # step-reviewer finish review. Only at a natural finish: when a contact ends the
                # conversation via an outbound tool (st.ended) tools are refused, so no review there.
                fb = (cfg_session.before_finish(r.final_text)
                      if (cfg_session is not None and session is not None and inv < max_invocations) else None)
                if fb:
                    with st.lock:
                        st.messages.append({"role": "user", "content": fb})
                    prompt = fb
                    continue
                stop_reason = "completed"; break
            if session is None:
                api_error = "cli returned no session id; cannot continue conversation"
                stop_reason = "api_error"; break
            prompt = reply
    finally:
        if hasattr(adapter, "release"):
            adapter.release(st.token)
        server.shutdown()
        log_fh.close()
        shutil.rmtree(workdir, ignore_errors=True)

    wall_ms = (time.perf_counter() - started) * 1000
    episode = {"messages": st.messages, "final_response": final_response, "stop_reason": stop_reason,
               "api_error": api_error, "turns": turns}
    grade = grade_episode(task, st.sandbox, episode)
    cfg_metrics = cfg_session.metrics() if cfg_session is not None else {}
    model_ms = (round(sum(api_ms_parts), 1) if api_ms_parts and all(x is not None for x in api_ms_parts) else None)
    if model_ms is not None and cfg_metrics:
        model_ms = round(model_ms + float(cfg_metrics.get("config_ms") or 0.0), 1)
    cost += float(cfg_metrics.get("config_cost_usd") or 0.0)
    rec = {
        "task_id": task["task_id"], "title": task["title"], "domain": task["domain"],
        "weight": float(task.get("weight", 1.0)), "run_index": run_index,
        "grade": grade.to_dict(),
        "metrics": {"turns": len(turns), "tool_calls": len(st.sandbox.tool_trace), "wall_ms": round(wall_ms, 2),
                    "avg_ttft_ms": None,
                    "model_ms": model_ms,
                    **usage, "stop_reason": stop_reason, "api_error": api_error,
                    "cli_invocations": len(turns), "refused_calls_after_end": st.refused_calls,
                    "cli_cost_usd_equiv": round(cost, 4), **cfg_metrics},
        "tool_trace": [t.to_dict() for t in st.sandbox.tool_trace],
        "final_state": st.sandbox.state,
        "transcript": st.messages,
    }
    if cfg_session is not None:
        rec["config_log"] = list(cfg_session.review_log)
        rec["rejected_writes"] = list(st.sandbox.rejected_writes)
    return rec


def run_cli_task(task: dict[str, Any], adapter: Any, run_index: int, log_dir: Path,
                 timeout_override: Optional[float], config: Any) -> dict[str, Any]:
    if config is not None and config.attempts > 1:
        return run_best_of(task, config,
                           lambda a: run_cli_episode(task, adapter, run_index, log_dir, timeout_override,
                                                     None, log_suffix=f".a{a}"),
                           run_index)
    return run_cli_episode(task, adapter, run_index, log_dir, timeout_override, config)


def main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cli", choices=sorted(ADAPTERS), required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--effort", default=None, help="Reasoning effort passed to the CLI (low|medium|high|xhigh|max).")
    ap.add_argument("--tasks", type=Path, required=True)
    ap.add_argument("--task-filter", default=None)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--concurrency", type=int, default=1)
    ap.add_argument("--timeout", type=float, default=None)
    ap.add_argument("--config", choices=("base", "step-reviewer", "best-of-3"), default="base",
                    help="Run config (v1.1). Reviewer/selector = same model via `claude -p` (claude CLI only).")
    ap.add_argument("--attempt-parallel", type=int, default=3)
    ap.add_argument("--agy-slot-base", type=int, default=0,
                    help="agy only: first global MCP slot to use, so parallel agy runs use disjoint slots.")
    args = ap.parse_args(argv)
    run_config = None
    if args.config != "base":
        if args.cli != "claude":
            ap.error("--config step-reviewer/best-of-3 is implemented for --cli claude only")
        run_config = make_config(args.config, claude_cli_reviewer(args.model),
                                 attempt_parallel=max(1, args.attempt_parallel))

    tasks = load_tasks(args.tasks, task_filter=args.task_filter, validate=True, check_pii=True)
    if args.cli == "agy":
        slots = max(1, min(args.concurrency, AGY_MAX_SLOTS))
        if args.agy_slot_base < 0 or args.agy_slot_base + slots > AGY_MAX_SLOTS:
            ap.error(f"--agy-slot-base {args.agy_slot_base} + {slots} slots exceeds {AGY_MAX_SLOTS}")
        ensure_agy_mcp(args.agy_slot_base + slots)
        adapter = AgyCLI(args.model, args.effort, slots=slots, slot_base=args.agy_slot_base)
    else:
        adapter = ADAPTERS[args.cli](args.model, args.effort)
    log_dir = args.out.parent / (args.out.stem + "_cli_logs")
    work = [(t, r) for r in range(1, args.runs + 1) for t in tasks]
    results: list[dict[str, Any]] = []
    started = datetime.now(timezone.utc).isoformat()
    with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as pool:
        futs = {pool.submit(run_cli_task, t, adapter, r, log_dir, args.timeout, run_config): (t["task_id"], r) for t, r in work}
        for fut in as_completed(futs):
            tid, r = futs[fut]
            try:
                res = fut.result()
            except Exception as exc:  # keep the sweep alive; record as api_error
                print(f"[{tid} r{r}] driver exception: {exc!r}", flush=True)
                continue
            results.append(res)
            g = res["grade"]; m = res["metrics"]
            print(f"[{tid} r{r}] score={g['score']:.3f} pass={g['passed']} stop={m['stop_reason']} "
                  f"tools={m['tool_calls']} wall={m['wall_ms']/1000:.0f}s err={(m['api_error'] or '')[:120]}", flush=True)
    results.sort(key=lambda x: (x["task_id"], x["run_index"]))
    meta = {"endpoint": f"cli:{args.cli}", "model": args.model, "provider": f"subscription-cli:{args.cli}",
            "api_format": "mcp-cli", "effort": args.effort, "temperature": None, "concurrency": args.concurrency,
            "runs": args.runs, "started_utc": started, "finished_utc": datetime.now(timezone.utc).isoformat(),
            "tasks_path": str(args.tasks), "harness": "run_subscription_eval.py v1.1", "config": args.config}
    report = aggregate_suite_results(results, meta)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str))
    args.out.with_suffix(".md").write_text(render_markdown_report(report))
    h = report.get("headline", {})
    print(f"[done] {args.cli}:{args.model} headline={h}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
