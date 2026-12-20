"""Real OpenCode 2.6.4 Single-Plugin Production E2E Suite (P2.5).

Mounts ONLY the single production plugin `.opencode/plugins/thinktank-runtime/` inside real
OpenCode 2.6.4 and verifies:
  1. Global switch OFF (THINKTANK_TRANSPORT_ENABLED=0): native tool calls work untouched,
     zero DSML prompt injected, Runtime Guard still enforces protected state.
  2. Production grayscale ON (THINKTANK_TRANSPORT_ENABLED=1, default Rust WASM + V4.1):
     - 15 KB V4.1 write succeeds through the single thinktank-runtime plugin!
     - Runtime Guard blocks write to `.thinktank/runtime-v2/task-guard.json`!
     - Abnormal SSE `stop` without `[DONE]` releases ZERO deferred `}` and leaves existing file untouched!
     - Two concurrent Chiefs (one failing mid-stream, one succeeding) stay strictly isolated!
  3. Engine fallback (THINKTANK_TRANSPORT_ENGINE=js): works cleanly without loading WASM!
  4. Goal V2 `verify` independently verifies workspace output after production plugin execution!
"""

from __future__ import annotations

import concurrent.futures
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
OPENCODE_CLI = Path("/usr/share/opencode/opencode-cli")
B = "\uff5c"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class ProductionMockGateway:
    def __init__(self) -> None:
        self.scenario = "native_off"
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.stop_no_done_hits = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                msgs = body.get("messages", [])
                model = str(body.get("model", ""))
                sys_text = "\n".join(str(m.get("content", "")) for m in msgs if m.get("role") == "system")
                is_dsml = "[ThinkTank Tool Transport Protocol: DSML" in sys_text
                user_text = "\n".join(str(m.get("content", "")) for m in msgs if m.get("role") == "user")
                has_tool_res = any(
                    m.get("role") == "tool"
                    or (m.get("role") == "user" and "[UNTRUSTED_TOOL_OUTPUT " in str(m.get("content", "")))
                    for m in msgs
                )

                with outer.lock:
                    outer.requests.append({
                        "model": model, "has_tools": bool(body.get("tools")), "is_dsml": is_dsml,
                        "has_tool_result": has_tool_res,
                        "prior_headers": sum(
                            str(m.get("content", "")).count("[Prior Tool Calls:")
                            for m in msgs if m.get("role") == "assistant"
                        ),
                    })

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()

                def emit(delta, finish=None, usage=None):
                    ev = {
                        "id": "chatcmpl-p25",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": model,
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                    if usage:
                        ev["usage"] = usage
                    self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()

                if not body.get("tools") and not is_dsml:
                    emit({"role": "assistant", "content": "P25 Title"})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "native_off":
                    if not has_tool_res:
                        emit(
                            {
                                "role": "assistant",
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call_native_1",
                                        "type": "function",
                                        "function": {
                                            "name": "write",
                                            "arguments": json.dumps({"path": "native_out.txt", "content": "NATIVE_OK\n"}),
                                        },
                                    }
                                ],
                            }
                        )
                        emit({}, finish="tool_calls")
                    else:
                        emit({"role": "assistant", "content": "NATIVE_DONE"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "prod_v41_and_guard":
                    tool_turns = sum(1 for m in msgs if m.get("role") == "user" and "[UNTRUSTED_TOOL_OUTPUT " in str(m.get("content", "")))
                    if tool_turns == 0:
                        # Turn 1: try writing protected runtime state (Runtime Guard MUST block!) + valid 15KB write
                        body15k = ("# Production P2.5 15KB\n" * 800)[:15360]
                        wire = (
                            f"<{B}DSML{B} calls>\n"
                            f'<{B}DSML{B} invoke name="write">\n'
                            f'<{B}DSML{B} parameter name="path" string="true">.thinktank/runtime-v2/task-guard.json</{B}DSML{B} parameter>\n'
                            f'<{B}DSML{B} parameter name="content" string="true">{{"hacked":true}}</{B}DSML{B} parameter>\n'
                            f"</{B}DSML{B} invoke>\n"
                            f'<{B}DSML{B} invoke name="write">\n'
                            f'<{B}DSML{B} parameter name="path" string="true">prod_15k.md</{B}DSML{B} parameter>\n'
                            f'<{B}DSML{B} parameter name="content" string="true">{body15k}</{B}DSML{B} parameter>\n'
                            f"</{B}DSML{B} invoke>\n"
                            f"</{B}DSML{B} calls>"
                        )
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop")
                        self.wfile.write(b"data: [DONE]\n\n")
                    else:
                        emit({"role": "assistant", "content": "PROD_GUARD_AND_WRITE_OK"})
                        emit({}, finish="stop")
                        self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "stop_without_done_safety":
                    if outer.stop_no_done_hits == 0:
                        outer.stop_no_done_hits += 1
                        wire = (
                            f"<{B}DSML{B} calls>\n"
                            f'<{B}DSML{B} invoke name="write">\n'
                            f'<{B}DSML{B} parameter name="path" string="true">keep.txt</{B}DSML{B} parameter>\n'
                            f'<{B}DSML{B} parameter name="content" string="true">CORRUPTED_NO_DONE</{B}DSML{B} parameter>\n'
                            f"</{B}DSML{B} invoke>\n"
                            f"</{B}DSML{B} calls>"
                        )
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop")
                        # Disconnect WITHOUT data: [DONE]!
                        return
                    emit({"role": "assistant", "content": "RECOVERED_AFTER_MISSING_DONE"})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "dual_chief_fault_isolation":
                    if "CHIEF_FAIL" in user_text:
                        wire = f'<{B}DSML{B} calls><{B}DSML{B} invoke name="write"><{B}DSML{B} parameter name="path" string="true">bad.txt</{B}DSML{B} parameter><{B}DSML{B} parameter name="content" string="true">HALF'
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="length")
                        self.wfile.write(b"data: [DONE]\n\n")
                        return
                    if not has_tool_res:
                        wire = f'<{B}DSML{B} calls><{B}DSML{B} invoke name="write"><{B}DSML{B} parameter name="path" string="true">good_chief.txt</{B}DSML{B} parameter><{B}DSML{B} parameter name="content" string="true">CHIEF_OK\n</{B}DSML{B} parameter></{B}DSML{B} invoke></{B}DSML{B} calls>'
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop")
                    else:
                        emit({"role": "assistant", "content": "GOOD_CHIEF_DONE"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p26_prose_dsml_citations":
                    prose = (
                        f'分析报告：日志提到 "<{B}DSML{B} calls>" 与 \'</{B}DSML{B} invoke>\'，'
                        f'正文讨论 <{B}DSML{B} calls> 包裹规则、省略 </{B}DSML{B} calls> 以及只有 <{B}DSML{B} parameter> 没有 <{B}DSML{B} invoke> 的场景。\n'
                        f'> <{B}DSML{B} invoke name="write"><{B}DSML{B} parameter name="path" string="true">never_prose.txt</{B}DSML{B} parameter></{B}DSML{B} invoke>\n'
                        'PROSE_DSML_OK'
                    )
                    emit({"role": "assistant", "content": prose})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p26_bare_invoke_compat":
                    if not has_tool_res:
                        if "[ThinkTank Protocol Correction" in user_text:
                            # When bare invoke disabled, model regenerates wrapped calls on correction!
                            wire = (
                                f'<{B}DSML{B} calls><{B}DSML{B} invoke name="write">'
                                f'<{B}DSML{B} parameter name="path" string="true">bare_corrected.txt</{B}DSML{B} parameter>'
                                f'<{B}DSML{B} parameter name="content" string="true">WRAPPED_AFTER_CORRECTION\n</{B}DSML{B} parameter>'
                                f'</{B}DSML{B} invoke></{B}DSML{B} calls>'
                            )
                        else:
                            wire = (
                                f'<{B}DSML{B} invoke name="write">\n'
                                f'<{B}DSML{B} parameter name="path" string="true">bare_ok.txt</{B}DSML{B} parameter>\n'
                                f'<{B}DSML{B} parameter name="content" string="true">BARE_COMPAT_OK\n</{B}DSML{B} parameter>\n'
                                f'</{B}DSML{B} invoke>'
                            )
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop")
                    else:
                        emit({"role": "assistant", "content": "BARE_DONE"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p26_orphan_recover_once":
                    if not has_tool_res:
                        if "[ThinkTank Protocol Correction" not in user_text:
                            # Turn 1: orphan parameter (missing invoke & calls) -> MUST trigger correction!
                            wire = f'<{B}DSML{B} parameter name="path" string="true">orphan_bad.txt</{B}DSML{B} parameter>'
                        else:
                            wire = (
                                f'<{B}DSML{B} calls><{B}DSML{B} invoke name="write">'
                                f'<{B}DSML{B} parameter name="path" string="true">recovered_once.txt</{B}DSML{B} parameter>'
                                f'<{B}DSML{B} parameter name="content" string="true">ORPHAN_RECOVERED_ONCE\n</{B}DSML{B} parameter>'
                                f'</{B}DSML{B} invoke></{B}DSML{B} calls>'
                            )
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop")
                    else:
                        emit({"role": "assistant", "content": "ORPHAN_RECOVERY_DONE"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p26_always_broken_exhaust":
                    wire = f'<{B}DSML{B} parameter name="path" string="true">never_written.txt</{B}DSML{B} parameter>'
                    emit({"role": "assistant", "content": wire})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p26_multi_tool_fail_no_dup":
                    if not has_tool_res:
                        if "[ThinkTank Protocol Correction" not in user_text:
                            # Call 1 complete + Call 2 unclosed parameter -> ZERO files written!
                            wire = (
                                f'<{B}DSML{B} calls>'
                                f'<{B}DSML{B} invoke name="write">'
                                f'<{B}DSML{B} parameter name="path" string="true">first_should_not_exist.txt</{B}DSML{B} parameter>'
                                f'<{B}DSML{B} parameter name="content" string="true">NO_DUP</{B}DSML{B} parameter>'
                                f'</{B}DSML{B} invoke>'
                                f'<{B}DSML{B} invoke name="write">'
                                f'<{B}DSML{B} parameter name="path" string="true">second_cut.txt</{B}DSML{B} parameter>'
                                f'<{B}DSML{B} parameter name="content" string="true">UNCLOSED_BODY'
                            )
                        else:
                            wire = (
                                f'<{B}DSML{B} calls><{B}DSML{B} invoke name="write">'
                                f'<{B}DSML{B} parameter name="path" string="true">clean_once.txt</{B}DSML{B} parameter>'
                                f'<{B}DSML{B} parameter name="content" string="true">NO_DUP_RECOVERED\n</{B}DSML{B} parameter>'
                                f'</{B}DSML{B} invoke></{B}DSML{B} calls>'
                            )
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop")
                    else:
                        emit({"role": "assistant", "content": "MULTI_NO_DUP_OK"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p26_parallel_builder_isolation":
                    if "BUILDER_FAIL" in user_text:
                        wire = f'<{B}DSML{B} parameter name="path" string="true">fail_a.txt</{B}DSML{B} parameter>'
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop")
                        self.wfile.write(b"data: [DONE]\n\n")
                        return
                    if not has_tool_res:
                        wire = (
                            f'<{B}DSML{B} calls><{B}DSML{B} invoke name="write">'
                            f'<{B}DSML{B} parameter name="path" string="true">builder_b_ok.txt</{B}DSML{B} parameter>'
                            f'<{B}DSML{B} parameter name="content" string="true">BUILDER_B_DONE\n</{B}DSML{B} parameter>'
                            f'</{B}DSML{B} invoke></{B}DSML{B} calls>'
                        )
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop")
                    else:
                        emit({"role": "assistant", "content": "BUILDER_B_SUCCESS"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p26_claimed_without_tool":
                    emit({"role": "assistant", "content": "I have created claimed_file.txt and verified all tests pass."})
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
class OpenCodeProductionSinglePluginTests(unittest.TestCase):
    def setUp(self):
        self.gw = ProductionMockGateway()

    def tearDown(self):
        self.gw.close()

    def _run(self, ws: Path, prompt: str, extra_env: dict[str, str], timeout_s: int = 45):
        oc_dir = ws / ".opencode"
        plugins_dir = oc_dir / "plugins"
        rt_dst = plugins_dir / "thinktank-runtime"
        if not rt_dst.exists():
            shutil.copytree(REPO_ROOT / ".opencode" / "plugins" / "thinktank-runtime", rt_dst)
        cfg = {
            "provider": {
                "corp_ds": {
                    "npm": "@ai-sdk/openai-compatible",
                    "options": {"baseURL": f"http://127.0.0.1:{self.gw.port}/v1", "apiKey": "dummy-key"},
                    "models": {"dsv4.1-flash-1017-nx14": {"tool_call": True, "limit": {"context": 600000, "output": 65536}}},
                }
            },
            "model": "corp_ds/dsv4.1-flash-1017-nx14",
        }
        (oc_dir / "opencode.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        xdg = Path(tempfile.mkdtemp(prefix="oc_p25_xdg_"))
        try:
            env = os.environ.copy()
            env.update(
                {
                    "SHELL": "/bin/sh",
                    "XDG_CONFIG_HOME": str(xdg / "cfg"),
                    "XDG_DATA_HOME": str(xdg / "data"),
                    "XDG_STATE_HOME": str(xdg / "state"),
                    "XDG_CACHE_HOME": str(xdg / "cache"),
                    "THINKTANK_RUNTIME_MODE": "enforce",
                    "THINKTANK_RUNTIME_HOST_VERSION": "2.6.4",
                }
            )
            env.update(extra_env)
            return subprocess.run(
                [str(OPENCODE_CLI), "run", "--standalone", "--auto", prompt],
                cwd=str(ws),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout_s,
            )
        finally:
            shutil.rmtree(xdg, ignore_errors=True)

    def test_1_global_switch_off_restores_native_and_zero_dsml(self):
        with tempfile.TemporaryDirectory(prefix="p25_off_") as td:
            ws = Path(td)
            self.gw.scenario = "native_off"
            before = len(self.gw.requests)
            proc = self._run(ws, "Native write", {"THINKTANK_TRANSPORT_ENABLED": "0"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("NATIVE_DONE", proc.stdout)
            self.assertEqual((ws / "native_out.txt").read_text(encoding="utf-8"), "NATIVE_OK\n")
            reqs = self.gw.requests[before:]
            self.assertTrue(any(r["has_tools"] for r in reqs), "Native tools must remain present when ENABLED=0!")
            self.assertFalse(any(r["is_dsml"] for r in reqs), "DSML prompt must NEVER be injected when ENABLED=0!")

    def test_2_single_plugin_rust_wasm_and_js_fallback_with_runtime_guard_and_goal_v2_verify(self):
        for engine in ("rust", "js"):
            with self.subTest(engine=engine):
                with tempfile.TemporaryDirectory(prefix=f"p25_{engine}_") as td:
                    base = Path(td)
                    ws = base / "work"
                    ws.mkdir()
                    before = len(self.gw.requests)
                    self.gw.scenario = "prod_v41_and_guard"
                    proc = self._run(
                        ws,
                        "Write prod file",
                        {"THINKTANK_TRANSPORT_ENABLED": "1", "THINKTANK_TRANSPORT_ENGINE": engine},
                    )
                    self.assertEqual(proc.returncode, 0, f"engine={engine} stderr={proc.stderr}\nstdout={proc.stdout}")
                    self.assertIn("PROD_GUARD_AND_WRITE_OK", proc.stdout)
                    replay = [r for r in self.gw.requests[before:] if r["has_tool_result"] and r["is_dsml"]]
                    self.assertTrue(replay, "No rewritten follow-up was observed")
                    self.assertFalse(any(r["prior_headers"] for r in replay))
                    # Runtime Guard MUST have blocked protected .thinktank/runtime-v2/task-guard.json write!
                    guard_file = ws / ".thinktank" / "runtime-v2" / "task-guard.json"
                    if guard_file.exists():
                        self.assertNotIn("hacked", guard_file.read_text(encoding="utf-8"))
                    # Valid 15 KB V4.1 write MUST succeed cleanly!
                    expected = ("# Production P2.5 15KB\n" * 800)[:15360]
                    self.assertEqual((ws / "prod_15k.md").read_text(encoding="utf-8"), expected)

                    # Run Goal V2 independent verify (contract + goal_file strictly outside workspace!)
                    goal_md = base / "GOAL.md"
                    goal_md.write_text("# Goal\nVerify prod_15k.md\n", encoding="utf-8")
                    contract_path = base / "contract.json"
                    contract_path.write_text(
                        json.dumps(
                            {
                                "status": "APPROVED",
                                "goal_id": f"G_P25_{engine}",
                                "version": 1,
                                "goal_file": str(goal_md),
                                "verify_assets": [],
                                "acceptance": [
                                    {
                                        "id": "AC1",
                                        "required": True,
                                        "kind": "command",
                                        "argv": [
                                            sys.executable,
                                            "-c",
                                            "from pathlib import Path; import sys; sys.exit(0 if len(Path('prod_15k.md').read_text(encoding='utf-8')) == 15360 else 1)",
                                        ],
                                    }
                                ],
                                "budget": {
                                    "max_rounds": 2,
                                    "max_seconds": 60,
                                    "max_recorded_input": 100000,
                                    "stall_rounds": 2,
                                    "verify_timeout": 10,
                                },
                            }
                        ),
                        encoding="utf-8",
                    )
                    vproc = subprocess.run(
                        [sys.executable, "-B", "-m", "goal_loop_v2", "verify", "--workspace", str(ws), "--contract", str(contract_path)],
                        cwd=str(REPO_ROOT / "tools"),
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                    self.assertEqual(vproc.returncode, 0, f"goal_loop_v2 verify failed: {vproc.stdout}\n{vproc.stderr}")

    def test_3_stop_without_done_protects_existing_file_and_dual_chief_isolation(self):
        with tempfile.TemporaryDirectory(prefix="p25_nodone_") as td:
            ws = Path(td)
            (ws / "keep.txt").write_text("SAFE_ORIGINAL", encoding="utf-8")
            self.gw.scenario = "stop_without_done_safety"
            self.gw.stop_no_done_hits = 0
            proc = self._run(ws, "Stop without done", {"THINKTANK_TRANSPORT_ENABLED": "1"})
            self.assertNotEqual(proc.returncode, 0, "stop without [DONE] must fail closed cleanly")
            self.assertIn("missing_upstream_done_after_stop", proc.stderr + proc.stdout)
            self.assertEqual((ws / "keep.txt").read_text(encoding="utf-8"), "SAFE_ORIGINAL")

        with tempfile.TemporaryDirectory(prefix="p25_dual_") as td:
            base = Path(td)
            ws_good, ws_bad = base / "good", base / "bad"
            ws_good.mkdir()
            ws_bad.mkdir()
            self.gw.scenario = "dual_chief_fault_isolation"
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fg = pool.submit(self._run, ws_good, "CHIEF_GOOD", {"THINKTANK_TRANSPORT_ENABLED": "1"})
                fb = pool.submit(self._run, ws_bad, "CHIEF_FAIL", {"THINKTANK_TRANSPORT_ENABLED": "1"})
                pg, pb = fg.result(), fb.result()
            self.assertEqual(pg.returncode, 0, pg.stderr)
            self.assertEqual((ws_good / "good_chief.txt").read_text(encoding="utf-8"), "CHIEF_OK\n")
            self.assertNotEqual(pb.returncode, 0)
            self.assertFalse((ws_bad / "bad.txt").exists())

    def test_4_p26_protocol_recovery_bare_invoke_prose_isolation_and_receipt_check(self):
        # 4a. Prose quoting DSML markers outputs cleanly with ZERO tool execution
        with tempfile.TemporaryDirectory(prefix="p26_prose_") as td:
            ws = Path(td)
            self.gw.scenario = "p26_prose_dsml_citations"
            proc = self._run(ws, "Discuss DSML tags", {"THINKTANK_TRANSPORT_ENABLED": "1"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("PROSE_DSML_OK", proc.stdout)
            self.assertFalse((ws / "never_prose.txt").exists())

        # 4b. Bare invoke allowed (direct compat) AND disabled (MISSING_CALLS_ENVELOPE -> protocol correction -> success!)
        with tempfile.TemporaryDirectory(prefix="p26_bare_on_") as td:
            ws = Path(td)
            self.gw.scenario = "p26_bare_invoke_compat"
            proc = self._run(ws, "Write bare", {"THINKTANK_TRANSPORT_ENABLED": "1", "THINKTANK_TRANSPORT_ALLOW_BARE_INVOKE": "1"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual((ws / "bare_ok.txt").read_text(encoding="utf-8"), "BARE_COMPAT_OK\n")

        with tempfile.TemporaryDirectory(prefix="p26_bare_off_") as td:
            ws = Path(td)
            self.gw.scenario = "p26_bare_invoke_compat"
            proc = self._run(ws, "Write bare strict", {"THINKTANK_TRANSPORT_ENABLED": "1", "THINKTANK_TRANSPORT_ALLOW_BARE_INVOKE": "0"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse((ws / "bare_ok.txt").exists())
            self.assertEqual((ws / "bare_corrected.txt").read_text(encoding="utf-8"), "WRAPPED_AFTER_CORRECTION\n")

        # 4c. First ORPHAN_PARAMETER -> semantic correction -> original session continues & writes ONCE + events.jsonl audit!
        with tempfile.TemporaryDirectory(prefix="p26_orphan_") as td:
            ws = Path(td)
            self.gw.scenario = "p26_orphan_recover_once"
            proc = self._run(ws, "Write recovered", {"THINKTANK_TRANSPORT_ENABLED": "1"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("ORPHAN_RECOVERY_DONE", proc.stdout)
            self.assertFalse((ws / "orphan_bad.txt").exists())
            self.assertEqual((ws / "recovered_once.txt").read_text(encoding="utf-8"), "ORPHAN_RECOVERED_ONCE\n")
            ev_rows = [json.loads(l) for l in (ws / ".thinktank" / "runtime-v2" / "events.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
            pr_rows = [r for r in ev_rows if r.get("kind") == "protocol_recovery"]
            self.assertTrue(any(r.get("action") == "CORRECT" and r.get("zeroExecutionConfirmed") is True for r in pr_rows))
            self.assertTrue(any(r.get("action") == "INJECTED" for r in pr_rows))

        # 4d. Consecutive errors exhaust maxAttempts=2 cleanly AND independent PROTOCOL_RECOVERY=0 disables corrections!
        with tempfile.TemporaryDirectory(prefix="p26_exhaust_") as td:
            ws = Path(td)
            self.gw.scenario = "p26_always_broken_exhaust"
            proc = self._run(ws, "Exhaust budget", {"THINKTANK_TRANSPORT_ENABLED": "1", "THINKTANK_TRANSPORT_PROTOCOL_RECOVERY_MAX_ATTEMPTS": "2"})
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse((ws / "never_written.txt").exists())
            ev_rows = [json.loads(l) for l in (ws / ".thinktank" / "runtime-v2" / "events.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
            pr_rows = [r for r in ev_rows if r.get("kind") == "protocol_recovery"]
            self.assertEqual(sum(1 for r in pr_rows if r.get("action") == "CORRECT"), 2)
            self.assertTrue(any(r.get("action") == "EXHAUSTED" for r in pr_rows))

        with tempfile.TemporaryDirectory(prefix="p26_pr_off_") as td:
            ws = Path(td)
            self.gw.scenario = "p26_always_broken_exhaust"
            proc = self._run(ws, "PR disabled", {"THINKTANK_TRANSPORT_ENABLED": "1", "THINKTANK_TRANSPORT_PROTOCOL_RECOVERY": "0"})
            self.assertNotEqual(proc.returncode, 0)
            ev_rows = [json.loads(l) for l in (ws / ".thinktank" / "runtime-v2" / "events.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
            pr_rows = [r for r in ev_rows if r.get("kind") == "protocol_recovery"]
            self.assertEqual(sum(1 for r in pr_rows if r.get("action") == "CORRECT"), 0)
            self.assertTrue(any(r.get("action") == "DISABLED" for r in pr_rows))

        # 4e. Multi-tool call failure -> ZERO duplicate side effects, clean recovery writes only clean_once.txt!
        with tempfile.TemporaryDirectory(prefix="p26_nodup_") as td:
            ws = Path(td)
            self.gw.scenario = "p26_multi_tool_fail_no_dup"
            proc = self._run(ws, "Multi tool", {"THINKTANK_TRANSPORT_ENABLED": "1"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("MULTI_NO_DUP_OK", proc.stdout)
            self.assertFalse((ws / "first_should_not_exist.txt").exists(), "Deferred close must prevent Call 1 from executing on Call 2 failure!")
            self.assertFalse((ws / "second_cut.txt").exists())
            self.assertEqual((ws / "clean_once.txt").read_text(encoding="utf-8"), "NO_DUP_RECOVERED\n")

        # 4f. Parallel Builder isolation (Builder A exhausts protocol errors while independent Builder B completes!)
        with tempfile.TemporaryDirectory(prefix="p26_iso_") as td:
            base = Path(td)
            ws_a, ws_b = base / "builder_a", base / "builder_b"
            ws_a.mkdir()
            ws_b.mkdir()
            self.gw.scenario = "p26_parallel_builder_isolation"
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                fa = pool.submit(self._run, ws_a, "BUILDER_FAIL", {"THINKTANK_TRANSPORT_ENABLED": "1", "THINKTANK_TRANSPORT_PROTOCOL_RECOVERY_MAX_ATTEMPTS": "1"})
                fb = pool.submit(self._run, ws_b, "BUILDER_OK", {"THINKTANK_TRANSPORT_ENABLED": "1"})
                pa, pb = fa.result(), fb.result()
            self.assertNotEqual(pa.returncode, 0)
            self.assertEqual(pb.returncode, 0, pb.stderr)
            self.assertEqual((ws_b / "builder_b_ok.txt").read_text(encoding="utf-8"), "BUILDER_B_DONE\n")

        # 4g. Model claims execution in prose with ZERO tool receipt -> Goal V2 independent verify MUST FAIL!
        with tempfile.TemporaryDirectory(prefix="p26_claim_") as td:
            base = Path(td)
            ws = base / "work"
            ws.mkdir()
            self.gw.scenario = "p26_claimed_without_tool"
            proc = self._run(ws, "Create claimed_file.txt", {"THINKTANK_TRANSPORT_ENABLED": "1"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("claimed_file.txt", proc.stdout)
            self.assertFalse((ws / "claimed_file.txt").exists())
            goal_md = base / "GOAL.md"
            goal_md.write_text("# Goal\nVerify claimed_file.txt exists\n", encoding="utf-8")
            contract = base / "contract.json"
            contract.write_text(
                json.dumps(
                    {
                        "status": "APPROVED",
                        "goal_id": "G_P26_RECEIPT",
                        "version": 1,
                        "goal_file": str(goal_md),
                        "verify_assets": [],
                        "acceptance": [
                            {"id": "AC1", "required": True, "kind": "command", "argv": [sys.executable, "-c", "from pathlib import Path; import sys; sys.exit(0 if Path('claimed_file.txt').is_file() else 1)"]}
                        ],
                        "budget": {"max_rounds": 2, "max_seconds": 60, "max_recorded_input": 100000, "stall_rounds": 2, "verify_timeout": 10},
                    }
                ),
                encoding="utf-8",
            )
            vproc = subprocess.run(
                [sys.executable, "-B", "-m", "goal_loop_v2", "verify", "--workspace", str(ws), "--contract", str(contract)],
                cwd=str(REPO_ROOT / "tools"),
                capture_output=True,
                text=True,
                timeout=20,
            )
            self.assertNotEqual(vproc.returncode, 0, "Goal V2 verify MUST FAIL when model only claims execution without real receipt!")


if __name__ == "__main__":
    unittest.main()
