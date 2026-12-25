---
name: agy-local-delegation
description: >-
  Delegate stateless prompts, cold Goldfish reviews, read-only codebase exploration, or
  autonomous coding tasks to the local vLLM-backed `agy-local` MCP server (`local_ask`,
  `local_subagent`, `local_models`). Use this skill whenever offloading work to a local model,
  reviewing a git diff or plan without context bias, resuming a local subagent session, or
  choosing which configured model to use.
---

# Delegating to `agy-local`

Use the `agy-local` MCP tools intentionally to save host quota and context while keeping answers grounded.

## 1. Choose the right tool and mode

| Need | Tool / Mode | Typical overhead |
| :--- | :--- | :--- |
| One-shot prompt, summary, cold "Goldfish" review (no tools) | `local_ask` | Lowest |
| Explore, search, or audit files without editing | `local_subagent(mode="readonly")` | ~8–12k tokens |
| Edit files, run shell commands, or call other MCP servers | `local_subagent(mode="self")` | ~35–40k+ tokens |
| Check endpoint health, allowed aliases, and live models | `local_models` | Minimal |

- Prefer `local_subagent(mode="readonly")` by default. Only use `mode="self"` when edits, `RUN_COMMAND`, or external MCP tools are actually required.
- In `mode="self"`, pass `mcp_servers=[]` if the subagent does not need external MCP servers (or restrict to the exact list, e.g. `["godot"]`).
- When calling `local_ask`, pass `include_usage=True` only when you need token counts or `reasoning_content`.

## 2. Choose the model

- Call `local_models` first if you are unsure which model names are configured/available.
- Use a smaller/faster model for quick checks, extraction, formatting, or smoke tests.
- Use `VLLM_DEFAULT_MODEL` (or a stronger model) for complex reasoning, multi-file analysis, Goldfish reviews, or edits.

## 3. Pass focused context (no shared history)

`local_subagent` has **no access** to the parent conversation:
- Put a concise summary in `context` (truncated at `AGY_LOCAL_MAX_CONTEXT_CHARS`, default `8000`).
- Pass paths the subagent should read itself in `context_files` (must stay inside `AGY_LOCAL_ROOT` when configured).
- Keep `max_model_calls` tight (default `12`; `4–6` for quick checks, up to `50` for larger tasks).

## 4. Cold "Goldfish" review workflow

Use `local_ask` to get an unbiased second opinion on a plan, architecture note, or `git diff` with zero conversation baggage:
1. Gather the minimal artifact to review (e.g. `git diff` or the target spec excerpt).
2. Call `local_ask` with your strongest configured model (omit `model` to use `VLLM_DEFAULT_MODEL`), `temperature=0.2`, and a sharp reviewer `system` prompt (e.g. *"You are a skeptical code reviewer with no prior context. List only concrete bugs, security risks, or missing edge cases. Be concise."*).
3. Verify every flagged issue against the real code before acting on it.

## 5. Resume a multi-turn session

To follow up with the same local subagent without re-reading the project:
1. On turn 1, pass a stable `scratch_dir` name and `persist_session=True`.
2. On subsequent turns, pass the **same** `scratch_dir` and `persist_session=True`.

Do not try to pass or fabricate a `conversation_id`; the server automatically resumes the latest `*.db` inside `<scratch_dir>/.agy_state`.

## 6. Verify results

- Always double-check critical claims, line numbers, or edits produced by a local subagent—especially when using a smaller model.
- Check the returned footer (`[model: ... | ...s | tools: ... | stop: ... | tokens: ... | scratch_dir: ...]`) to catch tool-free guesses or unexpectedly high token usage.
