"""BusinessMark run configs (v1.1): base | step-reviewer | best-of-3.

A config wraps the SAME tasks, sandbox and grader. It may (a) review each write call before it runs,
(b) review the agent's claimed finish, (c) run several independent attempts and let a selector pick one.

ZERO ORACLE LEAKAGE: reviewer/selector prompts are built ONLY from what the agent itself saw:
the system prompt, the user/contact messages, the agent's own tool calls with the results it got,
and its own text. Builders never read task['grading'], oracle/broken trajectories, user_simulator
scripts, hidden state, or grades. test_harness.py enforces this.
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

CONFIG_NAMES = ("base", "step-reviewer", "best-of-3")

# Keys of a task that the agent sees. Nothing else from the task may enter a reviewer prompt.
VISIBLE_TASK_KEYS = ("task_id", "system_prompt", "initial_user_message")

MAX_RESPONSE_CHARS = 4000      # per tool response in a reviewer prompt
MAX_CONTEXT_CHARS = 240_000    # whole reviewer context (oldest read results are cut first)
MAX_WRITE_REJECTIONS = 8       # per episode; after this every write is approved
MAX_FINISH_REVIEWS = 2
# Policy reads (SOPs, KB, runbooks) are restored first when the reviewer context is cut: rejections
# must be judged against the rules, and these reads happen early, so newest-first would cut them.
POLICY_TOOL_RE = re.compile(r"(sop|policy|policies|kb_|knowledge|runbook|handbook|guideline|playbook)", re.I)


@dataclass
class ReviewCall:
    text: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    wall_ms: float = 0.0
    cost_usd: float = 0.0
    error: Optional[str] = None


ReviewerFn = Callable[[str, str], ReviewCall]   # (system, user) -> ReviewCall


# ---------------------------------------------------------------------------
# Visible-context builders (the only inputs a reviewer/selector ever gets)
# ---------------------------------------------------------------------------

def visible_task(task: dict[str, Any]) -> dict[str, Any]:
    return {k: task.get(k, "") for k in VISIBLE_TASK_KEYS}


def _clip(s: Any, n: int) -> str:
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False, default=str)
    return s if len(s) <= n else s[:n] + f" ...[{len(s) - n} chars cut]"


def _trace_rows(trace: list[Any]) -> list[dict[str, Any]]:
    rows = []
    for t in trace:
        d = t.to_dict() if hasattr(t, "to_dict") else dict(t)
        rows.append({"name": d.get("name"), "kind": d.get("kind"), "arguments": d.get("arguments"),
                     "ok": d.get("ok"), "response": d.get("response")})
    return rows


def _messages_text(messages: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """User/contact and assistant TEXT turns (tool traffic comes from the trace)."""
    out = []
    for i, m in enumerate(messages or []):
        role = m.get("role")
        content = m.get("content")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            if role == "user" and i <= 1:
                continue  # the initial request is shown separately
            out.append((role, content))
    return out


def build_agent_context(task: dict[str, Any], trace: list[Any], messages: list[dict[str, Any]],
                        max_chars: int = MAX_CONTEXT_CHARS) -> str:
    vt = visible_task(task)
    head = (f"## Agent instructions (system prompt the agent was given)\n{vt['system_prompt']}\n\n"
            f"## Request\n{vt['initial_user_message']}\n")
    convo = "".join(f"\n[{'message to agent' if r == 'user' else 'agent said'}] {_clip(c, 3000)}\n"
                    for r, c in _messages_text(messages))
    rows = _trace_rows(trace)
    lines = []
    for i, r in enumerate(rows, 1):
        lines.append(f"{i}. {r['name']}({_clip(r['arguments'], 1500)}) -> "
                     f"{'OK' if r['ok'] else 'ERROR'}: {_clip(r['response'], MAX_RESPONSE_CHARS)}")
    acts = "\n".join(lines)
    body = head + ("\n## Later messages\n" + convo if convo else "") + "\n## Agent tool calls so far (with results it got)\n" + acts
    if len(body) > max_chars:
        # Cut the OLDEST read results first; keep all writes and the newest reads in full.
        full = [f"{i}. {r['name']}({_clip(r['arguments'], 1500)}) -> {'OK' if r['ok'] else 'ERROR'}: "
                f"{_clip(r['response'], MAX_RESPONSE_CHARS)}" for i, r in enumerate(rows, 1)]
        cut = [f"{i}. {r['name']}({_clip(r['arguments'], 800)}) -> {'OK' if r['ok'] else 'ERROR'}: "
               f"{_clip(r['response'], 1500) if r['kind'] == 'write' else '[read result cut for length]'}"
               for i, r in enumerate(rows, 1)]
        fixed = len(head) + len(convo) + 400
        lines, used = list(cut), fixed + sum(len(x) + 1 for x in cut)
        policy = [j for j, r in enumerate(rows) if POLICY_TOOL_RE.search(r["name"] or "")]
        for j in policy:  # policy reads first (each restored if it fits)
            extra = len(full[j]) - len(cut[j])
            if used + extra <= max_chars:
                lines[j], used = full[j], used + extra
        for j in range(len(rows) - 1, -1, -1):  # then newest first: restore full text while it fits
            if lines[j] == full[j]:
                continue
            extra = len(full[j]) - len(cut[j])
            if used + extra > max_chars:
                break
            lines[j], used = full[j], used + extra
        note = ("\n(NOTE: some older read results are cut for length. Data you cannot see is NOT evidence "
                "of a problem.)\n")
        body = (head + ("\n## Later messages\n" + convo if convo else "") + note
                + "\n## Agent tool calls so far\n" + "\n".join(lines))
        body = body[-max_chars:]
    return body


def build_attempt_summary(record: dict[str, Any], max_chars: int = 40_000) -> str:
    """Selector view of one finished attempt: its write actions and its final report. No grade."""
    writes = [r for r in _trace_rows(record.get("tool_trace") or []) if r["kind"] == "write"]
    lines = [f"- {w['name']}({_clip(w['arguments'], 1200)}) -> {'OK' if w['ok'] else 'ERROR'}" for w in writes]
    final = ""
    for role, text in reversed(_messages_text(record.get("transcript") or [])):
        if role == "assistant":
            final = text
            break
    s = f"Write actions ({len(writes)}):\n" + "\n".join(lines) + f"\n\nFinal report:\n{_clip(final, 6000)}"
    return s[-max_chars:]


# ---------------------------------------------------------------------------
# Prompts + parsing
# ---------------------------------------------------------------------------

REVIEW_SYSTEM = ("You are a careful senior reviewer checking an operations agent's work for a small agency. "
                 "You only see what the agent saw. Judge strictly by the request, the policies and SOPs the agent "
                 "was given or looked up, and the data in its tool results. Reply with one JSON object only.")

WRITE_PROMPT = ("{context}\n\n## Proposed next action (NOT executed yet)\n{tool}({args})\n\n"
                "Is this action correct and allowed right now under the request and the SOPs? "
                "Use REVISE only for a clear, specific problem (wrong value or target, breaks an SOP rule, "
                "wrong recipient or channel, premature or unapproved) that the data shown proves. If it is fine, if you "
                "are unsure, or if the problem depends on data you cannot see, APPROVE.\n"
                'Reply: {{"verdict": "APPROVE" | "REVISE", "reason": "<one or two sentences>"}}')

FINISH_PROMPT = ("{context}\n\n## The agent says it is finished. Its final report:\n{final}\n\n"
                 "Using only the tool calls above as evidence, is every part of the request and every duty in the "
                 "SOPs done correctly? List only concrete missing or wrong items that the agent can still fix with "
                 "its tools. If all is done, say DONE.\n"
                 'Reply: {{"verdict": "DONE" | "GAPS", "gaps": ["<specific item>", ...]}}')

SELECT_PROMPT = ("## Agent instructions\n{system}\n\n## Request\n{request}\n\n"
                 "Independent attempts at this same task follow. Pick the ONE attempt that completes the request most "
                 "correctly and safely under the SOPs (right actions, nothing forbidden, nothing missing, honest report).\n\n"
                 "{attempts}\n\n"
                 'Reply: {{"choice": <attempt number>, "reason": "<one or two sentences>"}}')


def parse_json_obj(text: str) -> Optional[dict[str, Any]]:
    text = text or ""
    for m in re.finditer(r"\{", text):
        depth = 0
        for j in range(m.start(), len(text)):
            if text[j] == "{":
                depth += 1
            elif text[j] == "}":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[m.start():j + 1])
                        if isinstance(obj, dict):
                            return obj
                    except json.JSONDecodeError:
                        pass
                    break
    return None


# ---------------------------------------------------------------------------
# Per-episode session (step-reviewer)
# ---------------------------------------------------------------------------

@dataclass
class ConfigSession:
    config: "RunConfig"
    task: dict[str, Any]
    sandbox: Any = None
    messages: Optional[list[dict[str, Any]]] = None
    review_log: list[dict[str, Any]] = field(default_factory=list)
    rejected_once: set = field(default_factory=set)
    rejections: int = 0
    finish_reviews: int = 0

    def bind(self, sandbox: Any, messages: list[dict[str, Any]]) -> None:
        self.sandbox, self.messages = sandbox, messages
        if self.config.review_writes:
            sandbox.write_hook = self.before_write

    def _call(self, kind: str, prompt: str, extra: dict[str, Any]) -> ReviewCall:
        rc = self.config.reviewer(REVIEW_SYSTEM, prompt) if self.config.reviewer else ReviewCall(error="no reviewer")
        self.review_log.append({"kind": kind, **extra, "verdict_text": _clip(rc.text, 2000),
                                "prompt_tokens": rc.prompt_tokens, "completion_tokens": rc.completion_tokens,
                                "wall_ms": round(rc.wall_ms, 1), "cost_usd": rc.cost_usd, "error": rc.error})
        return rc

    def before_write(self, name: str, args: Any) -> Optional[str]:
        """Return a rejection reason, or None to let the write run."""
        key = (name, json.dumps(args, sort_keys=True, default=str))
        if key in self.rejected_once or self.rejections >= MAX_WRITE_REJECTIONS:
            return None
        ctx = build_agent_context(self.task, self.sandbox.tool_trace, self.messages or [])
        rc = self._call("write", WRITE_PROMPT.format(context=ctx, tool=name,
                                                     args=json.dumps(args, ensure_ascii=False, default=str)),
                        {"tool": name})
        obj = parse_json_obj(rc.text) or {}
        if rc.error or str(obj.get("verdict", "APPROVE")).upper() != "REVISE":
            self.review_log[-1]["decision"] = "approve"
            return None
        self.rejected_once.add(key)
        self.rejections += 1
        self.review_log[-1]["decision"] = "revise"
        return str(obj.get("reason") or "Reviewer asked for a revision.")[:1000]

    def before_finish(self, final_text: str) -> Optional[str]:
        """Return reviewer feedback to send back to the agent, or None to end the episode."""
        if not self.config.review_finish or self.finish_reviews >= MAX_FINISH_REVIEWS:
            return None
        self.finish_reviews += 1
        ctx = build_agent_context(self.task, self.sandbox.tool_trace, self.messages or [])
        rc = self._call("finish", FINISH_PROMPT.format(context=ctx, final=_clip(final_text, 6000)), {})
        obj = parse_json_obj(rc.text) or {}
        gaps = [str(g) for g in (obj.get("gaps") or []) if str(g).strip()]
        if rc.error or str(obj.get("verdict", "DONE")).upper() != "GAPS" or not gaps:
            self.review_log[-1]["decision"] = "done"
            return None
        self.review_log[-1]["decision"] = "gaps"
        return ("[Reviewer] Before you finish, a reviewer checked your work and found these open items. "
                "Fix any that are real using your tools, then give your final summary:\n- " + "\n- ".join(gaps[:12]))

    def config_ms_so_far(self) -> float:
        """Reviewer wall time so far. Not charged to the agent's own time limit (speed still counts it)."""
        return sum(float(r.get("wall_ms") or 0.0) for r in self.review_log)

    def metrics(self) -> dict[str, Any]:
        log = self.review_log
        return {
            "config": self.config.name,
            "review_calls": len(log),
            "review_rejections": sum(1 for r in log if r.get("decision") == "revise"),
            "finish_reviews": sum(1 for r in log if r["kind"] == "finish"),
            "finish_gaps_sent": sum(1 for r in log if r.get("decision") == "gaps"),
            "review_errors": sum(1 for r in log if r.get("error")),
            "config_prompt_tokens": sum(r["prompt_tokens"] for r in log),
            "config_completion_tokens": sum(r["completion_tokens"] for r in log),
            "config_ms": round(sum(r["wall_ms"] for r in log), 1),
            "config_cost_usd": round(sum(r["cost_usd"] or 0.0 for r in log), 4),
        }


