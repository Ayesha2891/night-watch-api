from __future__ import annotations

import re
from typing import Any

# Plain-English enum shorthands -> (fact, value)
SHORTHAND_ENUM_LEAVES: list[tuple[re.Pattern[str], str, Any]] = [
    (re.compile(r"\b(?:sent by|over|via)\s+(NPSB|BEFTN|RTGS|INTERNAL)\b", re.I), "event.rail", lambda m: m.group(1).upper()),
    (re.compile(r"\b(?:elderly customers?|segment is elderly)\b", re.I), "event.customer.segment", lambda m: "ELDERLY"),
    (re.compile(r"\b(?:student customers?|segment is student)\b", re.I), "event.customer.segment", lambda m: "STUDENT"),
    (re.compile(r"\b(?:salaried customers?|segment is salaried)\b", re.I), "event.customer.segment", lambda m: "SALARIED"),
    (re.compile(r"\b(?:business customers?|segment is business)\b", re.I), "event.customer.segment", lambda m: "BUSINESS"),
    (re.compile(r"\b(?:expat family customers?|segment is expat[_ ]family)\b", re.I), "event.customer.segment", lambda m: "EXPAT_FAMILY"),
    (re.compile(r"\b(?:general customers?|segment is general)\b", re.I), "event.customer.segment", lambda m: "GENERAL"),
    (re.compile(r"\baged 60 or more\b", re.I), "event.customer.age_band", lambda m: "60+"),
    (re.compile(r"\baged (18-25|26-35|36-45|46-59)\b", re.I), "event.customer.age_band", lambda m: m.group(1)),
    (re.compile(r"\b(?:made |used )?online\b", re.I), "event.entry_mode", lambda m: "ONLINE"),
    (re.compile(r"\b(?:at a |in-person |)pos\b", re.I), "event.entry_mode", lambda m: "POS"),
]

# Fact pattern matching (ordered from most specific to least specific)
FEATURE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # SIM swap / device change / reset / fail / login / out mins_since
    (re.compile(r"\b(?:sim\s+(?:was\s+swapped|swap)|latest\s+sim\s+swap)\b", re.I), "f.mins_since_sim_swap"),
    (re.compile(r"\b(?:device\s+(?:was\s+changed|change)|latest\s+device\s+change)\b", re.I), "f.mins_since_device_change"),
    (re.compile(r"\b(?:password\s+(?:was\s+reset|reset)|latest\s+password\s+reset)\b", re.I), "f.mins_since_reset"),
    (re.compile(r"\b(?:latest|last)\s+failed\s+login\b", re.I), "f.mins_since_fail"),
    (re.compile(r"\b(?:latest|last)\s+successful\s+login\b", re.I), "f.mins_since_login"),
    (re.compile(r"\b(?:latest|last)\s+outgoing\s+payment\b", re.I), "f.mins_since_out"),
    # Latest values
    (re.compile(r"\b(?:last|latest)(?:\s+earlier)?\s+transfer(?:'s)?\s+memo\b|\bmemo\s+of\s+the\s+latest\s+(?:earlier\s+)?transfer\b", re.I), "f.last_memo"),
    (re.compile(r"\bmemo\s+of\s+the\s+latest\s+(?:earlier\s+)?(?:transfer\s+or\s+mfs\s+cash-?out|outgoing)\b", re.I), "f.last_out_memo"),
    (re.compile(r"\b(?:last|latest)\s+(?:password\s+)?reset\s+method\b", re.I), "f.last_reset_method"),
    (re.compile(r"\b(?:new\s+device\s+(?:from|of)\s+the\s+latest\s+device\s+change|latest\s+new\s+device)\b", re.I), "f.new_device"),
]


