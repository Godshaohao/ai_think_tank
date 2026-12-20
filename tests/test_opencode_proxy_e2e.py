"""Real OpenCode CLI (v2.6.4) end-to-end verification through tool_stream_proxy.

Exercises the actual `/usr/share/opencode/opencode-cli run --standalone` binary
against a loopback Mock Gateway that faithfully reproduces corporate buffered-tool
504 failures vs smooth text-only streaming:
  1. Direct without proxy on buffered model -> 504 blocks write
  2. Via tool_stream_proxy + Runtime V2 enforce -> 10KB+ Python + 50KB+ HTML written intact
  3. Via tool_stream_proxy -> multi-field raw Edit applied cleanly on disk
  4. Mid-stream disconnect during write -> zero partial file written
  5. Normal non-buffered model via same proxy -> raw byte passthrough untouched

Scope note: Uses a synthetic upstream Mock Gateway to verify OpenCode host + proxy +
Runtime V2 end-to-end wiring. Real intranet model compliance with the sentinel protocol
must still be verified on-site with `tools/transport_diagnostics/probe_tool_stream.py`.
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from tool_stream_proxy.protocol import format_tool_call_as_text  # noqa: E402
from tool_stream_proxy.server import ProxyConfig, ToolStreamProxyServer  # noqa: E402

OPENCODE_CLI = Path(os.environ.get("OPENCODE_CLI_BIN", "/usr/share/opencode/opencode-cli"))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_big_python() -> str:
    header = '"""Generated 10KB+ Python verification module."""\nfrom __future__ import annotations\n\n'
    body = "".join(
        f"def compute_metric_{i:03d}(value: int, offset: int = {i}) -> int:\n"
        f'    """Deterministic helper #{i:03d}."""\n'
        f"    return (value * 3 + offset) ^ {i}\n\n"
        for i in range(110)
    )
    return header + body


def _make_big_html() -> str:
    rows = "".join(
        f'<tr data-id="{i}"><td>lib_{i:03d}</td><td>"quoted" &amp; \'single\'</td>'
        f"<td>中文QoR检查_{i:03d}</td><td><code>PASS</code></td></tr>\n"
        for i in range(520)
    )
    return (
        "<!doctype html>\n<html lang=\"zh-CN\">\n<head><meta charset=\"utf-8\"><title>QoR 50KB Test</title></head>\n"
        "<body>\n"
        "<!-- Decoy XML tag that would break naive XML tool parsers -->\n"
        "<pre>&lt;tool_call&gt;<tool_call><name>evil</name></tool_call></pre>\n"
        "<table>\n"
        f"{rows}"
        "</table>\n</body>\n</html>\n"
    )


