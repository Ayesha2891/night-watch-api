from __future__ import annotations

import asyncio
import pytest
from httpx import ASGITransport, AsyncClient

from app import app, session_manager


def make_session_start(sid="S-TEST", gap_ms=200, accounts=None):
    if accounts is None:
        accounts = [{"account_id": "A-1", "customer_id": "C-1", "balance": 10000}]
    return {
        "session_id": sid,
        "seq": 1,
        "ts": "2026-12-10T22:30:00+06:00",
        "received_at": "2026-12-10T22:30:00+06:00",
        "type": "SESSION_START",
        "config": {
            "night_start": "2026-12-10T22:30:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": 5,
            "gap_timeout_ms": gap_ms,
            "accounts": accounts,
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }


def make_login(sid="S-TEST", seq=2, ts="2026-12-10T22:31:00+06:00", success=True):
    return {
        "session_id": sid,
        "seq": seq,
        "ts": ts,
        "received_at": ts,
        "type": "LOGIN",
        "customer": {
            "id": "C-1",
            "segment": "SALARIED",
            "age_band": "26-35",
            "account_age_days": 100,
            "last_active_days": 1,
            "avg_monthly_out": 5000,
            "home_geo": "Dhaka",
        },
        "device_id": "D-1",
        "geo": "Dhaka",
        "success": success,
    }


def make_transfer(sid="S-TEST", seq=2, account_id="A-1", rail="NPSB", cp_id="X-1"):
    return {
        "session_id": sid,
        "seq": seq,
        "ts": "2026-12-10T22:32:00+06:00",
        "received_at": "2026-12-10T22:32:00+06:00",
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
        "account_id": account_id,
        "amount": 500,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": cp_id,
            "bank": "Bank",
            "name": "Payee",
            "first_seen": None,
        },
    }


@pytest.mark.asyncio
async def test_session_errors_and_ordering():
    session_manager.sessions.clear()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # UNKNOWN_SESSION
        r = await client.post("/decide", json=make_login("S-NOPE", 2))
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_SESSION"}

        # Start session with 200ms gap timeout
        r = await client.post("/decide", json=make_session_start("S-ORD", gap_ms=200))
        assert r.status_code == 200

        # UNKNOWN_ACCOUNT
        r = await client.post("/decide", json=make_transfer("S-ORD", 2, account_id="A-999"))
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_ACCOUNT"}

        # UNKNOWN_ACCOUNT for INTERNAL counterparty
        r = await client.post("/decide", json=make_transfer("S-ORD", 2, account_id="A-1", rail="INTERNAL", cp_id="A-999"))
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_ACCOUNT"}

        # seq 2 normal
        r = await client.post("/decide", json=make_login("S-ORD", 2))
        assert r.status_code == 200

        # Out-of-order: send seq 4, then 50ms later send seq 3
        async def send_4():
            return await client.post("/decide", json=make_login("S-ORD", 4, "2026-12-10T22:34:00+06:00"))

        async def send_3():
            await asyncio.sleep(0.05)
            return await client.post("/decide", json=make_login("S-ORD", 3, "2026-12-10T22:33:00+06:00"))

        r4, r3 = await asyncio.gather(send_4(), send_3())
        assert r3.status_code == 200 and r4.status_code == 200
        hist_seqs = [e["seq"] for e in session_manager.sessions["S-ORD"].history]
        assert hist_seqs == [1, 2, 3, 4]

        # Duplicate with different received_at -> 200
        dup3 = make_login("S-ORD", 3, "2026-12-10T22:33:00+06:00")
        dup3["received_at"] = "2026-12-10T22:39:59+06:00"
        r = await client.post("/decide", json=dup3)
        assert r.status_code == 200

        # PAYLOAD_MISMATCH on seq 3
        bad3 = make_login("S-ORD", 3, "2026-12-10T22:33:00+06:00", success=False)
        r = await client.post("/decide", json=bad3)
        assert r.status_code == 409 and r.json() == {"error": "PAYLOAD_MISMATCH"}

        # Gap timeout: send seq 6 (skip 5) -> waits 200ms -> gives up 5 -> processes 6
        r6 = await client.post("/decide", json=make_login("S-ORD", 6, "2026-12-10T22:36:00+06:00"))
        assert r6.status_code == 200
        assert 5 in session_manager.sessions["S-ORD"].given_up
        assert [e["seq"] for e in session_manager.sessions["S-ORD"].history] == [1, 2, 3, 4, 6]

        # Late seq 5 -> STALE_SEQ
        r5 = await client.post("/decide", json=make_login("S-ORD", 5, "2026-12-10T22:35:00+06:00"))
        assert r5.status_code == 409 and r5.json() == {"error": "STALE_SEQ"}
