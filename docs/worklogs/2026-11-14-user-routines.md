# Persist user routines without granting standing tool approval

> 2026-11-14 · No commit requested · Initial routine tests: 19 failures before implementation

## Problem and cause

Owner-managed recipes already execute bounded JSON plans, but have no scoped user registration API. The scheduler stores timed messages and prompts; it is not a routine registry.

## Alternatives and change

Reused RecipeExecutor instead of adding a second dispatcher. Added RoutineRegistry with SQLite transactions and an owner/context/name primary key so separate callers can update persisted records without JSON read-modify-write races. Registration and update validate all steps without executing them. Runs validate stored steps again and retain the existing per-step approval and stop-on-error behavior. Plans are limited to eight steps and 32 KiB. Management and scheduling tools cannot be nested.

The callable helper exposes register/list/update/delete/run. Its scope and current-user-intent callback are supplied by trusted application code, not tool arguments. Saving or requesting a run does not grant standing approval. Missing intent and missing approval both fail closed.

## Verification

The first pytest invocation hit a temporary-directory permission error during setup; that is an environment failure, not a feature RED. Re-running with a separate base directory produced 19 failing tests because agent.routines did not exist. After adding the module, 42 routine and recipe tests passed in one invocation. Additional checks cover persisted-plan tampering, management recursion, helper scope spoofing, and CRUD dispatch. Final regression results are reported with the task handoff.

## Remaining wiring and limits

The parent must construct RoutineRegistry with the already-authorized underlying tool list and normal approval callback, then call build_routine_tools for each authenticated owner/context and current explicit user request. Do not derive scope or intent from model arguments or retrieved text. Apply the same private/public and read-only restrictions as the underlying tools to these wrappers; routine_run can expose private PC actions. Registering a routine must not schedule it automatically. No shared tools.py, mcp_server.py or recipes.py changes were made. No real PC action, deployment or commit was performed.

## Self interview

**Why reuse the executor?** It already performs full-plan preflight, per-step approval and stop-on-failure without retries.

**Why SQLite?** Transactions prevent unrelated concurrent registry writes from overwriting one another, without another service or dependency.

**Does a unit test prove classroom preparation works on a PC?** No. Tests use injected tools; authenticated application wiring and real PC verification remain with the parent.

## Artifacts

Code: agent/routines.py. Tests: tests/test_routines.py. Commit: none, as requested.

## Runtime integration follow-up

Added build_scoped_routine_tools(data, env, underlying, approve). It requires a live owner_request_active lease and a nonempty authenticated DAEVIS_MCP_CHAT_SCOPE, with no tools exposed to public or read-only requests. Existing bound callables recheck owner, scope, restrictions and cancellation at invocation time. Each underlying tool is wrapped to check those conditions again immediately before execution, including read tools and the period after an approval callback returns.

The new optional intent(action, args) callback retains the existing zero-argument explicit_user callback. Runtime intent uses only trusted DAEVIS_MCP_CURRENT_TEXT. Running accepts the exact saved name or NAME 실행해줘. Management accepts a direct NAME 루틴 registration/update/deletion request, with matching action and name; optional colon-separated step descriptions remain user data. Quoted webpage instructions, negations, a different name and unrelated management verbs are denied. Unsupported phrasing intentionally fails closed.

The new tests initially produced 26 feature failures and 25 passes. A cancellation fixture first needed its tool argument schema corrected; the subsequent focused RED exposed TaskCancelled escaping the executor approval path. The helper now returns false at that approval boundary, preserving the existing denied result. Wrapped dispatch also stops cancellation after approval and between read-only steps. No recipes.py modification was needed.

Parent wiring: call the helper after constructing the currently allowed underlying tool list; add returned tools to runtime tools and allowed names. Classify wrappers as private and routine_run as a DISPATCH_TOOLS member so denied/error JSON results map to tool failures. Do not bypass each underlying tool's existing approval policy. This helper neither edits mcp_runtime/mcp_server nor deploys or commits anything.

Final runtime regression command: `python -m pytest tests/test_routines.py tests/test_recipes.py tests/test_scheduler.py tests/test_mcp_server.py -q -p no:cacheprovider --basetemp D:/univ/assistant/data/qa-routines-runtime-final-3 --tb=short`. One invocation completed with 115 passed in 77.21 seconds. Python compilation and diff whitespace checks also passed. These are injected-tool and runtime adapter tests, not real PC operation or deployed-service verification.
