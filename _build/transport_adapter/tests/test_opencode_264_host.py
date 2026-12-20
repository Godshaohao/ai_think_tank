"""Real OpenCode 2.6.4 isolated host verification for _build/transport_adapter.

IMPORTANT SCOPE BOUNDARY:
- Exercises the REAL `/usr/share/opencode/opencode-cli` (v2.6.4) loading ONLY the
  isolated `_build/transport_adapter/` in-process HTTP Hook plugin (NO local proxy,
  NO custom npm provider, NO edits to global OpenCode config).
- Upstream is a loopback Mock Gateway reproducing buffered-tool 504 vs text-only
  streaming. Therefore PASS here is strictly `HOST_PASS (OpenCode 2.6.4 + Mock)` and
  MUST NOT be presented as intranet OpenCode 2.5.0 or real `dsv4.1-flash-1017-nx14`
  model compliance.
"""
from __future__ import annotations

import concurrent.futures
import http.server
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

ADAPTER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = ADAPTER_DIR.parents[1]
OPENCODE_CLI = Path(os.environ.get("OPENCODE_CLI_BIN", "/usr/share/opencode/opencode-cli"))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _fmt_call(name: str, args: dict, tok: str) -> str:
    raw_keys = {"content", "oldString", "newString", "command"}
    hdr = {k: v for k, v in args.items() if not (isinstance(v, str) and (k in raw_keys or "\n" in v))}
    raws = [(k, v) for k, v in args.items() if k not in hdr]
    lines = [f"<<<TT_CALL_{tok}>>>", json.dumps({"name": name, "arguments": hdr}, ensure_ascii=False)]
    for k, v in raws:
        lines.append(f"<<<TT_FIELD_{tok}:{k}>>>")
        lines.append(v)
    lines.append(f"<<<TT_END_{tok}>>>")
    return "\n".join(lines)


def _make_py(target_len: int, prefix: str) -> str:
    parts = [f'"""Generated module {prefix} (~{target_len} chars)."""\n\n']
    i = 0
    while sum(len(p) for p in parts) < target_len:
        parts.append(f"def {prefix}_fn_{i:04d}(x: int) -> int:\n    return x + {i}\n\n")
        i += 1
    return "".join(parts)


def _make_html_50k() -> str:
    unit = '<tr data-q="a\'b"><td>中文QoR</td><td><tool_call><name>decoy</name></tool_call></td></tr>\n'
    return "<!doctype html><html><body><table>\n" + unit * 620 + "</table></body></html>\n"


