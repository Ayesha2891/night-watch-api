from __future__ import annotations

import json
import re
from datetime import date, datetime
from typing import Any

KNOWN_TYPES = {
    "ANALYST_VERDICT",
    "BENEFICIARY_ADD",
    "BILL_PAY",
    "CARD_TXN",
    "DEVICE_CHANGE",
    "LOGIN",
    "MFS_CASHOUT",
    "PASSWORD_RESET",
    "REMITTANCE_IN",
    "RULES_UPDATE",
    "SALARY_CREDIT",
    "SESSION_END",
    "SESSION_START",
    "SIM_SWAP",
    "TRANSFER",
}

MONEY_IN_TYPES = {"SALARY_CREDIT", "REMITTANCE_IN"}
MONEY_OUT_TYPES = {"TRANSFER", "MFS_CASHOUT", "CARD_TXN", "BILL_PAY"}
MONEY_TYPES = MONEY_IN_TYPES | MONEY_OUT_TYPES

RAILS = {"NPSB", "BEFTN", "RTGS", "INTERNAL"}
ENTRY_MODES = {"ONLINE", "POS"}
VERDICTS = {"FRAUD", "LEGIT"}
SEGMENTS = {"STUDENT", "SALARIED", "BUSINESS", "ELDERLY", "EXPAT_FAMILY", "GENERAL"}
AGE_BANDS = {"18-25", "26-35", "36-45", "46-59", "60+"}

TS_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})\+06:00\Z")
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})\Z")


class ValidationError(Exception):
    def __init__(self, status_code: int, code: str) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code


def is_true_int(val: Any) -> bool:
    return type(val) is int


def parse_ts(val: Any) -> datetime:
    """Parse YYYY-MM-DDTHH:MM:SS+06:00 and verify it is a real calendar date/time."""
    if not isinstance(val, str):
        raise ValueError("not a string")
    m = TS_RE.match(val)
    if not m:
        raise ValueError("bad timestamp format")
    return datetime.fromisoformat(val)


def parse_date(val: Any) -> date:
    """Parse YYYY-MM-DD and verify it is a real calendar date."""
    if not isinstance(val, str):
        raise ValueError("not a string")
    if not DATE_RE.match(val):
        raise ValueError("bad date format")
    return date.fromisoformat(val)