def _extract_outcome(text: str) -> tuple[dict[str, Any], bool, str] | None:
    low = text.lower()

    # Stop flag
    if re.search(r"\b(?:don't|do not)\s+check\s+any\s+further\s+rules\b", low):
        stop = True
    elif re.search(r"\bkeep\s+checking\s+the\s+rest\b", low):
        stop = False
    else:
        return None

    # Decision
    if re.search(r"\bdecline\s+it\b", low):
        decision = "DECLINE"
    elif re.search(r"\bhold\s+it\b", low):
        decision = "HOLD"
    elif re.search(r"\bapprove\s+it\b", low):
        decision = "APPROVE"
    else:
        return None

    # Reason
    reason_map = [
        (r"\bas\s+an?\s+account\s+takeover\b", "ACCOUNT_TAKEOVER"),
        (r"\bas\s+mule\s+activity\b", "MULE_ACTIVITY"),
        (r"\bas\s+a\s+social\s+engineering\s+scam\b", "SOCIAL_ENGINEERING_SCAM"),
        (r"\bas\s+card\s+testing\b", "CARD_TESTING"),
        (r"\bas\s+a\s+dormant\s+reactivation\b", "DORMANT_REACTIVATION"),
        (r"\bwith\s+no\s+fraud\s+reason\b", "NONE"),
    ]
    reason = None
    for pat, code in reason_map:
        if re.search(pat, low):
            reason = code
            break
    if reason is None:
        return None

    freeze = decision == "DECLINE" and bool(re.search(r"\bfreeze\s+the\s+account\b", low))
    then = {"decision": decision, "reason": reason}
    if freeze:
        then["freeze"] = True

    # Strip outcome sentences/clauses to isolate condition text
    cond = text.strip()
    # Remove trailing stop sentence "Once that matches, ..."
    cond = re.sub(
        r"\.\s*(?:once\s+that\s+matches,\s*)?(?:don't|do\s+not)\s+check\s+any\s+further\s+rules\.?$",
        "",
        cond,
        flags=re.I | re.S,
    )
    cond = re.sub(
        r"\.\s*(?:once\s+that\s+matches,\s*)?keep\s+checking\s+the\s+rest\.?$",
        "",
        cond,
        flags=re.I | re.S,
    )
    # Check leading outcome-first form BEFORE trailing outcome stripping:
    # "Decline it as ... when <cond>" / "Hold it ... if <cond>"
    m_lead = re.match(
        r"^(?:approve|hold|decline)\s+it\b[^.]*?\b(?:when|if)\b\s*(.+)$",
        cond,
        flags=re.I | re.S,
    )
    if m_lead:
        cond = m_lead.group(1)
    else:
        # Remove trailing ", then <outcome>..." or ", (hold|approve|decline) it ..."
        cond = re.sub(
            r",?\s*\bthen\s+(?:approve|hold|decline)\s+it\b.*$",
            "",
            cond,
            flags=re.I | re.S,
        )
        cond = re.sub(
            r",?\s*\b(?:approve|hold|decline)\s+it\s+(?:for\s+the\s+analysts\s+)?(?:as\s+|with\s+).*$",
            "",
            cond,
            flags=re.I | re.S,
        )

    cond = cond.strip().rstrip(".").strip()
    return then, stop, cond


def _mask_quotes_and_parens(s: str) -> tuple[str, list[str], list[str]]:
    quotes: list[str] = []
    parens: list[str] = []

    def _q_sub(m: re.Match[str]) -> str:
        quotes.append(m.group(1))
        return f"__Q{len(quotes) - 1}__"

    s = re.sub(r'"([^"]*)"', _q_sub, s)

    def _p_sub(m: re.Match[str]) -> str:
        parens.append(m.group(0))
        return f"__P{len(parens) - 1}__"

    s = re.sub(r"\([^()]*\)", _p_sub, s)
    return s, quotes, parens


def _unmask(s: str, quotes: list[str], parens: list[str]) -> str:
    for idx, p in enumerate(parens):
        s = s.replace(f"__P{idx}__", p)
    for idx, q in enumerate(quotes):
        s = s.replace(f"__Q{idx}__", f'"{q}"')
    return s


