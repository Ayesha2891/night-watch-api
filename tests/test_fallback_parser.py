from __future__ import annotations

from fallback_parser import parse_rule_text


def test_fallback_parser_conventions():
    # contains_any with Bangla + exact string + not_in single-element list
    r1 = parse_rule_text(
        'If the memo contains any of these, ignoring case: "টাকা", "bonus", and the merchant\'s country is none of these: "BD", then hold it for the analysts as mule activity, and keep checking the rest.'
    )
    assert r1 == {
        "when": {
            "all": [
                {"fact": "event.memo", "op": "contains_any", "value": ["টাকা", "bonus"]},
                {"fact": "event.merchant.country", "op": "not_in", "value": ["BD"]},
            ]
        },
        "then": {"decision": "HOLD", "reason": "MULE_ACTIVITY"},
        "stop": False,
    }

    # Negation + either/or + enum shorthands
    r2 = parse_rule_text(
        "If it is not the case that either it is sent by RTGS or the available balance is less than 1000 Taka, then decline it as a social engineering scam, and don't check any further rules."
    )
    assert r2 == {
        "when": {
            "not": {
                "any": [
                    {"fact": "event.rail", "op": "eq", "value": "RTGS"},
                    {"fact": "account.balance", "op": "lt", "value": 1000},
                ]
            }
        },
        "then": {"decision": "DECLINE", "reason": "SOCIAL_ENGINEERING_SCAM"},
        "stop": True,
    }

    # is_missing + empty list
    r3 = parse_rule_text(
        "If the memo is missing or null, and the biller category is one of an empty list of values, which is never true, then approve it with no fraud reason, and keep checking the rest."
    )
    assert r3 == {
        "when": {
            "all": [
                {"fact": "event.memo", "op": "is_missing", "value": None},
                {"fact": "event.biller_category", "op": "in", "value": []},
            ]
        },
        "then": {"decision": "APPROVE", "reason": "NONE"},
        "stop": False,
    }
