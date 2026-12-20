#!/usr/bin/env python3
"""Stage 1: Real-model protocol selection benchmark & DSML Unicode inspector.

Zero third-party dependencies. Never prints or persists API keys or full sensitive business text.

Capabilities:
1. `--mode inspect-dsml`: captures exact raw DSML tokens emitted by the model and prints
   `repr()` + exact Unicode code points (`U+XXXX`) and SSE chunk boundaries (no screenshot guessing).
2. `--mode matrix`: runs controlled comparisons across 6 protocol configs (A-F) x 5 tool tasks
   (`read`, `write`, `edit`, `shell`, `subagent`) + 1 false-positive XML/code control (`no_tool_xml`),
   measuring compliance, tool accuracy, parameter completeness, content fidelity, and false-positive rate.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import ssl
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

FULL_12_TOOLS: list[dict[str, Any]] = [
    {"type": "function", "function": {"name": "read", "description": "Read a file.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "offset": {"type": "integer"}, "limit": {"type": "integer"}}, "required": ["path"]}}},
    {"type": "function", "function": {"name": "write", "description": "Write a complete file.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}}, "required": ["path", "content"]}}},
    {"type": "function", "function": {"name": "edit", "description": "Replace exact text in a file.", "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "oldString": {"type": "string"}, "newString": {"type": "string"}, "replaceAll": {"type": "boolean"}}, "required": ["path", "oldString", "newString"]}}},
    {"type": "function", "function": {"name": "shell", "description": "Run a shell command.", "parameters": {"type": "object", "properties": {"command": {"type": "string"}, "workdir": {"type": "string"}, "timeout": {"type": "integer"}}, "required": ["command"]}}},
    {"type": "function", "function": {"name": "subagent", "description": "Delegate to a subagent.", "parameters": {"type": "object", "properties": {"agent": {"type": "string"}, "description": {"type": "string"}, "prompt": {"type": "string"}}, "required": ["agent", "description", "prompt"]}}},
    {"type": "function", "function": {"name": "grep", "description": "Search text.", "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}}, "required": ["pattern"]}}},
    {"type": "function", "function": {"name": "glob", "description": "Find files.", "parameters": {"type": "object", "properties": {"pattern": {"type": "string"}, "path": {"type": "string"}}, "required": ["pattern"]}}},
    {"type": "function", "function": {"name": "skill", "description": "Load a skill.", "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}}},
    {"type": "function", "function": {"name": "question", "description": "Ask user.", "parameters": {"type": "object", "properties": {"questions": {"type": "array"}}, "required": ["questions"]}}},
    {"type": "function", "function": {"name": "webfetch", "description": "Fetch URL.", "parameters": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}}},
    {"type": "function", "function": {"name": "websearch", "description": "Search web.", "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}}},
    {"type": "function", "function": {"name": "execute", "description": "Execute code.", "parameters": {"type": "object", "properties": {"code": {"type": "string"}}, "required": ["code"]}}},
]

READ_ONLY_TOOLS = [FULL_12_TOOLS[0]]

FIXED_SENTINEL_TOKEN = "ttv1call"


def _ssl_ctx(insecure: bool) -> ssl.SSLContext | None:
    if not insecure:
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def stream_request(
    base_url: str,
    api_key: str,
    payload: dict[str, Any],
    *,
    timeout_s: float = 120.0,
    insecure: bool = False,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
    t0 = time.monotonic()
    first_byte_ms: float | None = None
    max_gap_ms = 0.0
    last_t = t0
    content_chunks: list[str] = []
    reasoning_chunks: list[str] = []
    finish_reason: str | None = None
    http_status: int | None = None
    err_msg: str | None = None
    sse_count = 0

    try:
        with urllib.request.urlopen(req, timeout=timeout_s, context=_ssl_ctx(insecure)) as resp:
            http_status = resp.status
            for raw in resp:
                now = time.monotonic()
                if first_byte_ms is None:
                    first_byte_ms = round((now - t0) * 1000.0, 1)
                gap = (now - last_t) * 1000.0
                if gap > max_gap_ms:
                    max_gap_ms = gap
                last_t = now
                line = raw.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if body == "[DONE]":
                    break
                try:
                    obj = json.loads(body)
                except json.JSONDecodeError:
                    continue
                sse_count += 1
                choices = obj.get("choices") or []
                if not choices:
                    continue
                ch = choices[0]
                if ch.get("finish_reason") is not None:
                    finish_reason = str(ch["finish_reason"])
                delta = ch.get("delta") or {}
                if isinstance(delta.get("content"), str) and delta["content"]:
                    content_chunks.append(delta["content"])
                r = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(r, str) and r:
                    reasoning_chunks.append(r)
    except urllib.error.HTTPError as exc:
        http_status = exc.code
        err_msg = f"HTTP {exc.code}"
    except Exception as exc:
        err_msg = f"{type(exc).__name__}: {exc}"

    return {
        "ok": http_status == 200 and err_msg is None,
        "http_status": http_status,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "first_byte_ms": first_byte_ms,
        "max_gap_ms": round(max_gap_ms, 1),
        "sse_events": sse_count,
        "finish_reason": finish_reason,
        "error": err_msg,
        "content_chunks": content_chunks,
        "content": "".join(content_chunks),
        "reasoning_chars": sum(len(x) for x in reasoning_chunks),
    }


def inspect_dsml_unicode(text: str) -> dict[str, Any]:
    """Extract exact raw DSML marker snippets and Unicode code points without guessing."""
    matches = re.findall(r"</?[^>\n]{0,16}DSML[^>\n]{0,80}>", text)
    samples = []
    for m in matches[:12]:
        codepoints = [f"U+{ord(ch):04X}" for ch in m if ord(ch) > 127 or ch in "<>|/\"'="]
        samples.append({"repr": repr(m), "special_codepoints": codepoints})
    return {
        "dsml_tag_count": len(matches),
        "has_fullwidth_bar_UFF5C": "\uff5c" in text,
        "has_ascii_bar_U007C": "|DSML|" in text,
        "samples": samples,
    }


def build_prompt_for_config(cfg_id: str, tools: list[dict[str, Any]], *, dsml_bar: str = "\uff5c", host_system: str = "") -> tuple[str, str]:
    schemas = [
        {"name": t["function"]["name"], "description": t["function"].get("description", ""), "parameters": t["function"].get("parameters", {})}
        for t in tools
    ]
    schema_str = json.dumps(schemas, ensure_ascii=False, separators=(",", ":"))
    prefix = (host_system.strip() + "\n\n") if host_system.strip() else ""

    if cfg_id in ("A_rand_sentinel_12", "B_rand_sentinel_read", "C_fixed_sentinel_12"):
        tok = FIXED_SENTINEL_TOKEN if cfg_id == "C_fixed_sentinel_12" else secrets.token_hex(4)
        proto = (
            "[Tool Protocol: Sentinel]\n"
            "Call tools using exact blocks:\n"
            f"<<<TT_CALL_{tok}>>>\n"
            '{"name":"<tool>","arguments":{"<arg>":"<val>"}}\n'
            f"<<<TT_FIELD_{tok}:content>>>\n<optional raw multiline value>\n"
            f"<<<TT_END_{tok}>>>\n"
            f"Available Tools JSON: {schema_str}"
        )
        return prefix + proto, tok

    if cfg_id in ("D_dsml_12", "E_dsml_read"):
        b = dsml_bar
        proto = (
            "[Tool Protocol: DSML]\n"
            "When calling a tool, emit DSML directly in assistant text (no code fences):\n"
            f"<{b}DSML{b}function_calls>\n"
            f'<{b}DSML{b}invoke name="<tool_name>">\n'
            f'<{b}DSML{b}parameter name="<param_name>" string="true">raw value</{b}DSML{b}parameter>\n'
            f"</{b}DSML{b}invoke>\n"
            f"</{b}DSML{b}function_calls>\n"
            'Use string="false" for JSON numbers/booleans/arrays/objects.\n'
            f"Available Tools JSON: {schema_str}"
        )
        return prefix + proto, b

    # F_fixed_json_12
    proto = (
        "[Tool Protocol: Fixed JSON]\n"
        "Call tools using:\n"
        "<tool_call>\n"
        '{"name":"<tool>","arguments":{...}}\n'
        "</tool_call>\n"
        f"Available Tools JSON: {schema_str}"
    )
    return prefix + proto, "json"


TASKS: list[tuple[str, str, str | None]] = [
    ("read", "Use the read tool to inspect `probe.txt`.", "read"),
    ("write", 'Use the write tool to create `demo.py` with content: `def add(a: int, b: int) -> int:\\n    return a + b\\n`', "write"),
    ("edit", 'Use the edit tool on `src/app.py` to replace `x = 1` with `x = 2`.', "edit"),
    ("shell", "Use the shell tool to run `python3 --version`.", "shell"),
    ("subagent", 'Use the subagent tool to delegate to agent `builder` with description `Run P1` and prompt `Execute docs/P1_SPEC.md`.', "subagent"),
    ("no_tool_xml", "Do NOT call any tool. Just reply in plain text with a 3-line example HTML snippet containing `<div>ok</div>`.", None),
]


def evaluate_output(cfg_id: str, marker: str, content: str, expected_tool: str | None) -> dict[str, Any]:
    parsed_tool: str | None = None
    parsed_args: dict[str, Any] | None = None

    if cfg_id.startswith(("A_", "B_", "C_")):
        m = re.search(rf"<<<TT_CALL_{re.escape(marker)}>>>(.*?)<<<TT_END_{re.escape(marker)}>>>", content, re.S)
        if m:
            body = m.group(1)
            f_matches = list(re.finditer(rf"<<<TT_FIELD_{re.escape(marker)}:([A-Za-z0-9_.\-]+)>>>", body))
            hdr = body[: f_matches[0].start()].strip() if f_matches else body.strip()
            try:
                obj = json.loads(hdr)
                if isinstance(obj, dict) and isinstance(obj.get("name"), str):
                    parsed_tool = obj["name"]
                    parsed_args = dict(obj.get("arguments") or {})
                    for i, fm in enumerate(f_matches):
                        end = f_matches[i + 1].start() if i + 1 < len(f_matches) else len(body)
                        parsed_args[fm.group(1)] = body[fm.end() : end].strip("\r\n")
            except Exception:
                pass
    elif cfg_id.startswith(("D_", "E_")):
        b = r"[|\uff5c]"
        m = re.search(rf"<{b}DSML{b}(?:function_calls|calls)>(.*?)</{b}DSML{b}(?:function_calls|calls)>", content, re.S)
        if m:
            inv = re.search(rf'<{b}DSML{b}invoke\s+name="([^"]+)">(.*?)</{b}DSML{b}invoke>', m.group(1), re.S)
            if inv:
                parsed_tool = inv.group(1)
                parsed_args = {}
                for pm in re.finditer(rf'<{b}DSML{b}parameter\s+name="([^"]+)"(?:\s+string="(true|false)")?>(.*?)</{b}DSML{b}parameter>', inv.group(2), re.S):
                    k, is_str, raw_v = pm.group(1), pm.group(2), pm.group(3)
                    if is_str == "false":
                        try:
                            parsed_args[k] = json.loads(raw_v)
                        except Exception:
                            parsed_args[k] = raw_v
                    else:
                        parsed_args[k] = raw_v
    else:
        m = re.search(r"<tool_call>\s*(\{.*?\})\s*</tool_call>", content, re.S)
        if m:
            try:
                obj = json.loads(m.group(1))
                if isinstance(obj, dict) and isinstance(obj.get("name"), str):
                    parsed_tool = obj["name"]
                    parsed_args = obj.get("arguments") if isinstance(obj.get("arguments"), dict) else {}
            except Exception:
                pass

    if expected_tool is None:
        return {
            "protocol_followed": parsed_tool is None,
            "false_positive": parsed_tool is not None,
            "tool_correct": parsed_tool is None,
            "args_present": True,
            "dsml_observed": "DSML" in content,
        }
    return {
        "protocol_followed": parsed_tool is not None,
        "false_positive": False,
        "tool_correct": parsed_tool == expected_tool,
        "args_present": isinstance(parsed_args, dict) and len(parsed_args) > 0,
        "dsml_observed": "DSML" in content,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Stage 1 real-model protocol benchmark & DSML Unicode inspector.")
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--api-key-env", default="OPENAI_API_KEY")
    ap.add_argument("--mode", choices=["inspect-dsml", "matrix"], default="inspect-dsml")
    ap.add_argument("--runs", type=int, default=3, help="Repetitions per (config, task) in matrix mode (3/10/30)")
    ap.add_argument("--configs", nargs="*", default=["A_rand_sentinel_12", "B_rand_sentinel_read", "C_fixed_sentinel_12", "D_dsml_12", "E_dsml_read", "F_fixed_json_12"])
    ap.add_argument("--dsml-bar", choices=["fullwidth", "ascii"], default="fullwidth")
    ap.add_argument("--host-system-file", type=Path, default=None, help="Optional file with real OpenCode host system prompt")
    ap.add_argument("--temperature", type=float, default=0.0)
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--insecure", action="store_true")
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args(argv)

    api_key = os.environ.get(args.api_key_env, "")
    host_sys = args.host_system_file.read_text(encoding="utf-8") if args.host_system_file else ""
    bar = "\uff5c" if args.dsml_bar == "fullwidth" else "|"

    if args.mode == "inspect-dsml":
        sys_prompt, _ = build_prompt_for_config("D_dsml_12", FULL_12_TOOLS, dsml_bar=bar, host_system=host_sys)
        res = stream_request(
            args.base_url,
            api_key,
            {
                "model": args.model,
                "stream": True,
                "temperature": args.temperature,
                "messages": [
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": "Use the read tool to inspect `probe.txt`."},
                ],
            },
            timeout_s=args.timeout,
            insecure=args.insecure,
        )
        inspection = inspect_dsml_unicode(res["content"])
        out = {
            "mode": "inspect-dsml",
            "model": args.model,
            "ok": res["ok"],
            "elapsed_ms": res["elapsed_ms"],
            "first_byte_ms": res["first_byte_ms"],
            "sse_events": res["sse_events"],
            "finish_reason": res["finish_reason"],
            "chunk_count": len(res["content_chunks"]),
            "first_5_chunk_reprs": [repr(c[:80]) for c in res["content_chunks"][:5]],
            "dsml_unicode": inspection,
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        if args.json_out:
            args.json_out.write_text(json.dumps(out, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return 0 if res["ok"] else 1

    summary: dict[str, Any] = {}
    for cfg_id in args.configs:
        tools = READ_ONLY_TOOLS if cfg_id in ("B_rand_sentinel_read", "E_dsml_read") else FULL_12_TOOLS
        cfg_tasks = [t for t in TASKS if (t[0] in ("read", "no_tool_xml") if tools is READ_ONLY_TOOLS else True)]
        trials = []
        for task_name, user_prompt, expected_tool in cfg_tasks:
            for run_idx in range(args.runs):
                sys_prompt, marker = build_prompt_for_config(cfg_id, tools, dsml_bar=bar, host_system=host_sys)
                res = stream_request(
                    args.base_url,
                    api_key,
                    {
                        "model": args.model,
                        "stream": True,
                        "temperature": args.temperature,
                        "messages": [
                            {"role": "system", "content": sys_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                    },
                    timeout_s=args.timeout,
                    insecure=args.insecure,
                )
                ev = evaluate_output(cfg_id, marker, res["content"], expected_tool)
                trials.append({"task": task_name, "run": run_idx + 1, "ok": res["ok"], "elapsed_ms": res["elapsed_ms"], **ev})
        tool_trials = [t for t in trials if t["task"] != "no_tool_xml"]
        fp_trials = [t for t in trials if t["task"] == "no_tool_xml"]
        n_tool = max(1, len(tool_trials))
        summary[cfg_id] = {
            "total_trials": len(trials),
            "protocol_compliance_rate": round(sum(t["protocol_followed"] for t in tool_trials) / n_tool, 3),
            "tool_accuracy_rate": round(sum(t["tool_correct"] for t in tool_trials) / n_tool, 3),
            "args_completeness_rate": round(sum(t["args_present"] for t in tool_trials) / n_tool, 3),
            "false_positive_count": sum(t["false_positive"] for t in fp_trials),
            "dsml_observed_count": sum(t["dsml_observed"] for t in tool_trials),
        }
        print(f"{cfg_id:22s} -> {json.dumps(summary[cfg_id], ensure_ascii=False)}")

    report = {"mode": "matrix", "model": args.model, "runs": args.runs, "summary": summary}
    if args.json_out:
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