def _split_top_level_and(masked: str) -> list[str]:
    # Handle ", and on top of both of those " or ", and " or " and " (not inside __Q/__P, not "and freeze" already stripped)
    # Protect "either ... or ..." blocks by scanning tokens
    parts: list[str] = []
    # Normalize "on top of both of those" separator
    s = re.sub(r",?\s*\band\s+on\s+top\s+of\s+both\s+of\s+those\b\s*", " __SEP_AND__ ", masked, flags=re.I)
    # Replace ", and " when not followed by "keep"/"don't"
    s = re.sub(r",\s*\band\s+", " __SEP_AND__ ", s, flags=re.I)
    # Replace standalone " and " when not part of "both ... and ..." inside same leaf
    # If there is "either " before an " or ", keep that whole "either ... or ..." together unless a ", " separates
    tokens = s.split(" __SEP_AND__ ")
    for tok in tokens:
        tok = tok.strip()
        if not tok:
            continue
        # Handle "both A and B"
        m_both = re.match(r"^both\s+(.+?)\s+and\s+(.+)$", tok, flags=re.I)
        if m_both:
            parts.append(m_both.group(1).strip())
            parts.append(m_both.group(2).strip())
            continue
        # Handle comma-separated clauses in "three things: A, B, and C" or "A, B"
        if ", " in tok and not re.search(r"\b(?:is one of|is none of|contains any)\b", tok, flags=re.I):
            sub_chunks = [c.strip() for c in tok.split(", ") if c.strip()]
            # Only split on commas if each chunk looks like a clause (has a verb/comparison)
            if len(sub_chunks) > 1 and all(
                re.search(r"\b(?:is|was|are|were|has|have|had|made|sent|paid|equals|more|less|at least|no more|missing|transfer|either|both)\b", c, flags=re.I)
                for c in sub_chunks
            ):
                parts.extend(sub_chunks)
                continue
        # Simple "A and B" when neither side has "either" spanning across "and"
        if " and " in tok.lower() and not re.search(r"\beither\b", tok, flags=re.I):
            sub = re.split(r"\s+\band\b\s+", tok, flags=re.I)
            if len(sub) > 1 and all(
                re.search(r"\b(?:is|was|are|were|has|have|had|made|sent|paid|equals|more|less|at least|no more|missing|transfer|either|both)\b", c, flags=re.I)
                for c in sub
            ):
                parts.extend(s_part.strip() for s_part in sub)
                continue
        parts.append(tok)
    return parts


def _parse_value_token(tok: str, quotes: list[str]) -> Any:
    t = tok.strip().rstrip(".").strip()
    m_num = re.match(r"^the number (-?\d+)$", t, flags=re.I)
    if m_num:
        return int(m_num.group(1))
    m_str = re.match(r"^the string __Q(\d+)__$", t, flags=re.I)
    if m_str:
        return quotes[int(m_str.group(1))]
    m_q = re.match(r"^__Q(\d+)__$", t)
    if m_q:
        return quotes[int(m_q.group(1))]
    if t.lower() == "true":
        return True
    if t.lower() == "false":
        return False
    if t.lower() == "null":
        return None
    if re.match(r"^-?\d+$", t):
        return int(t)
    return t


