from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from session import HoldRecord, SessionState
from validation import MONEY_IN_TYPES, MONEY_OUT_TYPES, parse_ts

# EngineEvalFn: (session, event, dt) -> (decision, reason_codes, matched_rules, freeze_flag, facts_dict)
EngineEvalFn = Callable[
    [SessionState, dict[str, Any], datetime],
    tuple[str, list[str], list[str], bool, dict[str, Any]],
]


def _default_engine_stub(
    session: SessionState, event: dict[str, Any], dt: datetime
) -> tuple[str, list[str], list[str], bool, dict[str, Any]]:
    rs = session.compiled_ruleset
    if rs is None:
        return "APPROVE", ["NONE"], [], False, {}
    default = rs["default"]
    return default["decision"], [default["reason"]], [], False, {}


def _format_facts_str(facts: dict[str, Any]) -> str:
    if not facts:
        return ""
    parts = []
    for k, v in facts.items():
        if v is None:
            parts.append(f"{k}=null")
        elif isinstance(v, bool):
            parts.append(f"{k}={'true' if v else 'false'}")
        else:
            parts.append(f"{k}={v}")
    return "; facts: " + ", ".join(parts) + "."


def process_non_compile_event(
    session: SessionState,
    event: dict[str, Any],
    eval_fn: EngineEvalFn = _default_engine_stub,
) -> tuple[int, dict[str, Any]]:
    """Process a non-compile event (money, analyst verdict, or other non-money event)."""
    ev_type: str = event["type"]
    seq: int = event["seq"]
    dt = parse_ts(event["ts"])

    # Attach parsed timestamp helper on internal copy/cache? Keep event dict clean;
    # store precomputed epoch in event_ts cache on session or helper if needed.
    if ev_type in MONEY_IN_TYPES:
        account_id = event["account_id"]
        amount = event["amount"]
        acc = session.accounts[account_id]
        acc.available_balance += amount
        _record_history(session, event, dt)
        return (
            200,
            {
                "decision": "APPROVE",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
                "balance_after": acc.available_balance,
                "explanation": f"APPROVE {ev_type} of {amount} Taka credited to {account_id}; balance_after={acc.available_balance}.",
            },
        )

    if ev_type in MONEY_OUT_TYPES:
        account_id = event["account_id"]
        amount = event["amount"]
        acc = session.accounts[account_id]

        # Step 2: Frozen account
        if acc.frozen:
            _record_history(session, event, dt)
            return (
                200,
                {
                    "decision": "DECLINE",
                    "reason_codes": ["ACCOUNT_FROZEN"],
                    "matched_rules": [],
                    "actions": [],
                    "balance_after": acc.available_balance,
                    "explanation": f"DECLINE {ev_type} of {amount} Taka: account {account_id} is frozen (ACCOUNT_FROZEN).",
                },
            )

        # Step 3: Insufficient funds
        if acc.available_balance < amount:
            _record_history(session, event, dt)
            return (
                200,
                {
                    "decision": "DECLINE",
                    "reason_codes": ["INSUFFICIENT_FUNDS"],
                    "matched_rules": [],
                    "actions": [],
                    "balance_after": acc.available_balance,
                    "explanation": f"DECLINE {ev_type} of {amount} Taka: available balance {acc.available_balance} < {amount} (INSUFFICIENT_FUNDS).",
                },
            )

        # Step 4: Rule engine
        decision, reason_codes, matched_rules, freeze_flag, facts = eval_fn(session, event, dt)

        # Step 5: Hold capacity per Dhaka clock hour
        capacity_exceeded = False
        if decision == "HOLD":
            hour_key = (dt.date(), dt.hour)
            used = session.hold_counts_by_hour.get(hour_key, 0)
            if used >= session.hold_capacity_per_hour:
                decision = "APPROVE"
                reason_codes = ["HOLD_CAPACITY_EXCEEDED"]
                capacity_exceeded = True
            else:
                session.hold_counts_by_hour[hour_key] = used + 1

        # Step 6: Freeze
        actions: list[dict[str, Any]] = []
        if decision == "DECLINE" and freeze_flag:
            actions = [{"type": "FREEZE", "account_id": account_id}]
            acc.frozen = True

        # Step 7: Apply and store
        if decision == "APPROVE":
            acc.available_balance -= amount
            if ev_type == "TRANSFER" and event["rail"] == "INTERNAL":
                cp_acc = session.accounts[event["counterparty"]["account_id"]]
                cp_acc.available_balance += amount
        elif decision == "HOLD":
            acc.available_balance -= amount
            cp_id = event["counterparty"]["account_id"] if ev_type == "TRANSFER" else None
            is_internal = ev_type == "TRANSFER" and event["rail"] == "INTERNAL"
            session.holds[seq] = HoldRecord(
                seq=seq,
                account_id=account_id,
                amount=amount,
                is_internal_transfer=is_internal,
                counterparty_account_id=cp_id,
                resolved=False,
            )

        balance_after = acc.available_balance
        _record_history(session, event, dt)

        rules_str = ", ".join(matched_rules) if matched_rules else "default"
        reasons_str = ", ".join(reason_codes)
        extra = " (hold capacity exceeded)" if capacity_exceeded else ""
        explanation = f"{decision} by {rules_str} ({reasons_str}){extra}{_format_facts_str(facts)}"

        return (
            200,
            {
                "decision": decision,
                "reason_codes": reason_codes,
                "matched_rules": matched_rules,
                "actions": actions,
                "balance_after": balance_after,
                "facts": facts,
                "explanation": explanation,
            },
        )

    if ev_type == "ANALYST_VERDICT":
        ref_seq = event["ref_seq"]
        verdict = event["verdict"]
        ref_ev = session.history_by_seq.get(ref_seq)

        # Resolve open HOLD if applicable
        hold = session.holds.get(ref_seq)
        if hold is not None and not hold.resolved:
            hold.resolved = True
            if verdict == "FRAUD":
                session.accounts[hold.account_id].available_balance += hold.amount
            elif verdict == "LEGIT":
                if hold.is_internal_transfer and hold.counterparty_account_id is not None:
                    session.accounts[hold.counterparty_account_id].available_balance += hold.amount

        # Confirmed fraudster propagation on processed TRANSFER regardless of decision
        if verdict == "FRAUD" and ref_ev is not None and ref_ev["type"] == "TRANSFER":
            session.confirmed_fraud_payees.add(ref_ev["counterparty"]["account_id"])

        _record_history(session, event, dt)
        return (
            200,
            {
                "decision": "ACK",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
            },
        )

    # Other non-money events (LOGIN, DEVICE_CHANGE, SIM_SWAP, PASSWORD_RESET, BENEFICIARY_ADD, SESSION_END)
    _record_history(session, event, dt)
    return (
        200,
        {
            "decision": "ACK",
            "reason_codes": ["NONE"],
            "matched_rules": [],
            "actions": [],
        },
    )


def _record_history(session: SessionState, event: dict[str, Any], dt: datetime) -> None:
    entry = {
        "seq": event["seq"],
        "ts_epoch": int(dt.timestamp()),
        "ts_date": dt.date(),
        "ts_hour": dt.hour,
        "event": event,
    }
    session.history.append(entry)
    session.history_by_seq[event["seq"]] = event
