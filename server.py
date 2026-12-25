"""MCP server wrapping the Google Antigravity Python SDK against a local/remote
OpenAI-compatible vLLM endpoint (with loopback Bearer-auth proxy).

Because google-antigravity 0.1.x's GemmaEndpoint proto only exposes `base_url`
(no `api_key` or `http_headers`), this server runs a tiny localhost-only proxy
bound to 127.0.0.1:0 that forwards requests to VLLM_BASE_URL with the
`Authorization: Bearer <VLLM_API_KEY>` header injected.
"""

from __future__ import annotations

import asyncio
import http.client
import http.server
import json
import os
import pathlib
import platform
import shutil
import ssl
import tempfile
import time
import uuid
import threading
import urllib.parse
from typing import Literal

from google.antigravity import (
    Agent,
    AgentBehavior,
    BuiltinTools,
    CapabilitiesConfig,
    LocalOpenAIAgentConfig,
)
from google.antigravity.hooks import policy
from google.antigravity.types import (
    BudgetConfig,
    McpStdioServer,
    McpStreamableHttpServer,
    ToolOutputTruncationConfig,
)
from mcp.server.mcpserver import MCPServer

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

VLLM_BASE_URL = os.environ.get("VLLM_BASE_URL", "https://vllm.example.com/v1").rstrip("/")
VLLM_API_KEY = os.environ.get("VLLM_API_KEY", "").strip()
VLLM_DEFAULT_MODEL = os.environ.get("VLLM_DEFAULT_MODEL", "").strip()
VLLM_ALLOWED_MODELS = tuple(
    m.strip()
    for m in os.environ.get("VLLM_ALLOWED_MODELS", "").split(",")
    if m.strip()
)
AGY_LOCAL_ROOT = os.environ.get("AGY_LOCAL_ROOT", "").strip()
SCRATCH_ROOT = pathlib.Path(os.environ.get("AGY_LOCAL_SCRATCH_ROOT") or (pathlib.Path.home() / ".gemini" / "antigravity" / "agy-local")).resolve()
SCRATCH_TTL_DAYS = float(os.environ.get("AGY_LOCAL_SCRATCH_TTL_DAYS", "7"))
MAX_CONTEXT_CHARS = int(os.environ.get("AGY_LOCAL_MAX_CONTEXT_CHARS", "8000"))
REQUEST_TIMEOUT_S = int(os.environ.get("VLLM_TIMEOUT_SECONDS", "180"))

READONLY_TOOLS = [
    BuiltinTools.LIST_DIR,
    BuiltinTools.SEARCH_DIR,
    BuiltinTools.FIND_FILE,
    BuiltinTools.VIEW_FILE,
    BuiltinTools.FINISH,
]

EDIT_TOOLS = [
    *READONLY_TOOLS,
    BuiltinTools.CREATE_FILE,
    BuiltinTools.EDIT_FILE,
    BuiltinTools.RUN_COMMAND,
]

_HOP_BY_HOP = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
})

# ---------------------------------------------------------------------------
# Loopback Bearer-Auth Proxy (127.0.0.1:0 -> VLLM_BASE_URL)
# ---------------------------------------------------------------------------


def _make_upstream_conn(parsed: urllib.parse.SplitResult, timeout: int) -> http.client.HTTPConnection:
    host = parsed.hostname or ""
    if parsed.scheme == "https":
        port = parsed.port or 443
        ctx = ssl.create_default_context()
        return http.client.HTTPSConnection(host, port, timeout=timeout, context=ctx)
    port = parsed.port or 80
    return http.client.HTTPConnection(host, port, timeout=timeout)


