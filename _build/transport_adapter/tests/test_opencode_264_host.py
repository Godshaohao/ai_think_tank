"""Real OpenCode 2.6.4 isolated host verification for _build/transport_adapter (P2.1 Codec edition).

HONESTY BOUNDARY:
- Every PASS in this file is strictly `MOCK_HOST_PASS` (real OpenCode 2.6.4 binary +
  local Mock Gateway). It MUST NEVER be reported as `REAL_MODEL_HOST_PASS` or intranet
  OpenCode 2.5.0 acceptance.
- Tests BOTH `dsml` (DeepSeek fullwidth U+FF5C DSML) and `fixed-sentinel` codecs end-to-end,
  plus P0 silent-failure rejection, mid-stream abort, 20-turn loop, concurrency, non-target
  passthrough, and real `subagent` parent -> child session chaining.
"""
from __future__ import annotations

import concurrent.futures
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

ADAPTER_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = ADAPTER_DIR.parents[1]
OPENCODE_CLI = Path(os.environ.get("OPENCODE_CLI_BIN", "/usr/share/opencode/opencode-cli"))
FW = "\uff5c"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _fmt_dsml(calls: list[tuple[str, dict]]) -> str:
    invokes = []
    for name, args in calls:
        lines = [f'<{FW}DSML{FW}invoke name="{name}">']
        for k, v in args.items():
            if isinstance(v, str):
                lines.append(f'<{FW}DSML{FW}parameter name="{k}" string="true">{v}</{FW}DSML{FW}parameter>')
            else:
                lines.append(f'<{FW}DSML{FW}parameter name="{k}" string="false">{json.dumps(v)}</{FW}DSML{FW}parameter>')
        lines.append(f"</{FW}DSML{FW}invoke>")
        invokes.append("\n".join(lines))
    return f"<{FW}DSML{FW}function_calls>\n" + "\n".join(invokes) + f"\n</{FW}DSML{FW}function_calls>"


def _fmt_fixed_sentinel(calls: list[tuple[str, dict]], tok: str = "ttv1call") -> str:
    blocks = []
    for name, args in calls:
        raw_keys = {"content", "oldString", "newString", "command"}
        hdr = {k: v for k, v in args.items() if not (isinstance(v, str) and (k in raw_keys or "\n" in v))}
        raws = [(k, v) for k, v in args.items() if k not in hdr]
        lines = [f"<<<TT_CALL_{tok}>>>", json.dumps({"name": name, "arguments": hdr}, ensure_ascii=False)]
        for k, v in raws:
            lines.append(f"<<<TT_FIELD_{tok}:{k}>>>")
            lines.append(v)
        lines.append(f"<<<TT_END_{tok}>>>")
        blocks.append("\n".join(lines))
    return "\n".join(blocks)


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


