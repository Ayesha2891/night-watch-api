from __future__ import annotations

import unicodedata
from datetime import datetime
from typing import Any

from features import ALL_FEATURE_NAMES, BUILTIN_FACT_NAMES, compute_fact
from session import SessionState

DECISION_SEVERITY = {
    "APPROVE": 1,
    "HOLD": 2,
    "DECLINE": 3,
}

# One-line switch for multi-rule resolution strategy: "most_severe" or "last_wins"
RESOLVE_STRATEGY = "most_severe"


def _is_json_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and type(val) is not bool


def _same_json_type(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return False
    if type(a) is bool or type(b) is bool:
        return type(a) is bool and type(b) is bool
    if _is_json_number(a) or _is_json_number(b):
        return _is_json_number(a) and _is_json_number(b)
    return type(a) is type(b)


def _type_strict_equal(a: Any, b: Any) -> bool:
    return _same_json_type(a, b) and a == b


def eval_operator(fact_val: Any, op: str, target_val: Any) -> bool:
    if op == "is_missing":
        return fact_val is None

    if fact_val is None:
        return False

    if op == "eq":
        return _same_json_type(fact_val, target_val) and fact_val == target_val

    if op == "neq":
        # Type mismatch returns False even for neq (RL section 1.4)
        return _same_json_type(fact_val, target_val) and fact_val != target_val

    if op in ("gt", "gte", "lt", "lte"):
        if not (_is_json_number(fact_val) and _is_json_number(target_val)):
            return False
        if op == "gt":
            return fact_val > target_val
        if op == "gte":
            return fact_val >= target_val
        if op == "lt":
            return fact_val < target_val
        return fact_val <= target_val

    if op in ("in", "not_in"):
        if not isinstance(target_val, list):
            return False
        matched = any(_type_strict_equal(fact_val, elem) for elem in target_val)
        return matched if op == "in" else not matched

    if op == "contains_any":
        if type(fact_val) is not str or not isinstance(target_val, list):
            return False
        if any(type(elem) is not str for elem in target_val):
            return False
        if len(target_val) == 0:
            return False
        norm_fact = unicodedata.normalize("NFC", fact_val).lower()
        for elem in target_val:
            norm_elem = unicodedata.normalize("NFC", elem).lower()
            if norm_elem in norm_fact:
                return True
        return False

    return False


def eval_condition(node: dict[str, Any], fact_values: dict[str, Any]) -> bool:
    if "all" in node:
        return all(eval_condition(child, fact_values) for child in node["all"])
    if "any" in node:
        return any(eval_condition(child, fact_values) for child in node["any"])
    if "not" in node:
        return not eval_condition(node["not"], fact_values)
    fact_name = node["fact"]
    return eval_operator(fact_values.get(fact_name), node["op"], node.get("value"))


def collect_referenced_facts(node: dict[str, Any], out: list[str]) -> None:
    if "all" in node:
        for child in node["all"]:
            collect_referenced_facts(child, out)
    elif "any" in node:
        for child in node["any"]:
            collect_referenced_facts(child, out)
    elif "not" in node:
        collect_referenced_facts(node["not"], out)
    elif "fact" in node:
        f = node["fact"]
        if f not in out:
            out.append(f)


def resolve(
    matches: list[dict[str, Any]],
    default: dict[str, str],
    strategy: str = RESOLVE_STRATEGY,
) -> tuple[str, list[str], list[str], bool]:
    """Combine matched rules into (decision, reason_codes, matched_rules, freeze_flag)."""
    if not matches:
        return default["decision"], [default["reason"]], [], False

    matched_ids = [r["id"] for r in matches]

    if strategy == "last_wins":
        last = matches[-1]
        decision = last["then"]["decision"]
        reason = last["then"]["reason"]
        freeze = decision == "DECLINE" and bool(last["then"].get("freeze", False))
        return decision, [reason], matched_ids, freeze

    # Default strategy: most severe decision wins (DECLINE > HOLD > APPROVE)
    decision = max((r["then"]["decision"] for r in matches), key=lambda d: DECISION_SEVERITY[d])

    reason_codes: list[str] = []
    seen_reasons: set[str] = set()
    for r in matches:
        rc = r["then"]["reason"]
        if rc == "NONE":
            continue
        if rc not in seen_reasons:
            seen_reasons.add(rc)
            reason_codes.append(rc)
    if not reason_codes:
        reason_codes = ["NONE"]

    freeze = decision == "DECLINE" and any(
        r["then"]["decision"] == "DECLINE" and bool(r["then"].get("freeze", False))
        for r in matches
    )
    return decision, reason_codes, matched_ids, freeze


def evaluate_ruleset(
    session: SessionState, event: dict[str, Any], dt: datetime
) -> tuple[str, list[str], list[str], bool, dict[str, Any]]:
    rs = session.compiled_ruleset
    if rs is None:
        return "APPROVE", ["NONE"], [], False, {}

    enabled_rules = [r for r in rs.get("rules", []) if r.get("enabled", True)]
    enabled_rules.sort(key=lambda r: (r["priority"], r["id"]))

    # Collect all referenced facts across all enabled rules in evaluation order
    ordered_fact_names: list[str] = []
    for r in enabled_rules:
        collect_referenced_facts(r["when"], ordered_fact_names)

    # Compute values for all referenced facts (event.* used internally only, not echoed in output facts)
    all_values: dict[str, Any] = {}
    reported_facts: dict[str, Any] = {}
    known_reported = BUILTIN_FACT_NAMES | ALL_FEATURE_NAMES

    for fname in ordered_fact_names:
        val = compute_fact(session, event, dt, fname)
        all_values[fname] = val
        if fname in known_reported:
            reported_facts[fname] = val

    matches: list[dict[str, Any]] = []
    for r in enabled_rules:
        if eval_condition(r["when"], all_values):
            matches.append(r)
            if r.get("stop", False):
                break

    decision, reason_codes, matched_rules, freeze = resolve(matches, rs["default"])
    return decision, reason_codes, matched_rules, freeze, reported_facts
