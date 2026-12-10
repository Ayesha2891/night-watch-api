# Assumptions & Ambiguity Resolutions

Every place where the specification left room for interpretation is resolved below and isolated to a single easily-changed function.

1. **Multi-rule outcome combination** (`engine.py` -> `resolve(matches, default, strategy=RESOLVE_STRATEGY)`):
   - *Choice*: Most severe decision wins (`DECLINE > HOLD > APPROVE`). `matched_rules` contains all matched rule IDs in evaluation order (`(priority, id)` ascending). `reason_codes` preserves evaluation order, de-duplicates, and drops `"NONE"` unless no other reason code is present (in which case `["NONE"]`). If no rule matches, uses `default.decision` and `[default.reason]`.
   - *Switch*: Change `RESOLVE_STRATEGY = "most_severe"` at the top of `engine.py` to `"last_wins"` (one-line switch).

2. **Unknown fact names in `facts` output** (`engine.py` -> `evaluate_ruleset`):
   - *Choice*: Unknown fact names not in the Keyword Table evaluate to `None` (missing) during rule evaluation and are omitted from the response `facts` object (permitted by PS §8.2: *"echo them as null or leave them out"*).
   - *Switch*: Include `all_values` (excluding `event.*`) instead of filtering by `known_reported` in `evaluate_ruleset`.

3. **`type` field non-string value** (`validation.py` -> `validate_static`):
   - *Choice*: If `type` is present, non-null, and a string not in `KNOWN_TYPES`, return `400 UNKNOWN_TYPE`. If `type` is present, non-null, and not a string (e.g., integer or boolean), return `400 INVALID_FIELD`.
   - *Switch*: Remove the `isinstance(ev_type, str)` guard in step 2 of `validate_static`.

4. **`ref_seq` integer bounds** (`validation.py` -> `validate_static`):
   - *Choice*: `seq` must be a positive integer (`>= 1`), whereas `ref_seq` on `ANALYST_VERDICT` accepts any true integer (`type(x) is int`), matching PS §7.4. An out-of-range `ref_seq` simply finds no matching processed event and has no money effect.
   - *Switch*: Add `or data["ref_seq"] < 1` in the `ANALYST_VERDICT` check of `validate_static`.

5. **Out-of-order multi-gap timeout** (`session.py` -> `SessionManager.handle_event`):
   - *Choice*: Each buffered event waits up to `config.gap_timeout_ms` from its own arrival time. On expiry, all missing sequence numbers strictly below `min(buffer.keys())` are added to `given_up` at once, `next_seq` advances to `min(buffer.keys())`, and all contiguous buffered events are drained in order.
   - *Switch*: Change the timeout handler in `SessionManager.handle_event`.

6. **Compilation deadline & fallback** (`compiler.py` -> `RuleCompiler.compile_rule_text`):
   - *Choice*: Primary compilation calls the configured LLM (`temperature=0`, parallel per rule, `4.0s` per-call cap, max 1 retry if within `6.0s` total compile budget and request deadline). If the LLM call fails, times out, or `LLM_API_KEY` is unset, `RuleCompiler` invokes the deterministic desk-convention parser (`fallback_parser.parse_rule_text`) before returning `422 COMPILATION_FAILED`.
   - *Switch*: Pass `fallback_fn=None` when instantiating `RuleCompiler` in `app.py`.

7. **Failed `SESSION_START` ruleset default** (`app.py` -> `_process_event`):
   - *Choice*: If `SESSION_START` fails rule compilation (`422 COMPILATION_FAILED`), the session still exists with its config and accounts, `seq=1` is consumed (so duplicates get `422`), and `compiled_ruleset` retains `config.rules.default` with an empty `rules: []` list (per RL §1.8).
   - *Switch*: Modify the `CompilationError` branch in `_process_event` in `app.py`.
