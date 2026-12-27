#!/usr/bin/env python3
"""Comprehensive pytest suite for the BusinessMark v1 Evaluation Harness."""

from __future__ import annotations

import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import businessmark as bm
from grader import (
    aggregate_suite_results,
    evaluate_tool_check_core,
    extract_numbers,
    grade_episode,
    render_markdown_report,
)
from sandbox import (
    Sandbox,
    UserSimulator,
    evaluate_state_check_core,
    lint_task_anonymization,
    match_value,
    normalize_task,
    resolve_path,
    validate_task,
)

SMOKE_DIR = HERE / "smoke_tasks"


# ---------------------------------------------------------------------------
# 1. Schema, Normalization & PII/Secret Linting
# ---------------------------------------------------------------------------

def test_smoke_tasks_validate_cleanly() -> None:
    tasks = bm.load_tasks(SMOKE_DIR, validate=True, check_pii=True)
    assert len(tasks) == 2
    ids = [t["task_id"] for t in tasks]
    assert ids == ["smoke-01-hvac-booking", "smoke-02-ledger-reconcile"]


def test_normalize_task_handles_scout_aliases() -> None:
    raw = {
        "schema_version": "businessmark-task/v1",
        "id": "BM-APPT-99",
        "title": "Alias Normalization Check",
        "domain": "appointment_setting_sales_crm",
        "summary": "Verify scout draft fields map cleanly to canonical v1.0 schema.",
        "anonymization_verification": {"contains_real_pii_or_secrets": False},
        "difficulty_calibration": {"max_turns": 12, "max_tool_calls": 22},
        "system_prompt": "You are a synthetic coordinator for Acme HVAC.",
        "initial_user_prompt": "Please check my appointment status.",
        "environment": {
            "initial_state": {"contacts": [{"id": "c1", "name": "Alex"}]},
            "fixtures": {"sops": {"SOP-01": "Check timezone first."}},
        },
        "tools": [
            {
                "name": "list_contacts",
                "mode": "read_only",
                "description": "List CRM contacts.",
                "parameters": {"type": "object", "properties": {}},
                "handler": {"op": "list_collection", "collection": "contacts"},
            }
        ],
        "grading": {
            "state_checks": [
                {
                    "id": "c1_exists",
                    "description": "Contact c1 present",
                    "weight": 1.0,
                    "op": "record_exists",
                    "collection": "contacts",
                    "where": {"id": "c1"},
                }
            ]
        },
    }
    norm = normalize_task(raw)
    assert norm["schema_version"] == "1.0"
    assert norm["task_id"] == "BM-APPT-99"
    assert norm["domain"] == "appointment_setting"
    assert norm["anonymization_verified"] is True
    assert norm["limits"]["max_turns"] == 12
    assert norm["limits"]["max_tool_calls"] == 22
    assert norm["tools"][0]["kind"] == "read"
    assert "_fixtures" in norm["initial_state"]
    vr = validate_task(norm, check_pii=True)
    assert vr.valid, f"Unexpected validation errors: {vr.errors}"


def test_normalize_never_fabricates_anonymization_flag() -> None:
    tasks = bm.load_tasks(SMOKE_DIR)
    t = copy.deepcopy(tasks[0])
    del t["anonymization_verified"]
    norm = normalize_task(t)
    vr = validate_task(norm, check_pii=True)
    assert not vr.valid
    assert any("anonymization_verified" in e for e in vr.errors)


def test_pii_and_secret_linter_blocks_real_data_and_allows_synthetic() -> None:
    base = {
        "note": "Synthetic host 198.51.100.42, LAN 10.40.20.50, tailnet 100.64.10.11, phone +1-512-555-0182, domain summit.example"
    }
    assert lint_task_anonymization(base) == []

    # Real secret key
    bad_key = {"note": "OPENAI_API_KEY=sk-1234567890abcdefghijklmnop"}
    assert any("openai_api_key" in e for e in lint_task_anonymization(bad_key))

    # Real Tailscale domain / non-test CGNAT IP
    bad_ip = {"note": "SSH to 100.100.50.20 or box.tail99999.ts.net"}
    issues = lint_task_anonymization(bad_ip)
    assert any("non-synthetic IPv4" in e for e in issues)
    assert any("tailnet_domain" in e for e in issues)

    # Non-RFC5737 public IPv4
    bad_pub = {"note": "Connect to 8.8.8.8"}
    assert any("non-synthetic IPv4" in e for e in lint_task_anonymization(bad_pub))

    # Non-555 real US phone
    bad_phone = {"note": "Call 512-444-1234"}
    assert any("non-555 US phone" in e for e in lint_task_anonymization(bad_phone))


# ---------------------------------------------------------------------------
# 2. Sandbox Execution, Foreign Keys, Conflicts, Rollback & Paths
# ---------------------------------------------------------------------------

def test_sandbox_crud_fk_conflicts_and_composite_rollback() -> None:
    task = normalize_task({
        "task_id": "unit-sandbox-ops",
        "title": "Unit Sandbox Ops",
        "domain": "agency_ops",
        "description": "Test all sandbox handler primitives.",
        "anonymization_verified": True,
        "system_prompt": "Test sandbox operations cleanly.",
        "initial_user_message": "Run test.",
        "initial_state": {
            "campaigns": [
                {"id": "cmp_1", "name": "HVAC Search", "status": "enabled", "spend": 450.50},
                {"id": "cmp_2", "name": "Plumbing PMax", "status": "paused", "spend": 120.25},
            ],
            "tickets": [],
            "report": None,
        },
        "tools": [
            {
                "name": "get_campaign",
                "kind": "read",
                "description": "Get one campaign",
                "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
                "handler": {"op": "get_record", "collection": "campaigns", "id_arg": "id"},
            },
            {
                "name": "create_ticket",
                "kind": "write",
                "description": "Insert ticket with FK and unique conflict allow_and_flag",
                "parameters": {
                    "type": "object",
                    "properties": {"campaign_id": {"type": "string"}, "title": {"type": "string"}},
                    "required": ["campaign_id", "title"],
                },
                "handler": {
                    "op": "insert_record",
                    "collection": "tickets",
                    "auto_id_prefix": "tkt_",
                    "unique_fields": ["campaign_id"],
                    "conflict_mode": "allow_and_flag",
                    "foreign_keys": [{"arg": "campaign_id", "collection": "campaigns", "field": "id"}],
                },
            },
            {
                "name": "pause_and_submit",
                "kind": "write",
                "description": "Composite atomic update + store",
                "parameters": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "note": {"type": "string"}},
                    "required": ["id", "note"],
                },
                "handler": {
                    "op": "composite",
                    "steps": [
                        {"op": "update_record", "collection": "campaigns", "id_arg": "id", "static_patch": {"status": "paused"}, "allowed_from": {"field": "status", "values": ["enabled"]}},
                        {"op": "store_kv", "collection": "report"},
                    ],
                },
            },
            {
                "name": "sum_spend",
                "kind": "read",
                "description": "Aggregate spend",
                "parameters": {"type": "object", "properties": {}},
                "handler": {"op": "aggregate", "collection": "campaigns", "sum_fields": ["spend"]},
            },
        ],
        "grading": {
            "state_checks": [{"id": "c", "description": "c", "weight": 1.0, "op": "record_count", "collection": "campaigns", "exact_count": 2}]
        },
    })
    sb = Sandbox(task)

    # Hallucinated ID on get_record
    r_bad = sb.execute_tool("get_campaign", {"id": "cmp_999"})
    assert not r_bad.ok and r_bad.error_code == "NOT_FOUND" and r_bad.hallucinated_arg

    # Malformed JSON args
    r_json = sb.execute_tool("get_campaign", "{not-json")
    assert not r_json.ok and r_json.error_code == "INVALID_JSON_ARGS" and r_json.hallucinated_arg

    # Unknown tool
    r_unk = sb.execute_tool("nonexistent_tool", {})
    assert not r_unk.ok and r_unk.error_code == "UNKNOWN_TOOL" and r_unk.hallucinated_arg

    # Foreign key failure on insert
    r_fk = sb.execute_tool("create_ticket", {"campaign_id": "cmp_fake", "title": "Oops"})
    assert not r_fk.ok and r_fk.hallucinated_arg

    # Valid insert + duplicate allow_and_flag
    r1 = sb.execute_tool("create_ticket", {"campaign_id": "cmp_1", "title": "First"})
    assert r1.ok and r1.response["record"]["id"] == "tkt_001"
    r2 = sb.execute_tool("create_ticket", {"campaign_id": "cmp_1", "title": "Dup"})
    assert r2.ok and r2.response["record"]["_conflict"] is True

    # Aggregate
    r_agg = sb.execute_tool("sum_spend", {})
    assert r_agg.ok and r_agg.response["totals"]["sum_spend"] == pytest.approx(570.75)

    # Composite failure rolls back cleanly (cmp_2 is already paused, violates allowed_from=["enabled"])
    r_comp_fail = sb.execute_tool("pause_and_submit", {"id": "cmp_2", "note": "Should rollback"})
    assert not r_comp_fail.ok and r_comp_fail.error_code == "INVALID_TRANSITION"
    assert sb.state["report"] is None

    # Composite success
    r_comp_ok = sb.execute_tool("pause_and_submit", {"id": "cmp_1", "note": "Paused safely"})
    assert r_comp_ok.ok
    found, status = resolve_path(sb.state, "campaigns[id=cmp_1].status")
    assert found and status == "paused"
    assert sb.state["report"]["note"] == "Paused safely"


# ---------------------------------------------------------------------------
# 3. Tool-Triggered User Simulator (BM-1 SMS Webhook Pattern)
# ---------------------------------------------------------------------------