def _parse_leaf(clause_masked: str, quotes: list[str], parens: list[str]) -> dict[str, Any] | None:
    c = clause_masked.strip()
    c_full = _unmask(c, quotes, parens)
    low = c_full.lower()

    # Special compound leaf: "it's a transfer to a payee they/this customer has never paid before"
    if re.search(r"\btransfer\s+to\s+a\s+payee\b.*\bnever\s+paid\s+before\b", low):
        return {"fact": "counterparty.is_new", "op": "eq", "value": True}

    # Empty list / empty group
    if re.search(r"\ball\s+of\s+an\s+empty\s+list\s+of\s+conditions\b", low):
        return {"all": []}
    if re.search(r"\b(?:any\s+)?one\s+of\s+an\s+empty\s+list\s+of\s+conditions\b", low):
        return {"any": []}

    # Shorthand enums
    for pat, fact, val_fn in SHORTHAND_ENUM_LEAVES:
        m = pat.search(c_full)
        if m:
            return {"fact": fact, "op": "eq", "value": val_fn(m)}

    # Identify operator and extract value
    op: str | None = None
    val: Any = None

    if re.search(r"\bis\s+missing\s+or\s+null\b", low):
        op = "is_missing"
        val = None
    elif re.search(r"\bis\s+one\s+of\s+an\s+empty\s+list\b", low):
        op = "in"
        val = []
    elif re.search(r"\bis\s+none\s+of\s+an\s+empty\s+list\b", low):
        op = "not_in"
        val = []
    elif m := re.search(r"\bcontains\s+any\s+of\s+these,\s*ignoring\s+case:\s*(.+)$", c, flags=re.I):
        op = "contains_any"
        items = [x.strip() for x in m.group(1).split(",") if x.strip()]
        val = [str(_parse_value_token(x, quotes)) for x in items]
    elif m := re.search(r"\bis\s+one\s+of(?:\s+these)?:\s*(.+)$", c, flags=re.I):
        op = "in"
        items = [x.strip() for x in m.group(1).split(",") if x.strip()]
        val = [_parse_value_token(x, quotes) for x in items]
    elif m := re.search(r"\bis\s+none\s+of(?:\s+these)?:\s*(.+)$", c, flags=re.I):
        op = "not_in"
        items = [x.strip() for x in m.group(1).split(",") if x.strip()]
        val = [_parse_value_token(x, quotes) for x in items]
    elif m := re.search(r"\b(?:is\s+not\s+equal\s+to|is\s+something\s+other\s+than)\s+(.+)$", c, flags=re.I):
        op = "neq"
        val = _parse_value_token(m.group(1), quotes)
    elif m := re.search(r"(-?\d+)\s+(?:Taka|minutes|times)?\s*(?:ago\s+)?or\s+more\b", low):
        op = "gte"
        val = int(m.group(1))
    elif m := re.search(r"\bat\s+least\s+(-?\d+)\b", low):
        op = "gte"
        val = int(m.group(1))
    elif m := re.search(r"(-?\d+)\s+(?:Taka|minutes|times)?\s*(?:ago\s+)?or\s+less\b", low):
        op = "lte"
        val = int(m.group(1))
    elif m := re.search(r"\bno\s+more\s+than\s+(-?\d+)\b", low):
        op = "lte"
        val = int(m.group(1))
    elif m := re.search(r"\bmore\s+than\s+(-?\d+)\b", low):
        op = "gt"
        val = int(m.group(1))
    elif m := re.search(r"\bless\s+than\s+(-?\d+)\b", low):
        op = "lt"
        val = int(m.group(1))
    elif m := re.search(r"\b(?:is\s+equal\s+to|equals|is)\s+(the number -?\d+|the string __Q\d+__|__Q\d+__|true|false|null|-?\d+)\b", c, flags=re.I):
        op = "eq"
        val = _parse_value_token(m.group(1), quotes)

    if op is None:
        return None

    # Identify fact name
    fact = _identify_fact(low)
    if fact is None:
        return None

    return {"fact": fact, "op": op, "value": val}


