from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from validation import MONEY_TYPES, ValidationError, canonical_payload, parse_ts

ResponseTuple = tuple[int, dict[str, Any]]
ProcessFn = Callable[["SessionState", dict[str, Any], float], Awaitable[ResponseTuple]]


@dataclass
class BufferedEvent:
    seq: int
    event: dict[str, Any]
    canon_payload: str
    future: asyncio.Future[ResponseTuple]
    buffered_at: float


@dataclass
class AccountState:
    account_id: str
    customer_id: str
    opening_balance: int
    available_balance: int
    frozen: bool = False


@dataclass
class HoldRecord:
    seq: int
    account_id: str
    amount: int
    is_internal_transfer: bool
    counterparty_account_id: str | None
    resolved: bool = False


@dataclass
class SessionState:
    session_id: str
    config: dict[str, Any]
    gap_timeout_ms: int
    hold_capacity_per_hour: int
    accounts: dict[str, AccountState] = field(default_factory=dict)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    # Ordering & idempotency
    next_seq: int = 1
    buffer: dict[int, BufferedEvent] = field(default_factory=dict)
    results: dict[int, ResponseTuple] = field(default_factory=dict)
    payloads: dict[int, str] = field(default_factory=dict)
    given_up: set[int] = field(default_factory=set)

    # Ledger, holds, fraud state, rules, history
    holds: dict[int, HoldRecord] = field(default_factory=dict)
    hold_counts_by_hour: dict[tuple[Any, int], int] = field(default_factory=dict)
    confirmed_fraud_payees: set[str] = field(default_factory=set)
    compiled_ruleset: dict[str, Any] | None = None
    history: list[dict[str, Any]] = field(default_factory=list)
    history_by_seq: dict[int, dict[str, Any]] = field(default_factory=dict)


def _create_session_state(event: dict[str, Any]) -> SessionState:
    cfg = event["config"]
    accounts: dict[str, AccountState] = {}
    for acc in cfg["accounts"]:
        aid = acc["account_id"]
        bal = acc["balance"]
        accounts[aid] = AccountState(
            account_id=aid,
            customer_id=acc["customer_id"],
            opening_balance=bal,
            available_balance=bal,
            frozen=False,
        )
    return SessionState(
        session_id=event["session_id"],
        config=cfg,
        gap_timeout_ms=cfg["gap_timeout_ms"],
        hold_capacity_per_hour=cfg["hold_capacity_per_hour"],
        accounts=accounts,
    )


class SessionManager:
    def __init__(self, process_fn: ProcessFn) -> None:
        self.sessions: dict[str, SessionState] = {}
        self.process_fn = process_fn

    async def handle_event(self, data: dict[str, Any]) -> ResponseTuple:
        start_mono = time.monotonic()
        deadline = start_mono + 6.5

        session_id: str = data["session_id"]
        ev_type: str = data["type"]
        seq: int = data["seq"]
        canon = canonical_payload(data)

        # Precompute parsed timestamp on event copy/dict or helper? Keep original event untouched;
        # attach _ts_epoch and _ts_dt? Better not mutate data; store parsed ts alongside or compute cleanly.
        session = self.sessions.get(session_id)
        if session is None:
            if ev_type != "SESSION_START":
                raise ValidationError(400, "UNKNOWN_SESSION")
            if seq != 1:
                raise ValidationError(400, "INVALID_FIELD")
            session = _create_session_state(data)
            self.sessions[session_id] = session

        wait_future: asyncio.Future[ResponseTuple] | None = None

        async with session.lock:
            # 6. Account check (only for money events)
            if ev_type in MONEY_TYPES:
                if data["account_id"] not in session.accounts:
                    raise ValidationError(400, "UNKNOWN_ACCOUNT")
                if ev_type == "TRANSFER" and data["rail"] == "INTERNAL":
                    if data["counterparty"]["account_id"] not in session.accounts:
                        raise ValidationError(400, "UNKNOWN_ACCOUNT")

            # 7. Duplicate or payload mismatch in stored results
            if seq in session.results:
                if session.payloads[seq] != canon:
                    raise ValidationError(409, "PAYLOAD_MISMATCH")
                return session.results[seq]

            # 7b. Duplicate or payload mismatch in buffer
            if seq in session.buffer:
                buf_entry = session.buffer[seq]
                if buf_entry.canon_payload != canon:
                    raise ValidationError(409, "PAYLOAD_MISMATCH")
                wait_future = buf_entry.future
            else:
                # 8. Stale seq (given-up slot)
                if seq in session.given_up or seq < session.next_seq:
                    raise ValidationError(409, "STALE_SEQ")

                # If seq == next_seq: process immediately and drain buffer
                if seq == session.next_seq:
                    res = await self._process_and_store(session, seq, data, canon, deadline)
                    await self._drain_buffer(session, deadline)
                    return res

                # seq > next_seq: buffer it and await future outside lock
                loop = asyncio.get_running_loop()
                fut: asyncio.Future[ResponseTuple] = loop.create_future()
                session.buffer[seq] = BufferedEvent(
                    seq=seq,
                    event=data,
                    canon_payload=canon,
                    future=fut,
                    buffered_at=start_mono,
                )
                wait_future = fut

        # Wait outside session lock for out-of-order resolution or gap timeout
        assert wait_future is not None
        timeout_s = max(0.01, min(session.gap_timeout_ms / 1000.0, deadline - time.monotonic()))
        try:
            return await asyncio.wait_for(asyncio.shield(wait_future), timeout=timeout_s)
        except asyncio.TimeoutError:
            async with session.lock:
                if wait_future.done():
                    return wait_future.result()
                if session.buffer:
                    smallest = min(session.buffer.keys())
                    for missing_seq in range(session.next_seq, smallest):
                        session.given_up.add(missing_seq)
                    session.next_seq = smallest
                    await self._drain_buffer(session, max(deadline, time.monotonic() + 2.0))
                if wait_future.done():
                    return wait_future.result()
                # Safety fallback if future still unresolved
                if seq in session.results:
                    return session.results[seq]
                raise RuntimeError(f"Buffered seq {seq} failed to resolve after gap timeout")

    async def _process_and_store(
        self,
        session: SessionState,
        seq: int,
        event: dict[str, Any],
        canon: str,
        deadline: float,
    ) -> ResponseTuple:
        res = await self.process_fn(session, event, deadline)
        session.results[seq] = res
        session.payloads[seq] = canon
        session.next_seq = seq + 1
        return res

    async def _drain_buffer(self, session: SessionState, deadline: float) -> None:
        while session.next_seq in session.buffer:
            entry = session.buffer.pop(session.next_seq)
            try:
                res = await self._process_and_store(
                    session, entry.seq, entry.event, entry.canon_payload, deadline
                )
                if not entry.future.done():
                    entry.future.set_result(res)
            except Exception as exc:
                if not entry.future.done():
                    entry.future.set_exception(exc)
                raise