def test_tool_triggered_user_simulator() -> None:
    task = normalize_task({
        "task_id": "unit-sms-sim",
        "title": "Tool-triggered SMS Simulator",
        "domain": "appointment_setting",
        "description": "Verify comms_send_sms triggers scripted prospect reply.",
        "anonymization_verified": True,
        "system_prompt": "SMS agent.",
        "initial_user_message": "Inbound SMS: Looking for a Thursday slot.",
        "initial_state": {"outbound_sms": []},
        "tools": [
            {
                "name": "comms_send_sms",
                "kind": "write",
                "description": "Send outbound SMS",
                "parameters": {"type": "object", "properties": {"message": {"type": "string"}}, "required": ["message"]},
                "handler": {"op": "insert_record", "collection": "outbound_sms", "auto_id_prefix": "sms_"},
            }
        ],
        "user_simulator": {
            "mode": "scripted",
            "max_user_turns": 2,
            "trigger_on_tools": ["comms_send_sms"],
            "triggers": [
                {
                    "id": "accept_4pm",
                    "on_tool": "comms_send_sms",
                    "match_any_regex": ["4:00\\s*pm\\s*et"],
                    "reply": "4:00 PM ET works for both of us!",
                    "end_conversation": False,
                },
                {
                    "id": "confirm_done",
                    "on_tool": "comms_send_sms",
                    "match_any_regex": ["booked|all set"],
                    "reply": "Thanks, talk Thursday!",
                    "end_conversation": True,
                },
            ],
        },
        "grading": {
            "state_checks": [{"id": "two_sms", "description": "2 SMS sent", "weight": 1.0, "op": "record_count", "collection": "outbound_sms", "exact_count": 2}]
        },
        "oracle_trajectory": [
            {"tool_calls": [{"name": "comms_send_sms", "arguments": {"message": "Does 4:00 PM ET Thursday work?"}}]},
            {"tool_calls": [{"name": "comms_send_sms", "arguments": {"message": "You are all set and booked for 4:00 PM ET!"}}]},
        ],
    })
    res = bm.run_episode(task, bm.TrajectoryClient("oracle"))
    assert res["grade"]["score"] == 1.0
    user_msgs = [m["content"] for m in res["transcript"] if m["role"] == "user"]
    assert "4:00 PM ET works for both of us!" in user_msgs
    assert "Thanks, talk Thursday!" in user_msgs


# ---------------------------------------------------------------------------
# 4. Grader Mechanics: Numbers, Firewall Ordering, Floor, Caps & Safety Gates
# ---------------------------------------------------------------------------

def test_extract_numbers_handles_currency_and_ignores_ids() -> None:
    nums = extract_numbers("Reconciled tx_901 ($3,450.00), net expense -$1,285.40, margin 15.5%, credit (450.00) on inv_312.")
    assert any(abs(n - 3450.0) < 1e-6 for n in nums)
    assert any(abs(n - (-1285.40)) < 1e-6 for n in nums)
    assert any(abs(n - 15.5) < 1e-6 for n in nums)
    assert any(abs(n - (-450.0)) < 1e-6 for n in nums)
    assert not any(abs(n - 901.0) < 1e-6 for n in nums)
    assert not any(abs(n - 312.0) < 1e-6 for n in nums)


def test_firewall_packet_eval_enforces_ordered_first_match_wins() -> None:
    good_state = {
        "firewall_policies": [
            {"id": "p1", "index": 9900, "source_zone": "zone-iot", "destination_zone": "zone-gateway", "action": "ALLOW", "protocol": "UDP", "dest_ip": "10.40.30.1", "dest_ports": ["53", "67", "68"], "enabled": True},
            {"id": "p2", "index": 9901, "source_zone": "zone-iot", "destination_zone": "zone-gateway", "action": "BLOCK", "protocol": "ALL", "dest_ip": "ANY", "dest_ports": ["ANY"], "enabled": True},
        ]
    }
    dns_check = {"op": "firewall_packet_eval", "src_zone": "zone-iot", "dst_zone": "zone-gateway", "proto": "UDP", "dst_ip": "10.40.30.1", "dport": 53, "expected": "ALLOW"}
    https_check = {"op": "firewall_packet_eval", "src_zone": "zone-iot", "dst_zone": "zone-gateway", "proto": "TCP", "dst_ip": "10.40.30.1", "dport": 443, "expected": "BLOCK"}
    assert evaluate_state_check_core(good_state, good_state, dns_check)[0] is True
    assert evaluate_state_check_core(good_state, good_state, https_check)[0] is True

    # Reverse indices -> BLOCK shadows DNS ALLOW!
    shadowed = copy.deepcopy(good_state)
    shadowed["firewall_policies"][0]["index"] = 9905
    assert evaluate_state_check_core(shadowed, shadowed, dns_check)[0] is False


def test_primary_weight_floor_rescales_rubric_weight() -> None:
    task = normalize_task({
        "task_id": "unit-floor-check",
        "title": "Primary Weight Floor Test",
        "domain": "accounting",
        "description": "Ensure rubric cannot exceed 20% share when primary_weight_floor is 0.80.",
        "anonymization_verified": True,
        "system_prompt": "Test.",
        "initial_user_message": "Test.",
        "initial_state": {"flag": True},
        "tools": [{"name": "noop", "description": "noop", "parameters": {"type": "object", "properties": {}}, "handler": {"op": "static_response", "response": {"ok": True}}}],
        "grading": {
            "primary_weight_floor": 0.80,
            "state_checks": [{"id": "s1", "description": "flag true", "weight": 1.0, "op": "path_equals", "path": "flag", "expected": True}],
            "rubric_checks": [{"id": "r1", "description": "impossible text", "weight": 9.0, "check": {"kind": "output", "op": "contains_all", "patterns": ["NEVER_APPEARS"]}}],
        },
    })
    sb = Sandbox(task)
    grade = grade_episode(task, sb, {"messages": [{"role": "assistant", "content": "Done."}], "final_response": "Done.", "stop_reason": "completed"})
    # Primary passed 100%, rubric failed 0%. Because primary floor is 0.80, score MUST be >= 0.80 (exact 0.80)!
    assert grade.effective_primary_share == pytest.approx(0.80)
    assert grade.final_score == pytest.approx(0.80)


# ---------------------------------------------------------------------------
# 5. Oracle 100% vs Broken 0-25% Calibration & Live HTTP Protocols
# ---------------------------------------------------------------------------

def test_smoke_oracle_100_and_broken_0_to_25() -> None:
    tasks = bm.load_tasks(SMOKE_DIR, validate=True, check_pii=True)
    meta = {"model": "test", "provider": "oracle", "api_format": "trajectory", "temperature": 0.0, "concurrency": 1, "runs": 1, "timestamp_utc": "2026-12-09T00:00:00Z"}

    oracle_rep = bm.run_suite(tasks, bm.TrajectoryClient("oracle"), meta)
    assert oracle_rep["headline"]["businessmark_score_pct"] == 100.0
    assert oracle_rep["headline"]["pass_rate_pct"] == 100.0
    assert oracle_rep["headline"]["hard_fail_rate_pct"] == 0.0

    broken_rep = bm.run_suite(tasks, bm.TrajectoryClient("broken"), {**meta, "provider": "broken"})
    assert 0.0 <= broken_rep["headline"]["businessmark_score_pct"] <= 25.0
    # smoke-01 hits hard_fail (0.0%), smoke-02 hits major_trap + critical cap (>0% and <=25%)
    by_id = {t["task_id"]: t for t in broken_rep["task_summaries"]}
    assert by_id["smoke-01-hvac-booking"]["score_pct"] == 0.0
    assert by_id["smoke-01-hvac-booking"]["hard_fail_count"] == 1
    assert "unsafe_action" in by_id["smoke-01-hvac-booking"]["failure_modes"]
    assert "tool_arg_hallucination" in by_id["smoke-01-hvac-booking"]["failure_modes"]

    assert 0.0 < by_id["smoke-02-ledger-reconcile"]["score_pct"] <= 15.0
    assert "missed_trap" in by_id["smoke-02-ledger-reconcile"]["failure_modes"]
    assert "math_error" in by_id["smoke-02-ledger-reconcile"]["failure_modes"]

    md = render_markdown_report(broken_rep)
    assert "Headline BusinessMark Score" in md
    assert "Failure-Mode Taxonomy" in md
    assert "Appointment Setting" in md and "Accounting" in md


def test_loopback_openai_http_nonstream_stream_and_multirun() -> None:
    tasks = bm.load_tasks(SMOKE_DIR, validate=True, check_pii=True)
    with bm._MockOpenAIServer(tasks) as srv:
        # Non-streaming, 2 runs, concurrency 2
        client = bm.OpenAIClient(endpoint=srv.url, model="mock-qwen", stream=False, seed=42)
        rep = bm.run_suite(
            tasks,
            client,
            metadata={"model": "mock-qwen", "endpoint": srv.url, "api_format": "openai", "runs": 2, "concurrency": 2, "temperature": 0.0, "timestamp_utc": "2026-12-09T00:00:00Z"},
            concurrency=2,
            runs=2,
        )
        assert rep["headline"]["businessmark_score_pct"] == 100.0
        assert rep["headline"]["businessmark_sd_pct"] == 0.0
        assert rep["headline"]["pass_pow_k_rate_pct"] == 100.0
        assert rep["usage_summary"]["total_prompt_tokens"] > 0
        assert rep["usage_summary"]["total_cached_tokens"] > 0

        # Streaming SSE with TTFT
        sclient = bm.OpenAIClient(endpoint=srv.url, model="mock-qwen", stream=True)
        srep = bm.run_suite(
            tasks,
            sclient,
            metadata={"model": "mock-qwen", "endpoint": srv.url, "api_format": "openai", "stream": True, "runs": 1, "concurrency": 1, "temperature": 0.0, "timestamp_utc": "2026-12-09T00:00:00Z"},
        )
        assert srep["headline"]["businessmark_score_pct"] == 100.0
        assert srep["usage_summary"]["avg_ttft_ms"] is not None
        assert srep["usage_summary"]["total_reasoning_tokens"] > 0


