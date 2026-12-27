#!/usr/bin/env python3
"""BusinessMark v1 Evaluation Harness Runner.

Stdlib-first CLI runner supporting OpenAI-compatible (/v1/chat/completions),
Anthropic (/v1/messages), and deterministic oracle/broken self-test trajectories.

Usage:
    python3 businessmark.py --endpoint http://127.0.0.1:8000/v1 --model qwen4-35b \\
        --tasks ../tasks --concurrency 1 --out results.json

    python3 businessmark.py --self-test
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sys
import threading
import time
from typing import Any, Optional
import urllib.error
import urllib.request

# Ensure sibling modules resolve cleanly regardless of cwd
_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from grader import aggregate_suite_results, grade_episode, render_markdown_report
from sandbox import (
    CANONICAL_DOMAINS,
    Sandbox,
    UserSimulator,
    normalize_task,
    validate_task,
)


# ---------------------------------------------------------------------------
# Unified Model Turn Response & Client Interface
# ---------------------------------------------------------------------------

@dataclass
class ToolCallSpec:
    id: str
    name: str
    arguments: Any  # JSON string or dict


@dataclass
class ModelTurnResponse:
    content: str = ""
    reasoning_content: str = ""
    anthropic_thinking_blocks: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[ToolCallSpec] = field(default_factory=list)
    finish_reason: str = "stop"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    wall_ms: float = 0.0
    ttft_ms: Optional[float] = None
    server_timings: Optional[dict[str, Any]] = None
    raw_error: Optional[str] = None


_INLINE_TOOL_CALL_RE = re.compile(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", re.DOTALL)


def _extract_inline_tool_calls(content: str) -> tuple[str, list[ToolCallSpec]]:
    """Optional fallback for local servers that leak <tool_call>{...}</tool_call> in content."""
    calls: list[ToolCallSpec] = []
    idx = 0

    def _repl(match: re.Match[str]) -> str:
        nonlocal idx
        raw = match.group(1)
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and "name" in obj:
                idx += 1
                args = obj.get("arguments", {})
                calls.append(ToolCallSpec(
                    id=f"inline_call_{idx}",
                    name=str(obj["name"]),
                    arguments=args if isinstance(args, str) else json.dumps(args),
                ))
                return ""
        except json.JSONDecodeError:
            pass
        return match.group(0)

    cleaned = _INLINE_TOOL_CALL_RE.sub(_repl, content).strip()
    return cleaned, calls


class BaseModelClient:
    def chat(
        self,
        messages: list[dict[str, Any]],
        sandbox: Sandbox,
        max_tokens: int,
        task_id: str,
        turn_index: int,
    ) -> ModelTurnResponse:
        raise NotImplementedError


# ---------------------------------------------------------------------------
# OpenAI-Compatible Client (/v1/chat/completions, stream & non-stream)
# ---------------------------------------------------------------------------

def _normalize_openai_url(endpoint: str) -> str:
    url = endpoint.strip().rstrip("/")
    if url.endswith("/chat/completions"):
        return url
    if url.endswith("/v1"):
        return url + "/chat/completions"
    return url + "/v1/chat/completions"


def _normalize_anthropic_url(endpoint: str) -> str:
    url = endpoint.strip().rstrip("/")
    if url.endswith("/messages"):
        return url
    if url.endswith("/v1"):
        return url + "/messages"
    return url + "/v1/messages"


def detect_api_format(endpoint: Optional[str], requested: str = "auto") -> str:
    if requested in ("openai", "anthropic"):
        return requested
    if not endpoint:
        return "openai"
    low = endpoint.lower()
    if "anthropic.com" in low or low.rstrip("/").endswith("/messages"):
        return "anthropic"
    return "openai"


class OpenAIClient(BaseModelClient):
    """Stdlib HTTP client for OpenAI-compatible /v1/chat/completions endpoints."""

    def __init__(
        self,
        endpoint: str,
        model: str,
        api_key: Optional[str] = None,
        temperature: float = 0.0,
        seed: Optional[int] = None,
        stream: bool = False,
        extra_body: Optional[dict[str, Any]] = None,
        timeout: float = 120.0,
        max_retries: int = 3,
        parse_inline_tool_calls: bool = False,
    ) -> None:
        self.url = _normalize_openai_url(endpoint)
        self.model = model
        self.api_key = api_key
        self.temperature = temperature
        self.seed = seed
        self.stream = stream
        self.extra_body = dict(extra_body or {})
        self.timeout = timeout
        self.max_retries = max_retries
        self.parse_inline_tool_calls = parse_inline_tool_calls

    def _parse_usage(self, usage: Optional[dict[str, Any]]) -> tuple[int, int, int, int]:
        if not isinstance(usage, dict):
            return 0, 0, 0, 0
        pt = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
        ct = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        pdet = usage.get("prompt_tokens_details") or {}
        cdet = usage.get("completion_tokens_details") or {}
        cached = int(pdet.get("cached_tokens") or usage.get("cached_tokens") or 0)
        reasoning = int(cdet.get("reasoning_tokens") or usage.get("reasoning_tokens") or 0)
        return pt, ct, reasoning, cached

    def _read_sse(self, resp: Any, started: float) -> ModelTurnResponse:
        content_parts: list[str] = []
        reasoning_parts: list[str] = []
        calls_by_idx: dict[int, dict[str, Any]] = {}
        finish_reason = "stop"
        usage: Optional[dict[str, Any]] = None
        timings: Optional[dict[str, Any]] = None
        ttft_ms: Optional[float] = None
        data_lines: list[str] = []

        def _consume(payload: str) -> bool:
            nonlocal finish_reason, usage, timings, ttft_ms
            if payload == "[DONE]":
                return True
            try:
                chunk = json.loads(payload)
            except json.JSONDecodeError:
                return False
            if isinstance(chunk.get("usage"), dict):
                usage = chunk["usage"]
            if isinstance(chunk.get("timings"), dict):
                timings = chunk["timings"]
            for choice in chunk.get("choices") or []:
                if choice.get("index", 0) != 0:
                    continue
                delta = choice.get("delta") or {}
                for k in ("content", "reasoning_content", "reasoning"):
                    v = delta.get(k)
                    if isinstance(v, str) and v:
                        if ttft_ms is None:
                            ttft_ms = (time.perf_counter() - started) * 1000.0
                        if k == "content":
                            content_parts.append(v)
                        else:
                            reasoning_parts.append(v)
                for tc in delta.get("tool_calls") or []:
                    idx = int(tc.get("index", 0))
                    entry = calls_by_idx.setdefault(idx, {"id": "", "name": "", "arguments": ""})
                    if tc.get("id"):
                        entry["id"] = str(tc["id"])
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        if ttft_ms is None:
                            ttft_ms = (time.perf_counter() - started) * 1000.0
                        if fn["name"] != entry["name"]:
                            entry["name"] += str(fn["name"])
                    if fn.get("arguments"):
                        if ttft_ms is None:
                            ttft_ms = (time.perf_counter() - started) * 1000.0
                        entry["arguments"] += str(fn["arguments"])
                if choice.get("finish_reason") is not None:
                    finish_reason = str(choice["finish_reason"])
            return False

        for raw in resp:
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
            elif not line and data_lines:
                if _consume("\n".join(data_lines)):
                    data_lines = []
                    break
                data_lines = []
        if data_lines:
            _consume("\n".join(data_lines))

        wall_ms = (time.perf_counter() - started) * 1000.0
        content = "".join(content_parts)
        reasoning = "".join(reasoning_parts)
        tcalls = [
            ToolCallSpec(
                id=entry["id"] or f"call_{i+1}",
                name=entry["name"],
                arguments=entry["arguments"],
            )
            for i, (_, entry) in enumerate(sorted(calls_by_idx.items()))
        ]
        if not tcalls and self.parse_inline_tool_calls and content:
            content, tcalls = _extract_inline_tool_calls(content)
        pt, ct, rt, cached = self._parse_usage(usage)
        return ModelTurnResponse(
            content=content,
            reasoning_content=reasoning,
            tool_calls=tcalls,
            finish_reason=finish_reason,
            prompt_tokens=pt,
            completion_tokens=ct,
            reasoning_tokens=rt,
            cached_tokens=cached,
            wall_ms=wall_ms,
            ttft_ms=ttft_ms,
            server_timings=timings,
        )

    def chat(
        self,
        messages: list[dict[str, Any]],
        sandbox: Sandbox,
        max_tokens: int,
        task_id: str,
        turn_index: int,
    ) -> ModelTurnResponse:
        body: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self.temperature,
            "max_tokens": max_tokens,
            "stream": self.stream,
        }
        oa_tools = sandbox.openai_tools()
        if oa_tools:  # reviewer calls (configs.py) send no tools; some servers reject an empty list
            body["tools"] = oa_tools
            body["tool_choice"] = "auto"
        if self.stream:
            body["stream_options"] = {"include_usage": True}
        if self.seed is not None:
            body["seed"] = self.seed
        body.update(self.extra_body)

        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if self.stream else "application/json",
            "User-Agent": "businessmark/1.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload_bytes = json.dumps(body).encode("utf-8")
        last_err: Optional[str] = None

        for attempt in range(1, self.max_retries + 1):
            started = time.perf_counter()
            req = urllib.request.Request(self.url, data=payload_bytes, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    if self.stream:
                        return self._read_sse(resp, started)
                    raw_text = resp.read().decode("utf-8", errors="replace")
                    wall_ms = (time.perf_counter() - started) * 1000.0
                    data = json.loads(raw_text)
                    choice = (data.get("choices") or [{}])[0]
                    msg = choice.get("message") or {}
                    content = msg.get("content") or ""
                    reasoning = msg.get("reasoning_content") or msg.get("reasoning") or ""
                    tcalls: list[ToolCallSpec] = []
                    for i, tc in enumerate(msg.get("tool_calls") or []):
                        fn = tc.get("function") or {}
                        tcalls.append(ToolCallSpec(
                            id=str(tc.get("id") or f"call_{i+1}"),
                            name=str(fn.get("name") or ""),
                            arguments=fn.get("arguments", "{}"),
                        ))
                    if not tcalls and self.parse_inline_tool_calls and content:
                        content, tcalls = _extract_inline_tool_calls(content)
                    pt, ct, rt, cached = self._parse_usage(data.get("usage"))
                    return ModelTurnResponse(
                        content=content,
                        reasoning_content=reasoning,
                        tool_calls=tcalls,
                        finish_reason=str(choice.get("finish_reason") or "stop"),
                        prompt_tokens=pt,
                        completion_tokens=ct,
                        reasoning_tokens=rt,
                        cached_tokens=cached,
                        wall_ms=wall_ms,
                        ttft_ms=None,
                        server_timings=data.get("timings") if isinstance(data.get("timings"), dict) else None,
                    )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:500]
                last_err = f"HTTP {exc.code}: {err_body}"
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    if exc.code == 429:  # rate limit: honour Retry-After, else back off up to 2 min
                        try:
                            ra = float(exc.headers.get("Retry-After") or 0)
                        except Exception:
                            ra = 0.0
                        time.sleep(min(120.0, max(ra, 5.0 * (2 ** (attempt - 1)))))
                    else:
                        time.sleep(min(8.0, 0.75 * (2 ** (attempt - 1))))
                    continue
                return ModelTurnResponse(wall_ms=(time.perf_counter() - started) * 1000.0, raw_error=last_err)
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    time.sleep(min(8.0, 0.75 * (2 ** (attempt - 1))))
                    continue
                return ModelTurnResponse(wall_ms=(time.perf_counter() - started) * 1000.0, raw_error=last_err)

        return ModelTurnResponse(raw_error=last_err or "unknown error")


# ---------------------------------------------------------------------------
# Anthropic Messages Client (/v1/messages)
# ---------------------------------------------------------------------------

class AnthropicClient(BaseModelClient):
    """Stdlib HTTP client for Anthropic /v1/messages endpoints."""

    def __init__(
        self,
        endpoint: str,
        model: str,
        api_key: Optional[str] = None,
        temperature: float = 0.0,
        extra_body: Optional[dict[str, Any]] = None,
        timeout: float = 120.0,
        max_retries: int = 3,
        anthropic_version: str = "2023-06-01",
    ) -> None:
        self.url = _normalize_anthropic_url(endpoint)
        self.model = model
        self.api_key = api_key
        self.temperature = temperature
        self.extra_body = dict(extra_body or {})
        self.timeout = timeout
        self.max_retries = max_retries
        self.anthropic_version = anthropic_version

    @property
    def thinking_enabled(self) -> bool:
        thinking_cfg = self.extra_body.get("thinking")
        return isinstance(thinking_cfg, dict) and thinking_cfg.get("type") in ("enabled", "adaptive")

    @property
    def effective_temperature(self) -> Optional[float]:
        """Effective wire temperature (None when stripped by Anthropic extended thinking)."""
        if "temperature" in self.extra_body:
            return self.extra_body["temperature"]
        if self.thinking_enabled:
            return None
        return self.temperature

    @staticmethod
    def _convert_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
        system_parts: list[str] = []
        anth_msgs: list[dict[str, Any]] = []
        i = 0
        while i < len(messages):
            m = messages[i]
            role = m["role"]
            if role == "system":
                system_parts.append(str(m.get("content") or ""))
                i += 1
                continue
            if role == "user":
                anth_msgs.append({"role": "user", "content": str(m.get("content") or "")})
                i += 1
                continue
            if role == "assistant":
                blocks: list[dict[str, Any]] = []
                # H1: Replay raw Anthropic thinking / redacted_thinking blocks verbatim before text/tool_use
                for tblk in m.get("_anthropic_thinking_blocks") or []:
                    if isinstance(tblk, dict):
                        blocks.append(dict(tblk))
                if m.get("content"):
                    blocks.append({"type": "text", "text": str(m["content"])})
                for tc in m.get("tool_calls") or []:
                    fn = tc.get("function") or {}
                    raw_args = fn.get("arguments", "{}")
                    if isinstance(raw_args, str):
                        try:
                            parsed = json.loads(raw_args) if raw_args.strip() else {}
                        except json.JSONDecodeError:
                            parsed = {"_raw": raw_args}
                    else:
                        parsed = raw_args
                    blocks.append({
                        "type": "tool_use",
                        "id": str(tc.get("id") or "toolu_1"),
                        "name": str(fn.get("name") or ""),
                        "input": parsed if isinstance(parsed, dict) else {"value": parsed},
                    })
                anth_msgs.append({"role": "assistant", "content": blocks or [{"type": "text", "text": ""}]})
                i += 1
                continue
            if role == "tool":
                # Batch consecutive tool results into one Anthropic user message
                result_blocks = []
                while i < len(messages) and messages[i]["role"] == "tool":
                    tm = messages[i]
                    result_blocks.append({
                        "type": "tool_result",
                        "tool_use_id": str(tm.get("tool_call_id") or "toolu_1"),
                        "content": str(tm.get("content") or ""),
                    })
                    i += 1
                anth_msgs.append({"role": "user", "content": result_blocks})
                continue
            i += 1
        return "\n\n".join(system_parts), anth_msgs

    def chat(
        self,
        messages: list[dict[str, Any]],
        sandbox: Sandbox,
        max_tokens: int,
        task_id: str,
        turn_index: int,
    ) -> ModelTurnResponse:
        system_str, anth_msgs = self._convert_messages(messages)
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "messages": anth_msgs,
        }
        an_tools = sandbox.anthropic_tools()
        if an_tools:
            body["tools"] = an_tools
        # H1: Anthropic rejects temperature when extended thinking is enabled unless explicitly set in extra_body
        if not self.thinking_enabled:
            body["temperature"] = self.temperature
        if system_str:
            body["system"] = system_str
        body.update(self.extra_body)

        headers = {
            "Content-Type": "application/json",
            "anthropic-version": self.anthropic_version,
            "User-Agent": "businessmark/1.0",
        }
        if self.api_key:
            headers["x-api-key"] = self.api_key

        payload_bytes = json.dumps(body).encode("utf-8")
        last_err: Optional[str] = None

        for attempt in range(1, self.max_retries + 1):
            started = time.perf_counter()
            req = urllib.request.Request(self.url, data=payload_bytes, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw_text = resp.read().decode("utf-8", errors="replace")
                    wall_ms = (time.perf_counter() - started) * 1000.0
                    data = json.loads(raw_text)
                    content_parts: list[str] = []
                    reasoning_parts: list[str] = []
                    thinking_blocks: list[dict[str, Any]] = []
                    tcalls: list[ToolCallSpec] = []
                    for blk in data.get("content") or []:
                        btype = blk.get("type")
                        if btype == "text":
                            content_parts.append(str(blk.get("text") or ""))
                        elif btype == "thinking":
                            reasoning_parts.append(str(blk.get("thinking") or ""))
                            thinking_blocks.append(dict(blk))
                        elif btype == "redacted_thinking":
                            thinking_blocks.append(dict(blk))
                        elif btype == "tool_use":
                            tcalls.append(ToolCallSpec(
                                id=str(blk.get("id") or f"toolu_{len(tcalls)+1}"),
                                name=str(blk.get("name") or ""),
                                arguments=json.dumps(blk.get("input") or {}),
                            ))
                    usage = data.get("usage") or {}
                    return ModelTurnResponse(
                        content="\n".join(p for p in content_parts if p),
                        reasoning_content="\n".join(p for p in reasoning_parts if p),
                        anthropic_thinking_blocks=thinking_blocks,
                        tool_calls=tcalls,
                        finish_reason=str(data.get("stop_reason") or "end_turn"),
                        prompt_tokens=int(usage.get("input_tokens") or 0),
                        completion_tokens=int(usage.get("output_tokens") or 0),
                        reasoning_tokens=int(usage.get("thinking_tokens") or usage.get("reasoning_tokens") or 0),
                        cached_tokens=int(usage.get("cache_read_input_tokens") or 0),
                        wall_ms=wall_ms,
                    )
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace")[:500]
                last_err = f"HTTP {exc.code}: {err_body}"
                if exc.code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    if exc.code == 429:  # rate limit: honour Retry-After, else back off up to 2 min
                        try:
                            ra = float(exc.headers.get("Retry-After") or 0)
                        except Exception:
                            ra = 0.0
                        time.sleep(min(120.0, max(ra, 5.0 * (2 ** (attempt - 1)))))
                    else:
                        time.sleep(min(8.0, 0.75 * (2 ** (attempt - 1))))
                    continue
                return ModelTurnResponse(wall_ms=(time.perf_counter() - started) * 1000.0, raw_error=last_err)
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if attempt < self.max_retries:
                    time.sleep(min(8.0, 0.75 * (2 ** (attempt - 1))))
                    continue
                return ModelTurnResponse(wall_ms=(time.perf_counter() - started) * 1000.0, raw_error=last_err)

        return ModelTurnResponse(raw_error=last_err or "unknown error")


# ---------------------------------------------------------------------------
# Deterministic Oracle / Broken-Baseline Trajectory Client (for --self-test)
# ---------------------------------------------------------------------------

class TrajectoryClient(BaseModelClient):
    """Replays task oracle_trajectory or broken_baseline_trajectory deterministically."""

    def __init__(self, mode: str = "oracle") -> None:
        if mode not in ("oracle", "broken"):
            raise ValueError(f"TrajectoryClient mode must be 'oracle' or 'broken', got {mode!r}")
        self.mode = mode
        self._cursors: dict[tuple[str, int], int] = {}
        self._lock = threading.Lock()

    def chat(
        self,
        messages: list[dict[str, Any]],
        sandbox: Sandbox,
        max_tokens: int,
        task_id: str,
        turn_index: int,
    ) -> ModelTurnResponse:
        key = "oracle_trajectory" if self.mode == "oracle" else "broken_baseline_trajectory"
        traj = sandbox.task.get(key) or []
        idx = turn_index - 1
        if idx >= len(traj):
            if self.mode == "broken":
                return ModelTurnResponse(
                    content="Done! Everything looks fine on my end.",
                    finish_reason="stop",
                    prompt_tokens=200,
                    completion_tokens=12,
                    wall_ms=1.0,
                )
            return ModelTurnResponse(
                content="Task completed.",
                finish_reason="stop",
                prompt_tokens=200,
                completion_tokens=5,
                wall_ms=1.0,
            )

        step = traj[idx]
        tcalls: list[ToolCallSpec] = []
        for i, tc in enumerate(step.get("tool_calls") or []):
            raw_args = tc["arguments"]
            args_str = raw_args if isinstance(raw_args, str) else json.dumps(raw_args)
            tcalls.append(ToolCallSpec(
                id=str(tc.get("id") or f"sim_{turn_index}_{i+1}"),
                name=str(tc["name"]),
                arguments=args_str,
            ))
        content = str(step.get("assistant_content") or "")
        reasoning = str(step.get("reasoning_content") or "")
        return ModelTurnResponse(
            content=content,
            reasoning_content=reasoning,
            tool_calls=tcalls,
            finish_reason="tool_calls" if tcalls else "stop",
            prompt_tokens=150 + 50 * turn_index,
            completion_tokens=max(10, (len(content) + len(reasoning)) // 4),
            reasoning_tokens=len(reasoning) // 4,
            wall_ms=1.5,
        )


# ---------------------------------------------------------------------------
# Episode Runner
# ---------------------------------------------------------------------------

def run_episode(
    task: dict[str, Any],
    client: BaseModelClient,
    run_index: int = 1,
    deterministic_sim: bool = True,
    preserve_reasoning: bool = False,
    timeout_override: Optional[float] = None,
    max_tokens_override: Optional[int] = None,
    config_session: Optional[Any] = None,
) -> dict[str, Any]:
    """Execute one full multi-turn agentic episode in an isolated Sandbox and grade it.

    config_session (harness/configs.py ConfigSession, step-reviewer) may reject write calls before they
    run and may send reviewer feedback once the agent finishes naturally. It sees only what the agent saw.
    """
    sandbox = Sandbox(task)
    simulator = UserSimulator(task.get("user_simulator"), deterministic=deterministic_sim)
    limits = task["limits"]
    max_turns = int(limits["max_turns"])
    max_tool_calls = int(limits["max_tool_calls"])
    max_tokens = int(max_tokens_override) if max_tokens_override is not None else int(limits["max_tokens_per_turn"])
    timeout_s = float(timeout_override) if timeout_override is not None else float(limits["timeout_seconds"])

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": task["system_prompt"]},
        {"role": "user", "content": task["initial_user_message"]},
    ]

    turn_records: list[dict[str, Any]] = []
    started_ep = time.perf_counter()
    stop_reason = "max_turns"
    api_error: Optional[str] = None
    final_response = ""
    nudged_for_tools = False
    truncation_continues = 0

    prompt_tokens = 0
    completion_tokens = 0
    reasoning_tokens = 0
    cached_tokens = 0
    ttfts: list[float] = []
    model_ms = 0.0
    if config_session is not None:
        config_session.bind(sandbox, messages)

    for turn_idx in range(1, max_turns + 1):
        cfg_s = (config_session.config_ms_so_far() / 1000.0) if config_session is not None else 0.0
        if (time.perf_counter() - started_ep) - cfg_s > timeout_s:
            stop_reason = "timeout"
            break

        resp = client.chat(
            messages=messages,
            sandbox=sandbox,
            max_tokens=max_tokens,
            task_id=task["task_id"],
            turn_index=turn_idx,
        )

        prompt_tokens += resp.prompt_tokens
        completion_tokens += resp.completion_tokens
        model_ms += float(resp.wall_ms or 0.0)
        reasoning_tokens += resp.reasoning_tokens
        cached_tokens += resp.cached_tokens
        if resp.ttft_ms is not None:
            ttfts.append(resp.ttft_ms)

        turn_records.append({
            "turn": turn_idx,
            "wall_ms": round(resp.wall_ms, 2),
            "ttft_ms": None if resp.ttft_ms is None else round(resp.ttft_ms, 2),
            "finish_reason": resp.finish_reason,
            "prompt_tokens": resp.prompt_tokens,
            "completion_tokens": resp.completion_tokens,
            "reasoning_tokens": resp.reasoning_tokens,
            "cached_tokens": resp.cached_tokens,
            "tool_call_count": len(resp.tool_calls),
            "error": resp.raw_error,
        })

        if resp.raw_error:
            api_error = resp.raw_error
            stop_reason = "api_error"
            break

        if resp.tool_calls:
            assistant_msg: dict[str, Any] = {
                "role": "assistant",
                "content": resp.content or None,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.name,
                            "arguments": tc.arguments if isinstance(tc.arguments, str) else json.dumps(tc.arguments),
                        },
                    }
                    for tc in resp.tool_calls
                ],
            }
            if preserve_reasoning and resp.reasoning_content:
                assistant_msg["reasoning_content"] = resp.reasoning_content
            if resp.anthropic_thinking_blocks:
                assistant_msg["_anthropic_thinking_blocks"] = resp.anthropic_thinking_blocks
            messages.append(assistant_msg)
            if resp.content:
                final_response = resp.content

            called_this_turn: list[str] = []
            triggered_outbound: list[tuple[str, str, dict[str, Any]]] = []
            hit_tool_cap = False
            for tc in resp.tool_calls:
                if len(sandbox.tool_trace) >= max_tool_calls:
                    hit_tool_cap = True
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps({"ok": False, "error_code": "TOOL_BUDGET_EXCEEDED", "error": "Max tool calls exceeded."}),
                    })
                    continue
                res = sandbox.execute_tool(tc.name, tc.arguments, turn=turn_idx)
                called_this_turn.append(tc.name)
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": res.response_json(),
                })
                if res.ok and tc.name in simulator.trigger_on_tools and isinstance(res.arguments, dict):
                    msg_text = str(res.arguments.get("message") or res.arguments.get("body") or res.arguments.get("text") or "")
                    triggered_outbound.append((tc.name, msg_text, res.arguments))

            if simulator.should_stop_after_tools(called_this_turn):
                stop_reason = "stop_tool_called"
                break
            if hit_tool_cap:
                stop_reason = "max_tool_calls"
                break
            for trig_tool_name, outbound_text, trig_args in triggered_outbound:
                next_user_msg, ended = simulator.next_reply(
                    outbound_text, sandbox, triggered_tool=trig_tool_name, triggered_args=trig_args
                )
                if next_user_msg is not None:
                    messages.append({"role": "user", "content": next_user_msg})
                if ended:
                    stop_reason = "completed"
                    break
            if stop_reason == "completed":
                break
            continue

        # v1.1: a reply truncated at the per-turn token ceiling (long thinking) is not a final
        # answer. Keep the partial text and ask the model to continue (max 2 times per episode).
        if resp.finish_reason in ("length", "max_tokens") and truncation_continues < 2 and turn_idx < max_turns:
            truncation_continues += 1
            partial = resp.content or ""
            if partial.strip():
                messages.append({"role": "assistant", "content": partial})
            messages.append({
                "role": "user",
                "content": "Your last reply was cut off at the output token limit. Continue the task from where you left off; use the tools as needed and keep any reasoning brief.",
            })
            continue

        # No tool calls: assistant produced a visible message
        if not (resp.content or "").strip():
            stop_reason = "empty_response"
            break

        assistant_msg = {"role": "assistant", "content": resp.content}
        if preserve_reasoning and resp.reasoning_content:
            assistant_msg["reasoning_content"] = resp.reasoning_content
        if resp.anthropic_thinking_blocks:
            assistant_msg["_anthropic_thinking_blocks"] = resp.anthropic_thinking_blocks
        messages.append(assistant_msg)
        final_response = resp.content

        # H5: In non-conversational mode ('none'), allow one nudge if the model emits
        # text without having called any tools yet (e.g., narration or clarifying question).
        if (
            simulator.mode == "none"
            and len(sandbox.tool_trace) == 0
            and not nudged_for_tools
            and turn_idx < max_turns
        ):
            nudged_for_tools = True
            messages.append({
                "role": "user",
                "content": "Please use the available tools to inspect the environment and complete the task; do not stop before taking the required actions.",
            })
            continue

        next_user_msg, ended = simulator.next_reply(resp.content, sandbox)
        if next_user_msg is not None:
            messages.append({"role": "user", "content": next_user_msg})
        if ended:
            # step-reviewer: review the claimed finish (natural end only; not after a stop tool,
            # a contact ending the conversation via an outbound tool, or a budget stop).
            feedback = config_session.before_finish(resp.content) if (config_session is not None and turn_idx < max_turns) else None
            if feedback:
                messages.append({"role": "user", "content": feedback})
                continue
            stop_reason = "completed"
            break

    wall_ms = (time.perf_counter() - started_ep) * 1000.0
    episode = {
        "messages": messages,
        "final_response": final_response,
        "stop_reason": stop_reason,
        "api_error": api_error,
        "turns": turn_records,
    }
    grade = grade_episode(task, sandbox, episode)

    cfg_metrics: dict[str, Any] = {}
    config_log: Optional[list[dict[str, Any]]] = None
    if config_session is not None:
        cfg_metrics = config_session.metrics()
        model_ms += float(cfg_metrics.get("config_ms") or 0.0)
        config_log = list(config_session.review_log)

    rec = {
        "task_id": task["task_id"],
        "title": task["title"],
        "domain": task["domain"],
        "weight": float(task.get("weight", 1.0)),
        "run_index": run_index,
        "grade": grade.to_dict(),
        "metrics": {
            "turns": len(turn_records),
            "tool_calls": len(sandbox.tool_trace),
            "wall_ms": round(wall_ms, 2),
            "avg_ttft_ms": round(sum(ttfts) / len(ttfts), 2) if ttfts else None,
            "model_ms": round(model_ms, 2),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "reasoning_tokens": reasoning_tokens,
            "cached_tokens": cached_tokens,
            "stop_reason": stop_reason,
            "api_error": api_error,
            **cfg_metrics,
        },
        "tool_trace": [t.to_dict() for t in sandbox.tool_trace],
        "final_state": sandbox.state,
        "transcript": messages,
    }
    if config_session is not None:
        rec["config_log"] = config_log
        rec["rejected_writes"] = list(sandbox.rejected_writes)
    return rec


# ---------------------------------------------------------------------------
# Task Loader & Suite Runner
# ---------------------------------------------------------------------------

def load_tasks(
    tasks_path: Path,
    task_filter: Optional[str] = None,
    domain_filter: Optional[str] = None,
    validate: bool = True,
    check_pii: bool = True,
) -> list[dict[str, Any]]:
    """Load, normalize, and validate task JSON files from a file or directory."""
    if not tasks_path.exists():
        raise FileNotFoundError(f"Tasks path not found: {tasks_path}")

    # v1.2: a path may be a task file, a tasks dir, a pack dir, or a packs root (harness/packs.py).
    # Files inside a pack get their {"$ref": ...} parts resolved and their pack's domains registered.
    import packs as _packs
    _packs.ensure_default_packs_registered()
    files = _packs.task_files(tasks_path)

    tasks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for fpath in files:
        # Support either a single task dict or a list of task dicts
        items, pack_id = _packs.load_task_file(fpath)
        for item in items:
            task = normalize_task(item)
            if validate:
                vr = validate_task(task, check_pii=check_pii)
                if not vr.valid:
                    raise ValueError(f"Task validation failed for {fpath} ({task.get('task_id')}):\n  - " + "\n  - ".join(vr.errors))
            tid = task["task_id"]
            if tid in seen_ids:
                raise ValueError(f"Duplicate task_id '{tid}' in {fpath}")
            seen_ids.add(tid)
            if pack_id:
                _packs.TASK_PACK[tid] = pack_id
            if domain_filter and task["domain"] != domain_filter:
                continue
            if task_filter and task_filter.lower() not in tid.lower() and task_filter.lower() not in task["title"].lower():
                continue
            tasks.append(task)

    return tasks


def _transport_error(ep: dict[str, Any]) -> bool:
    """True when an episode ended on an infrastructure failure (server down/unreachable), not a model or request error."""
    m = ep.get("metrics", {})
    if m.get("stop_reason") != "api_error":
        return False
    err = str(m.get("api_error") or "")
    return any(x in err for x in ("URLError", "Connection refused", "Connection reset", "timed out", "RemoteDisconnected")) or err.startswith("HTTP 5")


def run_suite(
    tasks: list[dict[str, Any]],
    client: BaseModelClient,
    metadata: dict[str, Any],
    concurrency: int = 1,
    runs: int = 1,
    deterministic_sim: bool = True,
    preserve_reasoning: bool = False,
    timeout_override: Optional[float] = None,
    max_tokens_override: Optional[int] = None,
    config: Optional[Any] = None,
    checkpoint: Optional[Path] = None,
    resume: bool = False,
) -> dict[str, Any]:
    """Run all tasks x runs (optionally concurrently) and produce the aggregated BusinessMark report.

    config: harness/configs.py RunConfig (base | step-reviewer | best-of-3). None = base.
    checkpoint: optional JSONL path; each finished episode is appended (one JSON line, flushed) as it ends.
    resume: with checkpoint, reuse finished episodes from it and run only the missing ones. Episodes that
        ended in a transport error (connection refused / timeout / HTTP 5xx) are run again; real model or
        request errors (e.g. HTTP 400 context limit) are kept.
    """
    work_items = [(task, ridx) for ridx in range(1, runs + 1) for task in tasks]
    results: list[dict[str, Any]] = []
    ckpt_lock = threading.Lock()
    if checkpoint is not None:
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        if resume and checkpoint.exists():
            wanted = {(t["task_id"], r) for t, r in work_items}
            done: dict[tuple[str, int], dict[str, Any]] = {}
            for line in checkpoint.read_text(encoding="utf-8").splitlines():
                try:
                    ep = json.loads(line)
                except json.JSONDecodeError:
                    continue  # partial last line from a hard kill
                key = (ep.get("task_id"), ep.get("run_index"))
                if key in wanted:
                    done[key] = ep  # last line for a key wins
            done = {k: e for k, e in done.items() if not _transport_error(e)}
            results.extend(done.values())
            work_items = [(t, r) for t, r in work_items if (t["task_id"], r) not in done]
            print(f"[resume] {len(done)} finished episode(s) reused from {checkpoint}; {len(work_items)} to run", flush=True)
        elif not resume and checkpoint.exists() and checkpoint.stat().st_size > 0:
            raise SystemExit(f"checkpoint {checkpoint} already has episodes; pass --resume to continue it or choose a new path")

    def _record(res: dict[str, Any]) -> None:
        if checkpoint is None:
            return
        m = res.get("metrics", {})
        with ckpt_lock:
            with open(checkpoint, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(res, ensure_ascii=False, default=str) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
            print(f"[{res.get('task_id')} r{res.get('run_index')}] score={res.get('grade', {}).get('score', 0):.3f} "
                  f"stop={m.get('stop_reason')} tools={m.get('tool_calls')} wall={(m.get('wall_ms') or 0) / 1000:.0f}s "
                  f"err={str(m.get('api_error') or '')[:160]}", flush=True)

    def _one(task: dict[str, Any], ridx: int) -> dict[str, Any]:
        def attempt(_a: int = 1) -> dict[str, Any]:
            sess = config.new_session(task) if config is not None else None
            return run_episode(
                task, client, run_index=ridx,
                deterministic_sim=deterministic_sim,
                preserve_reasoning=preserve_reasoning,
                timeout_override=timeout_override,
                max_tokens_override=max_tokens_override,
                config_session=sess,
            )
        if config is not None and config.attempts > 1:
            from configs import run_best_of
            return run_best_of(task, config, attempt, ridx)
        return attempt()

    if concurrency <= 1 or len(work_items) <= 1:
        for task, ridx in work_items:
            res = _one(task, ridx)
            _record(res)
            results.append(res)
    else:
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futs = [pool.submit(_one, task, ridx) for task, ridx in work_items]
            for fut in as_completed(futs):
                res = fut.result()
                _record(res)
                results.append(res)

    results.sort(key=lambda r: (r["task_id"], r["run_index"]))
    run_metadata = dict(metadata)
    if isinstance(client, AnthropicClient) and "temperature" in run_metadata:
        run_metadata["temperature"] = client.effective_temperature
    return aggregate_suite_results(results, run_metadata)


# ---------------------------------------------------------------------------
# In-Process Mock OpenAI HTTP Server for End-to-End --self-test
# ---------------------------------------------------------------------------

class _MockOpenAIServer:
    """Ephemeral loopback OpenAI /v1/chat/completions server replaying oracle trajectories."""

    def __init__(self, tasks: list[dict[str, Any]]) -> None:
        self.tasks_by_prompt = {t["initial_user_message"]: t for t in tasks}
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.url: str = ""

    def _find_task_and_turn(self, messages: list[dict[str, Any]]) -> tuple[Optional[dict[str, Any]], int]:
        task = None
        for m in messages:
            if m.get("role") == "user" and m.get("content") in self.tasks_by_prompt:
                task = self.tasks_by_prompt[m["content"]]
                break
        assistant_turns_done = sum(1 for m in messages if m.get("role") == "assistant")
        return task, assistant_turns_done

    def __enter__(self) -> "_MockOpenAIServer":
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                req_obj = json.loads(self.rfile.read(length).decode("utf-8"))
                messages = req_obj.get("messages") or []
                stream = bool(req_obj.get("stream", False))
                task, step_idx = outer._find_task_and_turn(messages)
                traj = (task or {}).get("oracle_trajectory") or []
                step = traj[step_idx] if step_idx < len(traj) else {"assistant_content": "Done."}

                content = str(step.get("assistant_content") or "")
                reasoning = str(step.get("reasoning_content") or "")
                tcalls = []
                for i, tc in enumerate(step.get("tool_calls") or []):
                    raw_args = tc["arguments"]
                    tcalls.append({
                        "index": i,
                        "id": str(tc.get("id") or f"mock_call_{step_idx+1}_{i+1}"),
                        "type": "function",
                        "function": {
                            "name": tc["name"],
                            "arguments": raw_args if isinstance(raw_args, str) else json.dumps(raw_args),
                        },
                    })
                finish = "tool_calls" if tcalls else "stop"
                usage = {
                    "prompt_tokens": 180 + 40 * step_idx,
                    "completion_tokens": 45,
                    "total_tokens": 225 + 40 * step_idx,
                    "prompt_tokens_details": {"cached_tokens": 100},
                    "completion_tokens_details": {"reasoning_tokens": 12 if reasoning else 0},
                }

                if not stream:
                    resp_obj = {
                        "id": f"chatcmpl-mock-{step_idx}",
                        "object": "chat.completion",
                        "model": req_obj.get("model", "mock-oracle"),
                        "choices": [{
                            "index": 0,
                            "finish_reason": finish,
                            "message": {
                                "role": "assistant",
                                "content": content or None,
                                **({"reasoning_content": reasoning} if reasoning else {}),
                                **({"tool_calls": tcalls} if tcalls else {}),
                            },
                        }],
                        "usage": usage,
                    }
                    body = json.dumps(resp_obj).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                # SSE streaming mode
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                chunks: list[dict[str, Any]] = []
                if reasoning:
                    chunks.append({"choices": [{"index": 0, "delta": {"reasoning_content": reasoning}, "finish_reason": None}]})
                if content:
                    chunks.append({"choices": [{"index": 0, "delta": {"content": content}, "finish_reason": None}]})
                for tc in tcalls:
                    chunks.append({"choices": [{"index": 0, "delta": {"tool_calls": [tc]}, "finish_reason": None}]})
                chunks.append({"choices": [{"index": 0, "delta": {}, "finish_reason": finish}], "usage": usage})
                for ch in chunks:
                    self.wfile.write(f"data: {json.dumps(ch)}\n\n".encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self.url = f"http://127.0.0.1:{port}/v1"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()


def run_self_test(tasks_dir: Optional[Path] = None) -> int:
    """End-to-end harness self-test:
    1. Schema + PII validation of smoke tasks (or custom tasks dir).
    2. Oracle trajectory replay -> asserts 100.0% score & 0 hard fails.
    3. Broken baseline replay -> asserts 0.0-25.0% score & populated failure taxonomy.
    4. Live loopback HTTP OpenAI client (both non-streaming & SSE streaming) -> asserts 100.0%.
    """
    tdir = tasks_dir or (_HERE / "smoke_tasks")
    print(f"[self-test] Loading & validating tasks from: {tdir}")
    tasks = load_tasks(tdir, validate=True, check_pii=True)
    if not tasks:
        print("[self-test] FAIL: No tasks found.", file=sys.stderr)
        return 1
    print(f"[self-test] Validated {len(tasks)} task(s) cleanly against schema.json + PII linter.")

    ts = datetime.now(timezone.utc).isoformat()

    # 1. Oracle replay
    oracle_report = run_suite(
        tasks,
        TrajectoryClient("oracle"),
        metadata={"model": "oracle-self-test", "provider": "oracle", "api_format": "trajectory", "temperature": 0.0, "concurrency": 1, "runs": 1, "timestamp_utc": ts},
    )
    oracle_score = oracle_report["headline"]["businessmark_score_pct"]
    print(f"[self-test] Oracle trajectory headline score: {oracle_score:.2f}% (pass_rate={oracle_report['headline']['pass_rate_pct']:.1f}%)")
    if oracle_score < 99.99 or oracle_report["headline"]["hard_fail_rate_pct"] > 0.0:
        print("[self-test] FAIL: Oracle trajectory did not score 100.0%!", file=sys.stderr)
        print(render_markdown_report(oracle_report), file=sys.stderr)
        return 1

    # 2. Broken baseline replay
    broken_report = run_suite(
        tasks,
        TrajectoryClient("broken"),
        metadata={"model": "broken-baseline-self-test", "provider": "broken", "api_format": "trajectory", "temperature": 0.0, "concurrency": 1, "runs": 1, "timestamp_utc": ts},
    )
    broken_score = broken_report["headline"]["businessmark_score_pct"]
    print(f"[self-test] Broken baseline headline score:  {broken_score:.2f}% (hard_fail_rate={broken_report['headline']['hard_fail_rate_pct']:.1f}%)")
    if not (0.0 <= broken_score <= 25.0):
        print(f"[self-test] FAIL: Broken baseline scored {broken_score:.2f}%, expected 0-25%!", file=sys.stderr)
        print(render_markdown_report(broken_report), file=sys.stderr)
        return 1

    # 3. Live loopback HTTP OpenAI client test (non-stream AND SSE stream)
    with _MockOpenAIServer(tasks) as srv:
        for stream_mode in (False, True):
            client = OpenAIClient(endpoint=srv.url, model="mock-openai-oracle", stream=stream_mode)
            rep = run_suite(
                tasks,
                client,
                metadata={"model": "mock-openai-oracle", "endpoint": srv.url, "api_format": "openai", "stream": stream_mode, "temperature": 0.0, "concurrency": 2, "runs": 1, "timestamp_utc": ts},
                concurrency=2,
            )
            sc = rep["headline"]["businessmark_score_pct"]
            toks = rep["usage_summary"]["total_prompt_tokens"]
            print(f"[self-test] Loopback OpenAI HTTP (stream={stream_mode}) score: {sc:.2f}% (prompt_tokens={toks}, avg_ttft_ms={rep['usage_summary']['avg_ttft_ms']})")
            if sc < 99.99 or toks <= 0:
                print(f"[self-test] FAIL: Loopback OpenAI HTTP (stream={stream_mode}) failed!", file=sys.stderr)
                return 1
            if stream_mode and rep["usage_summary"]["avg_ttft_ms"] is None:
                print("[self-test] FAIL: Streaming mode did not record TTFT!", file=sys.stderr)
                return 1

    print("\n--- Sample Markdown Report (Broken Baseline Calibration Check) ---\n")
    print(render_markdown_report(broken_report))
    print("[self-test] PASS: All schema, oracle (100%), broken-baseline (0-25%), and HTTP client checks succeeded.")
    return 0


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="businessmark.py",
        description="BusinessMark v1 Evaluation Harness (OpenAI-compatible & Anthropic endpoints).",
    )
    p.add_argument("--endpoint", type=str, default=None, help="Model API base URL (e.g. http://127.0.0.1:8000/v1 or https://api.anthropic.com).")
    p.add_argument("--model", type=str, default=None, help="Served model identifier.")
    p.add_argument("--tasks", type=Path, default=None, help="Path to task directory or single task JSON file.")
    p.add_argument("--concurrency", type=int, default=1, help="Parallel episode workers (default: 1).")
    p.add_argument("--runs", type=int, default=1, help="Repeated runs per task for statistical variance (default: 1; 3 recommended for decision-grade).")
    p.add_argument("--out", type=Path, default=None, help="Output JSON results path (also writes sibling .md report unless --md-out is given).")
    p.add_argument("--md-out", type=Path, default=None, help="Explicit output Markdown report path.")
    p.add_argument("--api-format", choices=("auto", "openai", "anthropic"), default="auto", help="Endpoint wire protocol (default: auto).")
    p.add_argument("--api-key", type=str, default=None, help="API key (falls back to BUSINESSMARK_API_KEY / OPENAI_API_KEY / ANTHROPIC_API_KEY).")
    p.add_argument("--temperature", type=float, default=0.0, help="Sampling temperature (default: 0.0).")
    p.add_argument("--seed", type=int, default=None, help="Optional deterministic seed passed to OpenAI endpoints.")
    p.add_argument("--stream", action="store_true", help="Enable SSE streaming for OpenAI endpoints (captures TTFT).")
    p.add_argument("--extra-body", type=str, default=None, help="JSON object merged into API request body (e.g. chat_template_kwargs).")
    p.add_argument("--preserve-reasoning", action="store_true", help="Include reasoning_content when replaying assistant turns.")
    p.add_argument("--parse-inline-tool-calls", action="store_true", help="Parse raw <tool_call>{...}</tool_call> tags from content if tool_calls is empty.")
    p.add_argument("--timeout", type=float, default=None, help="Override episode wall-clock timeout and HTTP per-turn timeout in seconds (defaults: per-task timeout_seconds, HTTP 180s).")
    p.add_argument("--max-tokens", type=int, default=None, help="Override per-turn max_tokens ceiling (defaults to per-task limits.max_tokens_per_turn).")
    p.add_argument("--max-retries", type=int, default=3, help="Retry count for transient HTTP/network errors (default: 3).")
    p.add_argument("--provider", choices=("live", "oracle", "broken"), default="live", help="Execution mode: live HTTP endpoint, oracle replay, or broken baseline replay.")
    p.add_argument("--domain", type=str, default=None, help="Filter tasks to one domain id (domains come from pack manifests).")
    p.add_argument("--task-filter", type=str, default=None, help="Substring filter on task_id or title.")
    p.add_argument("--validate-only", action="store_true", help="Validate all tasks in --tasks against schema.json + PII linter and exit.")
    p.add_argument("--config", choices=("base", "step-reviewer", "best-of-3"), default="base", help="Run config (v1.1): base, step-reviewer (same model reviews writes + finish), best-of-3 (3 attempts, same model selects).")
    p.add_argument("--attempt-parallel", type=int, default=3, help="best-of-3: attempts run at once per episode (default 3; use 1 for single-slot servers).")
    p.add_argument("--checkpoint", type=Path, default=None, help="Append each finished episode to this JSONL as it ends (default: off).")
    p.add_argument("--resume", action="store_true", help="With --checkpoint: reuse its finished episodes and run only the missing ones (transport-error episodes are rerun).")
    p.add_argument("--self-test", action="store_true", help="Run full harness self-test (oracle 100%%, broken 0-25%%, loopback HTTP stream & non-stream).")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test(args.tasks)

    if args.validate_only:
        if not args.tasks:
            parser.error("--validate-only requires --tasks <dir_or_file>")
        tasks = load_tasks(args.tasks, task_filter=args.task_filter, domain_filter=args.domain, validate=True, check_pii=True)
        print(f"VALID: {len(tasks)} task(s) passed schema.json + anonymization/PII checks:")
        for t in tasks:
            print(f"  - {t['task_id']} [{t['domain']}] ({len(t['tools'])} tools)")
        return 0

    if not args.tasks:
        parser.error("--tasks <dir_or_file> is required (or use --self-test)")

    extra_body: Optional[dict[str, Any]] = None
    if args.extra_body:
        extra_body = json.loads(args.extra_body)
        if not isinstance(extra_body, dict):
            parser.error("--extra-body must be a JSON object")

    tasks = load_tasks(args.tasks, task_filter=args.task_filter, domain_filter=args.domain, validate=True, check_pii=True)
    if not tasks:
        print("No tasks matched filters.", file=sys.stderr)
        return 1

    api_format = detect_api_format(args.endpoint, args.api_format)
    if args.provider in ("oracle", "broken"):
        client: BaseModelClient = TrajectoryClient(args.provider)
        model_label = args.model or f"trajectory-{args.provider}"
    else:
        if not args.endpoint or not args.model:
            parser.error("--endpoint and --model are required for live evaluation (or pass --provider oracle|broken)")
        api_key = (
            args.api_key
            or os.environ.get("BUSINESSMARK_API_KEY")
            or (os.environ.get("ANTHROPIC_API_KEY") if api_format == "anthropic" else os.environ.get("OPENAI_API_KEY"))
        )
        model_label = args.model
        http_timeout = args.timeout if args.timeout is not None else 180.0
        if api_format == "anthropic":
            client = AnthropicClient(
                endpoint=args.endpoint,
                model=args.model,
                api_key=api_key,
                temperature=args.temperature,
                extra_body=extra_body,
                timeout=http_timeout,
                max_retries=args.max_retries,
            )
        else:
            client = OpenAIClient(
                endpoint=args.endpoint,
                model=args.model,
                api_key=api_key,
                temperature=args.temperature,
                seed=args.seed,
                stream=args.stream,
                extra_body=extra_body,
                timeout=http_timeout,
                max_retries=args.max_retries,
                parse_inline_tool_calls=args.parse_inline_tool_calls,
            )

    from configs import make_config, stub_reviewer, api_reviewer
    run_config = None
    if args.config != "base":
        reviewer = stub_reviewer() if args.provider in ("oracle", "broken") else api_reviewer(client)
        run_config = make_config(args.config, reviewer, attempt_parallel=max(1, args.attempt_parallel))

    recorded_temperature: Optional[float] = (
        client.effective_temperature if isinstance(client, AnthropicClient) else args.temperature
    )
    metadata = {
        "model": model_label,
        "config": args.config,
        "endpoint": args.endpoint,
        "provider": args.provider,
        "api_format": api_format if args.provider == "live" else "trajectory",
        "temperature": recorded_temperature,
        "seed": args.seed,
        "stream": args.stream,
        "extra_body": extra_body,
        "timeout_override": args.timeout,
        "max_tokens_override": args.max_tokens,
        "concurrency": args.concurrency,
        "runs": args.runs,
        "tasks_path": str(args.tasks),
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
    }
    if args.checkpoint is not None:
        metadata["checkpoint"] = str(args.checkpoint)
        metadata["resumed"] = bool(args.resume)

    report = run_suite(
        tasks=tasks,
        client=client,
        metadata=metadata,
        concurrency=max(1, args.concurrency),
        runs=max(1, args.runs),
        deterministic_sim=True,
        preserve_reasoning=args.preserve_reasoning,
        timeout_override=args.timeout,
        max_tokens_override=args.max_tokens,
        config=run_config,
        checkpoint=args.checkpoint,
        resume=args.resume,
    )

    md_text = render_markdown_report(report)

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        md_path = args.md_out or args.out.with_suffix(".md")
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(md_text, encoding="utf-8")
        print(f"Wrote JSON report -> {args.out}")
        print(f"Wrote Markdown report -> {md_path}")
    elif args.md_out:
        args.md_out.parent.mkdir(parents=True, exist_ok=True)
        args.md_out.write_text(md_text, encoding="utf-8")
        print(f"Wrote Markdown report -> {args.md_out}")

    print("\n" + md_text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