def canonical_payload(data: dict[str, Any]) -> str:
    """Canonical JSON string ignoring received_at, preserving strict types (int vs bool)."""
    stripped = {k: v for k, v in data.items() if k != "received_at"}
    return json.dumps(stripped, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _require_fields(obj: dict[str, Any], fields: tuple[str, ...]) -> None:
    for f in fields:
        if f not in obj or obj[f] is None:
            raise ValidationError(400, "MISSING_FIELD")


def validate_static(data: Any) -> dict[str, Any]:
    """Run validation steps 1 through 4 (stateless checks before session lookup)."""
    # 1. Must be a JSON object
    if not isinstance(data, dict):
        raise ValidationError(400, "MALFORMED_JSON")

    # 2. type present (non-null) and string but not a known type -> UNKNOWN_TYPE
    ev_type = data.get("type")
    if ev_type is not None and isinstance(ev_type, str) and ev_type not in KNOWN_TYPES:
        raise ValidationError(400, "UNKNOWN_TYPE")

    # 3. Required fields absent or null -> MISSING_FIELD
    _require_fields(data, ("session_id", "seq", "type", "ts", "received_at"))

    if isinstance(ev_type, str):
        if ev_type == "ANALYST_VERDICT":
            _require_fields(data, ("ref_seq", "verdict"))
        elif ev_type == "BENEFICIARY_ADD":
            _require_fields(data, ("customer", "beneficiary"))
            if isinstance(data["beneficiary"], dict):
                _require_fields(data["beneficiary"], ("account_id", "bank", "name"))
        elif ev_type == "BILL_PAY":
            _require_fields(data, ("customer", "account_id", "amount", "biller_category"))
        elif ev_type == "CARD_TXN":
            _require_fields(data, ("customer", "account_id", "amount", "card_id", "merchant", "entry_mode"))
            if isinstance(data["merchant"], dict):
                _require_fields(data["merchant"], ("id", "category", "country"))
        elif ev_type == "DEVICE_CHANGE":
            _require_fields(data, ("customer", "old_device_id", "new_device_id"))
        elif ev_type == "LOGIN":
            _require_fields(data, ("customer", "device_id", "geo", "success"))
        elif ev_type == "MFS_CASHOUT":
            _require_fields(data, ("customer", "account_id", "amount", "agent_id", "geo"))
        elif ev_type == "PASSWORD_RESET":
            _require_fields(data, ("customer", "device_id", "method"))
        elif ev_type == "REMITTANCE_IN":
            _require_fields(data, ("customer", "account_id", "amount", "source_country"))
        elif ev_type == "RULES_UPDATE":
            _require_fields(data, ("rules",))
            if isinstance(data["rules"], dict):
                _require_fields(data["rules"], ("version", "default", "rules"))
                if isinstance(data["rules"]["default"], dict):
                    _require_fields(data["rules"]["default"], ("decision", "reason"))
        elif ev_type == "SALARY_CREDIT":
            _require_fields(data, ("customer", "account_id", "amount", "source"))
        elif ev_type == "SESSION_START":
            _require_fields(data, ("config",))
            cfg = data["config"]
            if isinstance(cfg, dict):
                _require_fields(
                    cfg,
                    ("night_start", "night_end", "hold_capacity_per_hour", "gap_timeout_ms", "accounts", "rules"),
                )
                if isinstance(cfg["accounts"], list):
                    for acc in cfg["accounts"]:
                        if isinstance(acc, dict):
                            _require_fields(acc, ("account_id", "customer_id", "balance"))
                if isinstance(cfg["rules"], dict):
                    _require_fields(cfg["rules"], ("version", "default", "rules"))
                    if isinstance(cfg["rules"]["default"], dict):
                        _require_fields(cfg["rules"]["default"], ("decision", "reason"))
        elif ev_type == "SIM_SWAP":
            _require_fields(data, ("customer",))
        elif ev_type == "TRANSFER":
            _require_fields(data, ("customer", "account_id", "amount", "rail", "device_id", "geo", "counterparty"))
            cp = data["counterparty"]
            if isinstance(cp, dict):
                _require_fields(cp, ("account_id", "bank", "name"))
                # first_seen key MUST exist, value may be null
                if "first_seen" not in cp:
                    raise ValidationError(400, "MISSING_FIELD")

        # Customer block check (for all event types that carry customer)
        if "customer" in data and isinstance(data["customer"], dict):
            _require_fields(
                data["customer"],
                ("id", "segment", "age_band", "account_age_days", "last_active_days", "avg_monthly_out", "home_geo"),
            )

    # 4. Wrong type / impossible value -> INVALID_FIELD
    if not isinstance(data["session_id"], str) or not data["session_id"]:
        raise ValidationError(400, "INVALID_FIELD")
    if not is_true_int(data["seq"]) or data["seq"] < 1:
        raise ValidationError(400, "INVALID_FIELD")
    if not isinstance(ev_type, str):
        raise ValidationError(400, "INVALID_FIELD")

    try:
        parse_ts(data["ts"])
        parse_ts(data["received_at"])
    except ValueError:
        raise ValidationError(400, "INVALID_FIELD")

    if "customer" in data and ev_type not in {"ANALYST_VERDICT", "RULES_UPDATE", "SESSION_END", "SESSION_START"}:
        cust = data["customer"]
        if not isinstance(cust, dict):
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(cust["id"], str) or not isinstance(cust["home_geo"], str):
            raise ValidationError(400, "INVALID_FIELD")
        if cust["segment"] not in SEGMENTS or cust["age_band"] not in AGE_BANDS:
            raise ValidationError(400, "INVALID_FIELD")
        if (
            not is_true_int(cust["account_age_days"])
            or cust["account_age_days"] < 0
            or not is_true_int(cust["last_active_days"])
            or cust["last_active_days"] < 0
            or not is_true_int(cust["avg_monthly_out"])
            or cust["avg_monthly_out"] < 0
        ):
            raise ValidationError(400, "INVALID_FIELD")

    if ev_type in MONEY_TYPES:
        if not isinstance(data["account_id"], str):
            raise ValidationError(400, "INVALID_FIELD")
        if not is_true_int(data["amount"]) or data["amount"] <= 0:
            raise ValidationError(400, "INVALID_FIELD")

    if ev_type == "TRANSFER":
        if data["rail"] not in RAILS:
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(data["device_id"], str) or not isinstance(data["geo"], str):
            raise ValidationError(400, "INVALID_FIELD")
        cp = data["counterparty"]
        if not isinstance(cp, dict):
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(cp["account_id"], str) or not isinstance(cp["bank"], str) or not isinstance(cp["name"], str):
            raise ValidationError(400, "INVALID_FIELD")
        if cp["first_seen"] is not None:
            try:
                parse_date(cp["first_seen"])
            except ValueError:
                raise ValidationError(400, "INVALID_FIELD")
        if "memo" in data and data["memo"] is not None and not isinstance(data["memo"], str):
            raise ValidationError(400, "INVALID_FIELD")

    elif ev_type == "MFS_CASHOUT":
        if not isinstance(data["agent_id"], str) or not isinstance(data["geo"], str):
            raise ValidationError(400, "INVALID_FIELD")
        if "memo" in data and data["memo"] is not None and not isinstance(data["memo"], str):
            raise ValidationError(400, "INVALID_FIELD")

    elif ev_type == "CARD_TXN":
        if not isinstance(data["card_id"], str) or data["entry_mode"] not in ENTRY_MODES:
            raise ValidationError(400, "INVALID_FIELD")
        merch = data["merchant"]
        if not isinstance(merch, dict):
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(merch["id"], str) or not isinstance(merch["category"], str) or not isinstance(merch["country"], str):
            raise ValidationError(400, "INVALID_FIELD")

    elif ev_type == "BILL_PAY":
        if not isinstance(data["biller_category"], str):
            raise ValidationError(400, "INVALID_FIELD")

    elif ev_type == "SALARY_CREDIT":
        if not isinstance(data["source"], str):
            raise ValidationError(400, "INVALID_FIELD")

    elif ev_type == "REMITTANCE_IN":
        if not isinstance(data["source_country"], str):
            raise ValidationError(400, "INVALID_FIELD")

    elif ev_type == "LOGIN":
        if not isinstance(data["device_id"], str) or not isinstance(data["geo"], str):
            raise ValidationError(400, "INVALID_FIELD")
        if type(data["success"]) is not bool:
            raise ValidationError(400, "INVALID_FIELD")

    elif ev_type == "DEVICE_CHANGE":
        if not isinstance(data["old_device_id"], str) or not isinstance(data["new_device_id"], str):
            raise ValidationError(400, "INVALID_FIELD")

    elif ev_type == "PASSWORD_RESET":
        if not isinstance(data["device_id"], str) or not isinstance(data["method"], str):
            raise ValidationError(400, "INVALID_FIELD")

    elif ev_type == "BENEFICIARY_ADD":
        ben = data["beneficiary"]
        if not isinstance(ben, dict):
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(ben["account_id"], str) or not isinstance(ben["bank"], str) or not isinstance(ben["name"], str):
            raise ValidationError(400, "INVALID_FIELD")

    elif ev_type == "ANALYST_VERDICT":
        if not is_true_int(data["ref_seq"]):
            raise ValidationError(400, "INVALID_FIELD")
        if data["verdict"] not in VERDICTS:
            raise ValidationError(400, "INVALID_FIELD")

    elif ev_type == "RULES_UPDATE":
        _validate_ruleset_shape(data["rules"])

    elif ev_type == "SESSION_START":
        if data["seq"] != 1:
            raise ValidationError(400, "INVALID_FIELD")
        cfg = data["config"]
        if not isinstance(cfg, dict):
            raise ValidationError(400, "INVALID_FIELD")
        try:
            parse_ts(cfg["night_start"])
            parse_ts(cfg["night_end"])
        except ValueError:
            raise ValidationError(400, "INVALID_FIELD")
        if not is_true_int(cfg["hold_capacity_per_hour"]) or cfg["hold_capacity_per_hour"] < 0:
            raise ValidationError(400, "INVALID_FIELD")
        if not is_true_int(cfg["gap_timeout_ms"]) or cfg["gap_timeout_ms"] < 0:
            raise ValidationError(400, "INVALID_FIELD")
        if not isinstance(cfg["accounts"], list):
            raise ValidationError(400, "INVALID_FIELD")
        for acc in cfg["accounts"]:
            if not isinstance(acc, dict):
                raise ValidationError(400, "INVALID_FIELD")
            if (
                not isinstance(acc["account_id"], str)
                or not isinstance(acc["customer_id"], str)
                or not is_true_int(acc["balance"])
                or acc["balance"] < 0
            ):
                raise ValidationError(400, "INVALID_FIELD")
        _validate_ruleset_shape(cfg["rules"])

    return data


def _validate_ruleset_shape(ruleset: Any) -> None:
    if not isinstance(ruleset, dict):
        raise ValidationError(400, "INVALID_FIELD")
    if not isinstance(ruleset.get("version"), str):
        raise ValidationError(400, "INVALID_FIELD")
    default = ruleset.get("default")
    if not isinstance(default, dict):
        raise ValidationError(400, "INVALID_FIELD")
    if not isinstance(default.get("decision"), str) or not isinstance(default.get("reason"), str):
        raise ValidationError(400, "INVALID_FIELD")
    if not isinstance(ruleset.get("rules"), list):
        raise ValidationError(400, "INVALID_FIELD")
