"""Lightweight unit tests for agy-local-mcp (stdlib unittest only)."""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import pathlib
import tempfile
import threading
import time
import unittest
import urllib.request
from unittest import mock

import server


class HelpersTest(unittest.TestCase):
    def test_resolve_model(self) -> None:
        with mock.patch.object(server, "VLLM_DEFAULT_MODEL", ""), mock.patch.object(
            server, "VLLM_ALLOWED_MODELS", ()
        ):
            self.assertEqual(server._resolve_model("model2"), "model2")
            with self.assertRaises(ValueError):
                server._resolve_model(None)

        with mock.patch.object(
            server, "VLLM_DEFAULT_MODEL", "model1"
        ), mock.patch.object(
            server,
            "VLLM_ALLOWED_MODELS",
            ("model1", "model2"),
        ):
            self.assertEqual(server._resolve_model(None), "model1")
            self.assertEqual(server._resolve_model("model2"), "model2")
            with self.assertRaises(ValueError):
                server._resolve_model("not-allowed")

    def test_resolve_workspace_and_context_files(self) -> None:
        with tempfile.TemporaryDirectory() as root_tmp, tempfile.TemporaryDirectory() as outside_tmp:
            root = pathlib.Path(root_tmp).resolve()
            ws = root / "proj"
            ws.mkdir()
            inside_file = ws / "a.txt"
            inside_file.write_text("ok", encoding="utf-8")
            outside_file = pathlib.Path(outside_tmp).resolve() / "secret.txt"
            outside_file.write_text("no", encoding="utf-8")

            with mock.patch.object(server, "AGY_LOCAL_ROOT", str(root)):
                self.assertEqual(server._resolve_workspace(str(ws)), ws)
                with self.assertRaises(ValueError):
                    server._resolve_workspace(str(outside_tmp))

                self.assertEqual(
                    server._validate_context_files(["a.txt"], ws),
                    [str(inside_file)],
                )
                with self.assertRaises(ValueError):
                    server._validate_context_files([str(outside_file)], ws)

    def test_resolve_scratch_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as scratch_tmp:
            root = pathlib.Path(scratch_tmp).resolve()
            with mock.patch.object(server, "SCRATCH_ROOT", root):
                d = server._resolve_scratch("task-1")
                self.assertTrue(d.is_dir())
                self.assertEqual(d.parent, root)

                with self.assertRaises(ValueError):
                    server._resolve_scratch("../escape")

                old = root / "old-dir"
                old.mkdir()
                old_ts = time.time() - (10 * 86400)
                os.utime(old, (old_ts, old_ts))

                active_session = root / "active-session"
                state = active_session / ".agy_state"
                state.mkdir(parents=True)
                (state / ("c" * 32 + ".db")).write_bytes(b"db")
                os.utime(active_session, (old_ts, old_ts))

                removed = server._cleanup_old_scratch(ttl_days=7)
                self.assertEqual(removed, 1)
                self.assertFalse(old.exists())
                self.assertTrue(active_session.exists())
                self.assertTrue(d.exists())

    def test_load_mcp_servers_skips_self_and_disabled(self) -> None:
        cfg = {
            "mcpServers": {
                "agy-local": {"command": "uv"},
                "off": {"command": "node", "disabled": True},
                "on": {"command": "python", "args": ["m.py"]},
                "http_on": {"url": "http://localhost:9999/mcp"},
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = pathlib.Path(tmp) / "mcp_config.json"
            cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGY_LOCAL_MCP_CONFIG": str(cfg_path)}):
                servers = server._load_mcp_servers(None)
                names = [s.name for s in servers]
                self.assertEqual(names, ["on", "http_on"])

                filtered = server._load_mcp_servers(["on"])
                self.assertEqual([s.name for s in filtered], ["on"])

    def test_collect_skills_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = pathlib.Path(tmp)
            local_skills = ws / ".agents" / "skills"
            local_skills.mkdir(parents=True)
            paths = server._collect_skills_paths(ws)
            self.assertIn(str(local_skills), paths)

    def test_find_saved_conversation_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            self.assertIsNone(server._find_saved_conversation_id(state_dir))
            (state_dir / "short.db").write_bytes(b"")
            self.assertIsNone(server._find_saved_conversation_id(state_dir))
            older = state_dir / ("a" * 32 + ".db")
            newer = state_dir / ("b" * 32 + ".db")
            older.write_bytes(b"")
            newer.write_bytes(b"")
            old_ts = time.time() - 60
            os.utime(older, (old_ts, old_ts))
            self.assertEqual(server._find_saved_conversation_id(state_dir), "b" * 32)


class ProxyTest(unittest.TestCase):
    def test_proxy_injects_auth_and_identity_encoding(self) -> None:
        seen: dict[str, str] = {}

        class Upstream(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                seen["auth"] = self.headers.get("Authorization", "")
                seen["enc"] = self.headers.get("Accept-Encoding", "")
                body = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        upstream = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
        thread = threading.Thread(target=upstream.serve_forever, daemon=True)
        thread.start()
        proxy = server._LoopbackAuthProxy(
            f"http://127.0.0.1:{upstream.server_address[1]}/v1",
            "secret-token",
        )
        try:
            req = urllib.request.Request(
                f"{proxy.base_url}/models",
                headers={"Accept-Encoding": "gzip"},
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(data, {"ok": True})
            self.assertEqual(seen["auth"], "Bearer secret-token")
            self.assertEqual(seen["enc"], "identity")
        finally:
            proxy.close()
            upstream.shutdown()
            upstream.server_close()


class JobsTest(unittest.IsolatedAsyncioTestCase):
    async def test_start_wait_and_list_jobs(self) -> None:
        async def fake_exec(**kwargs: object) -> str:
            await asyncio.sleep(0.05)
            return f"done:{kwargs['prompt']}"

        server._jobs.clear()
        with tempfile.TemporaryDirectory() as ws, mock.patch.object(
            server, "VLLM_DEFAULT_MODEL", "model1"
        ), mock.patch.object(server, "VLLM_ALLOWED_MODELS", ()), mock.patch.object(
            server, "_execute_local_subagent", side_effect=fake_exec
        ):
            started = json.loads(
                await server.local_subagent_start(prompt="hello", workspace=ws)
            )
            self.assertEqual(started["status"], "running")
            jid = started["job_id"]

            listing = json.loads(await server.local_job_wait())
            self.assertEqual([j["job_id"] for j in listing["jobs"]], [jid])

            finished = json.loads(await server.local_job_wait(job_id=jid, timeout_s=2.0))
            self.assertEqual(finished["status"], "completed")
            self.assertEqual(finished["result"], "done:hello")

    async def test_timeout_does_not_cancel_and_explicit_cancel_stops(self) -> None:
        started_ev = asyncio.Event()

        async def slow_exec(**kwargs: object) -> str:
            state = kwargs.get("job_state")
            if isinstance(state, dict):
                state["tool_calls"] = 2
                state["last_tool"] = "VIEW_FILE"
                state["text_chars"] = 42
            started_ev.set()
            await asyncio.sleep(10)
            return "late"

        server._jobs.clear()
        with tempfile.TemporaryDirectory() as ws, mock.patch.object(
            server, "VLLM_DEFAULT_MODEL", "model1"
        ), mock.patch.object(server, "VLLM_ALLOWED_MODELS", ()), mock.patch.object(
            server, "_execute_local_subagent", side_effect=slow_exec
        ):
            started = json.loads(
                await server.local_subagent_start(prompt="slow", workspace=ws)
            )
            jid = started["job_id"]
            await started_ev.wait()

            timed = json.loads(await server.local_job_wait(job_id=jid, timeout_s=0.05))
            self.assertEqual(timed["status"], "running")
            self.assertTrue(timed["timed_out"])
            self.assertEqual(timed["tool_calls"], 2)
            self.assertEqual(timed["last_tool"], "VIEW_FILE")
            self.assertEqual(timed["text_chars"], 42)

            cancelled = json.loads(await server.local_job_cancel(job_id=jid))
            self.assertTrue(cancelled["cancel_requested"])
            self.assertEqual(cancelled["status"], "cancelled")


if __name__ == "__main__":
    unittest.main()
