from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
import pytest
from httpx import ASGITransport, AsyncClient

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app import app, compiler, session_manager

NIGHT0_PATH = Path(__file__).resolve().parent.parent / "Night_Watch_Night_0.json"

EXPECTED_R2_RULES = [
    {
        "id": "R-ATO-02",
        "when": {
            "all": [
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
                {"fact": "counterparty.is_new", "op": "eq", "value": True},
                {
                    "any": [
                        {"fact": "event.amount", "op": "gte", "value": 50000},
                        {"fact": "f.out_count_10m", "op": "gte", "value": 1},
                    ]
                },
            ]
        },
        "then": {"decision": "DECLINE", "reason": "ACCOUNT_TAKEOVER", "freeze": True},
        "stop": True,
    },
    {
        "id": "R-ATO-03",
        "when": {
            "all": [
                {"fact": "f.failed_logins_45m", "op": "gte", "value": 2},
                {"fact": "f.mins_since_sim_swap", "op": "lte", "value": 60},
            ]
        },
        "then": {"decision": "HOLD", "reason": "ACCOUNT_TAKEOVER", "freeze": False},
        "stop": False,
    },
]


def _assert_matches_expected(actual: dict, expected: dict, seq: int) -> None:
    for field in ("decision", "reason_codes", "matched_rules", "actions"):
        assert actual.get(field) == expected.get(field), (
            f"seq {seq} field {field}: {actual.get(field)} != {expected.get(field)}"
        )
    if "balance_after" in expected:
        assert actual.get("balance_after") == expected["balance_after"], f"seq {seq} balance_after mismatch"
        assert isinstance(actual.get("explanation"), str) and len(actual["explanation"]) > 0
    else:
        assert "balance_after" not in actual or actual["balance_after"] is None
    if "facts" in expected:
        assert actual.get("facts") == expected["facts"], (
            f"seq {seq} facts: {actual.get('facts')} != {expected['facts']}"
        )


async def run_replay(client: AsyncClient) -> None:
    data = json.loads(NIGHT0_PATH.read_text(encoding="utf-8"))
    deliveries = data["deliveries"]

    i = 0
    while i < len(deliveries):
        d = deliveries[i]
        if d["wave"] == "seq":
            r = await client.post("/decide", json=d["event"])
            assert r.status_code == d["status"], f"seq {d['event']['seq']} status {r.status_code}: {r.text}"
            _assert_matches_expected(r.json(), d["body"], d["event"]["seq"])
            i += 1
        elif d["wave"] == "ooo":
            block_id = d["block"]
            block_items = []
            while (
                i < len(deliveries)
                and deliveries[i]["wave"] == "ooo"
                and deliveries[i].get("block") == block_id
            ):
                block_items.append(deliveries[i])
                i += 1

            by_seq = {item["event"]["seq"]: item for item in block_items}
            wave_spec = next((w for w in data["waves"] if w["kind"] == "ooo"), None)
            order = wave_spec["order"] if wave_spec else [item["event"]["seq"] for item in block_items]

            async def send_delayed(item: dict, delay_s: float):
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
                resp = await client.post("/decide", json=item["event"])
                return item, resp

            tasks = [
                send_delayed(by_seq[seq_num], idx * 0.05)
                for idx, seq_num in enumerate(order)
            ]
            results = await asyncio.gather(*tasks)
            for item, resp in results:
                assert resp.status_code == item["status"], (
                    f"seq {item['event']['seq']} status {resp.status_code}: {resp.text}"
                )
                _assert_matches_expected(resp.json(), item["body"], item["event"]["seq"])
        else:
            raise AssertionError(f"Unknown wave {d['wave']}")


@pytest.mark.asyncio
async def test_replay_night0():
    session_manager.sessions.pop("S-014", None)
    compiler._cache.clear()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        await run_replay(client)

    compiled_rules = session_manager.sessions["S-014"].compiled_ruleset["rules"]
    assert len(compiled_rules) == 2
    for actual_r, exp_r in zip(compiled_rules, EXPECTED_R2_RULES):
        assert actual_r["id"] == exp_r["id"]
        assert actual_r["when"] == exp_r["when"]
        assert actual_r["then"] == exp_r["then"]
        assert actual_r["stop"] == exp_r["stop"]


async def _main(base_url: str) -> None:
    async with AsyncClient(base_url=base_url, timeout=8.0, trust_env=False) as client:
        h = await client.get("/health")
        assert h.status_code == 200 and h.json() == {"status": "ok"}, (h.status_code, h.text)
        await run_replay(client)
        print("Live Night 0 replay PASSED!")


if __name__ == "__main__":
    url = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8080"
    asyncio.run(_main(url))
