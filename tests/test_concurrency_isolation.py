from __future__ import annotations

import asyncio
import time
import pytest
from httpx import ASGITransport, AsyncClient

from app import app, compiler, session_manager


def _start_payload(sid: str, balance: int = 10000, gap_ms: int = 1500):
    return {
        "session_id": sid,
        "seq": 1,
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "type": "SESSION_START",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": gap_ms,
            "accounts": [{"account_id": "A-1", "customer_id": "C-1", "balance": balance}],
            "rules": {
                "version": "R-0",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


def _transfer(sid: str, seq: int, amount: int, ts_sec: int = 0):
    ts = f"2026-12-10T22:01:{ts_sec:02d}+06:00"
    return {
        "session_id": sid,
        "seq": seq,
        "ts": ts,
        "received_at": ts,
        "type": "TRANSFER",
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
        "amount": amount,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None},
    }


@pytest.mark.asyncio
async def test_concurrency_30_simultaneous_transfers():
    session_manager.sessions.pop("S-RUSH", None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.post("/decide", json=_start_payload("S-RUSH", balance=10000))
        assert r.status_code == 200

        # 30 simultaneous transfers of 1000 each -> total 30000 > 10000 balance
        # Send in scrambled arrival order!
        seqs = list(range(2, 32))
        scrambled = seqs[::-1]

        t0 = time.monotonic()
        tasks = [client.post("/decide", json=_transfer("S-RUSH", s, 1000, ts_sec=s)) for s in scrambled]
        responses = await asyncio.gather(*tasks)
        elapsed = time.monotonic() - t0
        assert elapsed < 3.0

        by_seq = {s: resp.json() for s, resp in zip(scrambled, responses)}
        # First 10 (seqs 2..11) must APPROVE, remaining 20 (seqs 12..31) must DECLINE INSUFFICIENT_FUNDS
        for s in range(2, 12):
            assert by_seq[s]["decision"] == "APPROVE"
            assert by_seq[s]["balance_after"] == 10000 - (s - 1) * 1000
        for s in range(12, 32):
            assert by_seq[s]["decision"] == "DECLINE"
            assert by_seq[s]["reason_codes"] == ["INSUFFICIENT_FUNDS"]
            assert by_seq[s]["balance_after"] == 0
        assert session_manager.sessions["S-RUSH"].accounts["A-1"].available_balance == 0


@pytest.mark.asyncio
async def test_isolation_and_duplicate_after_rules_update(monkeypatch):
    session_manager.sessions.pop("S-ISO-1", None)
    session_manager.sessions.pop("S-ISO-2", None)
    monkeypatch.setenv("LLM_API_KEY", "k")

    async def fake_compile(self, ruleset, deadline):
        return {
            "version": ruleset["version"],
            "default": ruleset["default"],
            "rules": [
                {
                    "id": r["id"],
                    "priority": r["priority"],
                    "enabled": r["enabled"],
                    "when": {"fact": "event.amount", "op": "gte", "value": 500},
                    "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
                    "stop": False,
                }
                for r in ruleset["rules"]
            ],
        }

    monkeypatch.setattr(compiler.__class__, "compile_ruleset", fake_compile)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/decide", json=_start_payload("S-ISO-1", balance=5000))
        await client.post("/decide", json=_start_payload("S-ISO-2", balance=9000))

        # Both use account A-1; S-ISO-1 debits 1000, S-ISO-2 untouched
        t1 = _transfer("S-ISO-1", 2, 1000, ts_sec=10)
        r1 = await client.post("/decide", json=t1)
        assert r1.json()["decision"] == "APPROVE"
        assert r1.json()["balance_after"] == 4000

        r2 = await client.post("/decide", json=_transfer("S-ISO-2", 2, 2000, ts_sec=10))
        assert r2.json()["balance_after"] == 7000

        # RULES_UPDATE on S-ISO-1 adds HOLD rule
        upd = {
            "session_id": "S-ISO-1",
            "seq": 3,
            "ts": "2026-12-10T22:02:00+06:00",
            "received_at": "2026-12-10T22:02:00+06:00",
            "type": "RULES_UPDATE",
            "rules": {
                "version": "R-NEW",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [{"id": "R-H", "priority": 1, "enabled": True, "text": "hold"}],
            },
        }
        assert (await client.post("/decide", json=upd)).status_code == 200

        # Duplicate of seq 2 on S-ISO-1 MUST return its original APPROVE response even after RULES_UPDATE!
        r1_dup = await client.post("/decide", json=t1)
        assert r1_dup.status_code == 200
        assert r1_dup.json() == r1.json()


@pytest.mark.asyncio
async def test_gap_timeout_latency_under_7s():
    session_manager.sessions.pop("S-LAT", None)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await client.post("/decide", json=_start_payload("S-LAT", balance=5000, gap_ms=1500))
        t0 = time.monotonic()
        # Send seq 3 without seq 2 -> waits ~1.5s then gives up seq 2
        r3 = await client.post("/decide", json=_transfer("S-LAT", 3, 500, ts_sec=20))
        dt = time.monotonic() - t0
        assert r3.status_code == 200
        assert 1.4 <= dt < 7.0
        # Late seq 2 -> STALE_SEQ
        r2 = await client.post("/decide", json=_transfer("S-LAT", 2, 500, ts_sec=10))
        assert r2.status_code == 409 and r2.json() == {"error": "STALE_SEQ"}
