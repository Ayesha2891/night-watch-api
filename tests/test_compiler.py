from __future__ import annotations

import os
import time
import pytest
from httpx import ASGITransport, AsyncClient

from app import app, compiler, session_manager
from compiler import CompilationError, RuleCompiler, validate_compiled_rule_body


def test_validate_compiled_rule_body():
    # Unknown fact name is allowed
    valid = {
        "when": {"fact": "unknown.risk_score", "op": "gte", "value": 80},
        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
        "stop": False,
    }
    res = validate_compiled_rule_body(valid)
    assert res["when"]["fact"] == "unknown.risk_score"

    # Depth > 5 rejected
    deep = {"fact": "event.amount", "op": "gt", "value": 1}
    for _ in range(5):
        deep = {"not": deep}
    with pytest.raises(CompilationError):
        validate_compiled_rule_body({"when": deep, "then": {"decision": "APPROVE", "reason": "NONE"}, "stop": False})

    # Bad op value type rejected
    with pytest.raises(CompilationError):
        validate_compiled_rule_body(
            {"when": {"fact": "event.amount", "op": "gte", "value": "500"}, "then": {"decision": "HOLD", "reason": "NONE"}, "stop": False}
        )
    with pytest.raises(CompilationError):
        validate_compiled_rule_body(
            {"when": {"fact": "event.amount", "op": "gte", "value": True}, "then": {"decision": "HOLD", "reason": "NONE"}, "stop": False}
        )


@pytest.mark.asyncio
async def test_compiler_cache_retry_and_422(monkeypatch):
    session_manager.sessions.clear()
    monkeypatch.setenv("LLM_API_KEY", "test-key")

    calls = []

    async def fake_call_llm(self, rule_text: str, timeout_s: float):
        calls.append(rule_text)
        if "FAIL_ME" in rule_text:
            raise RuntimeError("boom")
        if "RETRY_ONCE" in rule_text and calls.count(rule_text) == 1:
            raise RuntimeError("transient")
        return {
            "when": {"fact": "event.amount", "op": "gte", "value": 1000},
            "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
            "stop": False,
        }

    monkeypatch.setattr(RuleCompiler, "_call_llm", fake_call_llm)
    compiler._cache.clear()

    # Test cache + retry
    rs = await compiler.compile_ruleset(
        {
            "version": "V1",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": "R1", "priority": 1, "enabled": True, "text": "RETRY_ONCE rule"}],
        },
        time.monotonic() + 7.0,
    )
    assert len(calls) == 2
    assert rs["rules"][0]["id"] == "R1"

    # Second time hits cache -> 0 new calls
    await compiler.compile_ruleset(
        {
            "version": "V1",
            "default": {"decision": "APPROVE", "reason": "NONE"},
            "rules": [{"id": "R2", "priority": 2, "enabled": True, "text": "RETRY_ONCE rule"}],
        },
        time.monotonic() + 7.0,
    )
    assert len(calls) == 2

    # Test 422 on SESSION_START + duplicate + default rule still works
    start_fail = {
        "session_id": "S-422",
        "seq": 1,
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "type": "SESSION_START",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": 1500,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": 5000}],
            "rules": {
                "version": "R-FAIL",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [{"id": "R-BAD", "priority": 1, "enabled": True, "text": "FAIL_ME"}],
            },
        },
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.post("/decide", json=start_fail)
        assert r1.status_code == 422 and r1.json() == {"error": "COMPILATION_FAILED"}

        # Duplicate of seq 1 gets the exact same 422
        r1_dup = await client.post("/decide", json=start_fail)
        assert r1_dup.status_code == 422 and r1_dup.json() == {"error": "COMPILATION_FAILED"}

        # seq 2 valid update succeeds
        upd_ok = {
            "session_id": "S-422",
            "seq": 2,
            "ts": "2026-12-10T22:05:00+06:00",
            "received_at": "2026-12-10T22:05:00+06:00",
            "type": "RULES_UPDATE",
            "rules": {
                "version": "R-OK",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [{"id": "R-GOOD", "priority": 1, "enabled": True, "text": "OK rule"}],
            },
        }
        r2 = await client.post("/decide", json=upd_ok)
        assert r2.status_code == 200

        # seq 3 failed RULES_UPDATE -> 422 and previous ruleset R-OK remains in force
        upd_fail = {
            "session_id": "S-422",
            "seq": 3,
            "ts": "2026-12-10T22:06:00+06:00",
            "received_at": "2026-12-10T22:06:00+06:00",
            "type": "RULES_UPDATE",
            "rules": {
                "version": "R-BAD2",
                "default": {"decision": "DECLINE", "reason": "NONE"},
                "rules": [{"id": "R-BAD", "priority": 1, "enabled": True, "text": "FAIL_ME"}],
            },
        }
        r3 = await client.post("/decide", json=upd_fail)
        assert r3.status_code == 422 and r3.json() == {"error": "COMPILATION_FAILED"}
        assert session_manager.sessions["S-422"].compiled_ruleset["version"] == "R-OK"

        # seq 4 money-out hits R-OK (HOLD >= 1000)
        tx = {
            "session_id": "S-422",
            "seq": 4,
            "ts": "2026-12-10T22:07:00+06:00",
            "received_at": "2026-12-10T22:07:00+06:00",
            "type": "BILL_PAY",
            "customer": {
                "id": "C-1",
                "segment": "SALARIED",
                "age_band": "26-35",
                "account_age_days": 100,
                "last_active_days": 1,
                "avg_monthly_out": 5000,
                "home_geo": "Dhaka",
            },
            "account_id": "A-1",
            "amount": 1500,
            "biller_category": "ELECTRICITY",
        }
        r4 = await client.post("/decide", json=tx)
        assert r4.status_code == 200
        assert r4.json()["decision"] == "HOLD"
        assert r4.json()["matched_rules"] == ["R-GOOD"]