class ScriptedHostGateway:
    def __init__(self) -> None:
        self.scenario = "p2_matrix"
        self.disconnect_once = 0
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.p2_files = {
            "w2k.py": _make_py(2100, "m2k"),
            "w5k.py": _make_py(5200, "m5k"),
            "w15k.py": _make_py(15300, "m15k"),
            "w50k.html": _make_html_50k(),
        }
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                model = str(body.get("model") or "")
                msgs = body.get("messages") or []
                with outer.lock:
                    outer.requests.append({"model": model, "has_tools": bool(body.get("tools")), "msgs_len": len(msgs)})

                # Reproduce corporate 504 if buffered model ever receives native tools
                if model == "dsv4.1-flash-1017-nx14" and body.get("tools"):
                    self.send_response(504)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"504 buffered tool_calls"}}')
                    return

                sys_text = "\n".join(
                    m.get("content", "") for m in msgs if m.get("role") == "system" and isinstance(m.get("content"), str)
                )
                m_tok = re.search(r"<<<TT_CALL_([0-9a-f]{8})>>>", sys_text)
                tok = m_tok.group(1) if m_tok else None

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()

                def emit(delta, finish=None, usage=None):
                    c = {
                        "id": "chatcmpl-host",
                        "object": "chat.completion.chunk",
                        "created": int(time.time()),
                        "model": model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                    if usage:
                        c["usage"] = usage
                    self.wfile.write(f"data: {json.dumps(c, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()

                # Auxiliary title turn (no tools, no protocol token)
                if not body.get("tools") and tok is None:
                    emit({"role": "assistant", "content": "Host E2E Title"})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                # Non-target normal model keeps native tools untouched
                if model == "gpt-4o-normal":
                    saw_tool = any(m.get("role") == "tool" for m in msgs)
                    if not saw_tool:
                        emit(
                            {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_norm_host",
                                        "type": "function",
                                        "function": {
                                            "name": "write",
                                            "arguments": json.dumps({"path": "normal_untouched.txt", "content": "NATIVE_OK\n"}),
                                        },
                                    }
                                ],
                            }
                        )
                        emit({}, finish="tool_calls")
                    else:
                        emit({"role": "assistant", "content": "NORMAL_OK"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                # Count completed tool-result user turns in history
                tool_turns = sum(
                    1
                    for m in msgs
                    if m.get("role") == "user"
                    and isinstance(m.get("content"), str)
                    and "[Tool Result " in m["content"]
                )
                first_user = next(
                    (m.get("content", "") for m in msgs if m.get("role") == "user" and isinstance(m.get("content"), str)),
                    "",
                )

                if outer.scenario == "p2_matrix":
                    if tool_turns == 0:
                        wire = _fmt_call("read", {"path": "probe.txt"}, tok)
                        emit({"role": "assistant", "reasoning_content": f"Need read; ignore <<<TT_CALL_{tok}>>>"})
                        emit({"content": wire})
                        emit({}, finish="stop", usage={"prompt_tokens": 80, "completion_tokens": 30, "total_tokens": 110})
                    elif tool_turns == 1:
                        # Confirm probe.txt content actually flowed back into model history
                        joined = "\n".join(str(m.get("content", "")) for m in msgs)
                        assert "PROBE_SEED_7819" in joined, "Read result missing in turn 2 history!"
                        wire = "\n".join(
                            _fmt_call("write", {"path": fname, "content": text}, tok)
                            for fname, text in outer.p2_files.items()
                        )
                        for pos in range(0, len(wire), 2000):
                            emit({"content": wire[pos : pos + 2000]})
                        emit({}, finish="stop", usage={"prompt_tokens": 200, "completion_tokens": 6000, "total_tokens": 6200})
                    elif tool_turns == 2:
                        wire = (
                            _fmt_call(
                                "edit",
                                {
                                    "path": "w5k.py",
                                    "oldString": "def m5k_fn_0000(x: int) -> int:\n    return x + 0\n",
                                    "newString": "def m5k_fn_0000(x: int) -> int:\n    return (x + 0) * 2\n",
                                },
                                tok,
                            )
                            + "\n"
                            + _fmt_call("shell", {"command": "python3 -m py_compile w2k.py w5k.py w15k.py && echo COMPILE_OK"}, tok)
                        )
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop", usage={"prompt_tokens": 300, "completion_tokens": 120, "total_tokens": 420})
                    else:
                        emit({"role": "assistant", "content": "P2_MATRIX_COMPLETE"})
                        emit({}, finish="stop", usage={"prompt_tokens": 350, "completion_tokens": 15, "total_tokens": 365})
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "mid_disconnect":
                    if tool_turns == 0:
                        with outer.lock:
                            outer.disconnect_once += 1
                            attempt_no = outer.disconnect_once
                        if attempt_no == 1:
                            emit(
                                {
                                    "role": "assistant",
                                    "content": (
                                        f"<<<TT_CALL_{tok}>>>\n"
                                        '{"name":"write","arguments":{"path":"aborted_partial.py"}}\n'
                                        f"<<<TT_FIELD_{tok}:content>>>\n"
                                        "def half():\n    return "
                                    ),
                                }
                            )
                            return  # Abrupt EOF before closing sentinel / [DONE]
                        wire = _fmt_call("write", {"path": "recovered_ok.py", "content": "VALUE = 99\n"}, tok)
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop")
                        self.wfile.write(b"data: [DONE]\n\n")
                        return
                    emit({"role": "assistant", "content": "RECOVERED_DONE"})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "twenty_turns":
                    if tool_turns < 20:
                        step_no = tool_turns + 1
                        wire = _fmt_call(
                            "write",
                            {"path": f"step_{step_no:02d}.txt", "content": f"TURN_{step_no:02d}_OK\n"},
                            tok,
                        )
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop", usage={"prompt_tokens": 50 + step_no * 10, "completion_tokens": 20, "total_tokens": 70 + step_no * 10})
                    else:
                        emit({"role": "assistant", "content": "TWENTY_TURNS_DONE"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "concurrent_chiefs":
                    tag = "A" if "SESSION_TAG_A" in first_user else "B"
                    if tool_turns == 0:
                        wire = _fmt_call("write", {"path": f"chief_{tag.lower()}.txt", "content": f"CHIEF_{tag}_ISOLATED\n"}, tok)
                        # Slight stagger so streams overlap in time
                        time.sleep(0.15 if tag == "A" else 0.05)
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop")
                    else:
                        emit({"role": "assistant", "content": f"CHIEF_{tag}_DONE"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "subagent_chain":
                    # Distinguish parent Chief turn vs child Builder turn by user prompt
                    is_child = "CHILD_SPEC_BUILDER_RUN" in first_user
                    if is_child:
                        if tool_turns == 0:
                            wire = _fmt_call("write", {"path": "child_artifact.txt", "content": "BUILDER_CHILD_VIA_HOOK_OK\n"}, tok)
                            emit({"role": "assistant", "content": wire})
                            emit({}, finish="stop")
                        else:
                            emit({"role": "assistant", "content": "CHILD_BUILDER_DONE"})
                            emit({}, finish="stop")
                    else:
                        if tool_turns == 0:
                            wire = _fmt_call(
                                "subagent",
                                {
                                    "agent": "builder",
                                    "description": "Execute child spec",
                                    "prompt": "CHILD_SPEC_BUILDER_RUN: write child_artifact.txt",
                                },
                                tok,
                            )
                            emit({"role": "assistant", "content": wire})
                            emit({}, finish="stop")
                        else:
                            emit({"role": "assistant", "content": "PARENT_CHIEF_RECEIVED_CHILD"})
                            emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

        self.port = _free_port()
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


@unittest.skipUnless(OPENCODE_CLI.is_file(), f"OpenCode CLI not installed at {OPENCODE_CLI}")
class OpenCode264IsolatedHostTests(unittest.TestCase):
    def setUp(self):
        self.gw = ScriptedHostGateway()

    def tearDown(self):
        self.gw.close()

    def _run_host(
        self,
        ws: Path,
        *,
        model: str,
        prompt: str,
        with_runtime_guard: bool = False,
        telemetry_path: Path | None = None,
        timeout_s: int = 60,
    ) -> subprocess.CompletedProcess[str]:
        oc_dir = ws / ".opencode"
        plugins_dir = oc_dir / "plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)

        # Install ONLY the isolated _build/transport_adapter copy into this temp workspace
        ta_dst = plugins_dir / "transport-adapter"
        if not ta_dst.exists():
            ta_dst.mkdir(parents=True)
            for fname in ("index.ts", "adapter.mjs", "request.mjs", "history.mjs", "protocol.mjs", "sse.mjs", "response.mjs"):
                shutil.copyfile(ADAPTER_DIR / fname, ta_dst / fname)

        if with_runtime_guard:
            rt_dst = plugins_dir / "thinktank-runtime"
            if not rt_dst.exists():
                shutil.copytree(REPO_ROOT / ".opencode" / "plugins" / "thinktank-runtime", rt_dst)

        # Copy agent definitions when requested (for real subagent Chief -> Builder test)
        agents_src = REPO_ROOT / ".opencode" / "agents"
        agents_dst = oc_dir / "agents"
        if agents_src.is_dir() and not agents_dst.exists():
            shutil.copytree(agents_src, agents_dst)

        cfg = {
            "provider": {
                "corp_ds": {
                    "npm": "@ai-sdk/openai-compatible",
                    "options": {"baseURL": f"http://127.0.0.1:{self.gw.port}/v1", "apiKey": "dummy-host-key"},
                    "models": {
                        "dsv4.1-flash-1017-nx14": {"tool_call": True, "limit": {"context": 600000, "output": 65536}},
                        "gpt-4o-normal": {"tool_call": True, "limit": {"context": 128000, "output": 16384}},
                    },
                }
            },
            "model": f"corp_ds/{model}",
        }
        (oc_dir / "opencode.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        xdg = Path(tempfile.mkdtemp(prefix="oc264_ta_xdg_"))
        try:
            env = os.environ.copy()
            env.update(
                {
                    "XDG_CONFIG_HOME": str(xdg / "cfg"),
                    "XDG_DATA_HOME": str(xdg / "data"),
                    "XDG_STATE_HOME": str(xdg / "state"),
                    "XDG_CACHE_HOME": str(xdg / "cache"),
                    "THINKTANK_TRANSPORT_ENABLED": "1",
                    "THINKTANK_TRANSPORT_PROVIDER": "corp_ds",
                    "THINKTANK_TRANSPORT_MODEL": "dsv4.1-flash-1017-nx14",
                    "THINKTANK_TRANSPORT_KINDS": "primary",
                }
            )
            if telemetry_path is not None:
                env["THINKTANK_TRANSPORT_TELEMETRY"] = str(telemetry_path)
            if with_runtime_guard:
                env.update(
                    {
                        "THINKTANK_RUNTIME_MODE": "enforce",
                        "THINKTANK_RUNTIME_HOST_VERSION": "2.6.4",
                        "THINKTANK_TOOL_STREAM_PROXY": "1",
                        "THINKTANK_MODEL_PROFILE": model,
                    }
                )
            return subprocess.run(
                [str(OPENCODE_CLI), "run", "--standalone", "--auto", "-m", f"corp_ds/{model}", prompt],
                cwd=str(ws),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        finally:
            shutil.rmtree(xdg, ignore_errors=True)

    def test_1_p2_read_2k_5k_15k_50k_write_edit_shell_with_runtime_guard(self):
        with tempfile.TemporaryDirectory(prefix="oc_ta_p2_") as td:
            ws = Path(td)
            (ws / "probe.txt").write_text("PROBE_SEED_7819\n", encoding="utf-8")
            tel = ws / "telemetry.jsonl"
            self.gw.scenario = "p2_matrix"
            proc = self._run_host(
                ws,
                model="dsv4.1-flash-1017-nx14",
                prompt="Run P2 verification",
                with_runtime_guard=True,
                telemetry_path=tel,
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("P2_MATRIX_COMPLETE", proc.stdout)

            # Verify 2K / 5K (edited) / 15K / 50K files exist and match byte-for-byte
            self.assertEqual((ws / "w2k.py").read_text(encoding="utf-8"), self.gw.p2_files["w2k.py"])
            self.assertEqual((ws / "w15k.py").read_text(encoding="utf-8"), self.gw.p2_files["w15k.py"])
            self.assertEqual((ws / "w50k.html").read_text(encoding="utf-8"), self.gw.p2_files["w50k.html"])
            w5k = (ws / "w5k.py").read_text(encoding="utf-8")
            self.assertIn("return (x + 0) * 2", w5k)
            compile(w5k, "w5k.py", "exec")

            # Verify telemetry distinguished upstream vs transformed SSE timing and exact request_ref correlation
            rows = [json.loads(l) for l in tel.read_text(encoding="utf-8").splitlines() if l.strip()]
            summaries = [r for r in rows if r.get("step") == "response-stream-summary"]
            self.assertGreaterEqual(len(summaries), 3)
            self.assertTrue(all(s.get("correlation") == "request_ref" for s in summaries))
            self.assertTrue(all(s.get("upstream_stream_ok") is True and s.get("local_synthesis_ok") is True for s in summaries))
            self.assertTrue(any(s.get("upstream_first_sse_ms") is not None and s.get("transformed_first_sse_ms") is not None for s in summaries))
            # Verify Runtime V2 enforce coexisted and logged session.execution.succeeded
            rt_ev = ws / ".thinktank" / "runtime-v2" / "events.jsonl"
            self.assertTrue(rt_ev.is_file())
            self.assertIn("session.execution.succeeded", rt_ev.read_text(encoding="utf-8"))

    def test_2_p2_mid_stream_disconnect_never_executes_incomplete_tool(self):
        with tempfile.TemporaryDirectory(prefix="oc_ta_cut_") as td:
            ws = Path(td)
            tel = ws / "telemetry.jsonl"
            self.gw.scenario = "mid_disconnect"
            proc = self._run_host(ws, model="dsv4.1-flash-1017-nx14", prompt="Write file", telemetry_path=tel)
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertFalse((ws / "aborted_partial.py").exists(), "Incomplete tool MUST NOT execute!")
            self.assertEqual((ws / "recovered_ok.py").read_text(encoding="utf-8"), "VALUE = 99\n")
            rows = [json.loads(l) for l in tel.read_text(encoding="utf-8").splitlines() if l.strip()]
            aborts = [r for r in rows if r.get("step") == "response-stream-summary" and r.get("incomplete_abort") is True]
            self.assertGreaterEqual(len(aborts), 1)
            self.assertEqual(aborts[0]["upstream_stream_ok"], False)
            self.assertEqual(aborts[0]["local_synthesis_ok"], False)

    def test_3_p3_continuous_20_turn_tool_loop(self):
        with tempfile.TemporaryDirectory(prefix="oc_ta_20_") as td:
            ws = Path(td)
            self.gw.scenario = "twenty_turns"
            proc = self._run_host(ws, model="dsv4.1-flash-1017-nx14", prompt="Execute 20 sequential steps", timeout_s=60)
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("TWENTY_TURNS_DONE", proc.stdout)
            for i in range(1, 21):
                p = ws / f"step_{i:02d}.txt"
                self.assertTrue(p.is_file(), f"Missing step_{i:02d}.txt")
                self.assertEqual(p.read_text(encoding="utf-8"), f"TURN_{i:02d}_OK\n")

    def test_4_p3_concurrent_chiefs_and_non_target_model_untouched(self):
        with tempfile.TemporaryDirectory(prefix="oc_ta_conc_") as td:
            base = Path(td)
            ws_a, ws_b, ws_n = base / "chief_a", base / "chief_b", base / "normal"
            for d in (ws_a, ws_b, ws_n):
                d.mkdir()
            self.gw.scenario = "concurrent_chiefs"
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                fa = pool.submit(self._run_host, ws_a, model="dsv4.1-flash-1017-nx14", prompt="SESSION_TAG_A")
                fb = pool.submit(self._run_host, ws_b, model="dsv4.1-flash-1017-nx14", prompt="SESSION_TAG_B")
                fn = pool.submit(self._run_host, ws_n, model="gpt-4o-normal", prompt="NORMAL_MODEL")
                pa, pb, pn = fa.result(), fb.result(), fn.result()
            self.assertEqual(pa.returncode, 0, pa.stderr)
            self.assertEqual(pb.returncode, 0, pb.stderr)
            self.assertEqual(pn.returncode, 0, pn.stderr)
            self.assertEqual((ws_a / "chief_a.txt").read_text(encoding="utf-8"), "CHIEF_A_ISOLATED\n")
            self.assertEqual((ws_b / "chief_b.txt").read_text(encoding="utf-8"), "CHIEF_B_ISOLATED\n")
            self.assertEqual((ws_n / "normal_untouched.txt").read_text(encoding="utf-8"), "NATIVE_OK\n")
            # Confirm normal model sent native tools to gateway untouched
            normal_reqs = [r for r in self.gw.requests if r["model"] == "gpt-4o-normal" and r["has_tools"]]
            self.assertGreaterEqual(len(normal_reqs), 1)
            # Confirm buffered model NEVER sent native tools to gateway
            bad_ds_reqs = [r for r in self.gw.requests if r["model"] == "dsv4.1-flash-1017-nx14" and r["has_tools"]]
            self.assertEqual(bad_ds_reqs, [])

    def test_5_p3_real_subagent_dispatch_and_child_session_through_same_hook(self):
        with tempfile.TemporaryDirectory(prefix="oc_ta_sub_") as td:
            ws = Path(td)
            tel = ws / "telemetry.jsonl"
            self.gw.scenario = "subagent_chain"
            proc = self._run_host(
                ws,
                model="dsv4.1-flash-1017-nx14",
                prompt="Dispatch builder subagent",
                telemetry_path=tel,
                timeout_s=45,
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertEqual((ws / "child_artifact.txt").read_text(encoding="utf-8"), "BUILDER_CHILD_VIA_HOOK_OK\n")
            rows = [json.loads(l) for l in tel.read_text(encoding="utf-8").splitlines() if l.strip()]
            rewritten = [r for r in rows if r.get("step") == "request-rewritten"]
            distinct_sessions = {r.get("sessionID") for r in rewritten if r.get("sessionID")}
            self.assertGreaterEqual(len(distinct_sessions), 2, f"Expected parent + child sessions in telemetry: {rewritten}")
            self.assertTrue(all(r.get("afterTools") == 0 for r in rewritten))


if __name__ == "__main__":
    unittest.main()
