from __future__ import annotations

from datetime import datetime
from engine import eval_condition, eval_operator, evaluate_ruleset, resolve
from features import compute_fact
from ledger import process_non_compile_event
from session import _create_session_state
from validation import parse_ts


def _make_session():
    return _create_session_state(
        {
            "session_id": "S-EF",
            "seq": 1,
            "ts": "2026-12-10T22:00:00+06:00",
            "received_at": "2026-12-10T22:00:00+06:00",
            "type": "SESSION_START",
            "config": {
                "night_start": "2026-12-10T22:00:00+06:00",
                "night_end": "2026-12-11T04:00:00+06:00",
                "hold_capacity_per_hour": 5,
                "gap_timeout_ms": 1500,
                "accounts": [
                    {"account_id": "A-1", "customer_id": "C-1", "balance": 100000},
                    {"account_id": "A-2", "customer_id": "C-2", "balance": 100000},
                ],
                "rules": {
                    "version": "R-1",
                    "default": {"decision": "APPROVE", "reason": "NONE"},
                    "rules": [],
                },
            },
        }
    )


def _cust(cid="C-1", avg=30000, home="Dhaka"):
    return {
        "id": cid,
        "segment": "SALARIED",
        "age_band": "26-35",
        "account_age_days": 500,
        "last_active_days": 2,
        "avg_monthly_out": avg,
        "home_geo": home,
    }


def _add_history(s, seq, ts, ev_type, **kwargs):
    ev = {"session_id": "S-EF", "seq": seq, "ts": ts, "received_at": ts, "type": ev_type, **kwargs}
    dt = parse_ts(ts)
    s.history.append({"seq": seq, "ts_epoch": int(dt.timestamp()), "ts_date": dt.date(), "ts_hour": dt.hour, "event": ev})
    s.history_by_seq[seq] = ev
    return ev


def test_operators_strict_types_and_missing():
    # Missing / null -> false for every op except is_missing (including neq, not_in!)
    for op, val in [("eq", 1), ("neq", 1), ("gt", 0), ("in", []), ("not_in", []), ("contains_any", ["a"])]:
        assert eval_operator(None, op, val) is False
    assert eval_operator(None, "is_missing", "ignored") is True
    assert eval_operator("", "is_missing", None) is False
    assert eval_operator(False, "is_missing", None) is False

    # Type strictness: bool vs int, str vs int
    assert eval_operator(True, "eq", 1) is False
    assert eval_operator(True, "neq", 1) is False  # type mismatch -> False!
    assert eval_operator(True, "gt", 0) is False
    assert eval_operator("7000", "eq", 7000) is False
    assert eval_operator("7000", "neq", 7000) is False
    assert eval_operator("7000", "neq", "8000") is True
    assert eval_operator(10**12, "gt", 10**11) is True  # >32-bit int

    # Case sensitive strings, no trimming
    assert eval_operator("Cash", "eq", "cash") is False
    assert eval_operator("Cash", "eq", "Cash ") is False

    # in / not_in
    assert eval_operator("A", "in", []) is False
    assert eval_operator("A", "not_in", []) is True
    assert eval_operator(1, "in", [True, "1"]) is False
    assert eval_operator(1, "not_in", [True, "1"]) is True

    # contains_any: NFC + lowercase, empty list=False, "" matches any present str
    decomposed = "e\u0301"  # NFD
    composed = "\u00e9"    # NFC
    assert eval_operator(f"Hello {decomposed}", "contains_any", [composed.upper()]) is True
    assert eval_operator("anything", "contains_any", []) is False
    assert eval_operator("anything", "contains_any", [""]) is True
    assert eval_operator(123, "contains_any", ["1"]) is False

    # Empty all / any / not flipping missing
    assert eval_condition({"all": []}, {}) is True
    assert eval_condition({"any": []}, {}) is False
    assert eval_condition({"not": {"fact": "missing_f", "op": "neq", "value": 1}}, {}) is True