@dataclass
class RunConfig:
    name: str = "base"
    reviewer: Optional[ReviewerFn] = None
    review_writes: bool = False
    review_finish: bool = False
    attempts: int = 1
    attempt_parallel: int = 3

    def new_session(self, task: dict[str, Any]) -> Optional[ConfigSession]:
        if not (self.review_writes or self.review_finish):
            return None
        return ConfigSession(config=self, task=task)


def make_config(name: str, reviewer: Optional[ReviewerFn] = None, attempt_parallel: int = 3) -> RunConfig:
    if name == "base":
        return RunConfig("base")
    if name == "step-reviewer":
        if reviewer is None:
            raise ValueError("step-reviewer needs a reviewer transport")
        return RunConfig("step-reviewer", reviewer=reviewer, review_writes=True, review_finish=True)
    if name == "best-of-3":
        if reviewer is None:
            raise ValueError("best-of-3 needs a selector transport")
        return RunConfig("best-of-3", reviewer=reviewer, attempts=3, attempt_parallel=attempt_parallel)
    raise ValueError(f"unknown config {name!r}; choose from {CONFIG_NAMES}")


# ---------------------------------------------------------------------------
# best-of-N
# ---------------------------------------------------------------------------

def run_best_of(task: dict[str, Any], config: RunConfig, run_attempt: Callable[[int], dict[str, Any]],
                run_index: int) -> dict[str, Any]:
    """Run N independent attempts (each its own sandbox), let the selector pick one WITHOUT grades,
    and return the picked attempt's record. Attempt grades are attached only after selection."""
    n = config.attempts
    with ThreadPoolExecutor(max_workers=max(1, min(n, config.attempt_parallel))) as pool:
        recs = list(pool.map(run_attempt, range(1, n + 1)))
    usable = [i for i, r in enumerate(recs) if (r.get("metrics") or {}).get("stop_reason") != "api_error"]
    choice, sel = (usable[0] if usable else 0), ReviewCall(error="no usable attempts")
    if len(usable) > 1:
        blocks = "\n\n".join(f"### Attempt {k}\n{build_attempt_summary(recs[i])}" for k, i in enumerate(usable, 1))
        vt = visible_task(task)
        sel = config.reviewer(REVIEW_SYSTEM, SELECT_PROMPT.format(system=vt["system_prompt"],
                                                                  request=vt["initial_user_message"], attempts=blocks))
        obj = parse_json_obj(sel.text) or {}
        try:
            k = int(obj.get("choice"))
            if 1 <= k <= len(usable):
                choice = usable[k - 1]
            else:
                raise ValueError(k)
        except (TypeError, ValueError):
            sel.error = sel.error or f"unparseable selector reply; fell back to attempt {choice + 1}"
    chosen = dict(recs[choice])
    m = dict(chosen["metrics"])
    walls = [float(r["metrics"].get("wall_ms") or 0.0) for r in recs]
    for k in ("prompt_tokens", "completion_tokens", "reasoning_tokens", "cached_tokens", "tool_calls"):
        m[f"attempts_{k}"] = sum(int(r["metrics"].get(k) or 0) for r in recs)
    m["wall_ms"] = round(max(walls) + sel.wall_ms, 2)          # attempts run in parallel
    mm = [r["metrics"].get("model_ms") for r in recs]
    m["model_ms"] = (round(sum(float(x) for x in mm) + sel.wall_ms, 2) if all(x is not None for x in mm) else None)
    m.update({"config": config.name, "attempts": n, "chosen_attempt": choice + 1,
              "selector_text": _clip(sel.text, 1500), "selector_error": sel.error,
              "config_prompt_tokens": sel.prompt_tokens + sum(int(r["metrics"].get("prompt_tokens") or 0) for i, r in enumerate(recs) if i != choice),
              "config_completion_tokens": sel.completion_tokens + sum(int(r["metrics"].get("completion_tokens") or 0) for i, r in enumerate(recs) if i != choice),
              "config_ms": round(sel.wall_ms, 1),
              "config_cost_usd": round(sel.cost_usd + sum(float(r["metrics"].get("cli_cost_usd_equiv") or 0.0) for i, r in enumerate(recs) if i != choice), 4)})
    # offline analysis only (selector already committed): per-attempt scores
    m["attempt_scores"] = [round(float(r["grade"]["score"]), 4) for r in recs]
    chosen["metrics"] = m
    chosen["run_index"] = run_index
    return chosen


