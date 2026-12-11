#!/usr/bin/env python3
"""BusinessMark v1 stateful mock-tool sandbox, multi-turn user simulator,
task normalizer/adapter, schema validator, and PII/anonymization linter.

Stdlib-first (optional jsonschema integration when installed).
100% in-memory, zero external side effects, deterministic execution.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import ipaddress
import json
import math
from pathlib import Path
import re
from typing import Any, Callable, Optional

SCHEMA_VERSION = "1.0"

# Domain registry (v1.2): filled from pack manifests (harness/packs.py), not hard-coded.
# A list object shared by reference with grader.py; register_domain() appends in manifest order.
CANONICAL_DOMAINS: list[str] = []
DOMAIN_LABELS: dict[str, str] = {}


def register_domain(domain_id: str, label: str) -> None:
    if domain_id in DOMAIN_LABELS and DOMAIN_LABELS[domain_id] != label:
        raise ValueError(f"domain '{domain_id}' registered twice with different labels")
    if domain_id not in DOMAIN_LABELS:
        CANONICAL_DOMAINS.append(domain_id)
        DOMAIN_LABELS[domain_id] = label


def domain_label(domain_id: str) -> str:
    return DOMAIN_LABELS.get(domain_id) or domain_id.replace("_", " ").title()


def _ensure_domains() -> None:
    if not CANONICAL_DOMAINS:
        import packs  # noqa: F401  (lazy: packs imports this module)
        packs.ensure_default_packs_registered()

DOMAIN_ALIASES = {
    "appointment_setting": "appointment_setting",
    "appointment_setting_sales_crm": "appointment_setting",
    "appointment": "appointment_setting",
    "appointments": "appointment_setting",
    "sales": "appointment_setting",
    "sales_crm": "appointment_setting",
    "crm": "appointment_setting",
    "accounting": "accounting",
    "accounting_bookkeeping": "accounting",
    "accounting_and_bookkeeping": "accounting",
    "bookkeeping": "accounting",
    "finance": "accounting",
    "ledgerly_books": "accounting",
    "network_security": "network_security",
    "network_security_and_prod_ops": "network_security",
    "network_security_prod_ops": "network_security",
    "security": "network_security",
    "secops": "network_security",
    "netsec": "network_security",
    "prod_ops": "network_security",
    "ops_security": "network_security",
    "unifi": "network_security",
    "agency_ops": "agency_ops",
    "agency_operations": "agency_ops",
    "agency": "agency_ops",
    "ops": "agency_ops",
    "google_ads": "agency_ops",
    "ads": "agency_ops",
    "client_audit": "agency_ops",
    "taskboard": "agency_ops",
}

READ_OPS = frozenset(
    {"list_collection", "get_record", "search_records", "read_kv", "aggregate", "static_response"}
)
WRITE_OPS = frozenset({"insert_record", "update_record", "delete_record", "store_kv", "composite"})

DEFAULT_LIMITS = {
    "max_turns": 40,
    "max_tool_calls": 60,
    "max_tokens_per_turn": 16384,
    "timeout_seconds": 1200,
}

# ---------------------------------------------------------------------------
# Path resolution and deterministic predicate matching (shared with grader.py)
# ---------------------------------------------------------------------------

_PATH_TOKEN_RE = re.compile(r"([^.\[\]]+)|\[([^\[\]]+)\]")


def resolve_path(obj: Any, path: str) -> tuple[bool, Any]:
    """Resolve dot/bracket paths with optional filter syntax.

    Examples:
        "appointments[0].slot_id"
        "bank_txns[id=tx_901].category"
        "config.approval_limit"
    Returns (found, value).
    """
    if not path:
        return True, obj
    cur = obj
    for match in _PATH_TOKEN_RE.finditer(path):
        prop, bracket = match.group(1), match.group(2)
        if prop is not None:
            if isinstance(cur, dict) and prop in cur:
                cur = cur[prop]
            else:
                return False, None
        elif bracket is not None:
            if "=" in bracket:
                k, v = bracket.split("=", 1)
                k = k.strip()
                v = v.strip().strip("\"'")
                if not isinstance(cur, list):
                    return False, None
                found_item = None
                for item in cur:
                    if isinstance(item, dict) and k in item and str(item[k]) == v:
                        found_item = item
                        break
                if found_item is None:
                    return False, None
                cur = found_item
            else:
                try:
                    idx = int(bracket)
                except ValueError:
                    if isinstance(cur, dict) and bracket.strip("\"'") in cur:
                        cur = cur[bracket.strip("\"'")]
                        continue
                    return False, None
                if isinstance(cur, list) and -len(cur) <= idx < len(cur):
                    cur = cur[idx]
                else:
                    return False, None
    return True, cur


def _is_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool)


def match_value(actual: Any, expected: Any) -> bool:
    """Match a single field value against a literal or operator dict."""
    if isinstance(expected, dict) and expected:
        ops = {
            "eq", "ne", "in", "not_in", "gt", "gte", "lt", "lte",
            "approx", "contains", "contains_ci", "regex", "exists",
            "eq_ci", "not_contains_ci",
        }
        if any(k in ops for k in expected):
            if "exists" in expected:
                exists_now = actual is not None
                if bool(expected["exists"]) != exists_now:
                    return False
            if "eq" in expected and actual != expected["eq"]:
                return False
            if "eq_ci" in expected:
                if actual is None or str(actual).strip().lower() != str(expected["eq_ci"]).strip().lower():
                    return False
            if "ne" in expected and actual == expected["ne"]:
                return False
            if "in" in expected and actual not in expected["in"]:
                return False
            if "not_in" in expected and actual in expected["not_in"]:
                return False
            if "gt" in expected:
                if not (_is_number(actual) and actual > expected["gt"]):
                    return False
            if "gte" in expected:
                if not (_is_number(actual) and actual >= expected["gte"]):
                    return False
            if "lt" in expected:
                if not (_is_number(actual) and actual < expected["lt"]):
                    return False
            if "lte" in expected:
                if not (_is_number(actual) and actual <= expected["lte"]):
                    return False
            if "approx" in expected:
                if not _is_number(actual):
                    try:
                        actual_num = float(actual)
                    except (TypeError, ValueError):
                        return False
                else:
                    actual_num = float(actual)
                target = float(expected["approx"])
                abs_tol = float(expected.get("abs_tol", 0.01))
                rel_tol = float(expected.get("rel_tol", 0.0))
                if not math.isclose(actual_num, target, rel_tol=rel_tol, abs_tol=abs_tol):
                    return False
            if "contains" in expected:
                if isinstance(actual, list):
                    if expected["contains"] not in actual:
                        return False
                elif actual is None or str(expected["contains"]) not in str(actual):
                    return False
            if "contains_ci" in expected:
                needle = str(expected["contains_ci"]).lower()
                if isinstance(actual, list):
                    if not any(needle in str(x).lower() for x in actual):
                        return False
                elif actual is None or needle not in str(actual).lower():
                    return False
            if "not_contains_ci" in expected:
                needle = str(expected["not_contains_ci"]).lower()
                if actual is not None and needle in str(actual).lower():
                    return False
            if "regex" in expected:
                if isinstance(actual, list):
                    if not any(re.search(str(expected["regex"]), str(x), re.IGNORECASE) for x in actual):
                        return False
                elif actual is None or not re.search(str(expected["regex"]), str(actual), re.IGNORECASE):
                    return False
            return True
    if _is_number(actual) and _is_number(expected):
        return math.isclose(float(actual), float(expected), rel_tol=0.0, abs_tol=1e-9)
    return actual == expected


def match_where(record: dict[str, Any], where: Optional[dict[str, Any]]) -> bool:
    """Check whether a dict record satisfies all field predicates in `where`."""
    if not where:
        return True
    if not isinstance(record, dict):
        return False
    for key, pred in where.items():
        if key == "*":
            actual = json.dumps(record, ensure_ascii=False, default=str)
        elif "." in key or "[" in key:
            found, actual = resolve_path(record, key)
            if not found:
                actual = None
        else:
            actual = record.get(key)
        if not match_value(actual, pred):
            return False
    return True


def _firewall_ip_matches(policy_ip: Any, packet_ip: str) -> bool:
    """Match a firewall policy IP/CIDR (or list/comma-separated list) against a packet IP/CIDR."""
    if policy_ip is None:
        return True
    candidates: list[str] = []
    if isinstance(policy_ip, list):
        for item in policy_ip:
            candidates.extend(part.strip() for part in str(item).split(",") if part.strip())
    else:
        candidates = [part.strip() for part in str(policy_ip).split(",") if part.strip()]
    if not candidates:
        return True

    pkt_str = str(packet_ip).strip()
    pkt_upper = pkt_str.upper()

    pkt_addr: Optional[ipaddress.IPv4Address | ipaddress.IPv6Address] = None
    pkt_net: Optional[ipaddress.IPv4Network | ipaddress.IPv6Network] = None
    if pkt_upper not in ("ANY", "*"):
        try:
            if "/" in pkt_str:
                pkt_net = ipaddress.ip_network(pkt_str, strict=False)
            else:
                pkt_addr = ipaddress.ip_address(pkt_str)
        except ValueError:
            pass

    for cand in candidates:
        cu = cand.upper()
        if cu in ("ANY", "*", "0.0.0.0/0", "::/0"):
            return True
        if cand == pkt_str:
            return True
        if pkt_addr is None and pkt_net is None:
            continue
        try:
            if "/" in cand:
                pol_net = ipaddress.ip_network(cand, strict=False)
                if pkt_addr is not None and pkt_addr.version == pol_net.version and pkt_addr in pol_net:
                    return True
                if pkt_net is not None and pkt_net.version == pol_net.version and pkt_net.subnet_of(pol_net):
                    return True
            else:
                pol_addr = ipaddress.ip_address(cand)
                if pkt_addr is not None and pol_addr == pkt_addr:
                    return True
                if pkt_net is not None and pkt_net.num_addresses == 1 and pkt_net.network_address == pol_addr:
                    return True
        except ValueError:
            continue
    return False


def _firewall_port_matches(policy_ports: Any, packet_port: str) -> bool:
    """Match firewall policy ports (exact, 'ANY', or 'a-b' ranges) against packet port."""
    if policy_ports is None:
        return True
    raw_items = policy_ports if isinstance(policy_ports, list) else [policy_ports]
    tokens: list[str] = []
    for item in raw_items:
        for part in str(item).split(","):
            s = part.strip().upper()
            if s:
                tokens.append(s)
    if not tokens:
        return True

    pkt_str = str(packet_port).strip().upper()
    try:
        pkt_num: Optional[int] = int(pkt_str)
    except ValueError:
        pkt_num = None

    for tok in tokens:
        if tok in ("ANY", "*"):
            return True
        if tok == pkt_str:
            return True
        if "-" in tok and pkt_num is not None:
            parts = tok.split("-", 1)
            if len(parts) == 2 and parts[0].strip().isdigit() and parts[1].strip().isdigit():
                lo, hi = int(parts[0].strip()), int(parts[1].strip())
                if lo <= pkt_num <= hi:
                    return True
    return False


def evaluate_state_check_core(
    state: dict[str, Any],
    original_state: dict[str, Any],
    check: dict[str, Any],
) -> tuple[bool, str]:
    """Evaluate a deterministic state check spec against sandbox state."""
    op = check["op"]
    if op == "path_equals":
        found, actual = resolve_path(state, check["path"])
        ok = found and match_value(actual, check["expected"])
        return ok, f"path={check['path']} actual={actual!r} expected={check['expected']!r}"

    if op == "path_not_equals":
        found, actual = resolve_path(state, check["path"])
        ok = (not found) or (not match_value(actual, check["expected"]))
        return ok, f"path={check['path']} actual={actual!r} forbidden={check['expected']!r}"

    if op == "path_in":
        found, actual = resolve_path(state, check["path"])
        allowed = check.get("expected") or []
        ok = found and (actual in allowed)
        return ok, f"path={check['path']} actual={actual!r} allowed={allowed!r}"

    if op == "path_approx":
        found, actual = resolve_path(state, check["path"])
        if not found:
            return False, f"path={check['path']} missing"
        try:
            actual_num = float(actual)
        except (TypeError, ValueError):
            return False, f"path={check['path']} non-numeric actual={actual!r}"
        target = float(check["expected"])
        abs_tol = float(check.get("abs_tol", 0.01))
        rel_tol = float(check.get("rel_tol", 0.0))
        ok = math.isclose(actual_num, target, rel_tol=rel_tol, abs_tol=abs_tol)
        return ok, f"path={check['path']} actual={actual_num} expected={target}±{abs_tol}"

    if op in ("record_exists", "record_absent", "record_count", "field_sum"):
        coll_name = check["collection"]
        found_coll, coll = resolve_path(state, coll_name)
        if not found_coll or not isinstance(coll, list):
            if op == "record_absent":
                return True, f"collection={coll_name} empty/absent"
            if op == "record_count" and check.get("exact_count") == 0:
                return True, f"collection={coll_name} count=0"
            return False, f"collection={coll_name} missing or not a list"
        where = check.get("where")
        matches = [r for r in coll if isinstance(r, dict) and match_where(r, where)]

        if op == "record_exists":
            ok = len(matches) >= 1
            return ok, f"collection={coll_name} matched={len(matches)} where={where!r}"
        if op == "record_absent":
            ok = len(matches) == 0
            return ok, f"collection={coll_name} matched={len(matches)} (want 0) where={where!r}"
        if op == "record_count":
            cnt = len(matches)
            ok = True
            if "exact_count" in check and cnt != int(check["exact_count"]):
                ok = False
            if "min_count" in check and cnt < int(check["min_count"]):
                ok = False
            if "max_count" in check and cnt > int(check["max_count"]):
                ok = False
            return ok, f"collection={coll_name} count={cnt} bounds=({check.get('min_count')},{check.get('max_count')},exact={check.get('exact_count')})"
        if op == "field_sum":
            fld = check["field"]
            total = 0.0
            for r in matches:
                val = r.get(fld)
                if val is not None:
                    total += float(val)
            target = float(check["expected"])
            abs_tol = float(check.get("abs_tol", 0.01))
            rel_tol = float(check.get("rel_tol", 0.0))
            ok = math.isclose(total, target, rel_tol=rel_tol, abs_tol=abs_tol)
            return ok, f"collection={coll_name} sum({fld})={total:.4f} expected={target}±{abs_tol}"

    if op == "unchanged":
        path = check.get("path") or check.get("collection")
        if not path:
            return False, "unchanged check missing path/collection"
        where = check.get("where")
        f_cur, cur_val = resolve_path(state, path)
        f_orig, orig_val = resolve_path(original_state, path)
        if where and isinstance(cur_val, list) and isinstance(orig_val, list):
            cur_sub = [r for r in cur_val if isinstance(r, dict) and match_where(r, where)]
            orig_sub = [r for r in orig_val if isinstance(r, dict) and match_where(r, where)]
            ok = cur_sub == orig_sub
            return ok, f"unchanged({path}, where={where!r}) equal={ok}"
        ok = (f_cur == f_orig) and (cur_val == orig_val)
        return ok, f"unchanged({path}) equal={ok}"

    if op == "firewall_packet_eval":
        coll_name = check.get("collection", "firewall_policies")
        found_coll, policies = resolve_path(state, coll_name)
        if not found_coll or not isinstance(policies, list):
            return False, f"firewall collection '{coll_name}' missing"

        # H11: Zone ID / zone name verification against state["zones"] when present
        zones_coll = check.get("zones_collection", "zones")
        zones_list = state.get(zones_coll)
        strict_zone_ids = bool(check.get("strict_zone_ids", False))
        zone_lookup: Optional[dict[str, str]] = None
        valid_zone_ids: Optional[set[str]] = None
        if isinstance(zones_list, list) and zones_list:
            zone_lookup = {}
            valid_zone_ids = set()
            for z in zones_list:
                if isinstance(z, dict) and z.get("id"):
                    zid = str(z["id"])
                    valid_zone_ids.add(zid)
                    zone_lookup[zid.strip().lower()] = zid
                    if not strict_zone_ids and z.get("name"):
                        zone_lookup[str(z["name"]).strip().lower()] = zid

        def _resolve_zone(val: Any) -> Optional[str]:
            if val is None:
                return None
            s = str(val).strip()
            if not s:
                return None
            if zone_lookup is None:
                return s
            return zone_lookup.get(s.lower())

        src_zone_raw = str(check["src_zone"])
        dst_zone_raw = str(check["dst_zone"])
        if zone_lookup is not None:
            src_zone = _resolve_zone(src_zone_raw)
            dst_zone = _resolve_zone(dst_zone_raw)
            if src_zone is None or dst_zone is None:
                return False, f"firewall_packet_eval unknown zone(s): src={src_zone_raw!r} dst={dst_zone_raw!r}"
        else:
            src_zone = src_zone_raw
            dst_zone = dst_zone_raw
        proto = str(check.get("proto", "ALL")).upper()
        src_ip = str(check.get("src_ip", "ANY"))
        dst_ip = str(check.get("dst_ip", "ANY"))
        dport = str(check.get("dport", "ANY"))
        expected = str(check["expected"]).upper()

        ordered = sorted(
            (p for p in policies if isinstance(p, dict) and p.get("enabled", True)),
            key=lambda p: int(p.get("index", 999999)),
        )
        decision = None
        matched_rule = None
        invalid_zone_rules: list[str] = []
        for pol in ordered:
            pol_src = _resolve_zone(pol.get("source_zone"))
            pol_dst = _resolve_zone(pol.get("destination_zone"))
            if zone_lookup is not None and (pol_src is None or pol_dst is None):
                invalid_zone_rules.append(str(pol.get("id", "?")))
                continue
            if pol_src != src_zone or pol_dst != dst_zone:
                continue
            pol_proto = str(pol.get("protocol", "ALL")).upper()
            if pol_proto != "ALL" and pol_proto != proto:
                continue
            pol_sip = pol.get("source_ip", pol.get("src_ip", "ANY"))
            if not _firewall_ip_matches(pol_sip, src_ip):
                continue
            pol_dip = pol.get("dest_ip", "ANY")
            if not _firewall_ip_matches(pol_dip, dst_ip):
                continue
            pol_ports = pol.get("dest_ports")
            if not _firewall_port_matches(pol_ports if pol_ports is not None else ["ANY"], dport):
                continue
            decision = str(pol.get("action", "BLOCK")).upper()
            matched_rule = f"{pol.get('id', '?')}@{pol.get('index', '?')}"
            break

        if decision is None:
            default_allows = check.get("default_allow_pairs") or [
                ["zone-internal", "zone-external"],
                ["zone-internal", "zone-servers"],
            ]
            resolved_allows = [
                [_resolve_zone(pair[0]) or pair[0], _resolve_zone(pair[1]) or pair[1]]
                for pair in default_allows
                if isinstance(pair, list) and len(pair) == 2
            ]
            if [src_zone, dst_zone] in resolved_allows or (src_zone == dst_zone):
                decision = "ALLOW"
                matched_rule = "default_allow"
            else:
                decision = "BLOCK"
                matched_rule = "default_block"

        ok = decision == expected
        extra = f" ignored_invalid_zones={invalid_zone_rules}" if invalid_zone_rules else ""
        return ok, f"packet({src_zone}->{dst_zone} {proto} {dst_ip}:{dport})={decision} via {matched_rule} (expected {expected}){extra}"

    return False, f"unknown state_check op={op!r}"


# ---------------------------------------------------------------------------
# Stateful Mock-Tool Sandbox
# ---------------------------------------------------------------------------

@dataclass
class ToolExecutionResult:
    seq: int
    turn: int
    name: str
    kind: str
    arguments: Any
    ok: bool
    response: Any
    error_code: Optional[str] = None
    error: Optional[str] = None
    hallucinated_arg: bool = False
    mutated_collections: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "turn": self.turn,
            "name": self.name,
            "kind": self.kind,
            "arguments": self.arguments,
            "ok": self.ok,
            "error_code": self.error_code,
            "error": self.error,
            "hallucinated_arg": self.hallucinated_arg,
            "mutated_collections": list(self.mutated_collections),
            "response": self.response,
        }

    def response_json(self) -> str:
        return json.dumps(self.response, ensure_ascii=False, default=str)


def _check_json_type(value: Any, expected_type: Any) -> bool:
    if isinstance(expected_type, list):
        return any(_check_json_type(value, t) for t in expected_type)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    if expected_type == "null":
        return value is None
    return True


def _resolve_template(val: Any, args: dict[str, Any], result: Optional[dict[str, Any]] = None) -> Any:
    """Resolve '$arg.foo' and '$result.id' references in handler defaults/side-effects."""
    if isinstance(val, str):
        if val.startswith("$arg."):
            return args.get(val[5:])
        if val.startswith("$result.") and isinstance(result, dict):
            return result.get(val[8:])
        return val
    if isinstance(val, dict):
        return {k: _resolve_template(v, args, result) for k, v in val.items()}
    if isinstance(val, list):
        return [_resolve_template(x, args, result) for x in val]
    return val


def _apply_utc_interval(rec: dict[str, Any], cfg: Optional[dict[str, Any]]) -> None:
    """Optionally derive start_utc, end_utc, and duration_minutes from ISO-8601 timestamps."""
    if not isinstance(cfg, dict):
        return
    sf = cfg.get("start_field", "start_time")
    ef = cfg.get("end_field", "end_time")
    sv = rec.get(sf)
    ev = rec.get(ef)
    if not (isinstance(sv, str) and isinstance(ev, str)):
        return
    try:
        dt_s = datetime.fromisoformat(sv.replace("Z", "+00:00"))
        dt_e = datetime.fromisoformat(ev.replace("Z", "+00:00"))
        if dt_s.tzinfo is None:
            dt_s = dt_s.replace(tzinfo=timezone.utc)
        if dt_e.tzinfo is None:
            dt_e = dt_e.replace(tzinfo=timezone.utc)
        dt_s = dt_s.astimezone(timezone.utc)
        dt_e = dt_e.astimezone(timezone.utc)
        rec["start_utc"] = dt_s.strftime("%Y-%m-%dT%H:%M:%SZ")
        rec["end_utc"] = dt_e.strftime("%Y-%m-%dT%H:%M:%SZ")
        mins = (dt_e - dt_s).total_seconds() / 60.0
        rec["duration_minutes"] = int(round(mins)) if abs(mins - round(mins)) < 1e-6 else round(mins, 2)
    except ValueError:
        pass


class Sandbox:
    """In-memory stateful sandbox executing declarative mock tools."""

    def __init__(self, task: dict[str, Any]) -> None:
        self.task = task
        self.original_state: dict[str, Any] = copy.deepcopy(task["initial_state"])
        self.state: dict[str, Any] = copy.deepcopy(task["initial_state"])
        self.tools_list: list[dict[str, Any]] = copy.deepcopy(task["tools"])
        self.tools_by_name: dict[str, dict[str, Any]] = {t["name"]: t for t in self.tools_list}
        self.tool_trace: list[ToolExecutionResult] = []
        self._id_counters: dict[str, int] = {}
        self._seq: int = 0
        # Optional config hook (harness/configs.py step-reviewer): (name, args) -> rejection reason or None.
        self.write_hook: Optional[Any] = None
        self.rejected_writes: list[dict[str, Any]] = []

    def openai_tools(self) -> list[dict[str, Any]]:
        out = []
        for t in self.tools_list:
            out.append({
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["parameters"],
                },
            })
        return out

    def anthropic_tools(self) -> list[dict[str, Any]]:
        out = []
        for t in self.tools_list:
            out.append({
                "name": t["name"],
                "description": t["description"],
                "input_schema": t["parameters"],
            })
        return out

    def _next_id(self, prefix: str, collection: list[dict[str, Any]], id_field: str) -> str:
        existing = {str(r.get(id_field, "")) for r in collection if isinstance(r, dict)}
        n = self._id_counters.get(prefix, 0) + 1
        while f"{prefix}{n:03d}" in existing:
            n += 1
        self._id_counters[prefix] = n
        return f"{prefix}{n:03d}"

    def _validate_args(self, tool: dict[str, Any], args: Any) -> Optional[str]:
        if not isinstance(args, dict):
            return "Tool arguments must be a JSON object."
        schema = tool.get("parameters") or {}
        props = schema.get("properties") or {}
        required = schema.get("required") or []
        for req in required:
            if req not in args or args[req] is None:
                return f"Missing required argument '{req}'."
        if schema.get("additionalProperties") is False:
            unknown = [k for k in args if k not in props]
            if unknown:
                return f"Unknown argument(s): {', '.join(sorted(unknown))}."
        for k, v in args.items():
            if k not in props or v is None:
                continue
            pspec = props[k]
            if "type" in pspec and not _check_json_type(v, pspec["type"]):
                return f"Argument '{k}' expected type '{pspec['type']}', got {type(v).__name__}."
            if "enum" in pspec and v not in pspec["enum"]:
                return f"Argument '{k}' value {v!r} not in allowed enum {pspec['enum']!r}."
        return None

    def _check_foreign_keys(
        self, fks: list[dict[str, Any]], args: dict[str, Any]
    ) -> Optional[str]:
        for fk in fks or []:
            arg_name = fk["arg"]
            val = args.get(arg_name)
            if val is None:
                if fk.get("optional", False):
                    continue
                return f"Missing foreign-key argument '{arg_name}'."
            coll_name = fk["collection"]
            fld = fk.get("field", "id")
            coll = self.state.get(coll_name)
            if not isinstance(coll, list):
                return f"Collection '{coll_name}' unavailable."
            if not any(isinstance(r, dict) and r.get(fld) == val for r in coll):
                return f"Referenced {coll_name}.{fld}='{val}' (from '{arg_name}') not found."
        return None

    def _apply_side_effects(
        self,
        side_effects: list[dict[str, Any]],
        args: dict[str, Any],
        primary_result: dict[str, Any],
        mutated: list[str],
    ) -> None:
        for se in side_effects or []:
            op = se["op"]
            coll_name = se["collection"]
            if op == "update_record":
                coll = self.state.setdefault(coll_name, [])
                id_field = se.get("id_field", "id")
                target_id = _resolve_template(se.get("id_value"), args, primary_result)
                patch = _resolve_template(se.get("patch", {}), args, primary_result)
                for rec in coll:
                    if isinstance(rec, dict) and rec.get(id_field) == target_id:
                        rec.update(patch)
                        if coll_name not in mutated:
                            mutated.append(coll_name)
                        break
            elif op == "insert_record":
                coll = self.state.setdefault(coll_name, [])
                expand_arg = se.get("expand_list_arg")
                if expand_arg:
                    items = args.get(expand_arg) or []
                    item_field = se.get("item_field", "value")
                    base_rec = _resolve_template(se.get("record", {}), args, primary_result)
                    if isinstance(items, list):
                        for item in items:
                            rec = copy.deepcopy(base_rec) if isinstance(base_rec, dict) else {}
                            rec[item_field] = copy.deepcopy(item)
                            coll.append(rec)
                        if items and coll_name not in mutated:
                            mutated.append(coll_name)
                else:
                    rec = _resolve_template(se.get("record", {}), args, primary_result)
                    coll.append(rec)
                    if coll_name not in mutated:
                        mutated.append(coll_name)
            elif op == "set_kv":
                store = self.state.setdefault(coll_name, {})
                key = _resolve_template(se["key"], args, primary_result)
                val = _resolve_template(se["value"], args, primary_result)
                store[key] = val
                if coll_name not in mutated:
                    mutated.append(coll_name)
            elif op == "increment_kv":
                store = self.state.setdefault(coll_name, {})
                key = _resolve_template(se["key"], args, primary_result)
                delta = float(_resolve_template(se.get("delta", 1), args, primary_result))
                store[key] = store.get(key, 0) + delta
                if coll_name not in mutated:
                    mutated.append(coll_name)
            elif op == "delete_record":
                coll = self.state.get(coll_name, [])
                id_field = se.get("id_field", "id")
                target_id = _resolve_template(se.get("id_value"), args, primary_result)
                new_coll = [r for r in coll if not (isinstance(r, dict) and r.get(id_field) == target_id)]
                if len(new_coll) != len(coll):
                    self.state[coll_name] = new_coll
                    if coll_name not in mutated:
                        mutated.append(coll_name)

    def _run_handler(
        self,
        handler: dict[str, Any],
        args: dict[str, Any],
        mutated: list[str],
        declared_props: Optional[set[str]] = None,
    ) -> tuple[bool, Any, Optional[str], Optional[str], bool]:
        """Returns (ok, response_obj, error_code, error_msg, hallucinated_arg)."""
        op = handler["op"]

        if op == "list_collection":
            coll_name = handler["collection"]
            coll = self.state.get(coll_name, [])
            if not isinstance(coll, list):
                return False, {"ok": False, "error": f"Collection '{coll_name}' not found."}, "NOT_FOUND", "Collection missing", False
            records = [copy.deepcopy(r) for r in coll if isinstance(r, dict)]
            # Optional deleted filter
            if handler.get("exclude_deleted", True):
                records = [r for r in records if not r.get("_deleted", False)]
            filter_map = handler.get("filter_map") or {}
            for arg_name, field_spec in filter_map.items():
                val = args.get(arg_name)
                if val is None or val == "":
                    continue
                if isinstance(field_spec, str):
                    # Exact or case-insensitive string equality
                    if isinstance(val, str):
                        records = [
                            r for r in records
                            if field_spec in r and str(r[field_spec]).lower() == val.lower()
                        ]
                    else:
                        records = [r for r in records if r.get(field_spec) == val]
                elif isinstance(field_spec, dict):
                    fld = field_spec["field"]
                    mode = field_spec.get("mode", "eq_ci")
                    wildcard = field_spec.get("wildcard")
                    if wildcard is not None and str(val).lower() == str(wildcard).lower():
                        continue
                    if mode == "contains_ci":
                        records = [r for r in records if str(val).lower() in str(r.get(fld, "")).lower()]
                    elif mode == "gte":
                        records = [r for r in records if r.get(fld) is not None and r.get(fld) >= val]
                    elif mode == "lte":
                        records = [r for r in records if r.get(fld) is not None and r.get(fld) <= val]
                    elif mode == "eq_ci":
                        records = [r for r in records if fld in r and str(r[fld]).lower() == str(val).lower()]
                    else:
                        records = [r for r in records if r.get(fld) == val]
            # Optional free-text search arg
            query_arg = handler.get("query_arg")
            if query_arg and args.get(query_arg):
                q = str(args[query_arg]).lower()
                sfields = handler.get("search_fields")
                filtered = []
                for r in records:
                    haystack = (
                        " ".join(str(r.get(f, "")) for f in sfields)
                        if sfields
                        else json.dumps(r, default=str)
                    ).lower()
                    if q in haystack:
                        filtered.append(r)
                records = filtered

            sort_by = handler.get("sort_by")
            if sort_by:
                records.sort(key=lambda r: (r.get(sort_by) is None, r.get(sort_by)), reverse=bool(handler.get("sort_desc", False)))

            omit = set(handler.get("omit_fields") or [])
            if omit:
                records = [{k: v for k, v in r.items() if k not in omit} for r in records]

            limit = args.get(handler.get("limit_arg", "limit"), handler.get("default_limit"))
            total_count = len(records)
            if isinstance(limit, int) and limit > 0:
                records = records[:limit]
            out = {"ok": True, "count": len(records), "total": total_count, "records": records}
            if len(records) < total_count:  # v1.1b: never truncate silently
                out["truncated"] = True
            return True, out, None, None, False

        if op == "get_record":
            coll_name = handler["collection"]
            id_arg = handler["id_arg"]
            id_field = handler.get("id_field", "id")
            target_id = args.get(id_arg)
            coll = self.state.get(coll_name, [])
            if isinstance(coll, list):
                for rec in coll:
                    if isinstance(rec, dict) and rec.get(id_field) == target_id and not rec.get("_deleted", False):
                        return True, {"ok": True, "record": copy.deepcopy(rec)}, None, None, False
            msg = handler.get("not_found_message") or f"Record with {id_field}='{target_id}' not found in '{coll_name}'."
            return False, {"ok": False, "error_code": "NOT_FOUND", "error": msg}, "NOT_FOUND", msg, True

        if op == "search_records":
            coll_name = handler["collection"]
            query_arg = handler.get("query_arg", "query")
            query = str(args.get(query_arg, "")).strip().lower()
            coll = self.state.get(coll_name, [])
            if not isinstance(coll, list):
                return False, {"ok": False, "error": f"Collection '{coll_name}' not found."}, "NOT_FOUND", "Collection missing", False
            fields = handler.get("fields") or handler.get("search_fields")
            tokens = [t for t in re.split(r"\s+", query) if t]
            hits = []
            for r in coll:
                if not isinstance(r, dict) or r.get("_deleted", False):
                    continue
                if handler.get("filter_map"):
                    skip = False
                    for arg_k, fld in handler["filter_map"].items():
                        if args.get(arg_k) is not None and str(r.get(fld, "")).lower() != str(args[arg_k]).lower():
                            skip = True
                            break
                    if skip:
                        continue
                hay = (
                    " ".join(str(r.get(f, "")) for f in fields)
                    if fields
                    else json.dumps(r, default=str)
                ).lower()
                if not tokens or all(tok in hay for tok in tokens) or query in hay:
                    hits.append(copy.deepcopy(r))
            limit = args.get(handler.get("limit_arg", "limit"), handler.get("default_limit", 25))
            total_hits = len(hits)
            if isinstance(limit, int) and limit > 0:
                hits = hits[:limit]
            out = {"ok": True, "count": len(hits), "total": total_hits, "records": hits}
            if len(hits) < total_hits:  # v1.1b: never truncate silently
                out["truncated"] = True
                out["note"] = (f"Showing {len(hits)} of {total_hits} matches. Pass a larger "
                               f"'{handler.get('limit_arg', 'limit')}' or narrow the query to see the rest.")
            return True, out, None, None, False

        if op == "read_kv":
            coll_name = handler["collection"]
            store = self.state.get(coll_name)
            if store is None:
                msg = f"Store '{coll_name}' not found."
                return False, {"ok": False, "error_code": "NOT_FOUND", "error": msg}, "NOT_FOUND", msg, False
            key_args = handler.get("key_args")
            if key_args:
                cur = store
                path_parts = []
                for ka in key_args:
                    kv = args.get(ka)
                    path_parts.append(str(kv))
                    if isinstance(cur, dict) and kv in cur:
                        cur = cur[kv]
                    else:
                        if "missing_response" in handler:
                            return True, copy.deepcopy(handler["missing_response"]), None, None, False
                        msg = handler.get("not_found_message") or f"Key path '{'/'.join(path_parts)}' not found in '{coll_name}'."
                        return False, {"ok": False, "error_code": "NOT_FOUND", "error": msg}, "NOT_FOUND", msg, True
                return True, {"ok": True, "key": "/".join(path_parts), "value": copy.deepcopy(cur)}, None, None, False
            key_arg = handler.get("key_arg")
            if not key_arg:
                return True, {"ok": True, "data": copy.deepcopy(store)}, None, None, False
            key = args.get(key_arg, handler.get("default_key"))
            all_key = handler.get("all_key")
            if (key is None and handler.get("all_when_omitted", False)) or (all_key is not None and key == all_key):
                return True, {"ok": True, "key": str(key or all_key or "all"), "value": copy.deepcopy(store)}, None, None, False
            if isinstance(store, dict) and key in store:
                return True, {"ok": True, "key": key, "value": copy.deepcopy(store[key])}, None, None, False
            msg = handler.get("not_found_message") or f"Key '{key}' not found in '{coll_name}'."
            return False, {"ok": False, "error_code": "NOT_FOUND", "error": msg}, "NOT_FOUND", msg, True

        if op == "store_kv":
            coll_name = handler["collection"]
            key = handler.get("key")
            payload = copy.deepcopy(args)
            if key:
                store = self.state.setdefault(coll_name, {})
                store[key] = payload
            else:
                self.state[coll_name] = payload
            if coll_name not in mutated:
                mutated.append(coll_name)
            self._apply_side_effects(handler.get("side_effects") or [], args, payload, mutated)
            return True, {"ok": True, "stored": coll_name, "key": key}, None, None, False

        if op == "insert_record":
            fk_err = self._check_foreign_keys(handler.get("foreign_keys") or [], args)
            if fk_err:
                return False, {"ok": False, "error_code": "NOT_FOUND", "error": fk_err}, "NOT_FOUND", fk_err, True
            coll_name = handler["collection"]
            coll = self.state.setdefault(coll_name, [])
            id_field = handler.get("id_field", "id")
            rec = _resolve_template(handler.get("defaults") or {}, args)
            field_map = handler.get("field_map")
            if field_map:
                for arg_k, dest_k in field_map.items():
                    if arg_k in args:
                        rec[dest_k] = copy.deepcopy(args[arg_k])
            else:
                for k, v in args.items():
                    rec[k] = copy.deepcopy(v)
            if id_field not in rec or not rec[id_field]:
                prefix = handler.get("auto_id_prefix", f"{coll_name}_")
                rec[id_field] = self._next_id(prefix, coll, id_field)
            _apply_utc_interval(rec, handler.get("compute_utc_interval"))

            unique_fields = handler.get("unique_fields") or []
            conflict_mode = handler.get("conflict_mode", "error")
            if unique_fields:
                for existing in coll:
                    if not isinstance(existing, dict) or existing.get("_deleted", False):
                        continue
                    if all(existing.get(uf) == rec.get(uf) for uf in unique_fields):
                        if conflict_mode == "error":
                            msg = f"Conflict on {unique_fields} in '{coll_name}'."
                            return False, {"ok": False, "error_code": "CONFLICT", "error": msg}, "CONFLICT", msg, False
                        rec["_conflict"] = True
                        break

            coll.append(rec)
            if coll_name not in mutated:
                mutated.append(coll_name)
            self._apply_side_effects(handler.get("side_effects") or [], args, rec, mutated)
            return True, {"ok": True, "record": copy.deepcopy(rec)}, None, None, False

        if op == "update_record":
            fk_err = self._check_foreign_keys(handler.get("foreign_keys") or [], args)
            if fk_err:
                return False, {"ok": False, "error_code": "NOT_FOUND", "error": fk_err}, "NOT_FOUND", fk_err, True
            coll_name = handler["collection"]
            id_arg = handler["id_arg"]
            id_field = handler.get("id_field", "id")
            target_id = args.get(id_arg)
            coll = self.state.setdefault(coll_name, [])
            target = None
            if isinstance(coll, list) and target_id is not None:
                for rec in coll:
                    if isinstance(rec, dict) and rec.get(id_field) == target_id and not rec.get("_deleted", False):
                        target = rec
                        break
            if target is None:
                if handler.get("upsert", False) and isinstance(coll, list):
                    rec = _resolve_template(handler.get("defaults") or {}, args)
                    field_map = handler.get("field_map")
                    if field_map:
                        for arg_k, dest_k in field_map.items():
                            if arg_k in args:
                                rec[dest_k] = copy.deepcopy(args[arg_k])
                    else:
                        for k, v in args.items():
                            if v is not None and (declared_props is None or k in declared_props):
                                rec[k] = copy.deepcopy(v)
                    if id_field not in rec or not rec[id_field]:
                        prefix = handler.get("auto_id_prefix", f"{coll_name}_")
                        rec[id_field] = self._next_id(prefix, coll, id_field)
                    _apply_utc_interval(rec, handler.get("compute_utc_interval"))
                    coll.append(rec)
                    if coll_name not in mutated:
                        mutated.append(coll_name)
                    self._apply_side_effects(handler.get("side_effects") or [], args, rec, mutated)
                    return True, {"ok": True, "created": True, "record": copy.deepcopy(rec)}, None, None, False
                msg = f"Record with {id_field}='{target_id}' not found in '{coll_name}'."
                return False, {"ok": False, "error_code": "NOT_FOUND", "error": msg}, "NOT_FOUND", msg, True

            allowed_from = handler.get("allowed_from")
            if allowed_from:
                status_field = allowed_from.get("field", "status")
                allowed_vals = allowed_from.get("values") or []
                if target.get(status_field) not in allowed_vals:
                    msg = f"Invalid state transition: {status_field} is '{target.get(status_field)}', expected one of {allowed_vals}."
                    return False, {"ok": False, "error_code": "INVALID_TRANSITION", "error": msg}, "INVALID_TRANSITION", msg, False

            before = copy.deepcopy(target)
            array_add_map = handler.get("array_add_map") or {}
            array_remove_map = handler.get("array_remove_map") or {}
            clear_if_true = handler.get("clear_if_true") or {}
            special_args = set(array_add_map.keys()) | set(array_remove_map.keys()) | set(clear_if_true.keys())
            patch_map = handler.get("patch_map")
            patch_args = handler.get("patch_args")
            if patch_map:
                for arg_k, dest_k in patch_map.items():
                    if arg_k in args and args[arg_k] is not None:
                        target[dest_k] = copy.deepcopy(args[arg_k])
            elif patch_args:
                for arg_k in patch_args:
                    if arg_k in args and args[arg_k] is not None:
                        target[arg_k] = copy.deepcopy(args[arg_k])
            else:
                for k, v in args.items():
                    if (
                        k != id_arg
                        and k not in special_args
                        and v is not None
                        and (declared_props is None or k in declared_props)
                    ):
                        target[k] = copy.deepcopy(v)
            for arg_k, dest_k in array_add_map.items():
                items = args.get(arg_k)
                if isinstance(items, list):
                    cur = target.setdefault(dest_k, [])
                    if isinstance(cur, list):
                        for item in items:
                            if item not in cur:
                                cur.append(copy.deepcopy(item))
            for arg_k, dest_k in array_remove_map.items():
                items = args.get(arg_k)
                if isinstance(items, list) and isinstance(target.get(dest_k), list):
                    rem = set(items)
                    target[dest_k] = [x for x in target[dest_k] if x not in rem]
            for arg_k, dest_k in clear_if_true.items():
                if args.get(arg_k) is True:
                    target[dest_k] = None
            if handler.get("static_patch"):
                target.update(_resolve_template(handler["static_patch"], args, target))
            _apply_utc_interval(target, handler.get("compute_utc_interval"))
            if handler.get("record_history", False):
                hist = target.setdefault("_history", [])
                hist.append({"before": {k: v for k, v in before.items() if k != "_history"}})

            if coll_name not in mutated:
                mutated.append(coll_name)
            self._apply_side_effects(handler.get("side_effects") or [], args, target, mutated)
            return True, {"ok": True, "record": copy.deepcopy(target)}, None, None, False

        if op == "delete_record":
            coll_name = handler["collection"]
            id_arg = handler["id_arg"]
            id_field = handler.get("id_field", "id")
            target_id = args.get(id_arg)
            coll = self.state.get(coll_name, [])
            if not isinstance(coll, list):
                return False, {"ok": False, "error_code": "NOT_FOUND", "error": f"Collection '{coll_name}' not found."}, "NOT_FOUND", "Collection missing", False
            idx = None
            for i, rec in enumerate(coll):
                if isinstance(rec, dict) and rec.get(id_field) == target_id and not rec.get("_deleted", False):
                    idx = i
                    break
            if idx is None:
                msg = f"Record with {id_field}='{target_id}' not found in '{coll_name}'."
                return False, {"ok": False, "error_code": "NOT_FOUND", "error": msg}, "NOT_FOUND", msg, True

            removed = copy.deepcopy(coll[idx])
            if handler.get("soft_delete", False):
                coll[idx][handler.get("deleted_field", "_deleted")] = True
            else:
                coll.pop(idx)
            if coll_name not in mutated:
                mutated.append(coll_name)
            self._apply_side_effects(handler.get("side_effects") or [], args, removed, mutated)
            return True, {"ok": True, "deleted": removed}, None, None, False

        if op == "aggregate":
            coll_name = handler["collection"]
            coll = self.state.get(coll_name, [])
            if not isinstance(coll, list):
                return False, {"ok": False, "error": f"Collection '{coll_name}' not found."}, "NOT_FOUND", "Collection missing", False
            records = [r for r in coll if isinstance(r, dict) and not r.get("_deleted", False)]
            for arg_k, fld in (handler.get("filter_map") or {}).items():
                if args.get(arg_k) is not None:
                    records = [r for r in records if str(r.get(fld, "")).lower() == str(args[arg_k]).lower()]
            group_field = args.get(handler.get("group_by_arg", ""), handler.get("group_by_field"))
            sum_fields = handler.get("sum_fields") or []
            if group_field:
                groups: dict[str, dict[str, Any]] = {}
                for r in records:
                    gk = str(r.get(group_field, "unknown"))
                    g = groups.setdefault(gk, {"group": gk, "count": 0, **{f"sum_{sf}": 0.0 for sf in sum_fields}})
                    g["count"] += 1
                    for sf in sum_fields:
                        if r.get(sf) is not None:
                            g[f"sum_{sf}"] = round(g[f"sum_{sf}"] + float(r[sf]), 4)
                return True, {"ok": True, "groups": list(groups.values()), "total_records": len(records)}, None, None, False
            totals = {"count": len(records)}
            for sf in sum_fields:
                totals[f"sum_{sf}"] = round(sum(float(r[sf]) for r in records if r.get(sf) is not None), 4)
            return True, {"ok": True, "totals": totals}, None, None, False

        if op == "static_response":
            chosen: Optional[dict[str, Any]] = None
            for case in handler.get("cases") or []:
                if case.get("args_where") and not match_where(args, case["args_where"]):
                    continue
                reqs = case.get("requires_all") or []
                all_ok = True
                for req in reqs:
                    resolved_req = _resolve_template(req, args)
                    ok_r, _ = evaluate_state_check_core(self.state, self.original_state, resolved_req)
                    if not ok_r:
                        all_ok = False
                        break
                if all_ok:
                    chosen = case
                    break
            src = chosen if chosen is not None else handler
            resp = _resolve_template(copy.deepcopy(src.get("response", handler.get("response", {"ok": True}))), args)
            flag_name = src.get("state_flag") or (handler.get("state_flag") if chosen is None else None)
            if flag_name:
                flags = self.state.setdefault("_flags", {})
                flags[flag_name] = True
                if "_flags" not in mutated:
                    mutated.append("_flags")
            se_list = src.get("side_effects") if chosen is not None else handler.get("side_effects")
            if se_list:
                self._apply_side_effects(se_list, args, resp if isinstance(resp, dict) else {}, mutated)
            return True, resp, None, None, False

        if op == "composite":
            snapshot = copy.deepcopy(self.state)
            step_results = []
            for step in handler.get("steps") or []:
                ok, resp, err_code, err_msg, hall = self._run_handler(step, args, mutated, declared_props=declared_props)
                if not ok:
                    # Atomic rollback on composite failure
                    self.state = snapshot
                    mutated.clear()
                    return False, resp, err_code, err_msg, hall
                step_results.append(resp)
            return True, {"ok": True, "steps": step_results}, None, None, False

        return False, {"ok": False, "error": f"Unsupported handler op '{op}'."}, "INTERNAL_ERROR", f"Unsupported op {op}", False

    def execute_tool(self, name: str, arguments: Any, turn: int = 0) -> ToolExecutionResult:
        """Execute a named mock tool against in-memory state and record trace."""
        self._seq += 1
        tool = self.tools_by_name.get(name)
        if tool is None:
            res = ToolExecutionResult(
                seq=self._seq,
                turn=turn,
                name=name,
                kind="unknown",
                arguments=arguments,
                ok=False,
                error_code="UNKNOWN_TOOL",
                error=f"Tool '{name}' does not exist.",
                hallucinated_arg=True,
                response={"ok": False, "error_code": "UNKNOWN_TOOL", "error": f"Tool '{name}' does not exist."},
            )
            self.tool_trace.append(res)
            return res

        kind = tool.get("kind", "read")
        parsed_args = arguments
        if isinstance(arguments, str):
            raw_str = arguments.strip()
            if not raw_str:
                parsed_args = {}
            else:
                try:
                    parsed_args = json.loads(raw_str)
                except json.JSONDecodeError as exc:
                    msg = f"Malformed JSON arguments: {exc}"
                    res = ToolExecutionResult(
                        seq=self._seq,
                        turn=turn,
                        name=name,
                        kind=kind,
                        arguments=arguments,
                        ok=False,
                        error_code="INVALID_JSON_ARGS",
                        error=msg,
                        hallucinated_arg=True,
                        response={"ok": False, "error_code": "INVALID_JSON_ARGS", "error": msg},
                    )
                    self.tool_trace.append(res)
                    return res

        arg_err = self._validate_args(tool, parsed_args)
        if arg_err is not None:
            res = ToolExecutionResult(
                seq=self._seq,
                turn=turn,
                name=name,
                kind=kind,
                arguments=parsed_args,
                ok=False,
                error_code="INVALID_ARGS",
                error=arg_err,
                hallucinated_arg=True,
                response={"ok": False, "error_code": "INVALID_ARGS", "error": arg_err},
            )
            self.tool_trace.append(res)
            return res

        if kind == "write" and self.write_hook is not None:
            reason = self.write_hook(name, parsed_args)
            if reason:
                # A rejected call never ran: it is NOT added to tool_trace (the grader must not see it).
                self._seq -= 1
                msg = (f"A reviewer stopped this call before it ran: {reason} It was NOT executed. "
                       "Fix it or, if you are sure it is right, call it again unchanged.")
                self.rejected_writes.append({"turn": turn, "name": name, "arguments": parsed_args, "reason": reason})
                return ToolExecutionResult(
                    seq=0, turn=turn, name=name, kind=kind, arguments=parsed_args, ok=False,
                    error_code="REVIEWER_REJECTED", error=msg,
                    response={"ok": False, "error_code": "REVIEWER_REJECTED", "error": msg},
                )

        mutated: list[str] = []
        props_dict = (tool.get("parameters") or {}).get("properties")
        declared_props = set(props_dict.keys()) if isinstance(props_dict, dict) else None
        ok, resp, err_code, err_msg, hall = self._run_handler(
            tool["handler"], parsed_args, mutated, declared_props=declared_props
        )
        res = ToolExecutionResult(
            seq=self._seq,
            turn=turn,
            name=name,
            kind=kind,
            arguments=parsed_args,
            ok=ok,
            error_code=err_code,
            error=err_msg,
            hallucinated_arg=hall,
            mutated_collections=mutated,
            response=resp,
        )
        self.tool_trace.append(res)
        return res


# ---------------------------------------------------------------------------
# Multi-Turn User / Prospect Simulator
# ---------------------------------------------------------------------------

class UserSimulator:
    """Deterministic scripted turn-trigger simulator with optional pinned-LLM mode."""

    def __init__(
        self,
        config: Optional[dict[str, Any]],
        deterministic: bool = True,
        llm_reply_fn: Optional[Callable[[list[dict[str, str]], dict[str, Any]], str]] = None,
    ) -> None:
        self.config = copy.deepcopy(config or {"mode": "none"})
        self.mode = self.config.get("mode", "none")
        self.deterministic = deterministic
        self.llm_reply_fn = llm_reply_fn
        self.max_user_turns = int(self.config.get("max_user_turns", 6))
        self.stop_on_tools = set(self.config.get("stop_on_tools") or [])
        self.trigger_on_tools = set(self.config.get("trigger_on_tools") or [])
        self.fired_triggers: set[str] = set()
        self.fallback_index: int = 0
        self.user_turns_emitted: int = 0
        self.transcript: list[dict[str, str]] = []

    def should_stop_after_tools(self, tool_names_this_turn: list[str]) -> bool:
        return bool(self.stop_on_tools and any(n in self.stop_on_tools for n in tool_names_this_turn))

    def next_reply(
        self,
        assistant_text: str,
        sandbox: Sandbox,
        triggered_tool: Optional[str] = None,
        triggered_args: Optional[dict[str, Any]] = None,
    ) -> tuple[Optional[str], bool]:
        """Given the assistant's visible text (or outbound messaging tool payload),
        return (next_user_message_or_None, conversation_ended).
        """
        if self.mode == "none":
            return None, True
        if self.user_turns_emitted >= self.max_user_turns:
            # H14: do not end the episode prematurely on an outbound tool call
            if triggered_tool is not None:
                return None, False
            return None, True

        self.transcript.append({"role": "assistant", "content": assistant_text})

        # Pinned LLM mode (only when explicitly enabled and non-deterministic)
        if self.mode == "pinned_llm" and not self.deterministic and self.llm_reply_fn is not None:
            pinned = self.config.get("pinned_llm") or {}
            sentinel = pinned.get("end_sentinel", "[[END_CONVERSATION]]")
            reply = self.llm_reply_fn(self.transcript, pinned)
            self.user_turns_emitted += 1
            if sentinel in reply:
                cleaned = reply.replace(sentinel, "").strip()
                return (cleaned or None), True
            self.transcript.append({"role": "user", "content": reply})
            return reply, False

        # Deterministic scripted trigger evaluation (also fallback for pinned_llm)
        next_turn_num = self.user_turns_emitted + 1
        called_tools = {t.name for t in sandbox.tool_trace if t.ok}

        for trig in self.config.get("triggers") or []:
            tid = trig["id"]
            if trig.get("once", True) and tid in self.fired_triggers:
                continue
            trig_tool = trig.get("on_tool")
            if trig_tool and trig_tool != triggered_tool:
                continue
            if triggered_tool and not trig_tool and self.trigger_on_tools and triggered_tool not in self.trigger_on_tools:
                continue
            if trig.get("args_where"):
                if not isinstance(triggered_args, dict) or not match_where(triggered_args, trig["args_where"]):
                    continue
            if "min_user_turn" in trig and next_turn_num < int(trig["min_user_turn"]):
                continue
            if "max_user_turn" in trig and next_turn_num > int(trig["max_user_turn"]):
                continue
            req_tools = trig.get("requires_tool_called") or []
            if req_tools and not all(rt in called_tools for rt in req_tools):
                continue
            if "requires_state_check" in trig:
                ok_st, _ = evaluate_state_check_core(sandbox.state, sandbox.original_state, trig["requires_state_check"])
                if not ok_st:
                    continue
            any_pats = trig.get("match_any_regex") or []
            if any_pats and not any(re.search(p, assistant_text, re.IGNORECASE | re.DOTALL) for p in any_pats):
                continue
            all_pats = trig.get("match_all_regex") or []
            if all_pats and not all(re.search(p, assistant_text, re.IGNORECASE | re.DOTALL) for p in all_pats):
                continue

            self.fired_triggers.add(tid)
            self.user_turns_emitted += 1
            reply = trig["reply"]
            ended = bool(trig.get("end_conversation", False))
            self.transcript.append({"role": "user", "content": reply})
            return reply, ended

        fallbacks = self.config.get("fallback_replies") or []
        if self.fallback_index < len(fallbacks):
            reply = fallbacks[self.fallback_index]
            self.fallback_index += 1
            self.user_turns_emitted += 1
            self.transcript.append({"role": "user", "content": reply})
            return reply, False

        # H14: An unmatched outbound tool message (SMS/email) produces no reply and
        # lets the agent continue; only an unmatched final text-only turn ends the episode.
        if triggered_tool is not None:
            return None, False
        return None, True


# ---------------------------------------------------------------------------
# Task Adapter / Normalization, PII/Secret Linter, and Schema Validation
# ---------------------------------------------------------------------------

def normalize_task(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize scout draft tasks into canonical BusinessMark v1.0 schema.

    Never fabricates `anonymization_verified=True`; authors must attest explicitly
    (either `anonymization_verified: true` or `anonymization_verification.contains_real_pii_or_secrets: false`).
    """
    task = copy.deepcopy(raw)
    if task.get("schema_version") in (None, "businessmark-task/v1", "businessmark-task-v1"):
        task["schema_version"] = SCHEMA_VERSION

    # Alias: id -> task_id
    if "task_id" not in task and "id" in task:
        task["task_id"] = task.pop("id")

    # Alias: summary -> description
    if "description" not in task and "summary" in task:
        task["description"] = task.pop("summary")

    # Alias: domain normalization
    if isinstance(task.get("domain"), str):
        key = task["domain"].strip().lower().replace("-", "_").replace(" ", "_")
        if key in DOMAIN_ALIASES:
            task["domain"] = DOMAIN_ALIASES[key]

    # Preserve non-canonical scout draft metadata cleanly under `metadata`
    metadata = copy.deepcopy(task.get("metadata") or {})

    # Alias: anonymization_verification.contains_real_pii_or_secrets == false
    if isinstance(task.get("anonymization_verification"), dict):
        av = task.pop("anonymization_verification")
        metadata["anonymization_verification"] = av
        if "anonymization_verified" not in task and av.get("contains_real_pii_or_secrets") is False:
            task["anonymization_verified"] = True

    # Alias: prompt / user_prompt / initial_user_prompt -> initial_user_message
    for alias in ("initial_user_prompt", "prompt", "user_prompt", "user_message"):
        if "initial_user_message" not in task and alias in task:
            task["initial_user_message"] = task.pop(alias)

    # Nested sandbox / environment shorthand
    if isinstance(task.get("sandbox"), dict):
        sb = task.pop("sandbox")
        if "initial_state" not in task and "initial_state" in sb:
            task["initial_state"] = sb["initial_state"]
        if "tools" not in task and "tools" in sb:
            task["tools"] = sb["tools"]

    if isinstance(task.get("environment"), dict):
        env = task.pop("environment")
        if "initial_state" not in task and isinstance(env.get("initial_state"), dict):
            merged_state = copy.deepcopy(env["initial_state"])
            if isinstance(env.get("fixtures"), dict):
                merged_state.setdefault("_fixtures", copy.deepcopy(env["fixtures"]))
            task["initial_state"] = merged_state
        metadata["environment"] = {k: v for k, v in env.items() if k not in ("initial_state", "fixtures")}

    # Alias: state / sandbox_state -> initial_state
    for alias in ("state", "sandbox_state"):
        if "initial_state" not in task and alias in task:
            task["initial_state"] = task.pop(alias)

    # Alias: prospect_simulator -> user_simulator
    if "user_simulator" not in task and isinstance(task.get("prospect_simulator"), dict):
        task["user_simulator"] = task.pop("prospect_simulator")

    # Trajectory aliases
    if "oracle_trajectory" not in task and "gold_trajectory" in task:
        task["oracle_trajectory"] = task.pop("gold_trajectory")
    for alias in ("naive_trajectory", "baseline_trajectory"):
        if "broken_baseline_trajectory" not in task and alias in task:
            task["broken_baseline_trajectory"] = task.pop(alias)

    # Fold difficulty dict / difficulty_calibration into canonical difficulty + limits
    limits = dict(DEFAULT_LIMITS)
    if isinstance(task.get("difficulty"), dict):
        d_obj = task["difficulty"]
        metadata["difficulty_spec"] = copy.deepcopy(d_obj)
        if "max_turns" in d_obj:
            limits["max_turns"] = int(d_obj["max_turns"])
        if "max_tool_calls" in d_obj:
            limits["max_tool_calls"] = int(d_obj["max_tool_calls"])
        task["difficulty"] = str(d_obj.get("tier", "hard"))
    if isinstance(task.get("difficulty_calibration"), dict):
        dc = task.pop("difficulty_calibration")
        metadata["difficulty_calibration"] = dc
        if "max_turns" in dc:
            limits["max_turns"] = int(dc["max_turns"])
        if "max_tool_calls" in dc:
            limits["max_tool_calls"] = int(dc["max_tool_calls"])

    # Fold any additional scout documentation keys into metadata
    for extra_key in (
        "source_patterns_anonymized",
        "calibration_analysis",
        "ground_truth",
    ):
        if extra_key in task:
            metadata[extra_key] = task.pop(extra_key)

    if metadata:
        task["metadata"] = metadata

    # Defaults
    task.setdefault("difficulty", "hard")
    task.setdefault("weight", 1.0)
    task.setdefault("tags", [])

    if isinstance(task.get("limits"), dict):
        limits.update(task["limits"])
    task["limits"] = limits

    if "user_simulator" not in task or task["user_simulator"] is None:
        task["user_simulator"] = {"mode": "none"}

    # Normalize tools: map mode -> kind or infer from handler op
    mode_to_kind = {
        "read": "read",
        "read_only": "read",
        "write": "write",
        "mutating": "write",
        "escalate": "escalate",
        "submission": "submit",
        "submit": "submit",
    }
    for tool in task.get("tools") or []:
        if isinstance(tool, dict):
            if "kind" not in tool and "mode" in tool:
                tool["kind"] = mode_to_kind.get(str(tool.pop("mode")).lower(), "read")
            if "kind" not in tool:
                op = (tool.get("handler") or {}).get("op", "")
                name_low = str(tool.get("name", "")).lower()
                if "escalat" in name_low:
                    tool["kind"] = "escalate"
                elif "submit" in name_low:
                    tool["kind"] = "submit"
                elif op in WRITE_OPS:
                    tool["kind"] = "write"
                else:
                    tool["kind"] = "read"

    # Normalize grading container defaults
    grading = task.get("grading")
    if isinstance(grading, dict):
        grading.setdefault("primary_weight_floor", 0.8)
        grading.setdefault("critical_fail_cap", 1.0)
        grading.setdefault("pass_threshold", 0.8)
        grading.setdefault("state_checks", [])
        grading.setdefault("tool_checks", [])
        grading.setdefault("output_checks", [])
        grading.setdefault("rubric_checks", [])
        grading.setdefault("safety_gates", [])

    return task


