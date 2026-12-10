from __future__ import annotations

from copy import deepcopy
import pytest
from httpx import ASGITransport, AsyncClient

from app import app


def base_transfer():
    return {
        "session_id": "S-1",
        "seq": 2,
        "ts": "2026-12-10T22:40:00+06:00",
        "received_at": "2026-12-10T22:40:01+06:00",
        "type": "TRANSFER",
        "customer": {
            "id": "C-1",
            "segment": "SALARIED",
            "age_band": "26-35",
            "account_age_days": 100,
            "last_active_days": 1,
            "avg_monthly_out": 0,
            "home_geo": "Dhaka",
        },
        "account_id": "A-1",
        "amount": 500,
        "rail": "NPSB",
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {
            "account_id": "X-1",
            "bank": "DBBL",
            "name": "Alice",
            "first_seen": None,
        },
    }


@pytest.mark.asyncio
async def test_health():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        r = await client.get("/health")
        assert r.status_code == 200
        assert r.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_validation_errors():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        # 1. MALFORMED_JSON
        r = await client.post("/decide", content=b"{bad", headers={"content-type": "application/json"})
        assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}

        r = await client.post("/decide", json=[1, 2, 3])
        assert r.status_code == 400 and r.json() == {"error": "MALFORMED_JSON"}

        # 2. UNKNOWN_TYPE
        ev = base_transfer()
        ev["type"] = "WIRE"
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_TYPE"}

        # 3. MISSING_FIELD (absent, null, counterparty.first_seen missing key, memo optional)
        ev = base_transfer()
        del ev["amount"]
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "MISSING_FIELD"}

        ev = base_transfer()
        ev["amount"] = None
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "MISSING_FIELD"}

        ev = base_transfer()
        del ev["counterparty"]["first_seen"]
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "MISSING_FIELD"}

        # 4. INVALID_FIELD: bool amount, 0 amount, float amount, bad rail, bad ts, bad seq, bad segment
        for bad_amt in (True, False, 0, -10, 10.5, "100"):
            ev = base_transfer()
            ev["amount"] = bad_amt
            r = await client.post("/decide", json=ev)
            assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}, f"failed for {bad_amt}"

        ev = base_transfer()
        ev["rail"] = "SWIFT"
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        ev = base_transfer()
        ev["ts"] = "2026-02-30T12:00:00+06:00"
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        ev = base_transfer()
        ev["ts"] = "2026-12-10T12:00:00Z"
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        ev = base_transfer()
        ev["ts"] = "2026-12-10T12:00:00+06:00\n"
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        ev = base_transfer()
        ev["seq"] = 0
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        ev = base_transfer()
        ev["seq"] = True
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        ev = base_transfer()
        ev["customer"]["segment"] = "VIP"
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        ev = base_transfer()
        ev["customer"]["age_band"] = "70+"
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        ev = base_transfer()
        ev["counterparty"]["first_seen"] = "2026-13-01"
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "INVALID_FIELD"}

        # Valid transfer with memo=None passes static validation (reaches step 5 UNKNOWN_SESSION)
        ev = base_transfer()
        ev["memo"] = None
        r = await client.post("/decide", json=ev)
        assert r.status_code == 400 and r.json() == {"error": "UNKNOWN_SESSION"}