def _identify_fact(low: str) -> str | None:
    # Check windowed features first
    m_win = re.search(r"\bin\s+the\s+(\d+)\s+minutes\s+before\b", low)
    win = int(m_win.group(1)) if m_win else None

    if win is not None:
        if "outgoing payment" in low and ("total" in low or "sum" in low or "amount" in low):
            if "including this" in low or "including the current" in low:
                if win == 30:
                    return "f.out_sum_30m_inc"
            if win in (15, 30, 60, 90):
                return f"f.out_sum_{win}m"
        if ("transfer" in low and ("never paid" in low or "first_seen" in low or "new payee" in low)) and ("total" in low or "sum" in low) and win == 90:
            return "f.out_new_sum_90m"
        if "outgoing payment" in low:
            if win in (10, 15, 20, 25, 30):
                return f"f.out_count_{win}m"
            if win == 60:
                return "f.out_cnt_60m"
        if ("failed to log in" in low or "failed login" in low):
            if "same device" in low and win == 30:
                return "f.dev_fail_30m"
            if win == 25:
                return "f.failed_25m"
            if win in (20, 30, 45, 60):
                return f"f.failed_logins_{win}m"
        if ("different" in low or "distinct" in low) and "device" in low and "login" in low and win == 60:
            return "f.devices_60m"
        if ("different" in low or "distinct" in low) and "customer" in low and "device" in low and win == 60:
            return "f.dev_people_60m"
        if ("at least 10000" in low or "10000 or more" in low) and "device" in low and win == 60:
            return "f.dev_big_60m"
        if ("total" in low or "sum" in low) and ("transfer" in low and "login" in low) and win == 60:
            return "f.cust_amt_60m"
        if "card payment" in low:
            if ("largest" in low or "max" in low):
                if win in (30, 120):
                    return f"f.card_max_{win}m"
            if ("at most 100" in low or "100 or less" in low) and win == 10:
                return "f.small_card_10m"
            if win == 5:
                return "f.card_cnt_5m"
            if win == 10:
                return "f.card_count_10m"
            if win == 15:
                return "f.card_txn_15m"
            if win == 30:
                return "f.card_30m"
        if "bill payment" in low and win == 20:
            return "f.bills_20m"
        if "mfs cash-out" in low or "mfs cashout" in low:
            if ("different" in low or "distinct" in low) and "agent" in low and win == 90:
                return "f.agents_90m"
            if ("largest" in low or "max" in low) and win == 45:
                return "f.cash_max_45m"
            if "customer" in low and win == 60:
                return "f.cash_count_60m"
            if win == 10:
                return "f.cashouts_10m"
        if "largest" in low and "transfer" in low and win == 60:
            return "f.tr_max_60m"
        if ("different" in low or "distinct" in low) and ("sender" in low or "sending account" in low or "payer" in low):
            if win == 15:
                return "f.senders_15m"
            if win == 30:
                return "f.cp_senders_30m"
            if win == 60:
                return "f.payers_60m" if "earlier" in low and "also" not in low else "f.senders_to_cp_60m"

    for pat, fname in FEATURE_PATTERNS:
        if pat.search(low):
            return fname

    # Built-in facts
    if "available balance" in low or "account balance" in low:
        return "account.balance"
    if "dhaka" in low and "hour" in low:
        return "txn.hour"
    if "home" in low and ("city" in low or "district" in low or "location" in low):
        return "txn.geo_is_home"
    if "percentage" in low and "monthly" in low:
        return "txn.amount_pct_of_monthly_avg"
    if "never paid before" in low or "payee is new" in low:
        return "counterparty.is_new"
    if "confirmed" in low and "fraudster" in low:
        return "counterparty.confirmed_fraud"
    if "beneficiary" in low and "minutes" in low:
        return "counterparty.mins_since_beneficiary_add"
    if "first paid this payee" in low and "days" in low:
        return "counterparty.first_seen_days"

    # Common event fields
    if "account age" in low or "account was opened" in low:
        return "event.customer.account_age_days"
    if "last active" in low or "days since" in low and "active" in low:
        return "event.customer.last_active_days"
    if "average monthly" in low:
        return "event.customer.avg_monthly_out"
    if "home city" in low or "home district" in low or "usual city" in low:
        return "event.customer.home_geo"
    if "customer segment" in low or "customer's segment" in low:
        return "event.customer.segment"
    if "age band" in low:
        return "event.customer.age_band"
    if "payee's bank" in low or "counterparty bank" in low:
        return "event.counterparty.bank"
    if "payee's name" in low or "counterparty name" in low:
        return "event.counterparty.name"
    if "payee's account" in low or "counterparty account" in low:
        return "event.counterparty.account_id"
    if re.search(r"\b(?:the\s+)?amount\b", low):
        return "event.amount"
    if re.search(r"\b(?:the\s+)?memo\b", low):
        return "event.memo"
    if re.search(r"\b(?:the\s+)?rail\b", low):
        return "event.rail"
    if re.search(r"\bmerchant(?:'s)?\s+country\b", low):
        return "event.merchant.country"
    if re.search(r"\bmerchant(?:'s)?\s+category\b", low):
        return "event.merchant.category"
    if re.search(r"\bentry\s+mode\b", low):
        return "event.entry_mode"
    if re.search(r"\bbiller\s+category\b", low):
        return "event.biller_category"
    if re.search(r"\bsource\s+country\b", low):
        return "event.source_country"
    if re.search(r"\bsalary\s+source\b|\bwho\s+paid\s+the\s+salary\b", low):
        return "event.source"
    if re.search(r"\bevent\s+type\b", low):
        return "event.type"
    if re.search(r"\b(?:city|district|location|geo)\b", low):
        return "event.geo"
    if re.search(r"\breset\s+method\b", low):
        return "event.method"

    return None