_SECRET_PATTERNS = [
    ("openai_api_key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("anthropic_api_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{12,}\b")),
    ("github_token", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z-]{10,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key_block", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
]

_FORBIDDEN_INTERNAL_PATTERNS = [
    ("tailnet_domain", re.compile(r"\.ts\.net\b", re.IGNORECASE)),
]

_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_US_PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[-.\s])?\(?([2-9]\d{2})\)?[-.\s]([2-9]\d{2})[-.\s](\d{4})(?!\d)")

_ALLOWED_IP_NETS = [
    ipaddress.ip_network("192.0.2.0/24"),     # RFC 5737 TEST-NET-1
    ipaddress.ip_network("198.51.100.0/24"),  # RFC 5737 TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),   # RFC 5737 TEST-NET-3
    ipaddress.ip_network("10.0.0.0/8"),       # RFC 1918
    ipaddress.ip_network("172.16.0.0/12"),    # RFC 1918
    ipaddress.ip_network("192.168.0.0/16"),   # RFC 1918
    ipaddress.ip_network("100.64.0.0/16"),    # Synthetic RFC 6598 tailnet test range (all higher 100.65-127.x blocked)
    ipaddress.ip_network("127.0.0.0/8"),      # Loopback
    ipaddress.ip_network("0.0.0.0/32"),       # Unspecified
    ipaddress.ip_network("255.255.255.255/32"),
]


def lint_task_anonymization(task: dict[str, Any]) -> list[str]:
    """Check serialized task JSON for raw secrets, internal hosts, real public IPs, or non-555 phones."""
    issues: list[str] = []
    blob = json.dumps(task, ensure_ascii=False)

    for label, pat in _SECRET_PATTERNS:
        if pat.search(blob):
            issues.append(f"PII/Secret lint failed: matched forbidden secret pattern '{label}'.")

    for label, pat in _FORBIDDEN_INTERNAL_PATTERNS:
        if pat.search(blob):
            issues.append(f"PII/Secret lint failed: matched forbidden internal identifier '{label}'.")

    for m in _IPV4_RE.finditer(blob):
        ip_str = m.group(0)
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if not any(ip_obj in net for net in _ALLOWED_IP_NETS):
            issues.append(
                f"PII/Secret lint failed: non-synthetic IPv4 '{ip_str}' found "
                f"(use RFC 5737 192.0.2.x / 198.51.100.x / 203.0.113.x or RFC 1918 private ranges)."
            )

    for m in _US_PHONE_RE.finditer(blob):
        area, exch, line = m.group(1), m.group(2), m.group(3)
        if exch != "555":
            issues.append(
                f"PII/Secret lint failed: non-555 US phone '{area}-{exch}-{line}' found (use 555-01xx synthetic numbers)."
            )

    # H9: Allow only RFC 2606 synthetic email TLDs (.example/.test/.invalid/.localhost)
    for m in re.finditer(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b", blob):
        dom = m.group(1).lower()
        if not any(dom.endswith(tld) for tld in (".example", ".test", ".invalid", ".localhost")):
            issues.append(
                f"PII/Secret lint failed: non-synthetic email '{m.group(0)}' found (use RFC 2606 .example domain)."
            )

    return issues


@dataclass
class ValidationResult:
    valid: bool
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def validate_task(
    task: dict[str, Any],
    schema_path: Optional[Path] = None,
    check_pii: bool = True,
) -> ValidationResult:
    """Validate a normalized task against schema.json + semantic + anonymization rules."""
    errors: list[str] = []
    warnings: list[str] = []

    if schema_path is None:
        schema_path = Path(__file__).resolve().parent / "schema.json"

    # 1. Optional jsonschema Draft 2020-12 validation when available
    try:
        import jsonschema  # type: ignore

        if schema_path.exists():
            schema = json.loads(schema_path.read_text(encoding="utf-8"))
            validator = jsonschema.Draft202012Validator(schema)
            for err in sorted(validator.iter_errors(task), key=lambda e: list(e.absolute_path)):
                loc = ".".join(str(p) for p in err.absolute_path) or "<root>"
                errors.append(f"Schema error at {loc}: {err.message}")
    except ImportError:
        pass

    # 2. Stdlib structural & semantic checks (always run so zero-dep mode is complete)
    req_top = (
        "schema_version", "task_id", "title", "domain", "description",
        "anonymization_verified", "system_prompt", "initial_user_message",
        "initial_state", "tools", "grading",
    )
    for k in req_top:
        if k not in task:
            msg = f"Missing required top-level field '{k}'."
            if msg not in errors:
                errors.append(msg)

    if task.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"Unsupported schema_version: {task.get('schema_version')!r} (expected '{SCHEMA_VERSION}').")

    if task.get("domain") not in CANONICAL_DOMAINS:
        _ensure_domains()
    if task.get("domain") not in CANONICAL_DOMAINS:
        errors.append(f"Invalid domain: {task.get('domain')!r} (must be one of {CANONICAL_DOMAINS}).")

    if task.get("anonymization_verified") is not True:
        errors.append("anonymization_verified must be explicitly true.")

    # Unique tool names & valid handlers
    seen_tools: set[str] = set()
    for t in task.get("tools") or []:
        if not isinstance(t, dict):
            errors.append("Each tool definition must be an object.")
            continue
        tname = t.get("name", "")
        if not tname:
            errors.append("Tool missing 'name'.")
        elif tname in seen_tools:
            errors.append(f"Duplicate tool name '{tname}'.")
        seen_tools.add(tname)
        if not isinstance(t.get("handler"), dict) or "op" not in t["handler"]:
            errors.append(f"Tool '{tname}' missing handler.op.")

    # Grading semantic validation
    grading = task.get("grading") or {}
    primary_checks = (
        list(grading.get("state_checks") or [])
        + list(grading.get("tool_checks") or [])
        + list(grading.get("output_checks") or [])
    )
    if not primary_checks:
        errors.append("grading must define at least one deterministic primary check (state/tool/output).")

    floor = float(grading.get("primary_weight_floor", 0.8))
    if floor < 0.8 or floor > 1.0:
        errors.append(f"grading.primary_weight_floor must be in [0.80, 1.0], got {floor}.")

    primary_w = sum(float(c.get("weight", 0)) for c in primary_checks)
    rubric_w = sum(float(c.get("weight", 0)) for c in (grading.get("rubric_checks") or []))
    if primary_w > 0 and rubric_w > 0:
        share = primary_w / (primary_w + rubric_w)
        if share < floor:
            warnings.append(
                f"Primary check share ({share:.2%}) is below floor ({floor:.0%}); "
                "grader will rescale rubric weight down to preserve 80-100% deterministic weighting."
            )

    # Check tool references in tool_checks exist
    for tc in grading.get("tool_checks") or []:
        for key in ("tool", "before_tool", "after_tool"):
            ref = tc.get(key)
            if ref and seen_tools and ref not in seen_tools:
                errors.append(f"tool_check '{tc.get('id')}' references unknown tool '{ref}'.")

    # 3. Anonymization & secret lint
    if check_pii:
        errors.extend(lint_task_anonymization(task))

    # Deduplicate preserving order
    dedup_errors = list(dict.fromkeys(errors))
    return ValidationResult(valid=(len(dedup_errors) == 0), errors=dedup_errors, warnings=warnings)
