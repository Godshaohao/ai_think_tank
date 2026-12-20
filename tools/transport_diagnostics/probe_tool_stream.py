#!/usr/bin/env python3
"""Zero-dependency OpenAI-compatible transport & text-tool protocol probe.

Runs up to 4 controlled experiments against a target model endpoint (e.g.
dsv4.1-flash-1017-nx14) to measure:
  1. tools_text_only    : tools present, prompt asks for long plain text (no tool call)
  2. tool_choice_none   : tools present + tool_choice="none", long plain text
  3. no_tools_text      : tools omitted, long plain text
  4. sentinel_protocol  : tools omitted, tests model compliance with the random-sentinel
                          header+raw-body protocol for a 10KB Python / 50KB HTML write

Never logs API keys. Uses Python 3 standard library only.
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import ssl
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

# Allow importing shared sentinel protocol when run from repo root
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "tools"))


DUMMY_WRITE_TOOL = [
    {
        "type": "function",
        "function": {
            "name": "write",
            "description": "Write complete file content to disk.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    }
]


def _make_ssl_context(insecure: bool) -> ssl.SSLContext | None:
    if not insecure:
        return None
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def stream_chat_completion(
    base_url: str,
    api_key: str,
    payload: dict[str, Any],
    timeout_s: float = 120.0,
    insecure: bool = False,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + "/chat/completions"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
    }
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    t0 = time.monotonic()
    first_byte_ms: float | None = None
    first_content_ms: float | None = None
    first_reasoning_ms: float | None = None
    first_tool_ms: float | None = None
    max_gap_ms = 0.0
    last_event_t = t0

    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_chunks = 0
    sse_events = 0
    finish_reason: str | None = None
    usage: dict[str, Any] | None = None
    http_status: int | None = None
    error_text: str | None = None

    try:
        with urllib.request.urlopen(req, timeout=timeout_s, context=_make_ssl_context(insecure)) as resp:
            http_status = resp.status
            for raw_line in resp:
                now = time.monotonic()
                if first_byte_ms is None:
                    first_byte_ms = round((now - t0) * 1000.0, 1)
                gap_ms = (now - last_event_t) * 1000.0
                if gap_ms > max_gap_ms:
                    max_gap_ms = gap_ms
                last_event_t = now

                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data:"):
                    continue
                body = line[5:].strip()
                if body == "[DONE]":
                    break
                try:
                    obj = json.loads(body)
                except json.JSONDecodeError:
                    continue
                sse_events += 1
                if isinstance(obj.get("usage"), dict):
                    usage = obj["usage"]
                choices = obj.get("choices") or []
                if not choices:
                    continue
                choice = choices[0]
                if choice.get("finish_reason") is not None:
                    finish_reason = str(choice["finish_reason"])
                delta = choice.get("delta") or {}
                c = delta.get("content")
                if isinstance(c, str) and c:
                    if first_content_ms is None:
                        first_content_ms = round((now - t0) * 1000.0, 1)
                    content_parts.append(c)
                r = delta.get("reasoning_content") or delta.get("reasoning")
                if isinstance(r, str) and r:
                    if first_reasoning_ms is None:
                        first_reasoning_ms = round((now - t0) * 1000.0, 1)
                    reasoning_parts.append(r)
                tc = delta.get("tool_calls")
                if tc:
                    if first_tool_ms is None:
                        first_tool_ms = round((now - t0) * 1000.0, 1)
                    tool_chunks += 1
    except urllib.error.HTTPError as exc:
        http_status = exc.code
        try:
            error_text = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            error_text = str(exc)
    except Exception as exc:
        error_text = f"{type(exc).__name__}: {exc}"

    elapsed_ms = round((time.monotonic() - t0) * 1000.0, 1)
    content = "".join(content_parts)
    reasoning = "".join(reasoning_parts)
    return {
        "http_status": http_status,
        "ok": http_status == 200 and error_text is None,
        "elapsed_ms": elapsed_ms,
        "first_byte_ms": first_byte_ms,
        "first_content_ms": first_content_ms,
        "first_reasoning_ms": first_reasoning_ms,
        "first_tool_ms": first_tool_ms,
        "max_gap_ms": round(max_gap_ms, 1),
        "sse_events": sse_events,
        "content_chars": len(content),
        "reasoning_chars": len(reasoning),
        "tool_chunks": tool_chunks,
        "finish_reason": finish_reason,
        "usage": usage,
        "error": error_text,
        "_content": content,
    }


def build_cases(model: str, target_chars: int) -> list[tuple[str, dict[str, Any], str | None]]:
    long_prompt = (
        f"Generate a standalone, syntactically valid Python module of approximately {target_chars} characters "
        "containing pure functions for matrix math, CSV parsing, and unit test helpers. "
        "Output ONLY plain text code, do NOT call any tools."
    )
    tok = secrets.token_hex(4)
    sentinel_system = (
        "When calling a tool, emit ONLY this exact block format with NO markdown fences around markers:\n"
        f"<<<TT_CALL_{tok}>>>\n"
        '{"name": "write", "arguments": {"path": "probe_output.py"}}\n'
        f"<<<TT_FIELD_{tok}:content>>>\n"
        "<raw unescaped file content>\n"
        f"<<<TT_END_{tok}>>>\n"
        "Available tool: write(path: string, content: string)."
    )
    sentinel_user = (
        f"Use the write tool protocol to write `probe_output.py` with a valid Python module "
        f"of approximately {target_chars} characters (include functions with docstrings, type hints, and edge-case checks)."
    )

    return [
        (
            "1_tools_text_only",
            {
                "model": model,
                "stream": True,
                "tools": DUMMY_WRITE_TOOL,
                "messages": [{"role": "user", "content": long_prompt}],
            },
            None,
        ),
        (
            "2_tool_choice_none",
            {
                "model": model,
                "stream": True,
                "tools": DUMMY_WRITE_TOOL,
                "tool_choice": "none",
                "messages": [{"role": "user", "content": long_prompt}],
            },
            None,
        ),
        (
            "3_no_tools_text",
            {
                "model": model,
                "stream": True,
                "messages": [{"role": "user", "content": long_prompt}],
            },
            None,
        ),
        (
            "4_sentinel_protocol",
            {
                "model": model,
                "stream": True,
                "messages": [
                    {"role": "system", "content": sentinel_system},
                    {"role": "user", "content": sentinel_user},
                ],
            },
            tok,
        ),
    ]


def verify_sentinel_output(content: str, token: str) -> dict[str, Any]:
    start_m = f"<<<TT_CALL_{token}>>>"
    field_m = f"<<<TT_FIELD_{token}:content>>>"
    end_m = f"<<<TT_END_{token}>>>"
    i_start = content.find(start_m)
    i_field = content.find(field_m, i_start + len(start_m)) if i_start >= 0 else -1
    i_end = content.find(end_m, i_field + len(field_m)) if i_field >= 0 else -1
    if i_start < 0 or i_field < 0 or i_end < 0:
        return {
            "parsed": False,
            "has_start": i_start >= 0,
            "has_field": i_field >= 0,
            "has_end": i_end >= 0,
            "python_syntax_ok": False,
            "extracted_chars": 0,
        }
    header_raw = content[i_start + len(start_m) : i_field].strip()
    body = content[i_field + len(field_m) : i_end]
    if body.startswith("\r\n"):
        body = body[2:]
    elif body.startswith("\n"):
        body = body[1:]
    if body.endswith("\r\n"):
        body = body[:-2]
    elif body.endswith("\n"):
        body = body[:-1]
    try:
        header = json.loads(header_raw)
        header_ok = isinstance(header, dict) and header.get("name") == "write"
    except json.JSONDecodeError:
        header_ok = False
    syntax_ok = False
    if header_ok and body.strip():
        try:
            compile(body, "probe_output.py", "exec")
            syntax_ok = True
        except SyntaxError:
            syntax_ok = False
    return {
        "parsed": header_ok,
        "has_start": True,
        "has_field": True,
        "has_end": True,
        "extracted_chars": len(body),
        "python_syntax_ok": syntax_ok,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Probe OpenAI-compatible tool-streaming & sentinel text protocol.")
    ap.add_argument("--base-url", required=True, help="OpenAI-compatible base URL ending in /v1")
    ap.add_argument("--model", required=True, help="Model ID (e.g. dsv4.1-flash-1017-nx14)")
    ap.add_argument("--api-key-env", default="OPENAI_API_KEY", help="Env var holding API key (default: OPENAI_API_KEY)")
    ap.add_argument("--target-chars", type=int, default=10000, help="Target code length in chars (default: 10000)")
    ap.add_argument("--timeout", type=float, default=120.0, help="Per-case HTTP timeout in seconds")
    ap.add_argument("--insecure", action="store_true", help="Disable TLS certificate verification for internal self-signed gateways")
    ap.add_argument("--only", nargs="*", help="Optional subset of case names to run")
    ap.add_argument("--json-out", type=Path, help="Optional path to write full JSON summary")
    args = ap.parse_args(argv)

    api_key = os.environ.get(args.api_key_env, "")
    cases = build_cases(args.model, args.target_chars)
    if args.only:
        wanted = set(args.only)
        cases = [c for c in cases if c[0] in wanted]

    results: list[dict[str, Any]] = []
    for name, payload, token in cases:
        res = stream_chat_completion(
            args.base_url, api_key, payload, timeout_s=args.timeout, insecure=args.insecure
        )
        raw_content = res.pop("_content", "")
        entry = {"case": name, **res}
        if token is not None:
            entry["sentinel_check"] = verify_sentinel_output(raw_content, token)
        results.append(entry)
        status = "OK" if entry["ok"] else f"FAIL({entry['http_status']})"
        extra = ""
        if "sentinel_check" in entry:
            sc = entry["sentinel_check"]
            extra = f" parsed={sc['parsed']} syntax={sc['python_syntax_ok']} body={sc['extracted_chars']}c"
        print(
            f"[{status}] {name:20s} elapsed={entry['elapsed_ms']:7.1f}ms "
            f"ttfb={entry['first_byte_ms']}ms max_gap={entry['max_gap_ms']:6.1f}ms "
            f"content={entry['content_chars']}c reasoning={entry['reasoning_chars']}c "
            f"finish={entry['finish_reason']}{extra}"
        )
        if entry["error"]:
            print(f"    error: {entry['error']}")

    report = {
        "model": args.model,
        "target_chars": args.target_chars,
        "results": results,
    }
    if args.json_out:
        args.json_out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