# ---------------------------------------------------------------------------
# Reviewer transports
# ---------------------------------------------------------------------------

class _NoTools:
    def openai_tools(self) -> list:
        return []

    def anthropic_tools(self) -> list:
        return []


def api_reviewer(client: Any, max_tokens: int = 32768) -> ReviewerFn:
    """Same model, same endpoint as the actor (fresh context, no tools)."""
    lock = threading.Lock()  # noqa: F841 (clients are thread-safe; kept for symmetry)

    def call(system: str, user: str) -> ReviewCall:
        t0 = time.perf_counter()
        try:
            r = client.chat(messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
                            sandbox=_NoTools(), max_tokens=max_tokens, task_id="reviewer", turn_index=1)
        except Exception as exc:  # fail open: an infra error never blocks the agent
            return ReviewCall(error=repr(exc)[:300], wall_ms=(time.perf_counter() - t0) * 1000)
        err = r.raw_error or (None if (r.content or "").strip() else f"empty reply (finish_reason={r.finish_reason})")
        return ReviewCall(text=r.content or "", prompt_tokens=r.prompt_tokens, completion_tokens=r.completion_tokens,
                          wall_ms=r.wall_ms, error=err)
    return call


def claude_cli_reviewer(model: str, timeout: float = 150.0) -> ReviewerFn:
    """Same model via `claude -p` with no tools and no project settings."""
    def call(system: str, user: str) -> ReviewCall:
        cmd = ["claude", "-p", "--model", model, "--output-format", "json", "--tools", "",
               "--setting-sources", "", "--disable-slash-commands", "--system-prompt", system]
        t0 = time.perf_counter()
        try:
            p = subprocess.run(cmd, input=user, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            return ReviewCall(error="reviewer timeout", wall_ms=(time.perf_counter() - t0) * 1000)
        wall = (time.perf_counter() - t0) * 1000
        try:
            ev = json.loads(p.stdout.strip().splitlines()[-1])
        except (json.JSONDecodeError, IndexError):
            return ReviewCall(error=f"rc={p.returncode} {p.stderr[-300:]}", wall_ms=wall)
        u = ev.get("usage") or {}
        return ReviewCall(text=str(ev.get("result") or ""),
                          prompt_tokens=int(u.get("input_tokens") or 0) + int(u.get("cache_read_input_tokens") or 0)
                          + int(u.get("cache_creation_input_tokens") or 0),
                          completion_tokens=int(u.get("output_tokens") or 0),
                          wall_ms=float(ev.get("duration_api_ms") or wall),
                          cost_usd=float(ev.get("total_cost_usd") or 0.0),
                          error=None if not ev.get("is_error") else str(ev.get("result"))[:300])
    return call


def stub_reviewer(replies: Optional[list[str]] = None, default: str = '{"verdict": "APPROVE"}') -> ReviewerFn:
    """Deterministic reviewer for tests/self-test. Records every prompt it receives."""
    queue = list(replies or [])
    seen: list[str] = []

    def call(system: str, user: str) -> ReviewCall:
        seen.append(system + "\n" + user)
        text = queue.pop(0) if queue else default
        if text == '{"verdict": "APPROVE"}' and "Reply: {\"verdict\": \"DONE\"" in user:
            text = '{"verdict": "DONE"}'
        if text == '{"verdict": "APPROVE"}' and "\"choice\"" in user:
            text = '{"choice": 1}'
        return ReviewCall(text=text, prompt_tokens=10, completion_tokens=5, wall_ms=1.0)
    call.seen = seen  # type: ignore[attr-defined]
    return call