class ScriptedBufferedGateway:
    """Loopback OpenAI gateway reproducing buffered-tool 504 vs text-stream success."""

    def __init__(self) -> None:
        self.scenario = "big_write"
        self.requests: list[dict] = []
        self.disconnect_count = 0
        self.big_py = _make_big_python()
        self.big_html = _make_big_html()
        assert len(self.big_py) > 10000
        assert len(self.big_html) > 50000

        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"object":"list","data":[]}')

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                outer.requests.append(body)
                model = str(body.get("model") or "")
                messages = body.get("messages") or []

                # Title / auxiliary non-tool turns
                sys_text = "\n".join(
                    m.get("content", "") for m in messages if m.get("role") == "system" and isinstance(m.get("content"), str)
                )
                tok = None
                idx = sys_text.find("<<<TT_CALL_")
                if idx >= 0:
                    tok = sys_text[idx + 11 : idx + 19]

                # Reproduce corporate gateway 504 whenever native tools are sent to buffered model
                if model == "dsv4.1-flash-1017-nx14" and body.get("tools"):
                    self.send_response(504)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"504 Gateway Time-out (buffered tool_calls)"}}')
                    return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()

                def emit(delta, finish=None, usage=None):
                    chunk = {
                        "id": "chatcmpl-e2e",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                    if usage:
                        chunk["usage"] = usage
                    self.wfile.write(f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()

                # Auxiliary title turn (no tools and no injected protocol token)
                if not body.get("tools") and tok is None:
                    emit({"role": "assistant", "content": "E2E Test Session"})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                # Normal model passthrough scenario
                if model == "gpt-4o-normal":
                    saw_tool_res = any(m.get("role") == "tool" for m in messages)
                    if not saw_tool_res:
                        emit(
                            {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_norm_1",
                                        "type": "function",
                                        "function": {
                                            "name": "write",
                                            "arguments": json.dumps({"path": "normal_model.txt", "content": "PASSTHROUGH_OK\n"}),
                                        },
                                    }
                                ],
                            }
                        )
                        emit({}, finish="tool_calls")
                    else:
                        emit({"role": "assistant", "content": "NORMAL_DONE"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                # Translated buffered model scenarios
                saw_tool_result = any(
                    m.get("role") == "user"
                    and isinstance(m.get("content"), str)
                    and "[Tool Result " in m["content"]
                    for m in messages
                )
                if saw_tool_result:
                    emit({"role": "assistant", "content": "E2E_TURN_COMPLETE"})
                    emit({}, finish="stop", usage={"prompt_tokens": 120, "completion_tokens": 10, "total_tokens": 130})
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "big_write":
                    # Inject decoy sentinel in reasoning_content (must be ignored!)
                    emit({"role": "assistant", "reasoning_content": f"Planning <<<TT_CALL_{tok}>>> decoy in thought"})
                    wire = (
                        format_tool_call_as_text("write", {"path": "big_module.py", "content": outer.big_py}, tok)
                        + "\n"
                        + format_tool_call_as_text("write", {"path": "big_report.html", "content": outer.big_html}, tok)
                    )
                    for pos in range(0, len(wire), 1500):
                        emit({"content": wire[pos : pos + 1500]})
                    emit({}, finish="stop", usage={"prompt_tokens": 200, "completion_tokens": 4000, "total_tokens": 4200})
                    self.wfile.write(b"data: [DONE]\n\n")
                elif outer.scenario == "large_edit":
                    wire = format_tool_call_as_text(
                        "edit",
                        {
                            "path": "src/parser.py",
                            "oldString": "def parse_line(raw: str) -> str:\n    return raw\n",
                            "newString": "def parse_line(raw: str) -> str:\n    cleaned = raw.strip()\n    return cleaned\n",
                        },
                        tok,
                    )
                    for pos in range(0, len(wire), 64):
                        emit({"content": wire[pos : pos + 64]})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                elif outer.scenario == "mid_disconnect":
                    outer.disconnect_count += 1
                    if outer.disconnect_count == 1:
                        emit(
                            {
                                "role": "assistant",
                                "content": (
                                    f"<<<TT_CALL_{tok}>>>\n"
                                    '{"name":"write","arguments":{"path":"aborted_half.py"}}\n'
                                    f"<<<TT_FIELD_{tok}:content>>>\n"
                                    "def incomplete():\n    return "
                                ),
                            }
                        )
                        # Abruptly drop stream before <<<TT_END_tok>>> and [DONE]
                        return
                    # On retry attempt 2, complete cleanly with a distinct verified file
                    wire = format_tool_call_as_text(
                        "write",
                        {"path": "recovered_complete.py", "content": "def complete() -> int:\n    return 42\n"},
                        tok,
                    )
                    emit({"role": "assistant", "content": wire})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")

        self.port = _free_port()
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


@unittest.skipUnless(OPENCODE_CLI.is_file(), f"OpenCode CLI not installed at {OPENCODE_CLI}")
class OpenCodeProxyE2ETests(unittest.TestCase):
    def setUp(self):
        self.gw = ScriptedBufferedGateway()
        self.proxy_port = _free_port()
        self.proxy = ToolStreamProxyServer(
            ProxyConfig(
                upstream_base_url=f"http://127.0.0.1:{self.gw.port}/v1",
                listen_port=self.proxy_port,
                policy_path=ROOT / ".opencode" / "plugins" / "thinktank-runtime" / "policy.json",
                keepalive_interval_s=0.3,
            )
        )
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()

    def tearDown(self):
        self.proxy.shutdown()
        self.proxy.server_close()
        self.gw.close()

    def _run_opencode(
        self,
        workspace: Path,
        *,
        base_url: str,
        model: str,
        prompt: str,
        with_runtime_plugin: bool = False,
        timeout_s: int = 35,
    ) -> subprocess.CompletedProcess[str]:
        oc_dir = workspace / ".opencode"
        oc_dir.mkdir(parents=True, exist_ok=True)
        if with_runtime_plugin:
            src_plugin = ROOT / ".opencode" / "plugins" / "thinktank-runtime"
            dst_plugin = oc_dir / "plugins" / "thinktank-runtime"
            if dst_plugin.exists():
                shutil.rmtree(dst_plugin)
            shutil.copytree(src_plugin, dst_plugin)
        cfg = {
            "provider": {
                "corp_ds": {
                    "npm": "@ai-sdk/openai-compatible",
                    "name": "Corp DeepSeek",
                    "options": {"baseURL": base_url, "apiKey": "dummy-e2e-key"},
                    "models": {
                        "dsv4.1-flash-1017-nx14": {
                            "name": "DeepSeek Flash 1017",
                            "tool_call": True,
                            "limit": {"context": 600000, "output": 65536},
                        },
                        "gpt-4o-normal": {
                            "name": "Normal Streaming Model",
                            "tool_call": True,
                            "limit": {"context": 128000, "output": 16384},
                        },
                    },
                }
            },
            "model": f"corp_ds/{model}",
        }
        (oc_dir / "opencode.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
        xdg_root = Path(tempfile.mkdtemp(prefix="oc264_xdg_"))
        try:
            env = os.environ.copy()
            env.update(
                {
                    "XDG_CONFIG_HOME": str(xdg_root / "cfg"),
                    "XDG_DATA_HOME": str(xdg_root / "data"),
                    "XDG_STATE_HOME": str(xdg_root / "state"),
                    "XDG_CACHE_HOME": str(xdg_root / "cache"),
                }
            )
            if with_runtime_plugin:
                env.update(
                    {
                        "THINKTANK_RUNTIME_MODE": "enforce",
                        "THINKTANK_RUNTIME_HOST_VERSION": "2.6.4",
                        "THINKTANK_TOOL_STREAM_PROXY": "1",
                        "THINKTANK_MODEL_PROFILE": model,
                    }
                )
            return subprocess.run(
                [
                    str(OPENCODE_CLI),
                    "run",
                    "--standalone",
                    "--auto",
                    "-m",
                    f"corp_ds/{model}",
                    prompt,
                ],
                cwd=str(workspace),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        finally:
            shutil.rmtree(xdg_root, ignore_errors=True)

    def test_1_direct_without_proxy_hits_504_and_writes_nothing(self):
        with tempfile.TemporaryDirectory(prefix="oc_e2e_direct_") as td:
            ws = Path(td)
            self.gw.scenario = "big_write"
            try:
                self._run_opencode(
                    ws,
                    base_url=f"http://127.0.0.1:{self.gw.port}/v1",
                    model="dsv4.1-flash-1017-nx14",
                    prompt="Write big_module.py and big_report.html",
                    timeout_s=7,
                )
            except subprocess.TimeoutExpired:
                # OpenCode retries 504s with exponential backoff when unproxied; expected.
                pass
            tool_504_reqs = [r for r in self.gw.requests if r.get("model") == "dsv4.1-flash-1017-nx14" and r.get("tools")]
            self.assertGreaterEqual(len(tool_504_reqs), 1, "Expected native tool request to hit 504 on gateway")
            self.assertFalse((ws / "big_module.py").exists())
            self.assertFalse((ws / "big_report.html").exists())

    def test_2_proxy_writes_10kb_python_and_50kb_html_under_runtime_enforce(self):
        with tempfile.TemporaryDirectory(prefix="oc_e2e_big_") as td:
            ws = Path(td)
            self.gw.scenario = "big_write"
            proc = self._run_opencode(
                ws,
                base_url=f"http://127.0.0.1:{self.proxy_port}/v1",
                model="dsv4.1-flash-1017-nx14",
                prompt="Write big_module.py and big_report.html",
                with_runtime_plugin=True,
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            py_path = ws / "big_module.py"
            html_path = ws / "big_report.html"
            self.assertTrue(py_path.is_file(), f"big_module.py missing; stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertTrue(html_path.is_file(), f"big_report.html missing; stdout={proc.stdout}\nstderr={proc.stderr}")
            py_text = py_path.read_text(encoding="utf-8")
            html_text = html_path.read_text(encoding="utf-8")
            self.assertEqual(py_text, self.gw.big_py)
            self.assertEqual(html_text, self.gw.big_html)
            compile(py_text, "big_module.py", "exec")
            self.assertIn("<tool_call><name>evil</name></tool_call>", html_text)
            # Confirm Runtime V2 plugin actually loaded in enforce mode with proxyActive=true
            events_path = ws / ".thinktank" / "runtime-v2" / "events.jsonl"
            self.assertTrue(events_path.is_file(), "Runtime V2 events.jsonl should be recorded")
            ev_rows = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines() if line.strip()]
            loaded = [r for r in ev_rows if r.get("kind") == "loaded"]
            self.assertTrue(loaded and loaded[0].get("mode") == "enforce" and loaded[0].get("proxyActive") is True)
            self.assertTrue(any(r.get("kind") == "host_event" and r.get("type") == "session.execution.succeeded" for r in ev_rows))
            # Confirm proxy translated the tool-bearing request (upstream saw NO tools)
            self.assertGreaterEqual(self.proxy.stats.snapshot()["translated_requests"], 1)
            self.assertGreaterEqual(self.proxy.stats.snapshot()["tool_calls_emitted"], 2)

    def test_3_proxy_applies_multiline_edit_cleanly(self):
        with tempfile.TemporaryDirectory(prefix="oc_e2e_edit_") as td:
            ws = Path(td)
            (ws / "src").mkdir()
            target = ws / "src" / "parser.py"
            target.write_text("def parse_line(raw: str) -> str:\n    return raw\n", encoding="utf-8")
            self.gw.scenario = "large_edit"
            proc = self._run_opencode(
                ws,
                base_url=f"http://127.0.0.1:{self.proxy_port}/v1",
                model="dsv4.1-flash-1017-nx14",
                prompt="Edit src/parser.py to strip raw input",
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            updated = target.read_text(encoding="utf-8")
            self.assertIn("cleaned = raw.strip()", updated)
            compile(updated, "parser.py", "exec")

    def test_4_mid_stream_disconnect_writes_zero_partial_files_and_recovers(self):
        with tempfile.TemporaryDirectory(prefix="oc_e2e_abort_") as td:
            ws = Path(td)
            self.gw.scenario = "mid_disconnect"
            proc = self._run_opencode(
                ws,
                base_url=f"http://127.0.0.1:{self.proxy_port}/v1",
                model="dsv4.1-flash-1017-nx14",
                prompt="Write file cleanly",
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            # Attempt 1 aborted cleanly: partial file MUST NOT exist!
            self.assertFalse((ws / "aborted_half.py").exists(), "Incomplete tool call must NEVER write partial file!")
            # Attempt 2 recovered via OpenCode automatic retry and wrote full file intact!
            rec = ws / "recovered_complete.py"
            self.assertTrue(rec.is_file(), f"Expected retry recovery file; stderr={proc.stderr}")
            self.assertEqual(rec.read_text(encoding="utf-8"), "def complete() -> int:\n    return 42\n")
            self.assertGreaterEqual(self.proxy.stats.snapshot()["incomplete_aborts"], 1)

    def test_5_normal_model_passthrough_untouched(self):
        with tempfile.TemporaryDirectory(prefix="oc_e2e_normal_") as td:
            ws = Path(td)
            before_pass = self.proxy.stats.snapshot()["passthrough_requests"]
            proc = self._run_opencode(
                ws,
                base_url=f"http://127.0.0.1:{self.proxy_port}/v1",
                model="gpt-4o-normal",
                prompt="Write normal_model.txt",
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertEqual((ws / "normal_model.txt").read_text(encoding="utf-8"), "PASSTHROUGH_OK\n")
            self.assertGreater(self.proxy.stats.snapshot()["passthrough_requests"], before_pass)


if __name__ == "__main__":
    unittest.main()
