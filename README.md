# agy-local-mcp

Lightweight stdio MCP server that connects the **Antigravity Python SDK** (`google-antigravity`) to any OpenAI-compatible endpoint (vLLM / LiteLLM).

## Quick Install (`uvx`)

Requires **`uv`** and **Python ≥ 3.13**. No `git clone` or hardcoded `--directory` path needed on Linux, macOS, or Windows. Add this to `~/.gemini/config/mcp_config.json` (or `%USERPROFILE%\.gemini\config\mcp_config.json` on Windows), then reload MCP servers in Antigravity:

```json
{
  "mcpServers": {
    "agy-local": {
      "command": "uvx",
      "args": [
        "--from", "git+https://github.com/ccdv-ai/agy-local-mcp",
        "agy-local-mcp"
      ],
      "env": {
        "VLLM_BASE_URL": "https://vllm.example.com/v1",
        "VLLM_API_KEY": "your-api-key",
        "VLLM_DEFAULT_MODEL": "model1"
      }
    }
  }
}
```

Only `VLLM_BASE_URL` and `VLLM_API_KEY` need to be set (you can also export them as system environment variables instead of storing them in JSON). To update: `uvx --refresh --from git+https://github.com/ccdv-ai/agy-local-mcp agy-local-mcp`.

## Why a built-in loopback auth proxy?

In `google-antigravity==0.1.24`, `LocalOpenAIAgentConfig` uses the `GemmaEndpoint` proto, which only exposes `base_url` (no `api_key` or `http_headers`).  
This server runs a tiny internal proxy bound strictly to **`127.0.0.1:<ephemeral-port>`** that injects `Authorization: Bearer <VLLM_API_KEY>` (and forces `Accept-Encoding: identity`) before forwarding requests to `VLLM_BASE_URL`, with SSE streaming support.

## Exposed Tools

- **`local_subagent`**: runs a real autonomous `google-antigravity` subagent using `VLLM_DEFAULT_MODEL` (or an explicit `model` name).
  - Default (`mode="readonly"`): `LIST_DIR`, `SEARCH_DIR`, `FIND_FILE`, `VIEW_FILE`, `FINISH`.
  - With `allow_edits=True`: adds `CREATE_FILE`, `EDIT_FILE`, `RUN_COMMAND` scoped to the workspace via `policy.workspace_only`.
  - With `mode="self"`: behaves like a `self` subagent (all default SDK tools, active MCP servers from `mcp_config.json`, global + workspace skills, and 1-level subagents).
  - Guardrail: `max_model_calls` (default `12`, max `50`).
- **`local_subagent_start` / `local_job_wait` / `local_job_cancel`**: non-blocking background runner for `local_subagent` (timeout in `local_job_wait` does **not** cancel the job; omit `job_id` to list active/recent jobs; `timeout_s=0` checks status immediately).
- **`local_ask`**: direct stateless `/chat/completions` call with no tool loop (fast, ideal for cold *Goldfish* reviews). Pass `include_usage=True` to include token counts and `reasoning_content` when returned.
- **`local_models`**: reports configuration (without exposing the API key) and optionally checks `GET /models`.

## Configuration

Environment variables:

| Variable | Default | Description |
| :--- | :--- | :--- |
| `VLLM_BASE_URL` | `https://vllm.example.com/v1` | OpenAI-compatible base URL (with `/v1`) |
| `VLLM_API_KEY` | *(empty)* | Bearer API key (required for protected endpoints) |
| `VLLM_DEFAULT_MODEL` | *(empty)* | Default model name (e.g. `model1`) |
| `VLLM_ALLOWED_MODELS` | *(any)* | Optional comma-separated allowlist (e.g. `model1,model2`) |
| `AGY_LOCAL_ROOT` | *(unrestricted)* | Allowed root directory for `workspace` and `context_files` (`*` to disable) |
| `AGY_LOCAL_SCRATCH_TTL_DAYS` | `7` | Retention for directories under `SCRATCH_ROOT` (`0` to disable) |
| `AGY_LOCAL_MAX_CONTEXT_CHARS` | `8000` | Truncation limit for `context` passed to `local_subagent` |
| `AGY_LOCAL_MCP_CONFIG` | `~/.gemini/config/mcp_config.json` | Optional alternate `mcp_config.json` loaded in `mode="self"` |
| `VLLM_TIMEOUT_SECONDS` | `180` | Upstream HTTP timeout |

See [mcp_config.example.json](mcp_config.example.json) for a local clone setup.

## `local_subagent` Details

- `mode="readonly"` (default): `LIST_DIR`, `SEARCH_DIR`, `FIND_FILE`, `VIEW_FILE` only.
- `mode="self"`: full SDK builtin tools (`RUN_COMMAND`, web search, workflows, 1-level subagents), enabled MCP servers from `mcp_config.json` (excluding `agy-local` and entries with `"disabled": true`; restrict with `mcp_servers=["godot"]`), and skills (global + workspace `.agents/skills` / `.gemini/skills`).
- `persist_session=True`: persists conversation state under `<scratch_dir>/.agy_state` so subsequent calls with the same `scratch_dir` resume the exact same conversation.
- Returns a compact metadata footer: `[model | duration | tool calls | stop reason | tokens | scratch_dir]`.
- No parent conversation history: pass a short summary in `context` and/or paths in `context_files`.
- **Limitation**: workspace containment is not guaranteed in `mode="self"` because `RUN_COMMAND` is enabled.

## Antigravity Plugin & Skills

This repository is packaged directly as an Antigravity plugin:

- [plugin.json](plugin.json): `agy-local` plugin manifest.
- [mcp_config.json](mcp_config.json): portable `uvx` MCP config (no API key hardcoded; set `VLLM_BASE_URL` and `VLLM_API_KEY` via env).
- [skills/agy-local-delegation/SKILL.md](skills/agy-local-delegation/SKILL.md): delegation guide (`local_ask` / Goldfish review, `readonly`, `self`, session resume).
- [.agents/skills/agy-local-maintenance/SKILL.md](.agents/skills/agy-local-maintenance/SKILL.md): local repository maintenance skill.

> If you enable this plugin in Antigravity, remove any duplicate `agy-local` entry from `~/.gemini/config/mcp_config.json` so the plugin manages its lifecycle.

## Tests

```powershell
uv run python -m unittest discover -s tests -v
```