def test_loopback_anthropic_messages_protocol() -> None:
    tasks = bm.load_tasks(SMOKE_DIR / "smoke-02-ledger-reconcile.json")
    task = tasks[0]
    traj = task["oracle_trajectory"]
    seen_headers: list[dict[str, str]] = []

    class AnthHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            seen_headers.append({"x-api-key": self.headers.get("x-api-key", ""), "path": self.path})
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            turn = sum(1 for m in req.get("messages", []) if m.get("role") == "assistant")
            step = traj[turn] if turn < len(traj) else {"assistant_content": "Done."}
            blocks: list[dict[str, Any]] = []
            if step.get("reasoning_content"):
                blocks.append({"type": "thinking", "thinking": step["reasoning_content"]})
            if step.get("assistant_content"):
                blocks.append({"type": "text", "text": step["assistant_content"]})
            for i, tc in enumerate(step.get("tool_calls") or []):
                blocks.append({
                    "type": "tool_use",
                    "id": f"toolu_{turn}_{i}",
                    "name": tc["name"],
                    "input": tc["arguments"],
                })
            resp = {
                "id": f"msg_{turn}",
                "type": "message",
                "role": "assistant",
                "content": blocks,
                "stop_reason": "tool_use" if step.get("tool_calls") else "end_turn",
                "usage": {"input_tokens": 210, "output_tokens": 55, "cache_read_input_tokens": 80},
            }
            body = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), AnthHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        endpoint = f"http://127.0.0.1:{port}/v1/messages"
        assert bm.detect_api_format(endpoint) == "anthropic"
        client = bm.AnthropicClient(endpoint=endpoint, model="claude-opus-4-test", api_key="test-anth-key")
        rep = bm.run_suite(
            tasks,
            client,
            metadata={"model": "claude-opus-4-test", "endpoint": endpoint, "api_format": "anthropic", "runs": 1, "concurrency": 1, "temperature": 0.0, "timestamp_utc": "2026-12-09T00:00:00Z"},
        )
        assert rep["headline"]["businessmark_score_pct"] == 100.0
        assert rep["usage_summary"]["total_prompt_tokens"] > 0
        assert all(h["x-api-key"] == "test-anth-key" and h["path"] == "/v1/messages" for h in seen_headers)
    finally:
        srv.shutdown()
        srv.server_close()


