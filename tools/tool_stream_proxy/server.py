"""Zero-dependency local loopback HTTP/SSE translating proxy for buffered tool-calling models.

Routes requests based on shared Runtime V2 `model_profiles`:
- Models with `tool_argument_streaming == "buffered"` and `long_content_transport == "text_stream"`
  (when the incoming request contains non-empty `tools`): rewrites request to random-sentinel
  text-only streaming and translates `delta.content` back into native OpenAI `delta.tool_calls`.
- All other models, requests without `tools`, and non-chat endpoints: raw byte pass-through.

Security:
- Binds strictly to 127.0.0.1 by default.
- Never logs Authorization/API keys or payload contents.
"""
from __future__ import annotations

import http.client
import http.server
import json
import ssl
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .profiles import load_model_profiles, resolve_model_profile, should_translate_tools
from .protocol import (
    IncompleteToolCallError,
    StreamTranslator,
    extract_allowed_tool_names,
    generate_sentinel_token,
    transform_request_body,
)

HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
})


@dataclass
class ProxyConfig:
    upstream_base_url: str
    listen_host: str = "127.0.0.1"
    listen_port: int = 18080
    provider_id: str | None = None
    policy_path: Path | None = None
    extra_profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    upstream_timeout_s: float = 300.0
    keepalive_interval_s: float = 2.0
    insecure_tls: bool = False
    emit_chunk_size: int = 16384
    verbose: bool = False


class ProxyStats:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.translated_requests = 0
        self.passthrough_requests = 0
        self.tool_calls_emitted = 0
        self.incomplete_aborts = 0
        self.upstream_errors = 0

    def inc(self, attr: str, delta: int = 1) -> None:
        with self._lock:
            setattr(self, attr, getattr(self, attr) + delta)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "translated_requests": self.translated_requests,
                "passthrough_requests": self.passthrough_requests,
                "tool_calls_emitted": self.tool_calls_emitted,
                "incomplete_aborts": self.incomplete_aborts,
                "upstream_errors": self.upstream_errors,
            }


def _join_upstream_path(base_path: str, req_path: str) -> str:
    """Join upstream base path (e.g. '/v1') with incoming path without duplicating '/v1'."""
    base = base_path.rstrip("/")
    parsed_req = urllib.parse.urlsplit(req_path)
    p = parsed_req.path
    if base and (p == base or p.startswith(base + "/")):
        full_path = p
    else:
        full_path = f"{base}/{p.lstrip('/')}" if base else p
    if parsed_req.query:
        return f"{full_path}?{parsed_req.query}"
    return full_path


def _open_upstream(
    parsed_url: urllib.parse.SplitResult,
    timeout_s: float,
    insecure_tls: bool,
) -> http.client.HTTPConnection:
    host = parsed_url.hostname or "127.0.0.1"
    if parsed_url.scheme == "https":
        port = parsed_url.port or 443
        ctx = ssl.create_default_context()
        if insecure_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return http.client.HTTPSConnection(host, port, timeout=timeout_s, context=ctx)
    port = parsed_url.port or 80
    return http.client.HTTPConnection(host, port, timeout=timeout_s)


def _iter_sse_lines(resp: http.client.HTTPResponse):
    """Yield decoded lines incrementally from an HTTPResponse without waiting for EOF."""
    buf = bytearray()
    while True:
        chunk = resp.read1(4096) if hasattr(resp, "read1") else resp.read(4096)
        if not chunk:
            if buf:
                yield bytes(buf).decode("utf-8", errors="replace")
            break
        buf.extend(chunk)
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                break
            line = bytes(buf[: nl + 1]).decode("utf-8", errors="replace")
            del buf[: nl + 1]
            yield line


def _build_sse_chunk(
    chunk_id: str,
    created: int,
    model: str,
    delta: dict[str, Any],
    finish_reason: str | None = None,
    usage: dict[str, Any] | None = None,
) -> bytes:
    payload: dict[str, Any] = {
        "id": chunk_id,
        "object": "chat.completion.chunk",
        "created": created,
        "model": model,
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
    }
    if usage is not None:
        payload["usage"] = usage
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