class _LoopbackAuthProxy:
    """In-process localhost proxy injecting Authorization: Bearer <VLLM_API_KEY>."""

    def __init__(self, upstream_base_url: str, api_key: str) -> None:
        self._parsed = urllib.parse.urlsplit(upstream_base_url)
        if self._parsed.scheme not in ("http", "https") or not self._parsed.hostname:
            raise ValueError(f"Invalid VLLM_BASE_URL: {upstream_base_url!r}")
        self._base_path = self._parsed.path.rstrip("/")
        self._api_key = api_key
        self._server: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def base_url(self) -> str:
        with self._lock:
            if self._server is None:
                self._start_locked()
            assert self._server is not None
            port = self._server.server_address[1]
        return f"http://127.0.0.1:{port}{self._base_path}"

    def _start_locked(self) -> None:
        parsed = self._parsed
        api_key = self._api_key

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                # Never write HTTP logs to stdout (corrupts MCP stdio) or leak headers.
                return

            def _forward(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(length) if length > 0 else None

                headers: dict[str, str] = {}
                for k, v in self.headers.items():
                    if k.lower() in _HOP_BY_HOP or k.lower() in ("authorization", "accept-encoding"):
                        continue
                    headers[k] = v
                headers["Host"] = parsed.netloc
                headers["Accept-Encoding"] = "identity"
                if api_key:
                    headers["Authorization"] = f"Bearer {api_key}"

                target = self.path if self.path.startswith("/") else f"/{self.path}"
                conn: http.client.HTTPConnection | None = None
                headers_sent = False
                try:
                    conn = _make_upstream_conn(parsed, timeout=REQUEST_TIMEOUT_S)
                    conn.request(self.command, target, body=body, headers=headers)
                    resp = conn.getresponse()

                    self.send_response(resp.status, resp.reason)
                    for k, v in resp.getheaders():
                        kl = k.lower()
                        if kl in _HOP_BY_HOP or kl == "content-length":
                            continue
                        self.send_header(k, v)

                    content_type = (resp.getheader("Content-Type") or "").lower()
                    if "text/event-stream" in content_type:
                        self.send_header("Connection", "close")
                        self.end_headers()
                        headers_sent = True
                        while True:
                            chunk = resp.read1(1024)
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            self.wfile.flush()
                    else:
                        data = resp.read()
                        self.send_header("Content-Length", str(len(data)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        headers_sent = True
                        if data:
                            self.wfile.write(data)
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                except Exception as exc:  # noqa: BLE001
                    if headers_sent:
                        return
                    err = json.dumps({"error": {"message": f"Upstream proxy error: {exc}"}}).encode()
                    self.send_response(502, "Bad Gateway")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(err)
                finally:
                    if conn is not None:
                        conn.close()

            def do_GET(self) -> None:  # noqa: N802
                self._forward()

            def do_POST(self) -> None:  # noqa: N802
                self._forward()

            def do_OPTIONS(self) -> None:  # noqa: N802
                self._forward()

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        with self._lock:
            if self._server is not None:
                self._server.shutdown()
                self._server.server_close()
                self._server = None


_proxy = _LoopbackAuthProxy(VLLM_BASE_URL, VLLM_API_KEY)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _resolve_workspace(workspace: str) -> pathlib.Path:
    ws = pathlib.Path(workspace).expanduser().resolve()
    if not ws.is_dir():
        raise ValueError(f"Workspace directory does not exist: {ws}")
    if AGY_LOCAL_ROOT and AGY_LOCAL_ROOT != "*":
        root = pathlib.Path(AGY_LOCAL_ROOT).expanduser().resolve()
        try:
            ws.relative_to(root)
        except ValueError as exc:
            raise ValueError(
                f"Workspace {ws} is outside allowed root AGY_LOCAL_ROOT={root}"
            ) from exc
    return ws


def _resolve_scratch(scratch_dir: str) -> pathlib.Path:
    """Persistent scratch dir, always confined under SCRATCH_ROOT.

    Empty -> new unique dir; a bare name or relative path -> reused under SCRATCH_ROOT.
    """
    name = scratch_dir.strip()
    if not name:
        name = uuid.uuid4().hex[:12]
    p = pathlib.Path(name)
    p = (p if p.is_absolute() else SCRATCH_ROOT / p).resolve()
    try:
        p.relative_to(SCRATCH_ROOT)
    except ValueError as exc:
        raise ValueError(f"scratch_dir must be inside {SCRATCH_ROOT}") from exc
    p.mkdir(parents=True, exist_ok=True)
    return p


def _find_saved_conversation_id(state_dir: pathlib.Path) -> str | None:
    """Return the most recent persisted conversation ID (>=32 chars) in state_dir."""
    dbs = sorted(
        (p for p in state_dir.glob("*.db") if len(p.stem) >= 32),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return dbs[0].stem if dbs else None


def _dir_latest_mtime(directory: pathlib.Path) -> float:
    latest = directory.stat().st_mtime
    state_dir = directory / ".agy_state"
    if state_dir.is_dir():
        try:
            latest = max(latest, state_dir.stat().st_mtime)
            for item in state_dir.iterdir():
                try:
                    latest = max(latest, item.stat().st_mtime)
                except OSError:
                    continue
        except OSError:
            pass
    return latest


def _cleanup_old_scratch(ttl_days: float = SCRATCH_TTL_DAYS) -> int:
    """Best-effort removal of stale directories under SCRATCH_ROOT."""
    if ttl_days <= 0 or not SCRATCH_ROOT.is_dir():
        return 0
    cutoff = time.time() - (ttl_days * 86400)
    removed = 0
    for child in SCRATCH_ROOT.iterdir():
        if not child.is_dir():
            continue
        try:
            if _dir_latest_mtime(child) < cutoff:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def _validate_context_files(context_files: list[str], ws: pathlib.Path) -> list[str]:
    resolved: list[str] = []
    root = (
        pathlib.Path(AGY_LOCAL_ROOT).expanduser().resolve()
        if AGY_LOCAL_ROOT and AGY_LOCAL_ROOT != "*"
        else None
    )
    for f in context_files:
        p = pathlib.Path(f)
        p = (p if p.is_absolute() else ws / p).resolve()
        if root is not None:
            try:
                p.relative_to(root)
            except ValueError as exc:
                raise ValueError(
                    f"context_file {p} is outside allowed root AGY_LOCAL_ROOT={root}"
                ) from exc
        resolved.append(str(p))
    return resolved


def _collect_skills_paths(ws: pathlib.Path) -> list[str]:
    candidates = [
        pathlib.Path.home() / ".gemini" / "config" / "skills",
        ws / ".agents" / "skills",
        ws / ".gemini" / "skills",
    ]
    return [str(p) for p in candidates if p.is_dir()]


def _shell_hint() -> str:
    if platform.system() == "Windows":
        return "Environment: Windows (default shell: PowerShell 5.1; avoid bash-only syntax like '&&' or 'head')."
    return f"Environment: {platform.system()}."


def _resolve_model(model: str | None) -> str:
    chosen = (model or VLLM_DEFAULT_MODEL).strip()
    if not chosen:
        raise ValueError(
            "No model specified and VLLM_DEFAULT_MODEL is not set. "
            "Pass `model` explicitly or set VLLM_DEFAULT_MODEL."
        )
    if VLLM_ALLOWED_MODELS and chosen not in VLLM_ALLOWED_MODELS:
        raise ValueError(
            f"Model {chosen!r} is not allowed. Choose one of: {', '.join(VLLM_ALLOWED_MODELS)}"
        )
    return chosen


def _direct_http_json(
    method: str,
    suffix: str,
    payload: dict | None = None,
) -> tuple[int, dict | str]:
    parsed = urllib.parse.urlsplit(VLLM_BASE_URL)
    path = f"{parsed.path.rstrip('/')}{suffix}"
    headers = {"Accept": "application/json"}
    if VLLM_API_KEY:
        headers["Authorization"] = f"Bearer {VLLM_API_KEY}"
    body: bytes | None = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    conn = _make_upstream_conn(parsed, timeout=REQUEST_TIMEOUT_S)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="replace")
        try:
            return resp.status, json.loads(raw)
        except json.JSONDecodeError:
            return resp.status, raw
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# MCP Server
# ---------------------------------------------------------------------------

mcp = MCPServer(
    name="agy-local",
    title="Antigravity Local Subagent (vLLM)",
    instructions=(
        "Delegates autonomous read-only (or workspace-scoped edit) subagent tasks "
        "and stateless prompts to the configured vLLM endpoint via google-antigravity SDK. "
        "Uses VLLM_DEFAULT_MODEL when `model` is omitted; call `local_models` to inspect available models."
    ),
)


def _load_mcp_servers(allowed: list[str] | None) -> list:
    """Load MCP servers from the host mcp_config.json (excluding this server).

    `allowed` is an optional allowlist of server names; None = all but self.
    """
    path = pathlib.Path(
        os.environ.get("AGY_LOCAL_MCP_CONFIG")
        or (pathlib.Path.home() / ".gemini" / "config" / "mcp_config.json")
    )
    if not path.is_file():
        return []
    try:
        servers = json.loads(path.read_text(encoding="utf-8")).get("mcpServers", {})
    except (OSError, json.JSONDecodeError):
        return []
    out: list = []
    for name, cfg in servers.items():
        if name == "agy-local" or not isinstance(cfg, dict) or cfg.get("disabled"):
            continue  # never recurse into ourselves or load disabled servers
        if allowed is not None and name not in allowed:
            continue
        if "command" in cfg:
            out.append(
                McpStdioServer(
                    name=name,
                    command=cfg["command"],
                    args=list(cfg.get("args", [])),
                    env=cfg.get("env") or None,
                )
            )
        elif cfg.get("url") or cfg.get("serverUrl"):
            out.append(
                McpStreamableHttpServer(
                    name=name,
                    url=cfg.get("url") or cfg.get("serverUrl"),
                    headers=cfg.get("headers") or None,
                )
            )
    return out


def _build_prompt(prompt: str, context: str, context_files: list[str], ws: pathlib.Path) -> str:
    parts: list[str] = []
    if context.strip():
        ctx = context.strip()
        if len(ctx) > MAX_CONTEXT_CHARS:
            ctx = ctx[:MAX_CONTEXT_CHARS] + "\n[... context truncated ...]"
        parts.append(f"## Context from the parent agent\n{ctx}")
    if context_files:
        resolved = _validate_context_files(context_files, ws)
        parts.append(
            "## Files to read first (use VIEW_FILE; read by line ranges if large)\n"
            + "\n".join(f"- {p}" for p in resolved)
        )
    parts.append(f"## Task\n{prompt}")
    return "\n\n".join(parts)


_MAX_JOBS = 50
_jobs: dict[str, dict[str, object]] = {}


def _evict_jobs() -> None:
    if len(_jobs) <= _MAX_JOBS:
        return
    for jid in list(_jobs.keys()):
        if len(_jobs) <= _MAX_JOBS:
            break
        if _jobs[jid]["status"] != "running":
            del _jobs[jid]


def _job_summary(job: dict[str, object]) -> dict[str, object]:
    elapsed = round(
        (float(job["finished_at"]) if job.get("finished_at") else time.monotonic())
        - float(job["started_at"]),
        2,
    )
    out: dict[str, object] = {
        "job_id": job["job_id"],
        "status": job["status"],
        "model": job["model"],
        "workspace": job["workspace"],
        "elapsed_s": elapsed,
        "tool_calls": job.get("tool_calls", 0),
    }
    if job.get("last_tool"):
        out["last_tool"] = job["last_tool"]
    if job.get("text_chars"):
        out["text_chars"] = job["text_chars"]
    if job.get("error"):
        out["error"] = job["error"]
    if job.get("result") is not None:
        out["result"] = job["result"]
    return out


async def _execute_local_subagent(
    prompt: str,
    workspace: str,
    model: str = "",
    mode: Literal["readonly", "self"] = "readonly",
    context: str = "",
    context_files: list[str] | None = None,
    scratch_dir: str = "",
    mcp_servers: list[str] | None = None,
    system_instructions: str = "",
    allow_edits: bool = False,
    minimal: bool = False,
    persist_session: bool = False,
    max_model_calls: int = 12,
    job_state: dict[str, object] | None = None,
) -> str:
    chosen_model = _resolve_model(model)
    ws_path = _resolve_workspace(workspace)
    scratch = _resolve_scratch(scratch_dir)
    if max_model_calls < 1 or max_model_calls > 50:
        raise ValueError("max_model_calls must be between 1 and 50.")

    behavior = AgentBehavior.MINIMAL if minimal else AgentBehavior.AUTONOMOUS
    policies = [*policy.workspace_only([str(ws_path), str(scratch)]), policy.allow_all()]

    if mode == "self":
        # None = harness defaults (all tools except the 4 listing/search ones),
        # then add the listing/search tools back.
        capabilities = CapabilitiesConfig(
            enable_subagents=True,
            max_subagent_depth=1,
            agent_behavior=behavior,
            enabled_tools=[
                *BuiltinTools.default(),
                BuiltinTools.LIST_DIR,
                BuiltinTools.SEARCH_DIR,
                BuiltinTools.FIND_FILE,
            ],
            tool_output_truncation_config=ToolOutputTruncationConfig(max_tokens=4000),
        )
        extra: dict = {
            "mcp_servers": _load_mcp_servers(mcp_servers),
            "skills_paths": _collect_skills_paths(ws_path),
        }
        default_instructions = (
            "You are a general-purpose coding subagent working for a parent agent, with no access "
            "to the parent's conversation. Use your tools to ground every claim; never invent "
            f"paths, symbols or line numbers. {_shell_hint()} Report concisely what you did and found."
        )
    else:
        capabilities = CapabilitiesConfig(
            enable_subagents=False,
            agent_behavior=behavior,
            enabled_tools=EDIT_TOOLS if allow_edits else READONLY_TOOLS,
            tool_output_truncation_config=ToolOutputTruncationConfig(max_tokens=4000),
        )
        extra = {}
        default_instructions = (
            "You are a concise, grounded subagent. Only cite file paths, symbols, "
            "and line numbers you actually read via your tools."
        )

    instructions = system_instructions.strip() or default_instructions
    full_prompt = _build_prompt(prompt, context, context_files or [], ws_path)
    full_prompt = (
        f"## Scratch directory (persistent, yours)\nWrite notes, reports and intermediate files in {scratch}. "
        f"Do not write inside the project unless the task requires it.\n\n" + full_prompt
    )

    async def _run(save_dir: str, conv_id: str | None) -> str:
        t0 = time.monotonic()
        config = LocalOpenAIAgentConfig(
            model=chosen_model,
            base_url=_proxy.base_url,
            system_instructions=instructions,
            workspaces=[str(ws_path), str(scratch)],
            save_dir=save_dir,
            conversation_id=conv_id,
            capabilities=capabilities,
            policies=policies,
            budget_config=BudgetConfig(max_model_calls=max_model_calls),
            **extra,
        )

        chunks: list[str] = []
        tool_call_count = 0
        text_chars = 0
        async with Agent(config) as agent:
            response = await agent.chat(full_prompt)
            async for chunk in response.chunks:
                kind = type(chunk).__name__
                text = getattr(chunk, "text", None)
                if kind == "Text" and isinstance(text, str):
                    chunks.append(text)
                    text_chars += len(text)
                    if job_state is not None:
                        job_state["text_chars"] = text_chars
                elif kind == "ToolCall":
                    tool_call_count += 1
                    if job_state is not None:
                        job_state["tool_calls"] = tool_call_count
                        name = (
                            getattr(chunk, "name", None)
                            or getattr(chunk, "tool_name", None)
                            or ""
                        )
                        if isinstance(name, str) and name:
                            job_state["last_tool"] = name

        elapsed = time.monotonic() - t0
        result = "".join(chunks).strip()
        meta = [f"model: {chosen_model}", f"{elapsed:.1f}s", f"tools: {tool_call_count}"]
        stop = getattr(response, "stop_reason", None)
        if stop is not None and getattr(stop, "name", "") not in ("", "UNSPECIFIED"):
            meta.append(f"stop: {stop.name}")
        usage = getattr(response, "usage_metadata", None)
        total_tokens = getattr(usage, "total_token_count", None) if usage is not None else None
        if total_tokens:
            meta.append(f"tokens: {total_tokens}")
        meta.append(f"scratch_dir: {scratch}")
        return (result or "(Subagent returned an empty response.)") + f"\n\n[{' | '.join(meta)}]"

    if persist_session:
        state_dir = scratch / ".agy_state"
        state_dir.mkdir(parents=True, exist_ok=True)
        # First call passes None so the SDK creates a DB; later calls resume it.
        return await _run(str(state_dir), _find_saved_conversation_id(state_dir))

    # Use a temporary save_dir so the target workspace stays completely clean.
    with tempfile.TemporaryDirectory(prefix="agy-local-") as tmp_dir:
        return await _run(tmp_dir, None)


@mcp.tool(
    description=(
        "Run an autonomous Antigravity SDK subagent backed by vLLM (uses VLLM_DEFAULT_MODEL "
        "when `model` is omitted). mode='readonly' (default): LIST_DIR, SEARCH_DIR, "
        "FIND_FILE, VIEW_FILE only. mode='self': behaves like a 'self' subagent - all builtin "
        "tools (files, RUN_COMMAND, web search, subagents, workflows), the host's MCP servers "
        "(from mcp_config.json, except agy-local; restrict with mcp_servers) and global skills. "
        "It has NO conversation history: pass `context` (short summary) and/or `context_files` "
        "(paths it reads itself). allow_edits=True is kept as a shortcut for file edits + commands."
    )
)
async def local_subagent(
    prompt: str,
    workspace: str,
    model: str = "",
    mode: Literal["readonly", "self"] = "readonly",
    context: str = "",
    context_files: list[str] | None = None,
    scratch_dir: str = "",
    mcp_servers: list[str] | None = None,
    system_instructions: str = "",
    allow_edits: bool = False,
    minimal: bool = False,
    persist_session: bool = False,
    max_model_calls: int = 12,
) -> str:
    return await _execute_local_subagent(
        prompt=prompt,
        workspace=workspace,
        model=model,
        mode=mode,
        context=context,
        context_files=context_files,
        scratch_dir=scratch_dir,
        mcp_servers=mcp_servers,
        system_instructions=system_instructions,
        allow_edits=allow_edits,
        minimal=minimal,
        persist_session=persist_session,
        max_model_calls=max_model_calls,
    )


@mcp.tool(
    description=(
        "Start a local_subagent run in the background and return immediately with job_id. "
        "Check or await completion with local_job_wait, or stop it with local_job_cancel."
    )
)
async def local_subagent_start(
    prompt: str,
    workspace: str,
    model: str = "",
    mode: Literal["readonly", "self"] = "readonly",
    context: str = "",
    context_files: list[str] | None = None,
    scratch_dir: str = "",
    mcp_servers: list[str] | None = None,
    system_instructions: str = "",
    allow_edits: bool = False,
    minimal: bool = False,
    persist_session: bool = False,
    max_model_calls: int = 12,
) -> str:
    chosen_model = _resolve_model(model)
    ws_path = _resolve_workspace(workspace)
    job_id = uuid.uuid4().hex[:12]
    job: dict[str, object] = {
        "job_id": job_id,
        "status": "running",
        "model": chosen_model,
        "workspace": str(ws_path),
        "started_at": time.monotonic(),
        "finished_at": None,
        "tool_calls": 0,
        "last_tool": "",
        "text_chars": 0,
        "result": None,
        "error": None,
        "task": None,
    }

    async def _runner() -> None:
        try:
            job["result"] = await _execute_local_subagent(
                prompt=prompt,
                workspace=str(ws_path),
                model=chosen_model,
                mode=mode,
                context=context,
                context_files=context_files,
                scratch_dir=scratch_dir,
                mcp_servers=mcp_servers,
                system_instructions=system_instructions,
                allow_edits=allow_edits,
                minimal=minimal,
                persist_session=persist_session,
                max_model_calls=max_model_calls,
                job_state=job,
            )
            job["status"] = "completed"
        except asyncio.CancelledError:
            job["status"] = "cancelled"
        except Exception as exc:  # noqa: BLE001
            job["status"] = "error"
            job["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            job["finished_at"] = time.monotonic()
            _evict_jobs()

    job["task"] = asyncio.create_task(_runner())
    _jobs[job_id] = job
    _evict_jobs()
    return json.dumps(
        {
            "job_id": job_id,
            "status": "running",
            "model": chosen_model,
            "workspace": str(ws_path),
        },
        ensure_ascii=False,
    )


@mcp.tool(
    description=(
        "Wait for a background job started with local_subagent_start (timeout_s=0 checks status "
        "without blocking). A timeout returns status='running' and timed_out=true without "
        "cancelling the job. Omit job_id to list active and recent jobs."
    )
)
async def local_job_wait(job_id: str = "", timeout_s: float = 120.0) -> str:
    if not job_id.strip():
        items = [
            {k: v for k, v in _job_summary(j).items() if k != "result"}
            for j in _jobs.values()
        ]
        return json.dumps({"jobs": items}, indent=2, ensure_ascii=False)

    job = _jobs.get(job_id.strip())
    if job is None:
        return json.dumps({"error": f"Unknown job_id: {job_id}"}, ensure_ascii=False)

    task = job.get("task")
    if isinstance(task, asyncio.Task) and not task.done() and timeout_s > 0:
        await asyncio.wait({task}, timeout=timeout_s)

    summary = _job_summary(job)
    if job["status"] == "running" and timeout_s > 0:
        summary["timed_out"] = True
    return json.dumps(summary, indent=2, ensure_ascii=False)


@mcp.tool(
    description="Request cancellation of a background job started with local_subagent_start."
)
async def local_job_cancel(job_id: str) -> str:
    job = _jobs.get(job_id.strip())
    if job is None:
        return json.dumps({"error": f"Unknown job_id: {job_id}"}, ensure_ascii=False)

    task = job.get("task")
    if isinstance(task, asyncio.Task) and not task.done():
        task.cancel()
        await asyncio.wait({task}, timeout=5.0)
        return json.dumps(
            {
                "job_id": job["job_id"],
                "cancel_requested": True,
                "status": job["status"],
            },
            ensure_ascii=False,
        )
    return json.dumps(
        {
            "job_id": job["job_id"],
            "cancel_requested": False,
            "status": job["status"],
        },
        ensure_ascii=False,
    )


@mcp.tool(
    description=(
        "Send a single stateless prompt (no tools / no agent loop) directly to the vLLM "
        "OpenAI-compatible /chat/completions endpoint. Fast and reliable for cold 'Goldfish' "
        "reviews, summaries, or models without strong tool-calling."
    )
)
async def local_ask(
    prompt: str,
    model: str = "",
    system: str = "",
    temperature: float = 0.2,
    max_tokens: int = 2048,
    include_usage: bool = False,
) -> str:
    chosen_model = _resolve_model(model)
    messages: list[dict[str, str]] = []
    if system.strip():
        messages.append({"role": "system", "content": system.strip()})
    messages.append({"role": "user", "content": prompt})

    payload = {
        "model": chosen_model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    status, data = await asyncio.to_thread(_direct_http_json, "POST", "/chat/completions", payload)
    if status >= 400:
        return f"HTTP {status} from {VLLM_BASE_URL}: {data}"
    if isinstance(data, dict):
        choices = data.get("choices") or []
        if choices and isinstance(choices[0], dict):
            msg = choices[0].get("message") or {}
            text = str(msg.get("content") or "").strip() or "(Empty response.)"
            if not include_usage:
                return text
            parts = [text]
            reasoning = str(msg.get("reasoning_content") or "").strip()
            if reasoning:
                parts.append(f"[reasoning]\n{reasoning}")
            usage = data.get("usage")
            if isinstance(usage, dict):
                parts.append(
                    f"[model: {chosen_model} | prompt: {usage.get('prompt_tokens', '?')} "
                    f"| completion: {usage.get('completion_tokens', '?')} "
                    f"| total: {usage.get('total_tokens', '?')}]"
                )
            return "\n\n".join(parts)
    return str(data)


@mcp.tool(
    description=(
        "Report configured vLLM endpoint, default model, optional allowed model list, "
        "whether VLLM_API_KEY is present (boolean only), and optionally query GET /v1/models."
    )
)
async def local_models(check_live: bool = True) -> str:
    info: dict[str, object] = {
        "base_url": VLLM_BASE_URL,
        "default_model": VLLM_DEFAULT_MODEL,
        "allowed_models": list(VLLM_ALLOWED_MODELS),
        "api_key_configured": bool(VLLM_API_KEY),
        "workspace_root": AGY_LOCAL_ROOT or "(unrestricted)",
        "sdk_proxy_url": _proxy.base_url,
    }
    if check_live:
        status, data = await asyncio.to_thread(_direct_http_json, "GET", "/models")
        info["live_status"] = status
        if isinstance(data, dict) and isinstance(data.get("data"), list):
            info["live_models"] = [
                item.get("id") for item in data["data"] if isinstance(item, dict) and item.get("id")
            ]
        elif status >= 400:
            info["live_error"] = str(data)[:500]
    return json.dumps(info, indent=2, ensure_ascii=False)


def main() -> None:
    _cleanup_old_scratch()
    try:
        mcp.run(transport="stdio")
    finally:
        _proxy.close()


if __name__ == "__main__":
    main()