def _parse_condition(cond_masked: str, quotes: list[str], parens: list[str]) -> dict[str, Any] | None:
    s = cond_masked.strip()
    # Strip leading "if ", "when ", "when X things come together: ", "all of these: ", "any one of these: "
    s = re.sub(r"^(?:if|when)\s+", "", s, flags=re.I)

    if m := re.match(r"^(?:(?:two|three|four|five|\d+)\s+things|all\s+of\s+these):\s*(.+)$", s, flags=re.I):
        inner = m.group(1)
        parts = _split_top_level_and(inner)
        children = [_parse_condition(p, quotes, parens) for p in parts]
        if any(c is None for c in children):
            return None
        return {"all": children}  # type: ignore[dict-item]

    if m := re.match(r"^any\s+one\s+of\s+these:\s*(.+)$", s, flags=re.I):
        inner = m.group(1)
        parts = [p.strip() for p in re.split(r",\s*(?:or\s+)?|\s+or\s+", inner) if p.strip()]
        children = [_parse_condition(p, quotes, parens) for p in parts]
        if any(c is None for c in children):
            return None
        return {"any": children}  # type: ignore[dict-item]

    if m := re.match(r"^it\s+is\s+not\s+the\s+case\s+that\s+(.+)$", s, flags=re.I):
        child = _parse_condition(m.group(1), quotes, parens)
        return {"not": child} if child is not None else None

    # Check if top-level AND split produces > 1 part
    and_parts = _split_top_level_and(s)
    if len(and_parts) > 1:
        children = [_parse_condition(p, quotes, parens) for p in and_parts]
        if any(c is None for c in children):
            return None
        return {"all": children}  # type: ignore[dict-item]

    # Check "either A or B"
    m_either = re.match(r"^either\s+(.+)$", s, flags=re.I)
    if m_either:
        body = m_either.group(1)
        # Protect "X or more" / "X or less" / "missing or null" before splitting on " or "
        prot = re.sub(r"\bor\s+(more|less|null)\b", r"__OR_\1__", body, flags=re.I)
        or_parts = [re.sub(r"__OR_(more|less|null)__", r"or \1", p, flags=re.I).strip() for p in re.split(r"\s+\bor\b\s+", prot, flags=re.I)]
        if len(or_parts) > 1:
            children = [_parse_condition(p, quotes, parens) for p in or_parts]
            if any(c is None for c in children):
                return None
            return {"any": children}  # type: ignore[dict-item]

    return _parse_leaf(s, quotes, parens)


def parse_rule_text(text: str) -> dict[str, Any] | None:
    """Deterministic desk-convention parser (fallback if LLM fails or no API key)."""
    extracted = _extract_outcome(text)
    if extracted is None:
        return None
    then, stop, cond_text = extracted
    masked, quotes, parens = _mask_quotes_and_parens(cond_text)
    when = _parse_condition(masked, quotes, parens)
    if when is None:
        return None
    return {"when": when, "then": then, "stop": stop}
