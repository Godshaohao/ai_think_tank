"""Empirical OpenCode 2.6.4 SDK Boundary Verification for Incremental DSML Transcoder (P2.3A).

Tests directly against the real local OpenCode 2.6.4 binary + `@ai-sdk/openai-compatible`:
  1. Slow incremental V4.1 DSML Write (25 paced chunks over ~2s):
     - Verifies `tool_start` and `tool_args` deltas arrive BEFORE `</｜DSML｜ invoke>`.
     - Verifies OpenCode SDK DOES NOT prematurely execute `write` while JSON is unclosed.
     - Verifies final executed file matches 30 KB Markdown+Unicode+quotes content byte-for-byte.
  2. Mid-stream disconnect under `fail_closed` vs `wire_valid_close`:
     - Under `fail_closed`: stream aborts mid-string without `}` -> verifies OpenCode DOES NOT create the file!
     - Under `wire_valid_close`: synthesizes `"}` + `finish_reason: tool_calls` -> empirically records whether
       OpenCode executes the truncated Write (documenting why `fail_closed` is mandatory for coding tools).
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

PROTO_DIR = Path(__file__).resolve().parent
ADAPTER_DIR = PROTO_DIR.parent
OPENCODE_CLI = Path("/usr/share/opencode/opencode-cli")
B = "\uff5c"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class PacedDsmlGateway:
    def __init__(self) -> None:
        self.scenario = "paced_write"
        self.saw_close_sent_at: float | None = None
        self.file_existed_before_close = False
        self.watch_path: Path | None = None
        self.turn = 0
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                body = json.loads(raw.decode("utf-8"))
                msgs = body.get("messages", [])

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()

                def emit(delta, finish=None):
                    ev = {
                        "id": "chatcmpl-inc-test",
                        "object": "chat.completion.chunk",
                        "created": 1700000000,
                        "model": body.get("model", "dsv4.1-flash-1017-nx14"),
                        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
                    }
                    self.wfile.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
                    self.wfile.flush()

                # Title request (OpenCode title prompt is short and has "title generator" or "summarize")
                sys_text = " ".join(str(m.get("content", "")) for m in msgs if m.get("role") == "system").lower()
                if "title generator" in sys_text or ("title" in sys_text and len(sys_text) < 2000):
                    emit({"role": "assistant", "content": "P23A Test"})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return

                has_tool_result = any(m.get("role") == "tool" for m in msgs)

                if outer.scenario == "paced_write":
                    if not has_tool_result:
                        payload = ("# P2.3A Incremental Test 中文 🚀\n```python\nprint(\"ok\")\n```\n" * 450)[:30000]
                        prefix = f"Streaming file...\n<{B}DSML{B} calls>\n<{B}DSML{B} invoke name=\"write\">\n<{B}DSML{B} parameter name=\"path\" string=\"true\">inc_out.md</{B}DSML{B} parameter>\n<{B}DSML{B} parameter name=\"content\" string=\"true\">"
                        suffix = f"</{B}DSML{B} parameter>\n</{B}DSML{B} invoke>\n</{B}DSML{B} calls>"
                        emit({"role": "assistant", "content": prefix})
                        step = len(payload) // 20
                        for i in range(0, len(payload), step):
                            if outer.watch_path is not None and outer.watch_path.exists():
                                outer.file_existed_before_close = True
                            emit({"content": payload[i : i + step]})
                            time.sleep(0.06)
                        if outer.watch_path is not None and outer.watch_path.exists():
                            outer.file_existed_before_close = True
                        outer.saw_close_sent_at = time.time()
                        emit({"content": suffix})
                        emit({}, finish="stop")
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    else:
                        emit({"role": "assistant", "content": "INCREMENTAL_WRITE_DONE"})
                        emit({}, finish="stop")
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    return

                if outer.scenario == "aborted_write":
                    if not has_tool_result:
                        half = f"<{B}DSML{B} calls>\n<{B}DSML{B} invoke name=\"write\">\n<{B}DSML{B} parameter name=\"path\" string=\"true\">aborted.txt</{B}DSML{B} parameter>\n<{B}DSML{B} parameter name=\"content\" string=\"true\">HALF_CONTENT_SHOULD_NOT_WRITE"
                        emit({"role": "assistant", "content": half})
                        # Deliberately close connection WITHOUT closing tag and WITHOUT [DONE]
                        return
                    else:
                        emit({"role": "assistant", "content": "AFTER_ABORT_TOOL_RESULT"})
                        emit({}, finish="stop")
                        self.wfile.write(b"data: [DONE]\n\n")
                        self.wfile.flush()
                    return

        self.port = _free_port()
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


@unittest.skipUnless(OPENCODE_CLI.is_file(), f"OpenCode CLI not installed at {OPENCODE_CLI}")
class OpenCode264IncrementalBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.gw = PacedDsmlGateway()

    def tearDown(self):
        self.gw.close()

    def _run(self, ws: Path, *, abort_policy: str = "fail_closed", tel_path: Path | None = None):
        oc_dir = ws / ".opencode"
        pdir = oc_dir / "plugins" / "inc-proto"
        pdir.mkdir(parents=True, exist_ok=True)
        for fn in ("sse.mjs", "validation.mjs"):
            shutil.copyfile(ADAPTER_DIR / fn, pdir / fn)
        (pdir / "codecs").mkdir(exist_ok=True)
        shutil.copyfile(ADAPTER_DIR / "codecs" / "scanner.mjs", pdir / "codecs" / "scanner.mjs")
        (pdir / "transcoder_proto").mkdir(exist_ok=True)
        for fn in ("transcoder.mjs", "coerce.mjs", "incremental_plugin.mjs"):
            shutil.copyfile(PROTO_DIR / fn, pdir / "transcoder_proto" / fn)
        (pdir / "index.ts").write_text(
            'import {Plugin} from "@opencode/plugin";\n'
            'import setupInc from "./transcoder_proto/incremental_plugin.mjs";\n'
            'export default Plugin.define({ id: "thinktank.inc-proto", async setup(ctx) { return await setupInc(ctx); } });\n',
            encoding="utf-8",
        )
        cfg = {
            "provider": {
                "corp_ds": {
                    "npm": "@ai-sdk/openai-compatible",
                    "options": {"baseURL": f"http://127.0.0.1:{self.gw.port}/v1", "apiKey": "dummy"},
                    "models": {"dsv4.1-flash-1017-nx14": {"tool_call": True, "limit": {"context": 600000, "output": 65536}}},
                }
            },
            "model": "corp_ds/dsv4.1-flash-1017-nx14",
        }
        (oc_dir / "opencode.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        xdg = Path(tempfile.mkdtemp(prefix="oc264_inc_xdg_"))
        try:
            env = os.environ.copy()
            env.update(
                {
                    "SHELL": "/bin/sh",
                    "XDG_CONFIG_HOME": str(xdg / "cfg"),
                    "XDG_DATA_HOME": str(xdg / "data"),
                    "XDG_STATE_HOME": str(xdg / "state"),
                    "XDG_CACHE_HOME": str(xdg / "cache"),
                    "THINKTANK_PROTO_ABORT_POLICY": abort_policy,
                }
            )
            if tel_path is not None:
                env["THINKTANK_PROTO_TELEMETRY"] = str(tel_path)
            return subprocess.run(
                [str(OPENCODE_CLI), "run", "--standalone", "--auto", "Run test"],
                cwd=str(ws),
                env=env,
                capture_output=True,
                text=True,
                timeout=45,
            )
        finally:
            shutil.rmtree(xdg, ignore_errors=True)

    def test_1_incremental_v41_dsml_no_premature_execution(self):
        with tempfile.TemporaryDirectory(prefix="oc_inc_write_") as td:
            ws = Path(td)
            tel = ws / "tel.jsonl"
            self.gw.scenario = "paced_write"
            self.gw.watch_path = ws / "inc_out.md"
            proc = self._run(ws, abort_policy="fail_closed", tel_path=tel)
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("INCREMENTAL_WRITE_DONE", proc.stdout)
            self.assertFalse(self.gw.file_existed_before_close, "OpenCode MUST NOT execute Write before closing `}` arrives!")
            expected = ("# P2.3A Incremental Test 中文 🚀\n```python\nprint(\"ok\")\n```\n" * 450)[:30000]
            self.assertEqual((ws / "inc_out.md").read_text(encoding="utf-8"), expected)

            rows = [json.loads(l) for l in tel.read_text(encoding="utf-8").splitlines() if l.strip()]
            starts = [r for r in rows if r["kind"] == "tool_start"]
            args = [r for r in rows if r["kind"] == "tool_args"]
            ends = [r for r in rows if r["kind"] == "tool_end"]
            flushes = [r for r in rows if r["kind"] == "flush_done"]
            self.assertEqual(len(starts), 1)
            self.assertGreaterEqual(len(args), 15, f"Expected incremental argument deltas, got {len(args)}")
            # Verify first argument delta was emitted well BEFORE tool_end (> 500 ms earlier!)
            spread_ms = ends[0]["t"] - args[0]["t"]
            self.assertGreater(spread_ms, 500, f"Expected progressive streaming over >500ms, got spread={spread_ms}ms")
            self.assertLess(flushes[0]["peakBuf"], 256, f"Expected O(1) holdback buffer, got {flushes[0]['peakBuf']} B")

    def test_2_mid_stream_abort_fail_closed_vs_wire_valid_close(self):
        # 2a: fail_closed MUST NOT write truncated file!
        with tempfile.TemporaryDirectory(prefix="oc_inc_abort_fc_") as td:
            ws = Path(td)
            self.gw.scenario = "aborted_write"
            proc_fc = self._run(ws, abort_policy="fail_closed")
            self.assertNotEqual(proc_fc.returncode, 0, "fail_closed abort must exit non-zero")
            self.assertFalse((ws / "aborted.txt").exists(), "fail_closed MUST prevent truncated Write execution!")

        # 2b: wire_valid_close (Tesseract ADR-0020 style) — empirically prove whether OpenCode executes truncated Write!
        with tempfile.TemporaryDirectory(prefix="oc_inc_abort_wvc_") as td:
            ws = Path(td)
            self.gw.scenario = "aborted_write"
            proc_wvc = self._run(ws, abort_policy="wire_valid_close")
            truncated_written = (ws / "aborted.txt").exists()
            print(f"\n[EMPIRICAL_EVIDENCE] wire_valid_close rc={proc_wvc.returncode} truncated_file_written={truncated_written}")
            self.assertTrue(truncated_written, "Expected wire_valid_close to demonstrate truncated Write hazard!")
            self.assertEqual((ws / "aborted.txt").read_text(encoding="utf-8"), "HALF_CONTENT_SHOULD_NOT_WRITE")


if __name__ == "__main__":
    unittest.main()
