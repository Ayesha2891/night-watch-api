from __future__ import annotations

from datetime import datetime
from ledger import process_non_compile_event
from session import SessionState, _create_session_state


def _make_session(bal_a=10000, bal_b=5000, hold_cap=2):
    start = {
        "session_id": "S-L",
        "seq": 1,
        "ts": "2026-12-10T22:00:00+06:00",
        "received_at": "2026-12-10T22:00:00+06:00",
        "type": "SESSION_START",
        "config": {
            "night_start": "2026-12-10T22:00:00+06:00",
            "night_end": "2026-12-11T04:00:00+06:00",
            "hold_capacity_per_hour": hold_cap,
            "gap_timeout_ms": 1500,
            "accounts": [
                {"account_id": "A-1", "customer_id": "C-1", "balance": bal_a},
                {"account_id": "A-2", "customer_id": "C-2", "balance": bal_b},
            ],
            "rules": {
                "version": "R-1",
                "default": {"decision": "APPROVE", "reason": "NONE"},
                "rules": [],
            },
        },
    }
    return _create_session_state(start)


def _transfer(seq, amt, rail="NPSB", cp="X-1", ts="2026-12-10T22:10:00+06:00", acc="A-1"):
    return {
        "session_id": "S-L",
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
        "account_id": acc,
        "amount": amt,
        "rail": rail,
        "device_id": "D-1",
        "geo": "Dhaka",
        "counterparty": {"account_id": cp, "bank": "Bank", "name": "N", "first_seen": None},
    }


def _verdict(seq, ref_seq, verdict, ts="2026-12-10T22:15:00+06:00"):
    return {
        "session_id": "S-L",
        "seq": seq,
        "ts": ts,
        "received_at": ts,
        "type": "ANALYST_VERDICT",
        "ref_seq": ref_seq,
        "verdict": verdict,
    }


def test_ledger_holds_capacity_freeze_internal_and_verdicts():
    s = _make_session(bal_a=10000, bal_b=5000, hold_cap=2)

    def hold_engine(session, event, dt):
        return "HOLD", ["ACCOUNT_TAKEOVER"], ["R-1"], False, {"txn.hour": dt.hour}

    # seq 2: HOLD internal transfer 3000 A-1 -> A-2 (uses cap 1/2)
    st, b = process_non_compile_event(s, _transfer(2, 3000, rail="INTERNAL", cp="A-2"), eval_fn=hold_engine)
    assert b["decision"] == "HOLD" and b["balance_after"] == 7000
    assert s.accounts["A-2"].available_balance == 5000  # NOT credited yet

    # seq 3: HOLD external transfer 2000 (uses cap 2/2)
    st, b = process_non_compile_event(s, _transfer(3, 2000, cp="X-9"), eval_fn=hold_engine)
    assert b["decision"] == "HOLD" and b["balance_after"] == 5000

    # seq 4: verdict FRAUD on seq 3 -> returns 2000, marks X-9 fraud, does NOT refund capacity!
    process_non_compile_event(s, _verdict(4, 3, "FRAUD"))
    assert s.accounts["A-1"].available_balance == 7000
    assert "X-9" in s.confirmed_fraud_payees

    # seq 5: HOLD attempt in same hour (22:xx) -> capacity exceeded -> APPROVE!
    st, b = process_non_compile_event(s, _transfer(5, 1000, rail="INTERNAL", cp="A-2"), eval_fn=hold_engine)
    assert b["decision"] == "APPROVE"
    assert b["reason_codes"] == ["HOLD_CAPACITY_EXCEEDED"]
    assert b["matched_rules"] == ["R-1"]
    assert b["balance_after"] == 6000
    assert s.accounts["A-2"].available_balance == 6000  # approved INTERNAL credits immediately

    # seq 6: verdict LEGIT on seq 2 -> credits A-2!
    process_non_compile_event(s, _verdict(6, 2, "LEGIT"))
    assert s.accounts["A-1"].available_balance == 6000
    assert s.accounts["A-2"].available_balance == 9000

    # seq 7: duplicate verdict on seq 2 -> no double credit
    process_non_compile_event(s, _verdict(7, 2, "LEGIT"))
    assert s.accounts["A-2"].available_balance == 9000

    # seq 8: next hour (23:xx) has fresh capacity!
    st, b = process_non_compile_event(s, _transfer(8, 1000, ts="2026-12-10T23:01:00+06:00"), eval_fn=hold_engine)
    assert b["decision"] == "HOLD" and b["balance_after"] == 5000

    # seq 9: insufficient funds (6000 > 5000) -> DECLINE INSUFFICIENT_FUNDS
    st, b = process_non_compile_event(s, _transfer(9, 6000), eval_fn=hold_engine)
    assert b["decision"] == "DECLINE" and b["reason_codes"] == ["INSUFFICIENT_FUNDS"]
    assert b["matched_rules"] == [] and b["actions"] == []

    # seq 10: DECLINE with freeze=true
    def freeze_engine(session, event, dt):
        return "DECLINE", ["ACCOUNT_TAKEOVER"], ["R-FRZ"], True, {}

    st, b = process_non_compile_event(s, _transfer(10, 500, cp="X-BAD"), eval_fn=freeze_engine)
    assert b["decision"] == "DECLINE"
    assert b["actions"] == [{"type": "FREEZE", "account_id": "A-1"}]
    assert s.accounts["A-1"].frozen is True

    # seq 11: money out on frozen account -> DECLINE ACCOUNT_FROZEN
    st, b = process_non_compile_event(s, _transfer(11, 100), eval_fn=hold_engine)
    assert b["decision"] == "DECLINE" and b["reason_codes"] == ["ACCOUNT_FROZEN"]

    # seq 12: verdict FRAUD on declined seq 10 -> still marks X-BAD confirmed fraud!
    process_non_compile_event(s, _verdict(12, 10, "FRAUD"))
    assert "X-BAD" in s.confirmed_fraud_payees

    # seq 13: SALARY_CREDIT on frozen account -> still credits!
    sal = {
        "session_id": "S-L",
        "seq": 13,
        "ts": "2026-12-10T23:20:00+06:00",
        "received_at": "2026-12-10T23:20:00+06:00",
        "type": "SALARY_CREDIT",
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
        "amount": 2500,
        "source": "Acme",
    }
    st, b = process_non_compile_event(s, sal)
    assert b["decision"] == "APPROVE" and b["balance_after"] == 7500