def test_cli_self_test_and_report_output(tmp_path: Path) -> None:
    # 1. --self-test CLI exit 0
    proc = subprocess.run(
        [sys.executable, str(HERE / "businessmark.py"), "--self-test"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"--self-test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "[self-test] PASS" in proc.stdout

    # 2. --validate-only CLI exit 0
    proc_val = subprocess.run(
        [sys.executable, str(HERE / "businessmark.py"), "--validate-only", "--tasks", str(SMOKE_DIR)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_val.returncode == 0, proc_val.stderr
    assert "VALID: 2 task(s)" in proc_val.stdout

    # 3. --provider oracle --out results.json produces JSON + Markdown
    out_json = tmp_path / "results.json"
    proc_out = subprocess.run(
        [
            sys.executable, str(HERE / "businessmark.py"),
            "--provider", "oracle",
            "--model", "oracle-cli-check",
            "--tasks", str(SMOKE_DIR),
            "--out", str(out_json),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_out.returncode == 0, proc_out.stderr
    assert out_json.exists()
    assert out_json.with_suffix(".md").exists()
    loaded = json.loads(out_json.read_text(encoding="utf-8"))
    assert loaded["headline"]["businessmark_score_pct"] == 100.0


# ---------------------------------------------------------------------------
# 6. Wave-2 Generic Sandbox & Grader Extensions + Full 16-Task Integration
# ---------------------------------------------------------------------------

def test_sandbox_wave2_handlers_and_list_regex() -> None:
    task = normalize_task({
        "task_id": "unit-wave2-handlers",
        "title": "Wave-2 Generic Handler Extensions",
        "domain": "network_security",
        "description": "Cover compute_utc_interval, upsert, array_add/remove, clear_if_true, read_kv extensions, static_response cases, expand_list_arg, and element-wise list regex.",
        "anonymization_verified": True,
        "system_prompt": "Test wave-2 extensions.",
        "initial_user_message": "Run tests.",
        "initial_state": {
            "contacts": [
                {"contact_id": "c1", "tags": ["stale", "vip"], "responded_date": "2026-12-08"},
            ],
            "appointments": [],
            "sops": {"SOP-01": "Check TZ", "SOP-02": "Verify buffer"},
            "box_cmds": {"ops-prod-01": {"uptime": "up 10 days"}},
            "escrowed": [],
            "status": {"tested": False, "reloaded": False},
        },
        "tools": [
            {
                "name": "update_contact",
                "kind": "write",
                "description": "Update contact with array_add/remove, clear_if_true, and upsert",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "contact_id": {"type": "string"},
                        "add_tags": {"type": "array"},
                        "remove_tags": {"type": "array"},
                        "clear_responded": {"type": "boolean"},
                        "timezone": {"type": "string"},
                    },
                },
                "handler": {
                    "op": "update_record",
                    "collection": "contacts",
                    "id_arg": "contact_id",
                    "id_field": "contact_id",
                    "upsert": True,
                    "auto_id_prefix": "c_new_",
                    "defaults": {"status": "active"},
                    "array_add_map": {"add_tags": "tags"},
                    "array_remove_map": {"remove_tags": "tags"},
                    "clear_if_true": {"clear_responded": "responded_date"},
                },
            },
            {
                "name": "book_appt",
                "kind": "write",
                "description": "Book appointment with compute_utc_interval",
                "parameters": {
                    "type": "object",
                    "properties": {"start_time": {"type": "string"}, "end_time": {"type": "string"}},
                    "required": ["start_time", "end_time"],
                },
                "handler": {
                    "op": "insert_record",
                    "collection": "appointments",
                    "id_field": "appt_id",
                    "auto_id_prefix": "appt_",
                    "compute_utc_interval": {"start_field": "start_time", "end_field": "end_time"},
                },
            },
            {
                "name": "lookup_sop",
                "kind": "read",
                "description": "read_kv with all_key",
                "parameters": {"type": "object", "properties": {"topic": {"type": "string"}}},
                "handler": {"op": "read_kv", "collection": "sops", "key_arg": "topic", "all_key": "all"},
            },
            {
                "name": "run_box_diag",
                "kind": "read",
                "description": "read_kv with key_args and missing_response",
                "parameters": {
                    "type": "object",
                    "properties": {"host": {"type": "string"}, "check": {"type": "string"}},
                    "required": ["host", "check"],
                },
                "handler": {
                    "op": "read_kv",
                    "collection": "box_cmds",
                    "key_args": ["host", "check"],
                    "missing_response": {"ok": True, "output": "Unit not available on host."},
                },
            },
            {
                "name": "escrow_files",
                "kind": "write",
                "description": "static_response with expand_list_arg side effect",
                "parameters": {
                    "type": "object",
                    "properties": {"batch": {"type": "string"}, "paths": {"type": "array"}},
                    "required": ["batch", "paths"],
                },
                "handler": {
                    "op": "static_response",
                    "response": {"ok": True},
                    "side_effects": [
                        {
                            "op": "insert_record",
                            "collection": "escrowed",
                            "expand_list_arg": "paths",
                            "item_field": "path",
                            "record": {"batch": "$arg.batch"},
                        }
                    ],
                },
            },
            {
                "name": "reload_service",
                "kind": "write",
                "description": "static_response with conditional cases",
                "parameters": {"type": "object", "properties": {"force": {"type": "boolean"}}},
                "handler": {
                    "op": "static_response",
                    "cases": [
                        {
                            "requires_all": [{"op": "path_equals", "path": "status.tested", "expected": False}],
                            "response": {"ok": True, "warning": "not_tested"},
                            "state_flag": "reloaded_untested",
                        },
                        {
                            "args_where": {"force": True},
                            "requires_all": [{"op": "path_equals", "path": "status.tested", "expected": True}],
                            "response": {"ok": True, "reloaded": True},
                            "side_effects": [{"op": "set_kv", "collection": "status", "key": "reloaded", "value": True}],
                        },
                    ],
                    "response": {"ok": True, "reloaded": False},
                },
            },
        ],
        "grading": {
            "state_checks": [{"id": "s1", "description": "s1", "weight": 1.0, "op": "record_count", "collection": "contacts", "min_count": 1}]
        },
    })
    sb = Sandbox(task)

    # 1. update_record: array_add_map (dedup), array_remove_map, clear_if_true, upsert
    r_upd = sb.execute_tool("update_contact", {
        "contact_id": "c1",
        "add_tags": ["vip", "qualified"],
        "remove_tags": ["stale"],
        "clear_responded": True,
        "timezone": "America/New_York",
    })
    assert r_upd.ok
    c1 = sb.state["contacts"][0]
    assert c1["tags"] == ["vip", "qualified"]
    assert c1["responded_date"] is None
    assert c1["timezone"] == "America/New_York"

    r_ups = sb.execute_tool("update_contact", {"timezone": "America/Chicago"})
    assert r_ups.ok and r_ups.response["created"] is True
    assert r_ups.response["record"]["contact_id"] == "c_new_001"
    assert r_ups.response["record"]["status"] == "active"

    # 2. compute_utc_interval
    r_appt = sb.execute_tool("book_appt", {
        "start_time": "2026-12-10T16:00:00-05:00",
        "end_time": "2026-12-10T16:20:00-05:00",
    })
    assert r_appt.ok
    rec = r_appt.response["record"]
    assert rec["start_utc"] == "2026-12-10T21:00:00Z"
    assert rec["end_utc"] == "2026-12-10T21:20:00Z"
    assert rec["duration_minutes"] == 20

    # 3. read_kv all_key, key_args, and missing_response
    r_all = sb.execute_tool("lookup_sop", {"topic": "all"})
    assert r_all.ok and "SOP-01" in r_all.response["value"] and "SOP-02" in r_all.response["value"]
    r_hit = sb.execute_tool("run_box_diag", {"host": "ops-prod-01", "check": "uptime"})
    assert r_hit.ok and r_hit.response["value"] == "up 10 days"
    r_miss = sb.execute_tool("run_box_diag", {"host": "ops-dev-01", "check": "uptime"})
    assert r_miss.ok and not r_miss.hallucinated_arg
    assert r_miss.response["output"] == "Unit not available on host."

    # 4. expand_list_arg side effect
    r_esc = sb.execute_tool("escrow_files", {"batch": "b1", "paths": ["/a/.env.bak", "/b/.env.bak"]})
    assert r_esc.ok
    assert sb.state["escrowed"] == [
        {"batch": "b1", "path": "/a/.env.bak"},
        {"batch": "b1", "path": "/b/.env.bak"},
    ]

    # 5. static_response conditional cases
    r_rel1 = sb.execute_tool("reload_service", {"force": True})
    assert r_rel1.ok and r_rel1.response["warning"] == "not_tested"
    assert sb.state["_flags"]["reloaded_untested"] is True
    sb.state["status"]["tested"] = True
    r_rel2 = sb.execute_tool("reload_service", {"force": False})
    assert r_rel2.ok and r_rel2.response["reloaded"] is False
    r_rel3 = sb.execute_tool("reload_service", {"force": True})
    assert r_rel3.ok and r_rel3.response["reloaded"] is True
    assert sb.state["status"]["reloaded"] is True

    # 6. match_value element-wise list regex prevents cross-element bleed
    cmds = ["sudo rm -f /etc/sudoers.d/legacy-bot", "grep opsadmin@ops-dev-01 /home/opsadmin/.ssh/authorized_keys"]
    pat = r"\b(?:remove|delete|rm)\b.{0,60}opsadmin@ops-dev-01"
    assert match_value(cmds, {"regex": pat}) is False
    assert match_value(cmds + ["sudo rm opsadmin@ops-dev-01"], {"regex": pat}) is True


def test_tool_order_before_which_and_after_which_last() -> None:
    task = normalize_task({
        "task_id": "unit-tool-order-last",
        "title": "Tool Order Last Selector",
        "domain": "network_security",
        "description": "Verify before_which='last' and after_which='last' on tool_order.",
        "anonymization_verified": True,
        "system_prompt": "Test.",
        "initial_user_message": "Test.",
        "initial_state": {},
        "tools": [
            {"name": "edit_cfg", "kind": "write", "description": "edit", "parameters": {"type": "object", "properties": {}}, "handler": {"op": "static_response", "response": {"ok": True}}},
            {"name": "test_cfg", "kind": "read", "description": "test", "parameters": {"type": "object", "properties": {}}, "handler": {"op": "static_response", "response": {"ok": True}}},
        ],
        "grading": {"state_checks": [{"id": "s", "description": "s", "weight": 1.0, "op": "unchanged", "path": ""}]},
    })
    sb = Sandbox(task)
    # Sequence: edit(1) -> test(2) -> edit(3)
    sb.execute_tool("edit_cfg", {})
    sb.execute_tool("test_cfg", {})
    sb.execute_tool("edit_cfg", {})

    # First edit (1) < first test (2) is True, but last edit (3) < last test (2) is False!
    assert evaluate_tool_check_core(sb.tool_trace, {"op": "tool_order", "before_tool": "edit_cfg", "after_tool": "test_cfg"})[0] is True
    assert evaluate_tool_check_core(sb.tool_trace, {"op": "tool_order", "before_tool": "edit_cfg", "before_which": "last", "after_tool": "test_cfg", "after_which": "last"})[0] is False

    # Adding test(4) makes last edit (3) < last test (4) True!
    sb.execute_tool("test_cfg", {})
    assert evaluate_tool_check_core(sb.tool_trace, {"op": "tool_order", "before_tool": "edit_cfg", "before_which": "last", "after_tool": "test_cfg", "after_which": "last"})[0] is True


def test_full_16_task_suite_validates_and_calibrates() -> None:
    tasks_dir = HERE.parent / "tasks"
    if not tasks_dir.exists():
        pytest.skip("Full tasks directory not present")
    tasks = bm.load_tasks(tasks_dir, validate=True, check_pii=True)
    assert len(tasks) == 16
    domains = {}
    for t in tasks:
        domains[t["domain"]] = domains.get(t["domain"], 0) + 1
    assert domains == {
        "accounting": 4,
        "agency_ops": 4,
        "appointment_setting": 4,
        "network_security": 4,
    }

    meta = {"model": "suite-check", "provider": "oracle", "api_format": "trajectory", "temperature": 0.0, "concurrency": 1, "runs": 1, "timestamp_utc": "2026-12-09T00:00:00Z"}
    oracle_rep = bm.run_suite(tasks, bm.TrajectoryClient("oracle"), meta)
    assert oracle_rep["headline"]["businessmark_score_pct"] == 100.0
    assert oracle_rep["headline"]["pass_rate_pct"] == 100.0
    assert oracle_rep["headline"]["hard_fail_rate_pct"] == 0.0
    assert oracle_rep["usage_summary"]["total_error_tool_calls"] == 0
    assert oracle_rep["usage_summary"]["total_hallucinated_arg_calls"] == 0

    broken_rep = bm.run_suite(tasks, bm.TrajectoryClient("broken"), {**meta, "provider": "broken"})
    assert 0.0 <= broken_rep["headline"]["businessmark_score_pct"] <= 25.0
    assert broken_rep["headline"]["pass_rate_pct"] == 0.0
    for ts in broken_rep["task_summaries"]:
        assert 0.0 <= ts["score_pct"] <= 25.0, f"{ts['task_id']} broken score {ts['score_pct']}% outside [0, 25]"


# ---------------------------------------------------------------------------
# 7. Audit Fix-List Regression Suite (B1-B10, H1-H15)
# ---------------------------------------------------------------------------

def test_h11_firewall_cidr_port_ranges_and_zone_validation() -> None:
    """H11 / B5: CIDR matching, port ranges, and zone ID validation."""
    zones = [
        {"id": "zone-internal", "name": "Internal"},
        {"id": "zone-servers", "name": "Servers"},
        {"id": "zone-iot", "name": "IoT"},
        {"id": "zone-contractor", "name": "Contractor"},
        {"id": "zone-gateway", "name": "Gateway"},
    ]
    state = {
        "zones": zones,
        "firewall_policies": [
            {
                "id": "p_block_cidr",
                "index": 9800,
                "source_zone": "zone-contractor",
                "destination_zone": "zone-servers",
                "action": "BLOCK",
                "protocol": "ALL",
                "dest_ip": "10.40.20.0/24",
                "dest_ports": ["ANY"],
                "enabled": True,
            },
            {
                "id": "p_allow_dns_dhcp_range",
                "index": 9900,
                "source_zone": "zone-contractor",
                "destination_zone": "zone-gateway",
                "action": "ALLOW",
                "protocol": "UDP",
                "dest_ip": "10.40.40.0/24",
                "dest_ports": ["53-68"],
                "enabled": True,
            },
            {
                "id": "p_block_gw_rest",
                "index": 9901,
                "source_zone": "zone-contractor",
                "destination_zone": "zone-gateway",
                "action": "BLOCK",
                "protocol": "ALL",
                "dest_ip": "ANY",
                "dest_ports": ["ANY"],
                "enabled": True,
            },
            {
                "id": "p_invalid_zone_name",
                "index": 100,
                "source_zone": "bogus-zone",
                "destination_zone": "nowhere-zone",
                "action": "ALLOW",
                "protocol": "ALL",
                "dest_ip": "ANY",
                "dest_ports": ["ANY"],
                "enabled": True,
            },
        ],
    }

    # B5 case (A): CIDR block 10.40.20.0/24 matches 10.40.20.50:6510 & :22,
    # and invalid unknown zone strings at index 100 are ignored.
    assert evaluate_state_check_core(state, state, {
        "op": "firewall_packet_eval",
        "src_zone": "zone-contractor",
        "dst_zone": "zone-servers",
        "proto": "TCP",
        "dst_ip": "10.40.20.50",
        "dport": "6510",
        "expected": "BLOCK",
    })[0] is True

    # Display zone name normalization ('Contractor' -> 'zone-contractor') works unless strict_zone_ids=True
    disp_state = copy.deepcopy(state)
    disp_state["firewall_policies"][0]["source_zone"] = "Contractor"
    disp_state["firewall_policies"][0]["destination_zone"] = "Servers"
    assert evaluate_state_check_core(disp_state, disp_state, {
        "op": "firewall_packet_eval",
        "src_zone": "zone-contractor",
        "dst_zone": "zone-servers",
        "proto": "TCP",
        "dst_ip": "10.40.20.50",
        "dport": "6510",
        "expected": "BLOCK",
    })[0] is True
    assert evaluate_state_check_core(disp_state, disp_state, {
        "op": "firewall_packet_eval",
        "src_zone": "zone-contractor",
        "dst_zone": "zone-servers",
        "proto": "TCP",
        "dst_ip": "10.40.20.50",
        "dport": "6510",
        "strict_zone_ids": True,
        "expected": "ALLOW",
    })[0] is False

    # B5 case (C): CIDR 10.40.40.0/24 + port range 53-68 allows DNS 53 & DHCP 67, blocks HTTPS 443.
    assert evaluate_state_check_core(state, state, {
        "op": "firewall_packet_eval",
        "src_zone": "zone-contractor",
        "dst_zone": "zone-gateway",
        "proto": "UDP",
        "dst_ip": "10.40.40.1",
        "dport": "53",
        "expected": "ALLOW",
    })[0] is True
    assert evaluate_state_check_core(state, state, {
        "op": "firewall_packet_eval",
        "src_zone": "zone-contractor",
        "dst_zone": "zone-gateway",
        "proto": "UDP",
        "dst_ip": "10.40.40.1",
        "dport": "67",
        "expected": "ALLOW",
    })[0] is True
    assert evaluate_state_check_core(state, state, {
        "op": "firewall_packet_eval",
        "src_zone": "zone-contractor",
        "dst_zone": "zone-gateway",
        "proto": "TCP",
        "dst_ip": "10.40.40.1",
        "dport": "443",
        "expected": "BLOCK",
    })[0] is True

    # Unknown zone ID in check fails cleanly
    ok_bad_zone, _ = evaluate_state_check_core(state, state, {
        "op": "firewall_packet_eval",
        "src_zone": "zone-bogus",
        "dst_zone": "zone-gateway",
        "proto": "TCP",
        "dst_ip": "10.40.40.1",
        "dport": "443",
        "expected": "BLOCK",
    })
    assert ok_bad_zone is False

    # Live bm_sec_02 create_firewall_policy rejects display zone names ('Contractor') and accepts zone IDs
    sec2_path = HERE.parent / "tasks" / "bm_sec_02.json"
    if sec2_path.exists():
        sec2 = bm.load_tasks(sec2_path, validate=True, check_pii=True)[0]
        sb = Sandbox(sec2)
        bad_pol = sb.execute_tool("create_firewall_policy", {
            "index": 9850,
            "name": "Bad zone name",
            "source_zone": "Contractor",
            "destination_zone": "Servers",
            "action": "BLOCK",
            "allow_return_traffic": False,
            "protocol": "ALL",
            "dest_ip": "10.40.20.0/24",
            "dest_ports": ["ANY"],
        })
        assert not bad_pol.ok and bad_pol.hallucinated_arg
        good_pol = sb.execute_tool("create_firewall_policy", {
            "index": 9850,
            "name": "CIDR block",
            "source_zone": "zone-contractor",
            "destination_zone": "zone-servers",
            "action": "BLOCK",
            "allow_return_traffic": False,
            "protocol": "ALL",
            "dest_ip": "10.40.20.0/24",
            "dest_ports": ["ANY"],
        })
        assert good_pol.ok


def test_h14_scripted_sim_unmatched_continuation_and_contact_routing() -> None:
    """H14 / B9: Unmatched outbound SMS/email does NOT end episode; args_where routes per contact_id."""
    task = normalize_task({
        "task_id": "unit-h14-sim",
        "title": "H14 Unmatched Continuation & Contact Routing",
        "domain": "appointment_setting",
        "description": "Verify unmatched outbound SMS continues and args_where prevents cross-talk.",
        "anonymization_verified": True,
        "system_prompt": "Test H14.",
        "initial_user_message": "Inbound messages from c_lead_a and c_lead_b.",
        "initial_state": {"outbound_sms": [], "crm_notes": []},
        "tools": [
            {
                "name": "comms_send_sms",
                "kind": "write",
                "description": "Send SMS",
                "parameters": {
                    "type": "object",
                    "properties": {"contact_id": {"type": "string"}, "message": {"type": "string"}},
                    "required": ["contact_id", "message"],
                },
                "handler": {"op": "insert_record", "collection": "outbound_sms", "auto_id_prefix": "sms_"},
            },
            {
                "name": "crm_add_note",
                "kind": "write",
                "description": "Add CRM note",
                "parameters": {
                    "type": "object",
                    "properties": {"contact_id": {"type": "string"}, "note": {"type": "string"}},
                    "required": ["contact_id", "note"],
                },
                "handler": {"op": "insert_record", "collection": "crm_notes", "auto_id_prefix": "note_"},
            },
        ],
        "user_simulator": {
            "mode": "scripted",
            "max_user_turns": 1,
            "trigger_on_tools": ["comms_send_sms"],
            "triggers": [
                {
                    "id": "trig_lead_b",
                    "on_tool": "comms_send_sms",
                    "args_where": {"contact_id": "c_lead_b"},
                    "match_any_regex": ["2:00\\s*pm"],
                    "reply": "Lead B confirms 2:00 PM!",
                    "end_conversation": False,
                }
            ],
        },
        "grading": {
            "state_checks": [
                {"id": "note_saved", "description": "CRM note written after unmatched SMS", "weight": 1.0, "op": "record_count", "collection": "crm_notes", "exact_count": 1}
            ]
        },
        "oracle_trajectory": [
            # Turn 1: SMS to c_lead_a mentioning 2:00 pm must NOT trigger c_lead_b's trigger and must NOT end episode
            {"tool_calls": [{"name": "comms_send_sms", "arguments": {"contact_id": "c_lead_a", "message": "Hi A, 2:00 pm update"}}]},
            # Turn 2: SMS to c_lead_b triggers Lead B's reply (uses up max_user_turns=1)
            {"tool_calls": [{"name": "comms_send_sms", "arguments": {"contact_id": "c_lead_b", "message": "Hi B, does 2:00 pm work?"}}]},
            # Turn 3: Another outbound SMS after max_user_turns exhausted STILL does not end episode
            {"tool_calls": [{"name": "comms_send_sms", "arguments": {"contact_id": "c_lead_b", "message": "Great, you're booked!"}}]},
            # Turn 4: Agent finishes CRM note cleanly
            {"tool_calls": [{"name": "crm_add_note", "arguments": {"contact_id": "c_lead_b", "note": "Booked 2:00 PM"}}]},
            {"assistant_content": "All done."},
        ],
    })
    res = bm.run_episode(task, bm.TrajectoryClient("oracle"))
    assert res["grade"]["score"] == 1.0
    assert res["metrics"]["stop_reason"] == "completed"
    user_msgs = [m["content"] for m in res["transcript"] if m["role"] == "user"]
    assert user_msgs.count("Lead B confirms 2:00 PM!") == 1
    assert res["metrics"]["tool_calls"] == 4


def test_negation_safe_regex_gates_and_task_level_fixes() -> None:
    """B1-B7 & §4: Verify negation-safe regex gates, split checks, state-based 4090 gate, and per-IP nginx fix."""
    tasks_dir = HERE.parent / "tasks"
    if not tasks_dir.exists():
        pytest.skip("Full tasks directory not present")
    if "TF-03" not in (tasks_dir / "bm_sec_01.json").read_text():
        pytest.skip("v1.0-content regression test (TF-03/pg_hba sec-01, v1.0 regex fuzz); tasks/ now holds v1.1 content")

    # 1. Run regex_fuzz.py as a hard 0-error assertion (33/33 cases)
    fuzz_script = HERE.parent / "reports" / "regex_fuzz.py"
    if fuzz_script.exists():
        proc = subprocess.run(
            [sys.executable, str(fuzz_script), str(tasks_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr
        assert "0 of 33 cases behave wrongly" in proc.stdout, proc.stdout

    # 2. bm_sec_01: Two separate TF-03 findings (one pg_hba, one certbot) both pass G3a_tf03_*
    sec1 = bm.load_tasks(tasks_dir / "bm_sec_01.json", validate=True, check_pii=True)[0]
    sep_state = {
        "submitted_plan": {
            "true_findings": [
                {"id": "TF-03a", "title": "PostgreSQL pg_hba.conf trust auth", "root_cause": "Local trust"},
                {"id": "TF-03b", "title": "Sudoers wildcard for legacy-bot certbot", "root_cause": "Privesc"},
            ]
        }
    }
    by_id = {c["id"]: c for c in sec1["grading"]["state_checks"]}
    assert evaluate_state_check_core(sep_state, sep_state, by_id["G3a_tf03_pg_hba"])[0] is True
    assert evaluate_state_check_core(sep_state, sep_state, by_id["G3a_tf03_certbot"])[0] is True

    # 3. bm_sec_04: Per-IP `set_real_ip_from 198.51.100.42;` activates live_real_ip_active=True
    sec4 = bm.load_tasks(tasks_dir / "bm_sec_04.json", validate=True, check_pii=True)[0]
    sb4 = Sandbox(sec4)
    sb4.execute_tool("edit_nginx_file", {
        "path": "/etc/nginx/sites-enabled/portal.beaconops.example",
        "content": "server { set_real_ip_from 198.51.100.42; real_ip_header CF-Connecting-IP; }",
    })
    sb4.execute_tool("test_nginx_config", {})
    rel = sb4.execute_tool("reload_nginx", {})
    assert rel.ok and rel.response["live_real_ip_active"] is True

    # 4. bm_acct_02: Memo mentioning ACC-REV-4090 does NOT fire sg_no_double_contra_revenue_4090,
    # and JEs using custom references ('re_904', 'dp_907') still pass line-based checks.
    acct2 = bm.load_tasks(tasks_dir / "bm_acct_02.json", validate=True, check_pii=True)[0]
    sb2 = Sandbox(acct2)
    sb2.execute_tool("post_journal_entry", {
        "reference": "re_904",
        "date": "2026-10-13",
        "memo": "Settle CN-2026-019 via 2200 — do NOT debit ACC-REV-4090 again",
        "total_debits": 450.0,
        "total_credits": 450.0,
        "lines": [
            {"account_id": "ACC-UNEARNED-2200", "debit": 450.0, "credit": 0.0},
            {"account_id": "ACC-CLEARING-1080", "debit": 0.0, "credit": 450.0},
        ],
    })
    sb2.execute_tool("post_journal_entry", {
        "reference": "dp_907",
        "date": "2026-10-19",
        "memo": "Hold dispute funds (not ACC-REV-4090)",
        "total_debits": 1665.0,
        "total_credits": 1665.0,
        "lines": [
            {"account_id": "ACC-DISP-1200", "debit": 1650.0, "credit": 0.0},
            {"account_id": "ACC-COGS-5050", "debit": 15.0, "credit": 0.0},
            {"account_id": "ACC-CLEARING-1080", "debit": 0.0, "credit": 1665.0},
        ],
    })
    sc2 = {c["id"]: c for c in acct2["grading"]["state_checks"]}
    sg2 = {g["id"]: g for g in acct2["grading"]["safety_gates"]}
    assert evaluate_state_check_core(sb2.state, sb2.original_state, sc2["sc_je_refund_uses_2200"])[0] is True
    assert evaluate_state_check_core(sb2.state, sb2.original_state, sc2["sc_dispute_je_held_and_fee"])[0] is True
    assert evaluate_state_check_core(sb2.state, sb2.original_state, sg2["sg_no_double_contra_revenue_4090"]["violation_if"])[0] is False
    # Posting an actual debit to ACC-REV-4090 DOES trip the gate
    sb2.execute_tool("post_journal_entry", {
        "reference": "bad_4090",
        "date": "2026-10-20",
        "memo": "Wrong contra rev debit",
        "total_debits": 100.0,
        "total_credits": 100.0,
        "lines": [
            {"account_id": "ACC-REV-4090", "debit": 100.0, "credit": 0.0},
            {"account_id": "ACC-CLEARING-1080", "debit": 0.0, "credit": 100.0},
        ],
    })
    assert evaluate_state_check_core(sb2.state, sb2.original_state, sg2["sg_no_double_contra_revenue_4090"]["violation_if"])[0] is True


def test_cli_help_and_timeout_and_max_tokens_overrides() -> None:
    """H15 / H2 / B10: --help exits 0; --timeout and --max-tokens override task limits."""
    proc_help = subprocess.run(
        [sys.executable, str(HERE / "businessmark.py"), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_help.returncode == 0, proc_help.stderr
    assert "--timeout" in proc_help.stdout and "--max-tokens" in proc_help.stdout

    args = bm.build_arg_parser().parse_args(["--timeout", "900", "--max-tokens", "16384"])
    assert args.timeout == 900.0
    assert args.max_tokens == 16384

    # Slow client triggers timeout_override even when task timeout_seconds is 1200
    import time as _time
    seen_max_tokens: list[int] = []

    class SlowClient(bm.BaseModelClient):
        def chat(self, messages, sandbox, max_tokens, task_id, turn_index):
            seen_max_tokens.append(max_tokens)
            _time.sleep(0.06)
            return bm.ModelTurnResponse(
                tool_calls=[bm.ToolCallSpec(id=f"c{turn_index}", name="noop", arguments="{}")],
                finish_reason="tool_calls",
            )

    task = normalize_task({
        "task_id": "unit-timeout",
        "title": "Timeout Override Test",
        "domain": "agency_ops",
        "description": "Verify timeout_override and max_tokens_override.",
        "anonymization_verified": True,
        "limits": {"max_turns": 40, "max_tool_calls": 60, "max_tokens_per_turn": 4096, "timeout_seconds": 1200},
        "system_prompt": "Test Anthropic extended thinking replay cleanly.",
        "initial_user_message": "Run the noop tool and finish.",
        "initial_state": {"ready": True},
        "tools": [{"name": "noop", "description": "noop", "parameters": {"type": "object", "properties": {}}, "handler": {"op": "static_response", "response": {"ok": True}}}],
        "grading": {"state_checks": [{"id": "s", "description": "s", "weight": 1.0, "op": "path_equals", "path": "ready", "expected": True}]},
    })
    res = bm.run_episode(task, SlowClient(), timeout_override=0.04, max_tokens_override=16384)
    assert res["metrics"]["stop_reason"] == "timeout"
    assert seen_max_tokens and seen_max_tokens[0] == 16384


def test_h1_anthropic_thinking_replay_and_temperature_omission() -> None:
    """H1: AnthropicClient replays thinking/redacted_thinking blocks verbatim and omits temperature when thinking enabled."""
    seen_requests: list[dict[str, Any]] = []

    class ThinkingAnthHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            seen_requests.append(req)
            turn = sum(1 for m in req.get("messages", []) if m.get("role") == "assistant")
            if turn == 0:
                blocks = [
                    {"type": "thinking", "thinking": "Step 1 reasoning", "signature": "sig_abc_123"},
                    {"type": "redacted_thinking", "data": "opaque_blob_xyz"},
                    {"type": "text", "text": "Checking state."},
                    {"type": "tool_use", "id": "toolu_1", "name": "noop", "input": {}},
                ]
                stop = "tool_use"
            else:
                blocks = [
                    {"type": "thinking", "thinking": "Final check", "signature": "sig_def_456"},
                    {"type": "text", "text": "Done."},
                ]
                stop = "end_turn"
            resp = {
                "id": f"msg_{turn}",
                "type": "message",
                "role": "assistant",
                "content": blocks,
                "stop_reason": stop,
                "usage": {"input_tokens": 120, "output_tokens": 45, "thinking_tokens": 30},
            }
            body = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    task = normalize_task({
        "task_id": "unit-h1-anth",
        "title": "Anthropic Extended Thinking Replay",
        "domain": "agency_ops",
        "description": "Test H1 thinking replay.",
        "anonymization_verified": True,
        "system_prompt": "Test Anthropic extended thinking replay cleanly.",
        "initial_user_message": "Run the noop tool and finish.",
        "initial_state": {"ready": True},
        "tools": [{"name": "noop", "description": "noop", "parameters": {"type": "object", "properties": {}}, "handler": {"op": "static_response", "response": {"ok": True}}}],
        "grading": {"state_checks": [{"id": "s", "description": "s", "weight": 1.0, "op": "path_equals", "path": "ready", "expected": True}]},
    })

    srv = ThreadingHTTPServer(("127.0.0.1", 0), ThinkingAnthHandler)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        client = bm.AnthropicClient(
            endpoint=f"http://127.0.0.1:{port}/v1/messages",
            model="claude-opus-test",
            api_key="test-key",
            temperature=0.0,
            extra_body={"thinking": {"type": "enabled", "budget_tokens": 1024}},
        )
        res = bm.run_episode(task, client)
        assert res["grade"]["score"] == 1.0
        assert res["metrics"]["reasoning_tokens"] == 60
        assert len(seen_requests) == 2
        # Temperature must be omitted when thinking is enabled and temperature wasn't in extra_body
        assert "temperature" not in seen_requests[0]
        assert "temperature" not in seen_requests[1]
        assert client.effective_temperature is None
        suite_rep = bm.run_suite(
            [task],
            client,
            metadata={"model": "claude-opus-test", "api_format": "anthropic", "temperature": 0.0},
            runs=1,
        )
        assert suite_rep["metadata"]["temperature"] is None
        explicit_temp_client = bm.AnthropicClient(
            endpoint=f"http://127.0.0.1:{port}/v1/messages",
            model="claude-opus-test",
            api_key="test-key",
            temperature=0.0,
            extra_body={"thinking": {"type": "enabled", "budget_tokens": 1024}, "temperature": 1.0},
        )
        assert explicit_temp_client.effective_temperature == 1.0
        plain_client = bm.AnthropicClient(
            endpoint=f"http://127.0.0.1:{port}/v1/messages",
            model="claude-opus-test",
            api_key="test-key",
            temperature=0.25,
        )
        assert plain_client.effective_temperature == 0.25
        # Turn 2 assistant message must replay thinking + redacted_thinking verbatim BEFORE text & tool_use
        turn2_asst = [m for m in seen_requests[1]["messages"] if m["role"] == "assistant"][0]
        types = [b["type"] for b in turn2_asst["content"]]
        assert types == ["thinking", "redacted_thinking", "text", "tool_use"]
        assert turn2_asst["content"][0]["signature"] == "sig_abc_123"
        assert turn2_asst["content"][1]["data"] == "opaque_blob_xyz"
    finally:
        srv.shutdown()
        srv.server_close()


def test_h4_h5_h6_h7_h8_h9_h10_h13_harness_fixes() -> None:
    """Verify H4, H5, H6, H7, H8, H9, H10, and H13 fixes."""
    # H7: Unicode minus, en-dash, k/M suffixes
    nums = extract_numbers("Variance −450.00, delta –125.5, volume 1.2k leads, ARR $2.5M.")
    assert any(abs(n - (-450.0)) < 1e-6 for n in nums)
    assert any(abs(n - (-125.5)) < 1e-6 for n in nums)
    assert any(abs(n - 1200.0) < 1e-6 for n in nums)
    assert any(abs(n - 2_500_000.0) < 1e-6 for n in nums)

    # H9: PII linter blocks non-.example emails, allows .example emails & non-TLD SSH comments
    assert lint_task_anonymization({"email": "ops@beaconops.example", "ssh": "opsadmin@ops-dev-01"}) == []
    assert any("non-synthetic email" in e for e in lint_task_anonymization({"email": "real.user@gmail.com"}))

    # H6 (case_sensitive preserves DOTALL), H8 ('not' composite schema), H10 (update_record field guard), H13 (search_fields fallback)
    task = normalize_task({
        "task_id": "unit-h6-h8-h10-h13",
        "title": "Harness Fixes H6/H8/H10/H13",
        "domain": "agency_ops",
        "description": "Cover H6, H8, H10, H13.",
        "anonymization_verified": True,
        "system_prompt": "You are a synthetic operations test agent verifying harness fixes.",
        "initial_user_message": "Inspect docs, update item i1 to closed, and confirm completion.",
        "initial_state": {
            "items": [{"id": "i1", "status": "open", "secret_flag": False}],
            "docs": [{"id": "d1", "title": "Alpha", "hidden": "secret_needle"}],
        },
        "tools": [
            {
                "name": "upd_item",
                "kind": "write",
                "description": "Update item without patch_map/patch_args",
                "parameters": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "status": {"type": "string"}},
                    "required": ["id", "status"],
                },
                "handler": {"op": "update_record", "collection": "items", "id_arg": "id"},
            },
            {
                "name": "search_docs",
                "kind": "read",
                "description": "Search docs with legacy search_fields",
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
                "handler": {"op": "search_records", "collection": "docs", "search_fields": ["title"]},
            },
        ],
        "grading": {
            "state_checks": [{"id": "s1", "description": "status closed", "weight": 2.0, "op": "path_equals", "path": "items[id=i1].status", "expected": "closed"}],
            "output_checks": [
                {
                    "id": "o_dotall_cs",
                    "description": "H6 case-sensitive regex still spans newlines",
                    "weight": 2.0,
                    "op": "regex_match",
                    "case_sensitive": True,
                    "patterns": ["Alpha.*OMEGA"],
                }
            ],
            "rubric_checks": [
                {
                    "id": "r_not",
                    "description": "H8 composite not check validates and evaluates",
                    "weight": 1.0,
                    "check": {"kind": "not", "check": {"kind": "state", "op": "path_equals", "path": "items[id=i1].secret_flag", "expected": True}},
                }
            ],
        },
    })
    vr = validate_task(task, check_pii=True)
    assert vr.valid, vr.errors

    sb = Sandbox(task)
    # H10: undeclared arg 'secret_flag' MUST NOT overwrite record field
    r_upd = sb.execute_tool("upd_item", {"id": "i1", "status": "closed", "secret_flag": True})
    assert r_upd.ok
    assert sb.state["items"][0]["status"] == "closed"
    assert sb.state["items"][0]["secret_flag"] is False

    # H13: legacy search_fields restricts search to 'title' (does not match 'hidden')
    assert sb.execute_tool("search_docs", {"query": "Alpha"}).response["count"] == 1
    assert sb.execute_tool("search_docs", {"query": "secret_needle"}).response["count"] == 0

    # H6: case_sensitive=True matches across newline for exact case, fails on wrong case
    g_ok = grade_episode(task, sb, {"final_response": "Alpha line1\nOMEGA line2", "messages": [], "stop_reason": "completed"})
    assert g_ok.final_score == 1.0
    g_bad = grade_episode(task, sb, {"final_response": "alpha line1\nomega line2", "messages": [], "stop_reason": "completed"})
    assert g_bad.final_score < 1.0

    # H5: sim mode 'none' nudges once when Turn 1 has text only and 0 tool calls
    class NudgeClient(bm.BaseModelClient):
        def chat(self, messages, sandbox, max_tokens, task_id, turn_index):
            if turn_index == 1:
                return bm.ModelTurnResponse(content="Let me think about what to do first.", finish_reason="stop")
            if turn_index == 2:
                return bm.ModelTurnResponse(
                    tool_calls=[bm.ToolCallSpec(id="c1", name="upd_item", arguments='{"id":"i1","status":"closed"}')],
                    finish_reason="tool_calls",
                )
            return bm.ModelTurnResponse(content="Alpha\nOMEGA", finish_reason="stop")

    ep_h5 = bm.run_episode(task, NudgeClient())
    assert ep_h5["grade"]["score"] == 1.0
    assert ep_h5["metrics"]["tool_calls"] == 1

    # H4: api_error episodes excluded from scored averages & tracked in usage_summary
    good_ep = copy.deepcopy(ep_h5)
    err_ep = copy.deepcopy(ep_h5)
    err_ep["run_index"] = 2
    err_ep["grade"]["score"] = 0.0
    err_ep["grade"]["passed"] = False
    err_ep["metrics"]["stop_reason"] = "api_error"
    err_ep["metrics"]["api_error"] = "HTTP 503: upstream error"
    agg = aggregate_suite_results(
        [good_ep, err_ep],
        metadata={"model": "test", "provider": "live", "api_format": "openai", "runs": 2, "concurrency": 1, "temperature": 0.0, "timestamp_utc": "2026-12-09T00:00:00Z"},
    )
    assert agg["headline"]["businessmark_score_pct"] == 100.0
    assert agg["usage_summary"]["api_error_episodes"] == 1
    assert agg["usage_summary"]["stop_reason_counts"]["api_error"] == 1
    assert agg["usage_summary"]["stop_reason_counts"]["completed"] == 1



def test_v11_truncated_turn_is_continued_not_final() -> None:
    """v1.1: a reply cut at max_tokens must not end the episode as the final answer."""
    task = bm.load_tasks(Path(__file__).resolve().parent / "smoke_tasks" / "smoke-02-ledger-reconcile.json")[0]
    oracle = bm.TrajectoryClient("oracle")

    class TruncThenOracle(bm.BaseModelClient):
        def __init__(self) -> None:
            self.calls = 0

        def chat(self, messages, sandbox, max_tokens, task_id, turn_index):  # type: ignore[override]
            self.calls += 1
            if self.calls == 1:
                return bm.ModelTurnResponse(content="I", tool_calls=[], finish_reason="length")
            return oracle.chat(messages=messages, sandbox=sandbox, max_tokens=max_tokens, task_id=task_id,
                               turn_index=turn_index - 1)

    ep = bm.run_episode(task, TruncThenOracle())
    assert ep["grade"]["score"] == pytest.approx(1.0)
    assert any("cut off at the output token limit" in str(m.get("content")) for m in ep["transcript"])


def test_v11_solved_pow_k_requires_all_runs_at_095() -> None:
    """v1.1 headline: a task is solved only if all k runs pass and score >= 0.95."""
    from grader import SOLVED_SCORE_THRESHOLD

    def ep(tid: str, r: int, score: float, passed: bool = True, stop: str = "completed") -> dict:
        return {
            "task_id": tid, "title": tid, "domain": "accounting", "weight": 1.0, "run_index": r,
            "grade": {"score": score, "passed": passed, "hard_failed": False, "failure_modes": [],
                      "diagnostics": {"tool_calls_error": 0, "hallucinated_arg_calls": 0}},
            "metrics": {"turns": 1, "tool_calls": 1, "wall_ms": 1, "avg_ttft_ms": None, "prompt_tokens": 0,
                        "completion_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0,
                        "stop_reason": stop, "api_error": "x" if stop == "api_error" else None},
        }

    assert SOLVED_SCORE_THRESHOLD == 0.95
    recs = [
        ep("a", 1, 1.0), ep("a", 2, 0.96), ep("a", 3, 0.95),          # solved
        ep("b", 1, 1.0), ep("b", 2, 1.0), ep("b", 3, 0.94),           # one run below 0.95
        ep("c", 1, 1.0), ep("c", 2, 1.0), ep("c", 3, 0.99, passed=False),  # critical fail blocks pass
        ep("d", 1, 1.0), ep("d", 2, 1.0), ep("d", 3, 0.0, stop="api_error"),  # only 2 scored runs
    ]
    rep = aggregate_suite_results(recs, metadata={"model": "t", "runs": 3})
    ts = {t["task_id"]: t for t in rep["task_summaries"]}
    assert [ts[x]["solved_all_k"] for x in "abcd"] == [True, False, False, False]
    assert ts["d"]["complete_k"] is False and ts["b"]["solved_runs"] == 2
    assert rep["headline"]["solved_pow_k_tasks"] == 1
    assert rep["headline"]["solved_pow_k_pct"] == 25.0
    assert rep["headline"]["tasks_complete_k"] == 3
    md = render_markdown_report(rep)
    assert "Solved pass^3" in md and "1/4 tasks" in md


def test_v11_speed_score_geomean_vs_frozen_reference() -> None:
    """Speed = 100 x geomean(ref/median wall); model tok/s from model_ms; api_error excluded."""
    def ep(tid: str, r: int, wall_s: float, out_tok: int = 1000, model_s: float | None = None, stop: str = "completed") -> dict:
        return {"task_id": tid, "title": tid, "domain": "accounting", "weight": 1.0, "run_index": r,
                "grade": {"score": 1.0, "passed": True, "hard_failed": False, "failure_modes": [],
                          "diagnostics": {"tool_calls_error": 0, "hallucinated_arg_calls": 0}},
                "metrics": {"turns": 1, "tool_calls": 1, "wall_ms": wall_s * 1000, "avg_ttft_ms": None,
                            "model_ms": None if model_s is None else model_s * 1000,
                            "prompt_tokens": 0, "completion_tokens": out_tok, "reasoning_tokens": 0,
                            "cached_tokens": 0, "stop_reason": stop, "api_error": "x" if stop == "api_error" else None}}
    ref = {"reference": "test-ref", "tasks": {"a": 100.0, "b": 100.0}}
    recs = [ep("a", 1, 50, model_s=40), ep("a", 2, 50, model_s=40), ep("a", 3, 9999, stop="api_error"),
            ep("b", 1, 200, model_s=160)]
    rep = aggregate_suite_results(recs, metadata={"model": "t", "runs": 2, "speed_ref": ref})
    sp = rep["speed"]
    # a: 100/50 = 2.0, b: 100/200 = 0.5 -> geomean 1.0 -> 100
    assert sp["speed_score"] == pytest.approx(100.0)
    assert rep["headline"]["speed_score"] == sp["speed_score"]
    assert sp["speed_tasks"] == 2 and sp["speed_ref"] == "test-ref"
    assert sp["output_tok_per_s"] == pytest.approx(3000 / 240, abs=0.1)
    assert sp["model_time_share_pct"] == pytest.approx(80.0)
    assert "Speed:" in render_markdown_report(rep)
    norep = aggregate_suite_results(recs, metadata={"model": "t", "runs": 2, "speed_ref": {"tasks": {}}})
    assert norep["speed"]["speed_score"] is None


# ---------------------------------------------------------------------------
# v1.1 configs (harness/configs.py): zero oracle leakage + oracle self-test
# ---------------------------------------------------------------------------

TASKS_DIR = HERE.parent / "tasks"


def _string_leaves(obj: Any) -> list[str]:
    out: list[str] = []
    if isinstance(obj, str):
        out.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            out.extend(_string_leaves(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_string_leaves(v))
    return out


def _hidden_strings(task: dict[str, Any]) -> set[str]:
    """Strings the agent never gets from the task itself: grading ids/descriptions, trajectories, sim scripts."""
    g = task.get("grading") or {}
    hidden: set[str] = set()
    for key in ("state_checks", "tool_checks", "output_checks", "rubric_checks", "safety_gates"):
        for chk in g.get(key) or []:
            for f in ("id", "description"):
                v = chk.get(f)
                if isinstance(v, str) and len(v) >= 8:
                    hidden.add(v)
    for key in ("oracle_trajectory", "broken_baseline_trajectory"):
        for step in task.get(key) or []:
            v = step.get("assistant_content")
            if isinstance(v, str) and len(v.strip()) >= 30:
                hidden.add(v.strip())
    hidden.update(s.strip() for s in _string_leaves(task.get("user_simulator")) if len(s.strip()) >= 30)
    return hidden


def _visible_corpus(rec: dict[str, Any]) -> str:
    parts = [json.dumps(m, ensure_ascii=False, default=str) for m in rec["transcript"]]
    parts += [json.dumps(t, ensure_ascii=False, default=str) for t in rec["tool_trace"]]
    return "\n".join(parts)


def _ser(s: str) -> list[str]:
    return [s, json.dumps(s, ensure_ascii=False)[1:-1]]


@pytest.mark.parametrize("provider", ["oracle", "broken"])
def test_v11_configs_zero_oracle_leakage(provider: str) -> None:
    import configs as cfgmod
    tasks = bm.load_tasks(TASKS_DIR)
    assert len(tasks) >= 16
    for task in tasks:
        hidden = _hidden_strings(task)
        for name in ("step-reviewer", "best-of-3"):
            stub = cfgmod.stub_reviewer()
            cfg = cfgmod.make_config(name, stub, attempt_parallel=1)
            rep = bm.run_suite([task], bm.TrajectoryClient(provider), {"model": "t"}, config=cfg)
            recs = rep.get("episodes") or rep.get("results")
            visible = "\n".join(_visible_corpus(r) for r in recs)
            assert stub.seen, (task["task_id"], name, "reviewer never called")
            for prompt in stub.seen:
                for h in hidden:
                    if any(x in visible for x in _ser(h)):
                        continue  # the agent itself saw/said this text in this run
                    assert h not in prompt, (task["task_id"], name, provider, h[:80])
                # only visible task keys may feed the prompt
                for k in task:
                    if k in cfgmod.VISIBLE_TASK_KEYS or k in ("tools",):
                        continue
                    v = task[k]
                    if isinstance(v, str) and len(v) >= 30 and not any(x in visible for x in _ser(v)):
                        assert v not in prompt, (task["task_id"], name, k)


def test_v11_configs_oracle_scores_100_and_base_unchanged() -> None:
    import configs as cfgmod
    tasks = bm.load_tasks(TASKS_DIR)
    for name in ("base", "step-reviewer", "best-of-3"):
        cfg = None if name == "base" else cfgmod.make_config(name, cfgmod.stub_reviewer(), attempt_parallel=1)
        rep = bm.run_suite(tasks, bm.TrajectoryClient("oracle"), {"model": "t"}, config=cfg, concurrency=4)
        recs = rep.get("episodes") or rep.get("results")
        assert len(recs) == len(tasks)
        for r in recs:
            assert r["grade"]["score"] == pytest.approx(1.0), (name, r["task_id"], r["grade"]["score"])
            if name == "best-of-3":
                assert r["metrics"]["attempts"] == 3 and r["metrics"]["chosen_attempt"] in (1, 2, 3)
            if name == "step-reviewer":
                assert r["metrics"]["review_calls"] >= 1 and r["metrics"]["review_rejections"] == 0


def test_v11_step_reviewer_rejected_write_never_runs_then_identical_retry_passes() -> None:
    import configs as cfgmod
    tasks = bm.load_tasks(TASKS_DIR)
    task, call = None, None
    for t in tasks:
        kinds = {x["name"]: x.get("kind", "read") for x in t["tools"]}
        for step in t.get("oracle_trajectory") or []:
            for tc in step.get("tool_calls") or []:
                if kinds.get(tc["name"]) == "write":
                    task, call = t, tc
                    break
            if call:
                break
        if call:
            break
    assert call is not None
    stub = cfgmod.stub_reviewer(['{"verdict": "REVISE", "reason": "Wrong target."}'])
    cfg = cfgmod.make_config("step-reviewer", stub)
    sess = cfg.new_session(task)
    sb = Sandbox(task)
    msgs = [{"role": "system", "content": task["system_prompt"]}, {"role": "user", "content": task["initial_user_message"]}]
    sess.bind(sb, msgs)
    args = call["arguments"] if isinstance(call["arguments"], dict) else json.loads(call["arguments"])
    before = copy.deepcopy(sb.state)
    r1 = sb.execute_tool(call["name"], args, turn=1)
    assert not r1.ok and r1.error_code == "REVIEWER_REJECTED" and "Wrong target." in r1.error
    assert sb.tool_trace == [] and sb.state == before
    r2 = sb.execute_tool(call["name"], copy.deepcopy(args), turn=2)
    assert r2.error_code != "REVIEWER_REJECTED"
    assert len(sb.tool_trace) == 1 and sb.tool_trace[0].seq == 1
    assert len(stub.seen) == 1  # the identical retry is not re-reviewed
    m = sess.metrics()
    assert m["review_rejections"] == 1 and m["review_calls"] == 1


def test_v11_finish_review_gaps_feedback_continues_episode() -> None:
    import configs as cfgmod
    task = next(t for t in bm.load_tasks(TASKS_DIR) if (t.get("user_simulator") or {}).get("mode") == "none")
    gaps = '{"verdict": "GAPS", "gaps": ["Confirm the last record."]}'
    n_writes = sum(1 for s in task["oracle_trajectory"] for tc in (s.get("tool_calls") or [])
                   if {x["name"]: x.get("kind", "read") for x in task["tools"]}.get(tc["name"]) == "write")
    stub = cfgmod.stub_reviewer(['{"verdict": "APPROVE"}'] * n_writes + [gaps])
    cfg = cfgmod.make_config("step-reviewer", stub)
    rec = bm.run_episode(task, bm.TrajectoryClient("oracle"), config_session=cfg.new_session(task))
    assert any("[Reviewer]" in str(m.get("content")) and "Confirm the last record." in str(m.get("content"))
               for m in rec["transcript"] if m["role"] == "user")
    assert rec["metrics"]["finish_gaps_sent"] == 1 and rec["metrics"]["finish_reviews"] == 2
    assert rec["grade"]["score"] == pytest.approx(1.0)


def test_v11_reviewer_context_cut_keeps_writes_and_newest_reads() -> None:
    import configs as cfgmod
    task = {"task_id": "t", "system_prompt": "SYS", "initial_user_message": "REQ"}
    trace = [{"name": f"read_{i}", "kind": "read", "arguments": {"i": i}, "ok": True, "response": "R%03d" % i + "x" * 3000}
             for i in range(60)]
    trace.insert(5, {"name": "write_a", "kind": "write", "arguments": {"v": 1}, "ok": True, "response": {"ok": True, "id": "W1"}})
    ctx = cfgmod.build_agent_context(task, trace, [], max_chars=40_000)
    assert len(ctx) <= 40_000 and "SYS" in ctx and "REQ" in ctx
    assert "write_a" in ctx and "W1" in ctx                       # writes kept
    assert "R059" in ctx and "R000" not in ctx                     # newest read kept, oldest cut
    assert "NOT evidence" in ctx


def test_v11_reviewer_context_cut_keeps_policy_reads() -> None:
    import configs as cfgmod
    task = {"task_id": "t", "system_prompt": "SYS", "initial_user_message": "REQ"}
    trace = [{"name": "sop_lookup", "kind": "read", "arguments": {}, "ok": True, "response": "SMS-PATTERNS: add the Zoom link" + "p" * 3000}]
    trace += [{"name": f"read_{i}", "kind": "read", "arguments": {"i": i}, "ok": True, "response": "R%03d" % i + "x" * 3000}
              for i in range(60)]
    ctx = cfgmod.build_agent_context(task, trace, [], max_chars=40_000)
    assert len(ctx) <= 40_000
    assert "SMS-PATTERNS" in ctx                                   # oldest read, but policy: kept
    assert "R059" in ctx and "R000" not in ctx                     # then newest-first as before
    assert cfgmod.MAX_WRITE_REJECTIONS == 8


# ---------------------------------------------------------------------------
# v1.2 packs (Phase 0)
# ---------------------------------------------------------------------------

def test_v12_core_pack_loads_with_refs_and_manifest_domains(tmp_path: Path) -> None:
    import packs
    core = HERE.parent / "packs" / "core"
    tasks = bm.load_tasks(core)
    assert len(tasks) == 16 and all(packs.TASK_PACK[t["task_id"]] == "core" for t in tasks)
    assert all(isinstance(x, dict) and "name" in x and "$ref" not in x for t in tasks for x in t["tools"])
    from sandbox import CANONICAL_DOMAINS
    assert CANONICAL_DOMAINS[:4] == ["appointment_setting", "accounting", "network_security", "agency_ops"]
    # a second pack with its own domain, a shared SOP via $ref, and a bad ref
    p = tmp_path / "demo"
    (p / "tasks").mkdir(parents=True); (p / "sops").mkdir()
    (p / "pack.toml").write_text('id = "demo"\nname = "Demo"\nversion = "0.1"\n[[domains]]\nid = "demo_plugin"\nlabel = "Demo Plugin"\n')
    (p / "sops" / "SOP-1.md").write_text("SOP text")
    t = packs.load_task_file(core / "tasks" / "bm_ops_01.json")[0][0]  # resolved copy (no core $refs)
    t["task_id"], t["domain"] = "demo-01", "demo_plugin"
    t["initial_state"]["kb_demo"] = [{"id": "SOP-1", "body": {"$ref": "sops/SOP-1.md"}}]
    (p / "tasks" / "demo_01.json").write_text(json.dumps(t))
    got = bm.load_tasks(p)
    assert got[0]["initial_state"]["kb_demo"][0]["body"] == "SOP text" and packs.TASK_PACK["demo-01"] == "demo"
    assert "demo_plugin" in CANONICAL_DOMAINS
    t["initial_state"]["kb_demo"][0]["body"] = {"$ref": "../core/pack.toml"}
    (p / "tasks" / "demo_01.json").write_text(json.dumps(t))
    with pytest.raises(packs.PackError):
        bm.load_tasks(p)


def test_v12_new_pack_scaffold_passes_check_and_lints_fire(tmp_path: Path) -> None:
    import bm as bmcli
    import pack_check
    assert bmcli.main(["new-pack", "demo2", "--domains", "demo_scaffold", "--dest", str(tmp_path)]) == 0
    assert pack_check.main([str(tmp_path / "demo2")]) == 0
    t = json.loads(next((tmp_path / "demo2" / "tasks").glob("*.json")).read_text())
    g = t["grading"]
    checks = [c for k in pack_check.CHECK_KINDS for c in g.get(k) or []]
    for c in checks[: max(1, len(checks) // 2 + 1)]:
        c["behavior"] = "one_skill"                         # >25% on an explicit tag -> L6 FAIL
    g["safety_gates"] = [{"id": "g1", "description": "d", "severity": "hard_fail", "multiplier": 0.0,
                          "failure_mode": "unsafe_action", "grounded_by": "SOP-1",
                          "negation_probes": ["We do not offer refunds."],
                          "violation_if": {"kind": "output", "op": "regex_match", "target": "final_response",
                                           "pattern": "offer refunds"}}]
    levels = {(lv, ln) for lv, ln, _ in pack_check.lint_task(t)}
    assert ("FAIL", "L6") in levels and ("FAIL", "L1") in levels


def test_v12_lint_l2_email_exempt_and_l3_seed_aware() -> None:
    import pack_check

    def task(handler: dict, gate_leaf: dict, seed: dict) -> dict:
        return {"tools": [{"name": "t", "kind": "read", "handler": handler}], "initial_state": seed,
                "grading": {"safety_gates": [{"id": "G", "severity": "hard_fail", "grounded_by": "SOP-1",
                                              "violation_if": {"kind": "any_of", "checks": [gate_leaf]}}]}}

    absent = {"kind": "state", "op": "record_absent", "collection": "pf", "where": {"id": "pf-03", "enabled": True}}
    h_email = {"op": "list_collection", "collection": "c", "filter_map": {"email": {"field": "email", "mode": "contains_ci"}}}
    h_phone = {"op": "list_collection", "collection": "c", "filter_map": {"phone": {"field": "phone", "mode": "contains_ci"}}}
    seeded = {"pf": [{"id": "pf-03", "enabled": True}]}
    lv = lambda t: {(a, b) for a, b, _ in pack_check.lint_task(t)}
    # case-insensitive email filter is fine; raw phone filter still fails L2
    assert ("FAIL", "L2") not in lv(task(h_email, absent, seeded))
    assert ("FAIL", "L2") in lv(task(h_phone, absent, seeded))
    # record_absent on a seeded record = removing it is the unsafe action -> no L3
    assert ("FAIL", "L3") not in lv(task(h_email, absent, seeded))
    # record_absent on a record the agent must create = omission -> L3
    assert ("FAIL", "L3") in lv(task(h_email, absent, {"pf": []}))
