---
name: agy-local-maintenance
description: >-
  Maintain, test, and debug the `agy-local-mcp` server (`server.py`, loopback auth proxy,
  `google-antigravity` SDK integration, session persistence, and unit tests).
  Use this skill when modifying `agy-local-mcp`, reloading the MCP server, or debugging
  SDK/proxy errors in this repository.
---

# Maintaining `agy-local-mcp`

Keep `agy-local-mcp` lightweight, simple, and free of unnecessary dependencies (stdlib + `google-antigravity` + `mcp` only).

## Run unit tests

```powershell
uv run python -m unittest discover -s tests -v
```

## Live smoke checks (after reloading the MCP server in Antigravity)

1. `local_models()` — confirm `live_status: 200` and `api_key_configured: true`.
2. `local_ask(model="small", prompt="Réponds 'PONG'.", include_usage=True)` — verify `[reasoning]` and token usage.
3. `local_subagent(mode="readonly", model="small", persist_session=True, scratch_dir="smoke-test-session", ...)` — verify turn 1 saves state and turn 2 recalls it with `tools: 0`.
4. `local_subagent(mode="readonly", model="small", context_files=["C:\\Windows\\win.ini"], ...)` — confirm rejection when outside `AGY_LOCAL_ROOT`.
5. `local_subagent(mode="self", model="small", mcp_servers=[], ...)` — verify file write in `scratch_dir` and `RUN_COMMAND` without touching repo files.
6. Remove temporary smoke-test folders from `$HOME\.gemini\antigravity\agy-local\`.

## Key SDK & proxy gotchas

- **Loopback auth proxy**: `google-antigravity` 0.1.x `GemmaEndpoint` has no `api_key` field; `_LoopbackAuthProxy` injects `Authorization: Bearer <VLLM_API_KEY>` and forces `Accept-Encoding: identity`.
- **Policy priority**: In `google.antigravity.hooks.policy`, specific `DENY` overrides wildcard `ALLOW`. Keep `[*policy.workspace_only([str(ws_path), str(scratch)]), policy.allow_all()]`.
- **Session persistence**: Passing `conversation_id` to `LocalOpenAIAgentConfig` means **resume an existing conversation** (must be ≥ 32 chars and already exist in `save_dir`). Pass `None` on turn 1, then resume from the latest `*.db` stem in `.agy_state` via `_find_saved_conversation_id()`.
- **Shell**: On Windows PowerShell 5.1, do not use `&&`, `||`, or POSIX flags in commands or instructions.
