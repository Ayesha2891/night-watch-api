from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from session import SessionState
from validation import MONEY_OUT_TYPES, parse_date

BUILTIN_FACT_NAMES = {
    "account.balance",
    "txn.hour",
    "txn.geo_is_home",
    "txn.amount_pct_of_monthly_avg",
    "counterparty.is_new",
    "counterparty.first_seen_days",
    "counterparty.confirmed_fraud",
    "counterparty.mins_since_beneficiary_add",
}


def get_dotted(obj: dict[str, Any], path: str) -> Any:
    """Resolve dotted path inside a dict; arrays are not addressable; absent/null -> None."""
    cur: Any = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def get_event_fact(event: dict[str, Any], fact_name: str) -> Any:
    if not fact_name.startswith("event."):
        return None
    return get_dotted(event, fact_name[6:])


def _type_strict_eq(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return False
    if type(a) is bool or type(b) is bool:
        return type(a) is bool and type(b) is bool and a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if type(a) is not type(b):
        return False
    return a == b


def _hashable_typed(val: Any) -> tuple[str, Any]:
    return (type(val).__name__, val)


def compute_builtin_fact(
    session: SessionState,
    event: dict[str, Any],
    dt: datetime,
    fact_name: str,
) -> Any:
    ev_type = event["type"]
    if ev_type not in MONEY_OUT_TYPES:
        return None

    if fact_name == "account.balance":
        return session.accounts[event["account_id"]].available_balance

    if fact_name == "txn.hour":
        return dt.hour

    if fact_name == "txn.geo_is_home":
        if ev_type in ("TRANSFER", "MFS_CASHOUT"):
            geo = event.get("geo")
            home_geo = event["customer"].get("home_geo")
            if isinstance(geo, str) and isinstance(home_geo, str):
                return geo == home_geo
        return None

    if fact_name == "txn.amount_pct_of_monthly_avg":
        amount = event["amount"]
        avg_out = event["customer"]["avg_monthly_out"]
        return (amount * 100) // max(1, avg_out)

    if ev_type != "TRANSFER":
        return None

    cp = event["counterparty"]

    if fact_name == "counterparty.is_new":
        return cp["first_seen"] is None

    if fact_name == "counterparty.first_seen_days":
        fs = cp["first_seen"]
        if fs is None:
            return None
        return (dt.date() - parse_date(fs)).days

    if fact_name == "counterparty.confirmed_fraud":
        return cp["account_id"] in session.confirmed_fraud_payees

    if fact_name == "counterparty.mins_since_beneficiary_add":
        cust_id = event["customer"]["id"]
        cp_acc = cp["account_id"]
        t_epoch = int(dt.timestamp())
        for entry in reversed(session.history):
            pev = entry["event"]
            if pev["type"] == "BENEFICIARY_ADD":
                if (
                    _type_strict_eq(pev["customer"]["id"], cust_id)
                    and _type_strict_eq(pev["beneficiary"]["account_id"], cp_acc)
                ):
                    return (t_epoch - entry["ts_epoch"]) // 60
        return None

    return None


# Feature computation helpers

def _window_events(
    session: SessionState,
    current_event: dict[str, Any],
    t_epoch: int,
    window_mins: int,
    event_types: set[str],
    key_path: str,
    include_current: bool,
    extra_filter: Callable[[dict[str, Any]], bool] | None = None,
) -> tuple[bool, list[dict[str, Any]]]:
    """Return (has_key, matching_events). If current event lacks key, has_key is False -> feature is None."""
    cur_key = get_dotted(current_event, key_path)
    if cur_key is None:
        return False, []

    start_epoch = t_epoch - window_mins * 60
    matched: list[dict[str, Any]] = []

    for entry in session.history:
        ts_e = entry["ts_epoch"]
        if ts_e < start_epoch or ts_e > t_epoch:
            continue
        pev = entry["event"]
        if pev["type"] not in event_types:
            continue
        pkey = get_dotted(pev, key_path)
        if not _type_strict_eq(pkey, cur_key):
            continue
        if extra_filter is not None and not extra_filter(pev):
            continue
        matched.append(pev)

    if include_current:
        if current_event["type"] in event_types:
            if extra_filter is None or extra_filter(current_event):
                matched.append(current_event)

    return True, matched


def _count_window(
    session: SessionState,
    event: dict[str, Any],
    t_epoch: int,
    window_mins: int,
    event_types: set[str],
    key_path: str,
    include_current: bool = False,
    extra_filter: Callable[[dict[str, Any]], bool] | None = None,
) -> int | None:
    has_key, matched = _window_events(
        session, event, t_epoch, window_mins, event_types, key_path, include_current, extra_filter
    )
    if not has_key:
        return None
    return len(matched)


def _sum_amount_window(
    session: SessionState,
    event: dict[str, Any],
    t_epoch: int,
    window_mins: int,
    event_types: set[str],
    key_path: str,
    include_current: bool = False,
    extra_filter: Callable[[dict[str, Any]], bool] | None = None,
) -> int | None:
    has_key, matched = _window_events(
        session, event, t_epoch, window_mins, event_types, key_path, include_current, extra_filter
    )
    if not has_key:
        return None
    total = 0
    for pev in matched:
        amt = pev.get("amount")
        if type(amt) is int:
            total += amt
    return total


def _max_amount_window(
    session: SessionState,
    event: dict[str, Any],
    t_epoch: int,
    window_mins: int,
    event_types: set[str],
    key_path: str,
    include_current: bool = False,
) -> int | None:
    has_key, matched = _window_events(
        session, event, t_epoch, window_mins, event_types, key_path, include_current
    )
    if not has_key:
        return None
    amounts = [pev["amount"] for pev in matched if type(pev.get("amount")) is int]
    return max(amounts) if amounts else None


def _distinct_window(
    session: SessionState,
    event: dict[str, Any],
    t_epoch: int,
    window_mins: int,
    event_types: set[str],
    key_path: str,
    target_path: str,
    include_current: bool = False,
) -> int | None:
    has_key, matched = _window_events(
        session, event, t_epoch, window_mins, event_types, key_path, include_current
    )
    if not has_key:
        return None
    seen: set[tuple[str, Any]] = set()
    for pev in matched:
        val = get_dotted(pev, target_path)
        if val is not None:
            seen.add(_hashable_typed(val))
    return len(seen)


def _latest_earlier_event(
    session: SessionState,
    event: dict[str, Any],
    event_types: set[str],
    key_path: str,
    extra_filter: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any] | None:
    cur_key = get_dotted(event, key_path)
    if cur_key is None:
        return None
    for entry in reversed(session.history):
        pev = entry["event"]
        if pev["type"] not in event_types:
            continue
        pkey = get_dotted(pev, key_path)
        if not _type_strict_eq(pkey, cur_key):
            continue
        if extra_filter is not None and not extra_filter(pev):
            continue
        return entry
    return None


def _mins_since(
    session: SessionState,
    event: dict[str, Any],
    t_epoch: int,
    event_types: set[str],
    key_path: str,
    extra_filter: Callable[[dict[str, Any]], bool] | None = None,
) -> int | None:
    entry = _latest_earlier_event(session, event, event_types, key_path, extra_filter)
    if entry is None:
        return None
    return (t_epoch - entry["ts_epoch"]) // 60


def _latest_field(
    session: SessionState,
    event: dict[str, Any],
    event_types: set[str],
    key_path: str,
    target_path: str,
) -> Any:
    entry = _latest_earlier_event(session, event, event_types, key_path)
    if entry is None:
        return None
    return get_dotted(entry["event"], target_path)


def _is_failed_login(pev: dict[str, Any]) -> bool:
    return pev.get("success") is False


def _is_success_login(pev: dict[str, Any]) -> bool:
    return pev.get("success") is True


def _is_new_cp(pev: dict[str, Any]) -> bool:
    return get_dotted(pev, "counterparty.first_seen") is None


def _is_big_amount(pev: dict[str, Any]) -> bool:
    amt = pev.get("amount")
    return type(amt) is int and amt >= 10000


def _is_small_card(pev: dict[str, Any]) -> bool:
    amt = pev.get("amount")
    return type(amt) is int and amt <= 100


FEATURE_DISPATCH: dict[str, Callable[[SessionState, dict[str, Any], int], Any]] = {
    # Outgoing counts (account_id)
    "f.out_count_10m": lambda s, e, t: _count_window(s, e, t, 10, MONEY_OUT_TYPES, "account_id"),
    "f.out_count_15m": lambda s, e, t: _count_window(s, e, t, 15, MONEY_OUT_TYPES, "account_id"),
    "f.out_count_20m": lambda s, e, t: _count_window(s, e, t, 20, MONEY_OUT_TYPES, "account_id"),
    "f.out_count_25m": lambda s, e, t: _count_window(s, e, t, 25, MONEY_OUT_TYPES, "account_id"),
    "f.out_count_30m": lambda s, e, t: _count_window(s, e, t, 30, MONEY_OUT_TYPES, "account_id"),
    "f.out_cnt_60m": lambda s, e, t: _count_window(s, e, t, 60, MONEY_OUT_TYPES, "account_id"),
    # Outgoing sums (account_id)
    "f.out_sum_15m": lambda s, e, t: _sum_amount_window(s, e, t, 15, MONEY_OUT_TYPES, "account_id"),
    "f.out_sum_30m": lambda s, e, t: _sum_amount_window(s, e, t, 30, MONEY_OUT_TYPES, "account_id"),
    "f.out_sum_60m": lambda s, e, t: _sum_amount_window(s, e, t, 60, MONEY_OUT_TYPES, "account_id"),
    "f.out_sum_90m": lambda s, e, t: _sum_amount_window(s, e, t, 90, MONEY_OUT_TYPES, "account_id"),
    "f.out_sum_30m_inc": lambda s, e, t: _sum_amount_window(
        s, e, t, 30, MONEY_OUT_TYPES, "account_id", include_current=True
    ),
    "f.out_new_sum_90m": lambda s, e, t: _sum_amount_window(
        s, e, t, 90, {"TRANSFER"}, "account_id", extra_filter=_is_new_cp
    ),
    "f.tr_max_60m": lambda s, e, t: _max_amount_window(s, e, t, 60, {"TRANSFER"}, "account_id"),
    # Bills & MFS cash-outs
    "f.bills_20m": lambda s, e, t: _count_window(s, e, t, 20, {"BILL_PAY"}, "account_id"),
    "f.cashouts_10m": lambda s, e, t: _count_window(s, e, t, 10, {"MFS_CASHOUT"}, "account_id"),
    "f.cash_count_60m": lambda s, e, t: _count_window(s, e, t, 60, {"MFS_CASHOUT"}, "customer.id"),
    "f.cash_max_45m": lambda s, e, t: _max_amount_window(s, e, t, 45, {"MFS_CASHOUT"}, "account_id"),
    "f.agents_90m": lambda s, e, t: _distinct_window(
        s, e, t, 90, {"MFS_CASHOUT"}, "account_id", "agent_id", include_current=True
    ),
    # Card transactions (card_id)
    "f.card_cnt_5m": lambda s, e, t: _count_window(s, e, t, 5, {"CARD_TXN"}, "card_id"),
    "f.card_count_10m": lambda s, e, t: _count_window(s, e, t, 10, {"CARD_TXN"}, "card_id"),
    "f.card_txn_15m": lambda s, e, t: _count_window(s, e, t, 15, {"CARD_TXN"}, "card_id"),
    "f.card_30m": lambda s, e, t: _count_window(s, e, t, 30, {"CARD_TXN"}, "card_id"),
    "f.card_max_30m": lambda s, e, t: _max_amount_window(s, e, t, 30, {"CARD_TXN"}, "card_id"),
    "f.card_max_120m": lambda s, e, t: _max_amount_window(
        s, e, t, 120, {"CARD_TXN"}, "card_id", include_current=True
    ),
    "f.small_card_10m": lambda s, e, t: _count_window(
        s, e, t, 10, {"CARD_TXN"}, "card_id", extra_filter=_is_small_card
    ),
    # Logins & devices
    "f.failed_logins_20m": lambda s, e, t: _count_window(
        s, e, t, 20, {"LOGIN"}, "customer.id", extra_filter=_is_failed_login
    ),
    "f.failed_25m": lambda s, e, t: _count_window(
        s, e, t, 25, {"LOGIN"}, "customer.id", extra_filter=_is_failed_login
    ),
    "f.failed_logins_30m": lambda s, e, t: _count_window(
        s, e, t, 30, {"LOGIN"}, "customer.id", extra_filter=_is_failed_login
    ),
    "f.failed_logins_45m": lambda s, e, t: _count_window(
        s, e, t, 45, {"LOGIN"}, "customer.id", extra_filter=_is_failed_login
    ),
    "f.failed_logins_60m": lambda s, e, t: _count_window(
        s, e, t, 60, {"LOGIN"}, "customer.id", extra_filter=_is_failed_login
    ),
    "f.dev_fail_30m": lambda s, e, t: _count_window(
        s, e, t, 30, {"LOGIN"}, "device_id", extra_filter=_is_failed_login
    ),
    "f.devices_60m": lambda s, e, t: _distinct_window(
        s, e, t, 60, {"LOGIN"}, "customer.id", "device_id"
    ),
    "f.dev_people_60m": lambda s, e, t: _distinct_window(
        s, e, t, 60, {"LOGIN", "TRANSFER"}, "device_id", "customer.id"
    ),
    "f.dev_big_60m": lambda s, e, t: _count_window(
        s, e, t, 60, {"TRANSFER", "MFS_CASHOUT"}, "device_id", extra_filter=_is_big_amount
    ),
    "f.cust_amt_60m": lambda s, e, t: _sum_amount_window(
        s, e, t, 60, {"TRANSFER", "LOGIN"}, "customer.id"
    ),
    # Counterparty senders (counterparty.account_id)
    "f.cp_senders_30m": lambda s, e, t: _distinct_window(
        s, e, t, 30, {"TRANSFER"}, "counterparty.account_id", "account_id", include_current=True
    ),
    "f.senders_15m": lambda s, e, t: _distinct_window(
        s, e, t, 15, {"TRANSFER"}, "counterparty.account_id", "account_id", include_current=True
    ),
    "f.senders_to_cp_60m": lambda s, e, t: _distinct_window(
        s, e, t, 60, {"TRANSFER"}, "counterparty.account_id", "account_id", include_current=True
    ),
    "f.payers_60m": lambda s, e, t: _distinct_window(
        s, e, t, 60, {"TRANSFER"}, "counterparty.account_id", "account_id", include_current=False
    ),
    # Latest values
    "f.last_memo": lambda s, e, t: _latest_field(s, e, {"TRANSFER"}, "account_id", "memo"),
    "f.last_out_memo": lambda s, e, t: _latest_field(
        s, e, {"TRANSFER", "MFS_CASHOUT"}, "account_id", "memo"
    ),
    "f.last_reset_method": lambda s, e, t: _latest_field(
        s, e, {"PASSWORD_RESET"}, "customer.id", "method"
    ),
    "f.new_device": lambda s, e, t: _latest_field(
        s, e, {"DEVICE_CHANGE"}, "customer.id", "new_device_id"
    ),
    # Mins since
    "f.mins_since_sim_swap": lambda s, e, t: _mins_since(s, e, t, {"SIM_SWAP"}, "customer.id"),
    "f.mins_since_device_change": lambda s, e, t: _mins_since(
        s, e, t, {"DEVICE_CHANGE"}, "customer.id"
    ),
    "f.mins_since_reset": lambda s, e, t: _mins_since(
        s, e, t, {"PASSWORD_RESET"}, "customer.id"
    ),
    "f.mins_since_fail": lambda s, e, t: _mins_since(
        s, e, t, {"LOGIN"}, "customer.id", extra_filter=_is_failed_login
    ),
    "f.mins_since_login": lambda s, e, t: _mins_since(
        s, e, t, {"LOGIN"}, "customer.id", extra_filter=_is_success_login
    ),
    "f.mins_since_out": lambda s, e, t: _mins_since(s, e, t, MONEY_OUT_TYPES, "account_id"),
}

ALL_FEATURE_NAMES = set(FEATURE_DISPATCH.keys())


def compute_fact(session: SessionState, event: dict[str, Any], dt: datetime, fact_name: str) -> Any:
    if fact_name.startswith("event."):
        return get_event_fact(event, fact_name)
    if fact_name in BUILTIN_FACT_NAMES:
        return compute_builtin_fact(session, event, dt, fact_name)
    fn = FEATURE_DISPATCH.get(fact_name)
    if fn is not None:
        return fn(session, event, int(dt.timestamp()))
    return None
