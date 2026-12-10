from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from compiler import CompilationError, RuleCompiler
from engine import evaluate_ruleset
from fallback_parser import parse_rule_text
from ledger import process_non_compile_event
from session import SessionManager, SessionState
from validation import ValidationError, parse_ts, validate_static

compiler = RuleCompiler(fallback_fn=parse_rule_text)


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    await compiler.aclose()


app = FastAPI(title="Night Watch", version="1.0.0", lifespan=lifespan)


async def _process_event(
    session: SessionState, event: dict[str, Any], deadline: float
) -> tuple[int, dict[str, Any]]:
    ev_type = event["type"]
    if ev_type in ("SESSION_START", "RULES_UPDATE"):
        rs = event["config"]["rules"] if ev_type == "SESSION_START" else event["rules"]
        dt = parse_ts(event["ts"])
        session.history.append(
            {
                "seq": event["seq"],
                "ts_epoch": int(dt.timestamp()),
                "ts_date": dt.date(),
                "ts_hour": dt.hour,
                "event": event,
            }
        )
        session.history_by_seq[event["seq"]] = event

        try:
            compiled = await compiler.compile_ruleset(rs, deadline)
        except CompilationError:
            if ev_type == "SESSION_START":
                session.compiled_ruleset = {
                    "version": rs["version"],
                    "default": rs["default"],
                    "rules": [],
                }
            # On RULES_UPDATE failure, previous ruleset stays in force.
            return 422, {"error": "COMPILATION_FAILED"}

        session.compiled_ruleset = compiled
        return (
            200,
            {
                "decision": "ACK",
                "reason_codes": ["NONE"],
                "matched_rules": [],
                "actions": [],
            },
        )

    return process_non_compile_event(session, event, eval_fn=evaluate_ruleset)


session_manager = SessionManager(_process_event)


def _reject_nonfinite(val: str) -> Any:
    raise ValueError(f"Non-finite JSON constant: {val}")


@app.get("/health")
async def health() -> JSONResponse:
    return JSONResponse(status_code=200, content={"status": "ok"})


@app.post("/decide")
async def decide(request: Request) -> JSONResponse:
    try:
        raw = await request.body()
        data = json.loads(raw.decode("utf-8"), parse_constant=_reject_nonfinite)
    except Exception:
        return JSONResponse(status_code=400, content={"error": "MALFORMED_JSON"})

    try:
        validate_static(data)
        status, body = await session_manager.handle_event(data)
        return JSONResponse(status_code=status, content=body)
    except ValidationError as exc:
        return JSONResponse(status_code=exc.status_code, content={"error": exc.code})
