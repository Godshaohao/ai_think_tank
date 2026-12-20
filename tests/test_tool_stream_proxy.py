"""Unit, streaming-boundary fuzz, and HTTP integration tests for tool_stream_proxy & probe."""
from __future__ import annotations

import http.client
import http.server
import json
import random
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))

from tool_stream_proxy.profiles import (  # noqa: E402
    load_model_profiles,
    resolve_model_profile,
    should_translate_tools,
)
from tool_stream_proxy.protocol import (  # noqa: E402
    IncompleteToolCallError,
    StreamTranslator,
    extract_allowed_tool_names,
    format_tool_call_as_text,
    generate_sentinel_token,
    parse_call_block,
    transform_request_body,
)
from tool_stream_proxy.server import ProxyConfig, ToolStreamProxyServer  # noqa: E402
from transport_diagnostics.probe_tool_stream import (  # noqa: E402
    build_cases,
    stream_chat_completion,
    verify_sentinel_output,
)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


SAMPLE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": "Write file",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit",
            "description": "Edit file",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "oldString": {"type": "string"},
                    "newString": {"type": "string"},
                },
                "required": ["path", "oldString", "newString"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read",
            "description": "Read file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]},
        },
    },
]


class ProtocolTests(unittest.TestCase):
    def test_50kb_html_with_fake_xml_and_quotes_roundtrip_random_chunks(self):
        tok = generate_sentinel_token()
        html = (
            "<!doctype html><html><head><title>QoR</title></head><body>\n"
            "<tool_call><name>fake</name></tool_call>\n"
            + ("<div data-q=\"a'b\\c\" class='row'>中文测试 &amp; <span>123</span></div>\n" * 800)
            + "</body></html>\n"
        )
        self.assertGreater(len(html), 50000)
        wire = (
            "Starting generation...\n"
            + format_tool_call_as_text("write", {"path": "report.html", "content": html}, tok)
            + "\nDone."
        )
        rng = random.Random(20261220)
        tr = StreamTranslator(token=tok, allowed_tools={"write", "edit", "read"}, emit_chunk_size=8192)
        collected_text: list[str] = []
        assembled_args: dict[int, list[str]] = {}
        assembled_names: dict[int, str] = {}

        pos = 0
        while pos < len(wire):
            step = rng.randint(1, 23)
            deltas = tr.feed_content(wire[pos : pos + step])
            pos += step
            for d in deltas:
                if "content" in d:
                    collected_text.append(d["content"])
                if "tool_calls" in d:
                    for tc in d["tool_calls"]:
                        idx = tc["index"]
                        fn = tc.get("function") or {}
                        if "name" in fn:
                            assembled_names[idx] = fn["name"]
                        assembled_args.setdefault(idx, []).append(fn.get("arguments", ""))

        tail, finish = tr.finalize("stop", stream_eof_clean=True)
        for d in tail:
            if "content" in d:
                collected_text.append(d["content"])

        self.assertEqual(finish, "tool_calls")
        self.assertEqual(assembled_names, {0: "write"})
        parsed = json.loads("".join(assembled_args[0]))
        self.assertEqual(parsed["path"], "report.html")
        self.assertEqual(parsed["content"], html)
        self.assertIn("Starting generation...", "".join(collected_text))
        self.assertIn("Done.", "".join(collected_text))

    def test_edit_multiple_raw_fields_and_parallel_calls(self):
        tok = "a1b2c3d4"
        wire = (
            f"<<<TT_CALL_{tok}>>>\n"
            '{"name":"edit","arguments":{"path":"src/parser.py"}}\n'
            f"<<<TT_FIELD_{tok}:oldString>>>\n"
            "def parse(x):\n    return x\n"
            f"<<<TT_FIELD_{tok}:newString>>>\n"
            "def parse(x):\n    return x.strip()\n"
            f"<<<TT_END_{tok}>>>\n"
            f"<<<TT_CALL_{tok}>>>\n"
            '{"name":"read","arguments":{"path":"tests/test_parser.py"}}\n'
            f"<<<TT_END_{tok}>>>\n"
        )
        tr = StreamTranslator(token=tok, allowed_tools={"edit", "read"})
        for ch in wire:
            tr.feed_content(ch)
        _, finish = tr.finalize("stop", stream_eof_clean=True)
        self.assertEqual(finish, "tool_calls")
        self.assertEqual(len(tr.emitted_calls), 2)
        self.assertEqual(tr.emitted_calls[0].name, "edit")
        self.assertEqual(tr.emitted_calls[0].arguments["oldString"], "def parse(x):\n    return x")
        self.assertEqual(tr.emitted_calls[0].arguments["newString"], "def parse(x):\n    return x.strip()")
        self.assertEqual(tr.emitted_calls[1].name, "read")
        self.assertEqual(tr.emitted_calls[1].arguments, {"path": "tests/test_parser.py"})

    def test_incomplete_tool_call_raises_and_never_finishes(self):
        tok = "deadbeef"
        tr = StreamTranslator(token=tok, allowed_tools={"write"})
        tr.feed_content(
            f"<<<TT_CALL_{tok}>>>\n"
            '{"name":"write","arguments":{"path":"half.py"}}\n'
            f"<<<TT_FIELD_{tok}:content>>>\n"
            "def broken():\n    return "
        )
        self.assertTrue(tr.in_tool_call)
        with self.assertRaises(IncompleteToolCallError):
            tr.finalize("length", stream_eof_clean=False)

    def test_undeclared_tool_rejected_without_synthesis(self):
        tok = "11223344"
        parsed, err = parse_call_block('{"name":"rm_rf","arguments":{}}', tok, {"read", "write"})
        self.assertIsNone(parsed)
        self.assertEqual(err, "undeclared_tool:rm_rf")

    def test_transform_request_strips_tools_and_rewrites_history(self):
        tok = "cafe1234"
        body = {
            "model": "dsv4.1-flash-1017-nx14",
            "stream": True,
            "tools": SAMPLE_TOOLS,
            "tool_choice": "auto",
            "messages": [
                {"role": "system", "content": "You are Builder."},
                {"role": "user", "content": "Read and edit app.py"},
                {
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": "Let me read app.py first.",
                    "tool_calls": [
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "read", "arguments": '{"path":"app.py"}'},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "call_1", "content": "x = 1\n"},
            ],
        }
        out = transform_request_body(body, tok)
        self.assertNotIn("tools", out)
        self.assertNotIn("tool_choice", out)
        self.assertIn(f"<<<TT_CALL_{tok}>>>", out["messages"][0]["content"])
        self.assertEqual(out["messages"][2]["role"], "assistant")
        self.assertNotIn("tool_calls", out["messages"][2])
        self.assertEqual(out["messages"][2]["reasoning_content"], "Let me read app.py first.")
        self.assertIn(f"<<<TT_CALL_{tok}>>>", out["messages"][2]["content"])
        self.assertEqual(out["messages"][3]["role"], "user")
        self.assertIn("[Tool Result id=call_1 name=read]", out["messages"][3]["content"])
        self.assertEqual(extract_allowed_tool_names(SAMPLE_TOOLS), {"write", "edit", "read"})


class ProxyHTTPIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.upstream_seen: list[dict] = []
        self.mode = "ok"
        parent = self

        class MockGateway(http.server.BaseHTTPRequestHandler):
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
                parent.upstream_seen.append(body)
                model = body.get("model", "")

                # Simulate corporate gateway bug: native tools on buffered model -> 504
                if model == "dsv4.1-flash-1017-nx14" and body.get("tools"):
                    self.send_response(504)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"504 Gateway Time-out (buffered tool_calls)"}}')
                    return

                # Extract per-request token from injected system prompt
                sys_text = ""
                for m in body.get("messages", []):
                    if m.get("role") == "system" and isinstance(m.get("content"), str):
                        sys_text += m["content"]
                tok = None
                idx = sys_text.find("<<<TT_CALL_")
                if idx >= 0:
                    tok = sys_text[idx + 11 : idx + 19]

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()

                def send_chunk(delta, finish=None, usage=None):
                    c = {
                        "id": "chatcmpl-mock",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                    if usage:
                        c["usage"] = usage
                    self.wfile.write(f"data: {json.dumps(c, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()

                if model != "dsv4.1-flash-1017-nx14":
                    # Normal model passthrough emits native tool_calls directly
                    send_chunk({"role": "assistant", "tool_calls": [{"index": 0, "id": "call_native", "type": "function", "function": {"name": "read", "arguments": '{"path":"ok.py"}'}}]})
                    send_chunk({}, finish="tool_calls")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if parent.mode == "incomplete":
                    send_chunk({"role": "assistant", "content": f"<<<TT_CALL_{tok}>>>\n" + '{"name":"write","arguments":{"path":"cut.py"}}\n' + f"<<<TT_FIELD_{tok}:content>>>\npartial = 1"})
                    # Abrupt EOF without closing sentinel or [DONE]
                    return

                # Emit reasoning containing fake sentinel-like text (must be ignored!)
                send_chunk({"role": "assistant", "reasoning_content": f"Thinking: maybe use <<<TT_CALL_{tok}>>> later"})
                py_code = "\n".join(f"def fn_{i}(x: int) -> int:\n    return x + {i}\n" for i in range(250))
                wire = format_tool_call_as_text("write", {"path": "big.py", "content": py_code}, tok)
                for pos in range(0, len(wire), 400):
                    send_chunk({"content": wire[pos : pos + 400]})
                send_chunk({}, finish="stop", usage={"prompt_tokens": 50, "completion_tokens": 500, "total_tokens": 550})
                self.wfile.write(b"data: [DONE]\n\n")

        self.up_port = _free_port()
        self.up_srv = http.server.ThreadingHTTPServer(("127.0.0.1", self.up_port), MockGateway)
        threading.Thread(target=self.up_srv.serve_forever, daemon=True).start()

        self.proxy_port = _free_port()
        cfg = ProxyConfig(
            upstream_base_url=f"http://127.0.0.1:{self.up_port}/v1",
            listen_port=self.proxy_port,
            extra_profiles={
                "dsv4.1-flash-1017-nx14": {
                    "execution_mode": "hybrid",
                    "tool_argument_streaming": "buffered",
                    "long_content_transport": "text_stream",
                }
            },
            keepalive_interval_s=0.2,
        )
        self.proxy = ToolStreamProxyServer(cfg)
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()

    def tearDown(self):
        self.proxy.shutdown()
        self.proxy.server_close()
        self.up_srv.shutdown()
        self.up_srv.server_close()

    def _post_sse(self, body: dict) -> tuple[int, list[dict], bool]:
        conn = http.client.HTTPConnection("127.0.0.1", self.proxy_port, timeout=15)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        conn.close()
        events = []
        saw_done = False
        for line in raw.splitlines():
            line = line.strip()
            if not line.startswith("data:"):
                continue
            val = line[5:].strip()
            if val == "[DONE]":
                saw_done = True
                break
            events.append(json.loads(val))
        return resp.status, events, saw_done

    def test_buffered_model_translated_and_reasoning_isolated(self):
        status, events, saw_done = self._post_sse(
            {
                "model": "dsv4.1-flash-1017-nx14",
                "stream": True,
                "tools": SAMPLE_TOOLS,
                "messages": [{"role": "user", "content": "Write big.py"}],
            }
        )
        self.assertEqual(status, 200)
        self.assertTrue(saw_done)
        # Upstream received NO tools field (avoiding 504!)
        self.assertNotIn("tools", self.upstream_seen[-1])
        reasoning = "".join(e["choices"][0]["delta"].get("reasoning_content", "") for e in events if e.get("choices"))
        self.assertIn("Thinking:", reasoning)
        arg_parts = []
        tool_name = None
        finish = None
        for e in events:
            if not e.get("choices"):
                continue
            ch = e["choices"][0]
            if ch.get("finish_reason"):
                finish = ch["finish_reason"]
            for tc in ch.get("delta", {}).get("tool_calls") or []:
                fn = tc.get("function") or {}
                if fn.get("name"):
                    tool_name = fn["name"]
                arg_parts.append(fn.get("arguments", ""))
        self.assertEqual(finish, "tool_calls")
        self.assertEqual(tool_name, "write")
        parsed = json.loads("".join(arg_parts))
        self.assertEqual(parsed["path"], "big.py")
        self.assertGreater(len(parsed["content"]), 8000)
        compile(parsed["content"], "big.py", "exec")

    def test_normal_model_passthrough_untouched(self):
        status, events, saw_done = self._post_sse(
            {
                "model": "gpt-4o-normal",
                "stream": True,
                "tools": SAMPLE_TOOLS,
                "messages": [{"role": "user", "content": "Read ok.py"}],
            }
        )
        self.assertEqual(status, 200)
        self.assertTrue(saw_done)
        # Upstream DID receive native tools untouched
        self.assertEqual(len(self.upstream_seen[-1].get("tools") or []), 3)
        self.assertEqual(self.proxy.stats.snapshot()["passthrough_requests"], 1)

    def test_incomplete_stream_never_emits_finish_tool_calls_or_done(self):
        self.mode = "incomplete"
        status, events, saw_done = self._post_sse(
            {
                "model": "dsv4.1-flash-1017-nx14",
                "stream": True,
                "tools": SAMPLE_TOOLS,
                "messages": [{"role": "user", "content": "Write cut.py"}],
            }
        )
        self.assertEqual(status, 200)
        self.assertFalse(saw_done)
        self.assertTrue(any("error" in e and e["error"].get("code") == "INCOMPLETE_TOOL_CALL" for e in events))
        self.assertFalse(any(e.get("choices") and e["choices"][0].get("finish_reason") == "tool_calls" for e in events))
        self.assertEqual(self.proxy.stats.snapshot()["incomplete_aborts"], 1)

    def test_probe_script_runs_against_mock_and_checks_sentinel(self):
        cases = build_cases("dsv4.1-flash-1017-nx14", 2000)
        self.assertEqual(len(cases), 4)
        # Verify sentinel checker on valid and truncated outputs
        tok = "abcd1234"
        good = format_tool_call_as_text("write", {"path": "probe_output.py", "content": "def f(x):\n    return x + 1\n"}, tok)
        res = verify_sentinel_output(good, tok)
        self.assertTrue(res["parsed"])
        self.assertTrue(res["python_syntax_ok"])
        bad = good.replace(f"<<<TT_END_{tok}>>>", "")
        self.assertFalse(verify_sentinel_output(bad, tok)["parsed"])

        # Run case 3 (no_tools_text) against mock upstream directly
        res3 = stream_chat_completion(f"http://127.0.0.1:{self.up_port}/v1", "", cases[2][1], timeout_s=10)
        self.assertTrue(res3["ok"])

    def test_profile_resolution_prefers_provider_model_then_model_then_default(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "policy.json"
            p.write_text(
                json.dumps(
                    {
                        "model_profiles": {
                            "default": {"execution_mode": "native", "tool_argument_streaming": "unknown"},
                            "dsv4.1-flash-1017-nx14": {
                                "execution_mode": "hybrid",
                                "tool_argument_streaming": "buffered",
                                "long_content_transport": "text_stream",
                            },
                            "corp_b/dsv4.1-flash-1017-nx14": {
                                "execution_mode": "native",
                                "tool_argument_streaming": "streaming",
                                "long_content_transport": "native_tool_call",
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            profs = load_model_profiles(p)
            k1, pr1 = resolve_model_profile("dsv4.1-flash-1017-nx14", profs, provider="corp_a")
            self.assertEqual(k1, "dsv4.1-flash-1017-nx14")
            self.assertTrue(should_translate_tools(pr1))

            k2, pr2 = resolve_model_profile("dsv4.1-flash-1017-nx14", profs, provider="corp_b")
            self.assertEqual(k2, "corp_b/dsv4.1-flash-1017-nx14")
            self.assertFalse(should_translate_tools(pr2))

            k3, pr3 = resolve_model_profile("claude-sonnet", profs)
            self.assertEqual(k3, "default")
            self.assertFalse(should_translate_tools(pr3))


if __name__ == "__main__":
    unittest.main()