def test_windows_current_counts_mins_since_and_builtins():
    s = _make_session()
    # seq 2: BENEFICIARY_ADD at 22:00:00
    _add_history(
        s, 2, "2026-12-10T22:00:00+06:00", "BENEFICIARY_ADD",
        customer=_cust(), beneficiary={"account_id": "X-1", "bank": "B", "name": "N"}
    )
    # seq 3: LOGIN fail at 22:00:00 (exactly 30m before 22:30:00)
    _add_history(s, 3, "2026-12-10T22:00:00+06:00", "LOGIN", customer=_cust(), device_id="D-1", geo="Dhaka", success=False)
    # seq 4: LOGIN fail at 21:59:59 (30m + 1s before 22:30:00 -> outside 30m!)
    _add_history(s, 4, "2026-12-10T21:59:59+06:00", "LOGIN", customer=_cust(), device_id="D-1", geo="Dhaka", success=False)
    # seq 5: TRANSFER at 22:10:00 with memo="first" and first_seen=None
    _add_history(
        s, 5, "2026-12-10T22:10:00+06:00", "TRANSFER",
        customer=_cust(), account_id="A-1", amount=12000, rail="NPSB", device_id="D-1", geo="Dhaka",
        counterparty={"account_id": "X-1", "bank": "B", "name": "N", "first_seen": None}, memo="first"
    )
    # seq 6: TRANSFER at 22:15:00 with NO memo (must make f.last_memo None!)
    _add_history(
        s, 6, "2026-12-10T22:15:00+06:00", "TRANSFER",
        customer=_cust(), account_id="A-1", amount=3000, rail="NPSB", device_id="D-1", geo="Dhaka",
        counterparty={"account_id": "X-2", "bank": "B", "name": "N2", "first_seen": "2026-12-01"}
    )
    # seq 7: MFS_CASHOUT at 22:20:00 agent AG-1
    _add_history(
        s, 7, "2026-12-10T22:20:00+06:00", "MFS_CASHOUT",
        customer=_cust(), account_id="A-1", amount=2000, agent_id="AG-1", geo="Chattogram", memo="cash"
    )
    # seq 8: CARD_TXN at 22:25:00 card CARD-1 amount 50 (small)
    _add_history(
        s, 8, "2026-12-10T22:25:00+06:00", "CARD_TXN",
        customer=_cust(), account_id="A-1", amount=50, card_id="CARD-1",
        merchant={"id": "M-1", "category": "GROCERY", "country": "BD"}, entry_mode="ONLINE"
    )

    # Test current TRANSFER at 22:30:00
    cur_tr = {
        "session_id": "S-EF", "seq": 9, "ts": "2026-12-10T22:30:00+06:00", "received_at": "2026-12-10T22:30:00+06:00",
        "type": "TRANSFER", "customer": _cust(avg=0), "account_id": "A-1", "amount": 5000, "rail": "NPSB",
        "device_id": "D-1", "geo": "Sylhet",
        "counterparty": {"account_id": "X-1", "bank": "B", "name": "N", "first_seen": "2026-12-08"},
    }
    dt = parse_ts(cur_tr["ts"])

    assert compute_fact(s, cur_tr, dt, "txn.hour") == 22
    assert compute_fact(s, cur_tr, dt, "txn.geo_is_home") is False
    assert compute_fact(s, cur_tr, dt, "txn.amount_pct_of_monthly_avg") == 500000  # avg=0 -> max(1,0)=1
    assert compute_fact(s, cur_tr, dt, "counterparty.is_new") is False
    assert compute_fact(s, cur_tr, dt, "counterparty.first_seen_days") == 2
    assert compute_fact(s, cur_tr, dt, "counterparty.mins_since_beneficiary_add") == 30

    # Window inclusivity at exactly t - 30m (seq 3 at 22:00:00 counts, seq 4 at 21:59:59 does NOT)
    assert compute_fact(s, cur_tr, dt, "f.failed_logins_30m") == 1
    assert compute_fact(s, cur_tr, dt, "f.failed_logins_45m") == 2
    assert compute_fact(s, cur_tr, dt, "f.dev_fail_30m") == 1

    # last_memo must NOT skip seq 6 (no memo) back to seq 5!
    assert compute_fact(s, cur_tr, dt, "f.last_memo") is None
    assert compute_fact(s, cur_tr, dt, "f.last_out_memo") == "cash"

    # out_sum_30m vs out_sum_30m_inc
    # seq 5 (12000) + seq 6 (3000) + seq 7 (2000) + seq 8 (50) = 17050; + cur_tr (5000) = 22050
    assert compute_fact(s, cur_tr, dt, "f.out_sum_30m") == 17050
    assert compute_fact(s, cur_tr, dt, "f.out_sum_30m_inc") == 22050
    assert compute_fact(s, cur_tr, dt, "f.out_new_sum_90m") == 12000  # only seq 5 has first_seen=None
    assert compute_fact(s, cur_tr, dt, "f.tr_max_60m") == 12000

    # Current counts on counterparty senders: seq 5 sent to X-1 from A-1, cur_tr also sends from A-1 -> still 1 distinct!
    assert compute_fact(s, cur_tr, dt, "f.cp_senders_30m") == 1
    assert compute_fact(s, cur_tr, dt, "f.payers_60m") == 1

    # dev_big_60m: seq 5 (12000 >= 10000) = 1
    assert compute_fact(s, cur_tr, dt, "f.dev_big_60m") == 1

    # Missing key on current event: TRANSFER has no card_id -> f.card_30m MUST be None (not 0!)
    assert compute_fact(s, cur_tr, dt, "f.card_30m") is None

    # Test mins_since floor (59s -> 0, 61s -> 1)
    cur_card = {
        "session_id": "S-EF", "seq": 10, "ts": "2026-12-10T22:25:59+06:00", "received_at": "2026-12-10T22:25:59+06:00",
        "type": "CARD_TXN", "customer": _cust(), "account_id": "A-1", "amount": 200, "card_id": "CARD-1",
        "merchant": {"id": "M-1", "category": "GROCERY", "country": "BD"}, "entry_mode": "POS",
    }
    dt_c = parse_ts(cur_card["ts"])
    assert compute_fact(s, cur_card, dt_c, "f.mins_since_out") == 0  # 59s since seq 8 -> 0
    assert compute_fact(s, cur_card, dt_c, "f.small_card_10m") == 1
    assert compute_fact(s, cur_card, dt_c, "f.card_max_30m") == 50
    assert compute_fact(s, cur_card, dt_c, "f.card_max_120m") == 200  # current counts!
    assert compute_fact(s, cur_card, dt_c, "txn.geo_is_home") is None  # CARD_TXN has no geo!

    # Test f.agents_90m current counts on MFS_CASHOUT
    cur_mfs = {
        "session_id": "S-EF", "seq": 11, "ts": "2026-12-10T22:26:00+06:00", "received_at": "2026-12-10T22:26:00+06:00",
        "type": "MFS_CASHOUT", "customer": _cust(), "account_id": "A-1", "amount": 500, "agent_id": "AG-2", "geo": "Dhaka",
    }
    assert compute_fact(s, cur_mfs, parse_ts(cur_mfs["ts"]), "f.agents_90m") == 2