class ToolStreamProxyServer(http.server.ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, config: ProxyConfig):
        self.config = config
        self.upstream_parsed = urllib.parse.urlsplit(config.upstream_base_url)
        if self.upstream_parsed.scheme not in ("http", "https") or not self.upstream_parsed.hostname:
            raise ValueError(f"Invalid upstream_base_url: {config.upstream_base_url}")
        profiles = load_model_profiles(config.policy_path)
        for k, v in config.extra_profiles.items():
            if isinstance(v, dict):
                profiles[k] = {**profiles.get("default", {}), **v}
        self.profiles = profiles
        self.stats = ProxyStats()
        super().__init__((config.listen_host, config.listen_port), ToolStreamProxyHandler)


class ToolStreamProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: ToolStreamProxyServer  # type: ignore[assignment]

    def log_message(self, fmt: str, *args: Any) -> None:
        if self.server.config.verbose:
            sys.stderr.write(f"[tool-stream-proxy] {fmt % args}\n")

    def _read_request_body(self) -> bytes:
        cl = self.headers.get("Content-Length")
        if cl is not None:
            return self.rfile.read(int(cl))
        if (self.headers.get("Transfer-Encoding") or "").lower() == "chunked":
            chunks: list[bytes] = []
            while True:
                size_line = self.rfile.readline().strip()
                if not size_line:
                    break
                size = int(size_line.split(b";", 1)[0], 16)
                if size == 0:
                    self.rfile.readline()
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.read(2)  # trailing CRLF
            return b"".join(chunks)
        return b""

    def _forward_headers(self, *, strip_encoding: bool = False) -> dict[str, str]:
        out: dict[str, str] = {}
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in HOP_BY_HOP_HEADERS:
                continue
            if strip_encoding and lk == "accept-encoding":
                continue
            out[k] = v
        if strip_encoding:
            out["Accept-Encoding"] = "identity"
        return out

    def _write_json(self, status: int, obj: dict[str, Any]) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)
        self.wfile.flush()

    def _passthrough(self, method: str, raw_body: bytes | None) -> None:
        self.server.stats.inc("passthrough_requests")
        cfg = self.server.config
        upstream_path = _join_upstream_path(self.server.upstream_parsed.path, self.path)
        headers = self._forward_headers(strip_encoding=False)
        if raw_body is not None:
            headers["Content-Length"] = str(len(raw_body))
        conn = _open_upstream(self.server.upstream_parsed, cfg.upstream_timeout_s, cfg.insecure_tls)
        try:
            conn.request(method, upstream_path, body=raw_body, headers=headers)
            resp = conn.getresponse()
            self.send_response(resp.status, resp.reason)
            is_sse = "text/event-stream" in (resp.getheader("Content-Type") or "").lower()
            has_cl = resp.getheader("Content-Length") is not None
            for hk, hv in resp.getheaders():
                if hk.lower() in HOP_BY_HOP_HEADERS:
                    continue
                if is_sse and hk.lower() == "content-length":
                    continue
                self.send_header(hk, hv)
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                chunk = resp.read1(8192) if hasattr(resp, "read1") else resp.read(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
            if not has_cl and not is_sse:
                self.close_connection = True
        except Exception as exc:
            self.server.stats.inc("upstream_errors")
            try:
                self._write_json(502, {"error": {"message": f"upstream_proxy_error: {type(exc).__name__}", "type": "proxy_error"}})
            except Exception:
                pass
        finally:
            conn.close()

    def _handle_translated_chat(self, body: dict[str, Any], profile: dict[str, Any]) -> None:
        self.server.stats.inc("translated_requests")
        cfg = self.server.config
        token = generate_sentinel_token()
        allowed_tools = extract_allowed_tool_names(body.get("tools"))
        translated_body = transform_request_body(
            body,
            token,
            preserve_reasoning_content=profile.get("preserve_reasoning_content", True) is not False,
        )
        is_stream = bool(translated_body.get("stream", False))
        raw_out = json.dumps(translated_body, ensure_ascii=False).encode("utf-8")

        upstream_path = _join_upstream_path(self.server.upstream_parsed.path, self.path)
        headers = self._forward_headers(strip_encoding=True)
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw_out))

        conn = _open_upstream(self.server.upstream_parsed, cfg.upstream_timeout_s, cfg.insecure_tls)
        try:
            conn.request("POST", upstream_path, body=raw_out, headers=headers)
            resp = conn.getresponse()
            if resp.status != 200:
                self.server.stats.inc("upstream_errors")
                err_bytes = resp.read()
                self.send_response(resp.status, resp.reason)
                ct = resp.getheader("Content-Type") or "application/json"
                self.send_header("Content-Type", ct)
                self.send_header("Content-Length", str(len(err_bytes)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(err_bytes)
                self.wfile.flush()
                return

            if not is_stream:
                self._finish_non_streaming(resp, token, allowed_tools, str(body.get("model") or ""))
                return

            self._finish_streaming(resp, token, allowed_tools, str(body.get("model") or ""))
        except BrokenPipeError:
            self.close_connection = True
        except Exception as exc:
            self.server.stats.inc("upstream_errors")
            try:
                self._write_json(502, {"error": {"message": f"upstream_translation_error: {type(exc).__name__}", "type": "proxy_error"}})
            except Exception:
                self.close_connection = True
        finally:
            conn.close()

    def _finish_non_streaming(
        self,
        resp: http.client.HTTPResponse,
        token: str,
        allowed_tools: set[str],
        req_model: str,
    ) -> None:
        raw = resp.read()
        data = json.loads(raw.decode("utf-8"))
        choices = data.get("choices") or []
        if not choices:
            self._write_json(200, data)
            return
        choice = choices[0]
        msg = choice.get("message") or {}
        content = msg.get("content") or ""
        translator = StreamTranslator(
            token=token,
            allowed_tools=allowed_tools,
            emit_chunk_size=self.server.config.emit_chunk_size,
        )
        deltas = translator.feed_content(content)
        try:
            tail_deltas, final_reason = translator.finalize(
                choice.get("finish_reason") or "stop", stream_eof_clean=True
            )
        except IncompleteToolCallError:
            self.server.stats.inc("incomplete_aborts")
            self._write_json(
                502,
                {
                    "error": {
                        "message": "incomplete tool call in translated upstream response",
                        "type": "provider.transport",
                        "code": "INCOMPLETE_TOOL_CALL",
                    }
                },
            )
            return

        text_parts = [d["content"] for d in (deltas + tail_deltas) if "content" in d]
        new_msg = dict(msg)
        if translator.emitted_calls:
            self.server.stats.inc("tool_calls_emitted", len(translator.emitted_calls))
            new_msg["content"] = "".join(text_parts) if text_parts else None
            new_msg["tool_calls"] = [
                {
                    "id": tc.call_id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments, ensure_ascii=False),
                    },
                }
                for tc in translator.emitted_calls
            ]
        else:
            new_msg["content"] = "".join(text_parts)
        choice["message"] = new_msg
        choice["finish_reason"] = final_reason
        data.setdefault("model", req_model)
        self._write_json(200, data)

    def _finish_streaming(
        self,
        resp: http.client.HTTPResponse,
        token: str,
        allowed_tools: set[str],
        req_model: str,
    ) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        translator = StreamTranslator(
            token=token,
            allowed_tools=allowed_tools,
            emit_chunk_size=self.server.config.emit_chunk_size,
        )
        chunk_id = f"chatcmpl-tt-{token}"
        created = int(time.time())
        model_name = req_model
        role_sent = False
        upstream_finish_reason: str | None = None
        seen_done = False
        last_usage: dict[str, Any] | None = None
        last_write_t = time.monotonic()
        keepalive_s = max(0.2, self.server.config.keepalive_interval_s)

        def write_delta(delta: dict[str, Any], finish_reason: str | None = None, usage: dict[str, Any] | None = None) -> None:
            nonlocal role_sent, last_write_t
            payload_delta = dict(delta)
            if not role_sent and finish_reason is None:
                payload_delta.setdefault("role", "assistant")
                role_sent = True
            self.wfile.write(_build_sse_chunk(chunk_id, created, model_name, payload_delta, finish_reason, usage))
            self.wfile.flush()
            last_write_t = time.monotonic()

        for raw_line in _iter_sse_lines(resp):
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith(":"):
                continue
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                seen_done = True
                break
            try:
                obj = json.loads(data_str)
            except json.JSONDecodeError:
                continue
            if isinstance(obj.get("id"), str) and obj["id"]:
                chunk_id = obj["id"]
            if isinstance(obj.get("created"), int):
                created = obj["created"]
            if isinstance(obj.get("model"), str) and obj["model"]:
                model_name = obj["model"]
            if isinstance(obj.get("usage"), dict):
                last_usage = obj["usage"]

            choices = obj.get("choices") or []
            if not choices:
                continue
            choice = choices[0]
            if choice.get("finish_reason") is not None:
                upstream_finish_reason = str(choice["finish_reason"])
            delta = choice.get("delta") or {}

            # 1. Strictly isolate reasoning_content / reasoning from sentinel parser.
            reasoning_out: dict[str, Any] = {}
            for rk in ("reasoning_content", "reasoning"):
                if isinstance(delta.get(rk), str) and delta[rk]:
                    reasoning_out[rk] = delta[rk]
            if reasoning_out:
                write_delta(reasoning_out)

            # 2. Feed delta.content into deterministic sentinel translator.
            content_piece = delta.get("content")
            if isinstance(content_piece, str) and content_piece:
                emitted = translator.feed_content(content_piece)
                for d in emitted:
                    write_delta(d)
                if not emitted and translator.in_tool_call:
                    now = time.monotonic()
                    if now - last_write_t >= keepalive_s:
                        self.wfile.write(b": tt-keepalive\n\n")
                        self.wfile.flush()
                        last_write_t = now

        # Stream EOF reached: verify clean completion before emitting finish_reason.
        eof_clean = seen_done or upstream_finish_reason is not None
        try:
            tail_deltas, final_reason = translator.finalize(
                upstream_finish_reason, stream_eof_clean=eof_clean
            )
        except IncompleteToolCallError as exc:
            self.server.stats.inc("incomplete_aborts")
            # Emit explicit SSE error object and close WITHOUT finish_reason:tool_calls or [DONE]
            # so OpenCode aborts the turn and NEVER applies a half-written file.
            err_event = {
                "error": {
                    "message": f"Incomplete translated tool call: {exc}",
                    "type": "provider.transport",
                    "code": "INCOMPLETE_TOOL_CALL",
                }
            }
            self.wfile.write(f"data: {json.dumps(err_event, ensure_ascii=False)}\n\n".encode("utf-8"))
            self.wfile.flush()
            return

        if translator.emitted_calls:
            self.server.stats.inc("tool_calls_emitted", len(translator.emitted_calls))

        for d in tail_deltas:
            write_delta(d)
        write_delta({}, finish_reason=final_reason, usage=last_usage)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def do_GET(self) -> None:
        if self.path == "/health":
            self._write_json(
                200,
                {
                    "status": "ok",
                    "upstream_host": self.server.upstream_parsed.hostname,
                    "provider_id": self.server.config.provider_id,
                    "profiles": sorted(self.server.profiles.keys()),
                    "stats": self.server.stats.snapshot(),
                },
            )
            return
        self._passthrough("GET", None)

    def do_POST(self) -> None:
        raw_body = self._read_request_body()
        req_path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        if req_path.endswith("/chat/completions"):
            try:
                body = json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = None
            if isinstance(body, dict) and isinstance(body.get("tools"), list) and len(body["tools"]) > 0:
                provider_hdr = self.headers.get("X-ThinkTank-Provider") or self.server.config.provider_id
                _key, profile = resolve_model_profile(
                    body.get("model"),
                    self.server.profiles,
                    provider=provider_hdr,
                )
                if should_translate_tools(profile):
                    self._handle_translated_chat(body, profile)
                    return
        self._passthrough("POST", raw_body)