class ScriptedCodecGateway:
    def __init__(self) -> None:
        self.scenario = "p2_dsml"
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

                if model == "dsv4.1-flash-1017-nx14" and body.get("tools"):
                    self.send_response(504)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"504 buffered tool_calls"}}')
                    return

                sys_text = "\n".join(
                    m.get("content", "") for m in msgs if m.get("role") == "system" and isinstance(m.get("content"), str)
                )
                is_dsml_prompt = "[ThinkTank Tool Transport Protocol: DSML" in sys_text
                is_sentinel_prompt = "[ThinkTank Tool Transport Protocol: Fixed Sentinel]" in sys_text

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

                if not body.get("tools") and not is_dsml_prompt and not is_sentinel_prompt:
                    emit({"role": "assistant", "content": "Host Title"})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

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

                fmt = _fmt_dsml if is_dsml_prompt else _fmt_fixed_sentinel
                tool_turns = sum(
                    1
                    for m in msgs
                    if m.get("role") == "user"
                    and isinstance(m.get("content"), str)
                    and ("[UNTRUSTED_TOOL_OUTPUT " in m["content"] or "[Tool Result " in m["content"])
                )
                first_user = next(
                    (m.get("content", "") for m in msgs if m.get("role") == "user" and isinstance(m.get("content"), str)),
                    "",
                )

                if outer.scenario in ("p2_dsml", "p2_sentinel"):
                    if tool_turns == 0:
                        emit({"role": "assistant", "reasoning_content": f"Thinking with decoy <{FW}DSML{FW}invoke>"})
                        emit({"content": fmt([("read", {"path": "probe.txt"})])})
                        emit({}, finish="stop", usage={"prompt_tokens": 80, "completion_tokens": 30, "total_tokens": 110})
                    elif tool_turns == 1:
                        joined = "\n".join(str(m.get("content", "")) for m in msgs)
                        assert "PROBE_SEED_7819" in joined, "Read result missing in turn 2 history!"
                        wire = fmt([( "write", {"path": fn, "content": txt}) for fn, txt in outer.p2_files.items()])
                        for pos in range(0, len(wire), 2000):
                            emit({"content": wire[pos : pos + 2000]})
                        emit({}, finish="stop", usage={"prompt_tokens": 200, "completion_tokens": 6000, "total_tokens": 6200})
                    elif tool_turns == 2:
                        wire = fmt(
                            [
                                (
                                    "edit",
                                    {
                                        "path": "w5k.py",
                                        "oldString": "def m5k_fn_0000(x: int) -> int:\n    return x + 0\n",
                                        "newString": "def m5k_fn_0000(x: int) -> int:\n    return (x + 0) * 2\n",
                                    },
                                ),
                                ("shell", {"command": "python3 -m py_compile w2k.py w5k.py w15k.py && echo COMPILE_OK"}),
                            ]
                        )
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop", usage={"prompt_tokens": 300, "completion_tokens": 120, "total_tokens": 420})
                    else:
                        emit({"role": "assistant", "content": "P2_CODEC_COMPLETE"})
                        emit({}, finish="stop", usage={"prompt_tokens": 350, "completion_tokens": 15, "total_tokens": 365})
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "mid_disconnect":
                    if tool_turns == 0:
                        with outer.lock:
                            outer.disconnect_once += 1
                            attempt_no = outer.disconnect_once
                        if attempt_no == 1:
                            # Call 1 complete, Call 2 unclosed -> atomic abort MUST prevent BOTH from executing!
                            bad = (
                                f'<{FW}DSML{FW}function_calls>\n'
                                f'<{FW}DSML{FW}invoke name="write"><{FW}DSML{FW}parameter name="path" string="true">never_written_1.py</{FW}DSML{FW}parameter>'
                                f'<{FW}DSML{FW}parameter name="content" string="true">X = 1\n</{FW}DSML{FW}parameter></{FW}DSML{FW}invoke>\n'
                                f'<{FW}DSML{FW}invoke name="write"><{FW}DSML{FW}parameter name="path" string="true">aborted_partial.py</{FW}DSML{FW}parameter>'
                                f'<{FW}DSML{FW}parameter name="content" string="true">def half():'
                            )
                            emit({"role": "assistant", "content": bad})
                            return
                        emit({"role": "assistant", "content": fmt([("write", {"path": "recovered_ok.py", "content": "VALUE = 99\n"})])})
                        emit({}, finish="stop")
                        self.wfile.write(b"data: [DONE]\n\n")
                        return
                    emit({"role": "assistant", "content": "RECOVERED_DONE"})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "twenty_turns":
                    if tool_turns < 20:
                        n_step = tool_turns + 1
                        emit({"role": "assistant", "content": fmt([("write", {"path": f"step_{n_step:02d}.txt", "content": f"TURN_{n_step:02d}_OK\n"})])})
                        emit({}, finish="stop")
                    else:
                        emit({"role": "assistant", "content": "TWENTY_TURNS_DONE"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "concurrent_chiefs":
                    tag = "A" if "SESSION_TAG_A" in first_user else "B"
                    if tool_turns == 0:
                        time.sleep(0.15 if tag == "A" else 0.05)
                        emit({"role": "assistant", "content": fmt([("write", {"path": f"chief_{tag.lower()}.txt", "content": f"CHIEF_{tag}_ISOLATED\n"})])})
                        emit({}, finish="stop")
                    else:
                        emit({"role": "assistant", "content": f"CHIEF_{tag}_DONE"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "subagent_chain":
                    is_child = "CHILD_SPEC_BUILDER_RUN" in first_user
                    if is_child:
                        if tool_turns == 0:
                            emit({"role": "assistant", "content": fmt([("write", {"path": "child_artifact.txt", "content": "BUILDER_CHILD_DSML_OK\n"})])})
                            emit({}, finish="stop")
                        else:
                            emit({"role": "assistant", "content": "CHILD_BUILDER_DONE"})
                            emit({}, finish="stop")
                    else:
                        if tool_turns == 0:
                            emit(
                                {
                                    "role": "assistant",
                                    "content": fmt(
                                        [
                                            (
                                                "subagent",
                                                {
                                                    "agent": "builder",
                                                    "description": "Execute child spec",
                                                    "prompt": "CHILD_SPEC_BUILDER_RUN: write child_artifact.txt",
                                                },
                                            )
                                        ]
                                    ),
                                }
                            )
                            emit({}, finish="stop")
                        else:
                            emit({"role": "assistant", "content": "PARENT_CHIEF_RECEIVED_CHILD"})
                            emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return


                if outer.scenario == "markdown_dsml_example":
                    # Complete valid DSML write call wrapped inside Markdown code fence -> MUST NOT execute!
                    doc = (
                        "Here is an example DSML call in Markdown:\n\n"
                        "```xml\n"
                        + _fmt_dsml([("write", {"path": "must_not_exist.txt", "content": "EVIL_FALSE_POSITIVE\n"})])
                        + "\n```\n\nMARKDOWN_EXAMPLE_SAFE\n"
                    )
                    emit({"role": "assistant", "content": doc})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p23_markdown_backticks_heredoc":
                    if tool_turns == 0:
                        md_doc = "# Spec 文档\n````markdown\n```python\ndef f():\n    return `ok`\n```\n````\n"
                        wire = _fmt_dsml(
                            [
                                ("write", {"path": "GUIDE.md", "content": md_doc}),
                                (
                                    "edit",
                                    {
                                        "path": "fmt.js",
                                        "oldString": "const s = `old`;\n",
                                        "newString": "const s = `new_${x}`;\n",
                                    },
                                ),
                                (
                                    "shell",
                                    {
                                        "command": "cat << 'EOF' > heredoc_out.txt\nHEREDOC_`OK`\nEOF\ncat heredoc_out.txt"
                                    },
                                ),
                            ]
                        )
                        emit({"role": "assistant", "content": wire})
                        emit({}, finish="stop")
                    else:
                        emit({"role": "assistant", "content": "P23_RICH_BODY_DONE"})
                        emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p23_proto_mismatch_no_retry":
                    # Deliberately emit stray un-fenced DSML under Sentinel codec -> must fail immediately with 1 hit (ZERO network retries!)
                    emit({"role": "assistant", "content": _fmt_dsml([("read", {"path": "x.txt"})])})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p24_multi_abort_deferred_close":
                    # Attempt 1: invoke #1 cleanly completes (write keep.txt), invoke #2 aborts mid-string!
                    # Deferred JSON close MUST prevent BOTH keep.txt overwrite AND second.txt creation!
                    # Attempt 2 (OpenCode retry): verify on-disk state was untouched and finish cleanly!
                    if outer.abort_attempts == 0:
                        outer.abort_attempts += 1
                        b = "\uff5c"
                        wire = (
                            f"<{b}DSML{b} calls>\n"
                            f'<{b}DSML{b} invoke name="write">\n'
                            f'<{b}DSML{b} parameter name="path" string="true">keep.txt</{b}DSML{b} parameter>\n'
                            f'<{b}DSML{b} parameter name="content" string="true">OVERWRITTEN_BAD</{b}DSML{b} parameter>\n'
                            f"</{b}DSML{b} invoke>\n"
                            f'<{b}DSML{b} invoke name="write">\n'
                            f'<{b}DSML{b} parameter name="path" string="true">second.txt</{b}DSML{b} parameter>\n'
                            f'<{b}DSML{b} parameter name="content" string="true">HALF_ABORTED'
                        )
                        for i in range(0, len(wire), 24):
                            delta = {"content": wire[i : i + 24]}
                            if i == 0:
                                delta["role"] = "assistant"
                            emit(delta)
                        # Disconnect without closing tag or [DONE]
                        return
                    emit({"role": "assistant", "content": "DEFERRED_CLOSE_RECOVERED_CLEAN"})
                    emit({}, finish="stop")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p24_v41_15k_omitted_outer_close":
                    # Screenshot regression: 15 KB V4.1 write where inner </parameter> & </invoke>
                    # cleanly close, ONLY outer </｜DSML｜ calls> omitted before clean finish_reason="stop"!
                    if tool_turns == 0:
                        b = "\uff5c"
                        body15k = ("# V4.1 15KB 中文 Spec\n```python\nprint('ok')\n```\n" * 350)[:15360]
                        wire = (
                            f"<{b}DSML{b} calls>\n"
                            f'<{b}DSML{b} invoke name="write">\n'
                            f'<{b}DSML{b} parameter name="path" string="true">v41_15k.md</{b}DSML{b} parameter>\n'
                            f'<{b}DSML{b} parameter name="content" string="true">{body15k}</{b}DSML{b} parameter>\n'
                            f"</{b}DSML{b} invoke>\n"
                        )
                        for i in range(0, len(wire), 512):
                            delta = {"content": wire[i : i + 512]}
                            if i == 0:
                                delta["role"] = "assistant"
                            emit(delta)
                        emit({}, finish="stop", usage={"prompt_tokens": 120, "completion_tokens": 3900, "total_tokens": 4020})
                        self.wfile.write(b"data: [DONE]\n\n")
                    else:
                        emit({"role": "assistant", "content": "V41_15K_OMITTED_OUTER_OK"})
                        emit({}, finish="stop")
                        self.wfile.write(b"data: [DONE]\n\n")
                    return

                if outer.scenario == "p24_finish_length_no_exec":
                    b = "\uff5c"
                    wire = (
                        f"<{b}DSML{b} calls>\n"
                        f'<{b}DSML{b} invoke name="write">\n'
                        f'<{b}DSML{b} parameter name="path" string="true">len_cut.txt</{b}DSML{b} parameter>\n'
                        f'<{b}DSML{b} parameter name="content" string="true">TRUNCATED</{b}DSML{b} parameter>\n'
                        f"</{b}DSML{b} invoke>"
                    )
                    emit({"role": "assistant", "content": wire})
                    emit({}, finish="length")
                    self.wfile.write(b"data: [DONE]\n\n")
                    return

        self.port = _free_port()
        self.srv = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


@unittest.skipUnless(OPENCODE_CLI.is_file(), f"OpenCode CLI not installed at {OPENCODE_CLI}")
class OpenCode264CodecHostTests(unittest.TestCase):
    def setUp(self):
        self.gw = ScriptedCodecGateway()

    def tearDown(self):
        self.gw.close()

    def _run_host(
        self,
        ws: Path,
        *,
        model: str,
        prompt: str,
        codec: str = "dsml",
        with_runtime_guard: bool = False,
        telemetry_path: Path | None = None,
        extra_env: dict[str, str] | None = None,
        timeout_s: int = 60,
    ) -> subprocess.CompletedProcess[str]:
        oc_dir = ws / ".opencode"
        plugins_dir = oc_dir / "plugins"
        plugins_dir.mkdir(parents=True, exist_ok=True)

        if with_runtime_guard:
            # P2.5: thinktank-runtime embeds the production transport adapter; mount only the single production plugin.
            rt_dst = plugins_dir / "thinktank-runtime"
            if not rt_dst.exists():
                shutil.copytree(REPO_ROOT / ".opencode" / "plugins" / "thinktank-runtime", rt_dst)
        else:
            ta_dst = plugins_dir / "transport-adapter"
            if not ta_dst.exists():
                ta_dst.mkdir(parents=True)
                for fname in ("index.ts", "adapter.mjs", "request.mjs", "history.mjs", "validation.mjs", "sse.mjs", "response.mjs", "telemetry.mjs"):
                    shutil.copyfile(ADAPTER_DIR / fname, ta_dst / fname)
                shutil.copytree(ADAPTER_DIR / "codecs", ta_dst / "codecs")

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

        xdg = Path(tempfile.mkdtemp(prefix="oc264_p21_xdg_"))
        try:
            env = os.environ.copy()
            env.update(
                {
                    "SHELL": "/bin/sh",
                    "XDG_CONFIG_HOME": str(xdg / "cfg"),
                    "XDG_DATA_HOME": str(xdg / "data"),
                    "XDG_STATE_HOME": str(xdg / "state"),
                    "XDG_CACHE_HOME": str(xdg / "cache"),
                    "THINKTANK_TRANSPORT_ENABLED": "1",
                    "THINKTANK_TRANSPORT_CODEC": codec,
                    "THINKTANK_TRANSPORT_PROVIDER": "corp_ds",
                    "THINKTANK_TRANSPORT_MODEL": "dsv4.1-flash-1017-nx14",
                    "THINKTANK_TRANSPORT_KINDS": "primary",
                }
            )
            if telemetry_path is not None:
                env["THINKTANK_TRANSPORT_TELEMETRY"] = str(telemetry_path)
            if extra_env:
                env.update(extra_env)
            if with_runtime_guard:
                env.update(
                    {
                        "THINKTANK_RUNTIME_MODE": "enforce",
                        "THINKTANK_RUNTIME_HOST_VERSION": "2.6.4",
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

    def test_1_p2_dsml_read_2k_5k_15k_50k_write_edit_shell_with_runtime_guard(self):
        with tempfile.TemporaryDirectory(prefix="oc_p21_dsml_") as td:
            ws = Path(td)
            (ws / "probe.txt").write_text("PROBE_SEED_7819\n", encoding="utf-8")
            tel = ws / "telemetry.jsonl"
            self.gw.scenario = "p2_dsml"
            proc = self._run_host(
                ws,
                model="dsv4.1-flash-1017-nx14",
                prompt="Run DSML P2",
                codec="dsml",
                with_runtime_guard=True,
                telemetry_path=tel,
            )
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("P2_CODEC_COMPLETE", proc.stdout)
            self.assertEqual((ws / "w2k.py").read_text(encoding="utf-8"), self.gw.p2_files["w2k.py"])
            self.assertEqual((ws / "w15k.py").read_text(encoding="utf-8"), self.gw.p2_files["w15k.py"])
            self.assertEqual((ws / "w50k.html").read_text(encoding="utf-8"), self.gw.p2_files["w50k.html"])
            self.assertIn("return (x + 0) * 2", (ws / "w5k.py").read_text(encoding="utf-8"))
            rows = [json.loads(l) for l in tel.read_text(encoding="utf-8").splitlines() if l.strip()]
            summaries = [r for r in rows if r.get("step") == "response-stream-summary"]
            self.assertTrue(all(s.get("codec") == "dsml" and s.get("correlation") == "request_ref" for s in summaries))
            self.assertTrue(any(s.get("outcome") == "TOOL_CALL_VALIDATED" for s in summaries))

    def test_2_p2_fixed_sentinel_codec_compat(self):
        with tempfile.TemporaryDirectory(prefix="oc_p21_sent_") as td:
            ws = Path(td)
            (ws / "probe.txt").write_text("PROBE_SEED_7819\n", encoding="utf-8")
            self.gw.scenario = "p2_sentinel"
            proc = self._run_host(ws, model="dsv4.1-flash-1017-nx14", prompt="Run Sentinel P2", codec="fixed-sentinel")
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("P2_CODEC_COMPLETE", proc.stdout)
            self.assertEqual((ws / "w50k.html").read_text(encoding="utf-8"), self.gw.p2_files["w50k.html"])

    def test_3_p2_atomic_abort_blocks_partial_multi_call_and_recovers(self):
        with tempfile.TemporaryDirectory(prefix="oc_p21_cut_") as td:
            ws = Path(td)
            tel = ws / "telemetry.jsonl"
            self.gw.scenario = "mid_disconnect"
            proc = self._run_host(ws, model="dsv4.1-flash-1017-nx14", prompt="Write", codec="dsml", telemetry_path=tel)
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            # Atomic deferred commit: NEITHER Call 1 nor partial Call 2 executed!
            self.assertFalse((ws / "never_written_1.py").exists(), "Call 1 MUST NOT execute when Call 2 disconnects!")
            self.assertFalse((ws / "aborted_partial.py").exists())
            self.assertEqual((ws / "recovered_ok.py").read_text(encoding="utf-8"), "VALUE = 99\n")

    def test_4_p3_continuous_20_turn_dsml_loop(self):
        with tempfile.TemporaryDirectory(prefix="oc_p21_20_") as td:
            ws = Path(td)
            self.gw.scenario = "twenty_turns"
            proc = self._run_host(ws, model="dsv4.1-flash-1017-nx14", prompt="20 steps", codec="dsml")
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("TWENTY_TURNS_DONE", proc.stdout)
            for i in range(1, 21):
                self.assertEqual((ws / f"step_{i:02d}.txt").read_text(encoding="utf-8"), f"TURN_{i:02d}_OK\n")

    def test_5_p3_concurrent_chiefs_subagent_and_non_target_passthrough(self):
        with tempfile.TemporaryDirectory(prefix="oc_p21_conc_") as td:
            base = Path(td)
            ws_a, ws_b, ws_n, ws_s = base / "a", base / "b", base / "n", base / "s"
            for d in (ws_a, ws_b, ws_n, ws_s):
                d.mkdir()
            self.gw.scenario = "concurrent_chiefs"
            with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
                fa = pool.submit(self._run_host, ws_a, model="dsv4.1-flash-1017-nx14", prompt="SESSION_TAG_A", codec="dsml")
                fb = pool.submit(self._run_host, ws_b, model="dsv4.1-flash-1017-nx14", prompt="SESSION_TAG_B", codec="dsml")
                fn = pool.submit(self._run_host, ws_n, model="gpt-4o-normal", prompt="NORMAL", codec="dsml")
                pa, pb, pn = fa.result(), fb.result(), fn.result()
            self.assertEqual(pa.returncode, 0, pa.stderr)
            self.assertEqual(pb.returncode, 0, pb.stderr)
            self.assertEqual(pn.returncode, 0, pn.stderr)
            self.assertEqual((ws_a / "chief_a.txt").read_text(encoding="utf-8"), "CHIEF_A_ISOLATED\n")
            self.assertEqual((ws_b / "chief_b.txt").read_text(encoding="utf-8"), "CHIEF_B_ISOLATED\n")
            self.assertEqual((ws_n / "normal_untouched.txt").read_text(encoding="utf-8"), "NATIVE_OK\n")

            # Real subagent parent -> child Builder via DSML codec
            tel = ws_s / "sub_tel.jsonl"
            self.gw.scenario = "subagent_chain"
            ps = self._run_host(ws_s, model="dsv4.1-flash-1017-nx14", prompt="Dispatch builder", codec="dsml", telemetry_path=tel)
            self.assertEqual(ps.returncode, 0, ps.stderr)
            self.assertEqual((ws_s / "child_artifact.txt").read_text(encoding="utf-8"), "BUILDER_CHILD_DSML_OK\n")
            rows = [json.loads(l) for l in tel.read_text(encoding="utf-8").splitlines() if l.strip()]
            distinct_sessions = {r.get("sessionID") for r in rows if r.get("step") == "request-rewritten" and r.get("sessionID")}
            self.assertGreaterEqual(len(distinct_sessions), 2)

    def test_6_p0_markdown_dsml_example_never_executed_on_host(self):
        with tempfile.TemporaryDirectory(prefix="oc_p22_md_") as td:
            ws = Path(td)
            self.gw.scenario = "markdown_dsml_example"
            proc = self._run_host(ws, model="dsv4.1-flash-1017-nx14", prompt="Explain DSML with a code block", codec="dsml")
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("MARKDOWN_EXAMPLE_SAFE", proc.stdout)
            self.assertFalse((ws / "must_not_exist.txt").exists(), "Markdown DSML example MUST NOT be executed as a tool call!")

    def test_7_p23_write_markdown_fences_edit_backticks_shell_heredoc(self):
        with tempfile.TemporaryDirectory(prefix="oc_p23_rich_") as td:
            ws = Path(td)
            (ws / "fmt.js").write_text("const s = `old`;\n", encoding="utf-8")
            self.gw.scenario = "p23_markdown_backticks_heredoc"
            proc = self._run_host(ws, model="dsv4.1-flash-1017-nx14", prompt="Write GUIDE.md, edit fmt.js, run heredoc", codec="dsml")
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("P23_RICH_BODY_DONE", proc.stdout)
            expected_md = "# Spec 文档\n````markdown\n```python\ndef f():\n    return `ok`\n```\n````\n"
            self.assertEqual((ws / "GUIDE.md").read_text(encoding="utf-8"), expected_md)
            self.assertEqual((ws / "fmt.js").read_text(encoding="utf-8"), "const s = `new_${x}`;\n")
            self.assertEqual((ws / "heredoc_out.txt").read_text(encoding="utf-8"), "HEREDOC_`OK`\n")

    def test_8_p23_protocol_mismatch_propagates_without_network_retry(self):
        with tempfile.TemporaryDirectory(prefix="oc_p23_noretry_") as td:
            ws = Path(td)
            self.gw.scenario = "p23_proto_mismatch_no_retry"
            before = len(self.gw.requests)
            proc = self._run_host(
                ws,
                model="dsv4.1-flash-1017-nx14",
                prompt="Read x.txt",
                codec="fixed-sentinel",
                extra_env={"THINKTANK_TRANSPORT_PROTOCOL_RECOVERY": "0"},
                timeout_s=15,
            )
            self.assertNotEqual(proc.returncode, 0, "Protocol mismatch must surface as error, not exit 0!")
            self.assertIn("TOOL_PROTOCOL_MISMATCH", proc.stderr + proc.stdout)
            # Count primary model requests (exclude title request): MUST be exactly 1 (ZERO spurious network retries!)
            primary_hits = [r for r in self.gw.requests[before:] if r["model"] == "dsv4.1-flash-1017-nx14" and r["msgs_len"] >= 2]
            # Title request has msgs_len==2 too, so check total <= 2 (1 title + 1 primary, ZERO retry!)
            self.assertLessEqual(len(primary_hits), 2, f"Expected zero retries on TOOL_PROTOCOL_MISMATCH, got hits={primary_hits}")

    def test_9_p24_rust_wasm_deferred_close_v41_15k_and_length_safety(self):
        # 9a: Multi-tool abort under Rust WASM Deferred Close -> pre-existing keep.txt untouched AND second.txt not created, then clean retry recovery!
        with tempfile.TemporaryDirectory(prefix="oc_p24_mabort_") as td:
            ws = Path(td)
            (ws / "keep.txt").write_text("ORIGINAL_KEEP", encoding="utf-8")
            self.gw.scenario = "p24_multi_abort_deferred_close"
            self.gw.abort_attempts = 0
            proc = self._run_host(ws, model="dsv4.1-flash-1017-nx14", prompt="Multi write abort", codec="dsml", timeout_s=30)
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("DEFERRED_CLOSE_RECOVERED_CLEAN", proc.stdout)
            self.assertEqual(self.gw.abort_attempts, 1)
            self.assertEqual((ws / "keep.txt").read_text(encoding="utf-8"), "ORIGINAL_KEEP", "Deferred close MUST protect pre-existing file from earlier invoke when later invoke aborts!")
            self.assertFalse((ws / "second.txt").exists())

        # 9b: 15KB V4.1 write with cleanly closed </parameter>+</invoke> and omitted outer </｜DSML｜ calls> at clean stop
        with tempfile.TemporaryDirectory(prefix="oc_p24_v41_") as td:
            ws = Path(td)
            tel = ws / "p24_tel.jsonl"
            self.gw.scenario = "p24_v41_15k_omitted_outer_close"
            proc = self._run_host(ws, model="dsv4.1-flash-1017-nx14", prompt="Write 15KB V4.1", codec="dsml", telemetry_path=tel)
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            self.assertIn("V41_15K_OMITTED_OUTER_OK", proc.stdout)
            expected15k = ("# V4.1 15KB 中文 Spec\n```python\nprint('ok')\n```\n" * 350)[:15360]
            self.assertEqual((ws / "v41_15k.md").read_text(encoding="utf-8"), expected15k)
            rows = [json.loads(l) for l in tel.read_text(encoding="utf-8").splitlines() if l.strip()]
            summaries = [r for r in rows if r.get("step") == "response-stream-summary" and r.get("outcome") == "TOOL_CALL_VALIDATED"]
            self.assertEqual(len(summaries), 1)
            self.assertEqual(summaries[0]["engine"], "rust_wasm")
            self.assertEqual(summaries[0]["streaming_mode"], "incremental")
            self.assertEqual(summaries[0]["dialect"], "v41")
            self.assertLess(summaries[0]["parser_peak_buffered_bytes"], 512)
            self.assertGreater(summaries[0]["emitted_arg_json_bytes"], 15000)
            self.assertEqual(summaries[0]["usage"]["total_tokens"], 4020)

        # 9c: finish_reason="length" MUST fail closed with ZERO files written!
        with tempfile.TemporaryDirectory(prefix="oc_p24_len_") as td:
            ws = Path(td)
            self.gw.scenario = "p24_finish_length_no_exec"
            proc = self._run_host(ws, model="dsv4.1-flash-1017-nx14", prompt="Length truncated", codec="dsml", timeout_s=20)
            self.assertNotEqual(proc.returncode, 0)
            self.assertFalse((ws / "len_cut.txt").exists(), "finish_reason=length MUST NOT execute tool call!")


if __name__ == "__main__":
    unittest.main()