def test_rule_evaluation_priority_disabled_and_resolve():
    s = _make_session()
    s.compiled_ruleset = {
        "version": "R-T",
        "default": {"decision": "APPROVE", "reason": "NONE"},
        "rules": [
            {
                "id": "R-B",
                "priority": 10,
                "enabled": True,
                "when": {"fact": "txn.hour", "op": "eq", "value": 22},
                "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY", "freeze": False},
                "stop": False,
            },
            {
                "id": "R-A",
                "priority": 10,
                "enabled": True,
                "when": {"fact": "event.amount", "op": "gte", "value": 100},
                "then": {"decision": "APPROVE", "reason": "NONE", "freeze": False},
                "stop": False,
            },
            {
                "id": "R-DIS",
                "priority": 1,
                "enabled": False,
                "when": {"fact": "f.out_count_10m", "op": "gte", "value": 0},
                "then": {"decision": "DECLINE", "reason": "CARD_TESTING", "freeze": True},
                "stop": True,
            },
        ],
    }
    tx = {
        "session_id": "S-EF", "seq": 2, "ts": "2026-12-10T22:10:00+06:00", "received_at": "2026-12-10T22:10:00+06:00",
        "type": "BILL_PAY", "customer": _cust(), "account_id": "A-1", "amount": 500, "biller_category": "GAS",
    }
    decision, reasons, matched, freeze, facts = evaluate_ruleset(s, tx, parse_ts(tx["ts"]))
    # R-A sorts before R-B on priority tie (10, "R-A") < (10, "R-B")
    assert matched == ["R-A", "R-B"]
    # HOLD > APPROVE; NONE dropped because MULE_ACTIVITY present
    assert decision == "HOLD"
    assert reasons == ["MULE_ACTIVITY"]
    assert freeze is False
    # Disabled rule's f.out_count_10m must NOT appear in facts, event.amount must NOT appear
    assert facts == {"txn.hour": 22}
