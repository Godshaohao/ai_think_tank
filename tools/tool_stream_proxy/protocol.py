"""Deterministic per-request random-sentinel text-tool wire protocol.

Translates OpenAI `/v1/chat/completions` `tools` definitions and multi-turn tool history
into normal streaming text, then parses `delta.content` chunks back into native OpenAI
`delta.tool_calls` SSE chunks.

Key invariants:
- Per-request random 8-hex sentinel token prevents accidental collisions with arbitrary
  HTML/XML/Markdown/Python/C/Shell source payloads.
- Header JSON + raw unescaped body fields (`<<<TT_FIELD_<tok>:<name>>>>`) eliminate
  JSON-escaping corruption on 10KB-100KB code/HTML payloads.
- `reasoning_content` / `reasoning` deltas are strictly isolated and NEVER parsed for
  tool sentinels.
- Incomplete/unterminated tool calls at EOF or mid-stream disconnect raise
  `IncompleteToolCallError` so OpenCode NEVER receives a partial `tool_calls` completion.
"""
from __future__ import annotations

import copy
import json
import re
import secrets
from dataclasses import dataclass, field
from typing import Any

# Fields commonly carrying large multiline source/HTML/diff/script payloads.
RAW_BODY_FIELD_HINTS = frozenset({
    "content",
    "oldString",
    "newString",
    "old_string",
    "new_string",
    "patchText",
    "patch",
    "diff",
    "code",
    "command",
    "prompt",
    "text",
    "body",
})


class IncompleteToolCallError(RuntimeError):
    """Raised when upstream ends mid-tool-call without closing sentinel."""


@dataclass
class ParsedToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]


def generate_sentinel_token() -> str:
    return secrets.token_hex(4)


def _call_start(token: str) -> str:
    return f"<<<TT_CALL_{token}>>>"


def _field_prefix(token: str) -> str:
    return f"<<<TT_FIELD_{token}:"


def _call_end(token: str) -> str:
    return f"<<<TT_END_{token}>>>"


def _field_marker(token: str, field_name: str) -> str:
    return f"<<<TT_FIELD_{token}:{field_name}>>>"


def _strip_single_edge_newlines(text: str) -> str:
    """Strip at most one structural newline right after field header and before next marker."""
    if text.startswith("\r\n"):
        text = text[2:]
    elif text.startswith("\n"):
        text = text[1:]
    if text.endswith("\r\n"):
        text = text[:-2]
    elif text.endswith("\n"):
        text = text[:-1]
    return text


def _should_use_raw_field(name: str, value: Any) -> bool:
    return isinstance(value, str) and (
        name in RAW_BODY_FIELD_HINTS or "\n" in value or len(value) >= 160
    )


def format_tool_call_as_text(name: str, arguments: dict[str, Any], token: str) -> str:
    """Render a tool call into the exact sentinel wire format (for multi-turn history)."""
    header_args: dict[str, Any] = {}
    raw_fields: list[tuple[str, str]] = []
    for k, v in arguments.items():
        if _should_use_raw_field(k, v):
            raw_fields.append((k, v))
        else:
            header_args[k] = v
    header_json = json.dumps({"name": name, "arguments": header_args}, ensure_ascii=False)
    lines = [_call_start(token), header_json]
    for fk, fv in raw_fields:
        lines.append(_field_marker(token, fk))
        lines.append(fv)
    lines.append(_call_end(token))
    return "\n".join(lines)


def _summarize_tool_schema(tool: dict[str, Any]) -> dict[str, Any]:
    fn = tool.get("function") if tool.get("type") == "function" else tool
    if not isinstance(fn, dict):
        return {}
    return {
        "name": fn.get("name"),
        "description": fn.get("description", ""),
        "parameters": fn.get("parameters", {"type": "object", "properties": {}}),
    }


def extract_allowed_tool_names(tools: list[dict[str, Any]] | None) -> set[str]:
    names: set[str] = set()
    if not isinstance(tools, list):
        return names
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if tool.get("type") == "function" else tool
        if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"]:
            names.add(fn["name"])
    return names


def build_protocol_system_prompt(tools: list[dict[str, Any]], token: str) -> str:
    schemas = [_summarize_tool_schema(t) for t in tools if isinstance(t, dict)]
    schemas = [s for s in schemas if s.get("name")]
    schema_json = json.dumps(schemas, ensure_ascii=False, separators=(",", ":"))
    start = _call_start(token)
    end = _call_end(token)
    fld_content = _field_marker(token, "content")
    fld_old = _field_marker(token, "oldString")
    fld_new = _field_marker(token, "newString")

    return (
        "[ThinkTank Text-Tool Transport Protocol]\n"
        "Native tool_calls are disabled on this transport. Whenever you need to call any tool, "
        "emit one or more exact sentinel blocks directly in your assistant response text (NEVER wrap "
        "sentinel markers in markdown code fences, and NEVER put sentinel blocks inside reasoning/thinking).\n"
        "\n"
        "Format for a short tool call (all arguments in JSON header):\n"
        f"{start}\n"
        '{"name":"read","arguments":{"path":"src/app.py"}}\n'
        f"{end}\n"
        "\n"
        "Format for a tool call with large/multiline text fields (e.g. write.content, edit.oldString/"
        "newString, apply_patch.patchText, shell.command, execute.code) — put small args in JSON header "
        "and emit each large string RAW and UNESCAPED after its field marker:\n"
        f"{start}\n"
        '{"name":"write","arguments":{"path":"report.html"}}\n'
        f"{fld_content}\n"
        "<!doctype html>...raw unescaped content...\n"
        f"{end}\n"
        "\n"
        f"Edit example with multiple raw fields ({fld_old} and {fld_new}):\n"
        f"{start}\n"
        '{"name":"edit","arguments":{"path":"src/parser.py"}}\n'
        f"{fld_old}\n"
        "exact old lines\n"
        f"{fld_new}\n"
        "exact new lines\n"
        f"{end}\n"
        "\n"
        "Rules:\n"
        "1. Emit ONLY declared tool names from Available Tools below.\n"
        "2. Raw field content MUST NOT be JSON-escaped; a single newline immediately after a field "
        "marker and a single newline immediately before the next marker are framing syntax.\n"
        "3. Multiple tool calls may be emitted sequentially in one turn.\n"
        "4. If no tool is needed, reply in normal plain text without sentinel markers.\n"
        "\n"
        f"Available Tools JSON: {schema_json}"
    )


def _content_to_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"])
                else:
                    parts.append(json.dumps(item, ensure_ascii=False))
        return "\n".join(parts)
    return json.dumps(content, ensure_ascii=False)


def transform_request_body(
    body: dict[str, Any],
    token: str,
    *,
    preserve_reasoning_content: bool = True,
) -> dict[str, Any]:
    """Rewrite an OpenAI `/v1/chat/completions` body to text-only tool transport."""
    out = copy.deepcopy(body)
    tools = out.pop("tools", None) or []
    out.pop("tool_choice", None)
    out.pop("parallel_tool_calls", None)
    out.pop("functions", None)
    out.pop("function_call", None)

    proto_prompt = build_protocol_system_prompt(tools, token)
    raw_messages = out.get("messages") or []
    new_messages: list[dict[str, Any]] = []
    tool_id_to_name: dict[str, str] = {}

    for msg in raw_messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            text_parts: list[str] = []
            existing_text = _content_to_text(msg.get("content"))
            if existing_text:
                text_parts.append(existing_text)
            for tc in msg.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                fn = tc.get("function") or {}
                fn_name = str(fn.get("name") or "")
                tc_id = str(tc.get("id") or "")
                if tc_id and fn_name:
                    tool_id_to_name[tc_id] = fn_name
                raw_args = fn.get("arguments")
                if isinstance(raw_args, str):
                    try:
                        parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                    except json.JSONDecodeError:
                        parsed_args = {"_raw_arguments": raw_args}
                elif isinstance(raw_args, dict):
                    parsed_args = raw_args
                else:
                    parsed_args = {}
                if not isinstance(parsed_args, dict):
                    parsed_args = {"value": parsed_args}
                if fn_name:
                    text_parts.append(format_tool_call_as_text(fn_name, parsed_args, token))
            rewritten: dict[str, Any] = {
                "role": "assistant",
                "content": "\n".join(text_parts),
            }
            if preserve_reasoning_content:
                for rk in ("reasoning_content", "reasoning"):
                    if rk in msg and msg[rk] is not None:
                        rewritten[rk] = msg[rk]
            new_messages.append(rewritten)
        elif role == "tool":
            tc_id = str(msg.get("tool_call_id") or "")
            fn_name = str(msg.get("name") or tool_id_to_name.get(tc_id) or "unknown")
            result_text = _content_to_text(msg.get("content"))
            wrapped = f"[Tool Result id={tc_id} name={fn_name}]\n{result_text}\n[/Tool Result]"
            # Merge adjacent synthetic tool-result user turns to keep clean user/assistant alternation.
            if (
                new_messages
                and new_messages[-1].get("role") == "user"
                and isinstance(new_messages[-1].get("content"), str)
                and new_messages[-1]["content"].startswith("[Tool Result ")
            ):
                new_messages[-1]["content"] += "\n\n" + wrapped
            else:
                new_messages.append({"role": "user", "content": wrapped})
        else:
            cleaned = dict(msg)
            if not preserve_reasoning_content:
                cleaned.pop("reasoning_content", None)
                cleaned.pop("reasoning", None)
            new_messages.append(cleaned)

    # Append protocol specification to the last existing system message or prepend a new one.
    if new_messages and new_messages[0].get("role") == "system" and isinstance(new_messages[0].get("content"), str):
        new_messages[0]["content"] = new_messages[0]["content"].rstrip() + "\n\n" + proto_prompt
    else:
        new_messages.insert(0, {"role": "system", "content": proto_prompt})

    out["messages"] = new_messages
    return out


def parse_call_block(
    block_body: str,
    token: str,
    allowed_tools: set[str],
) -> tuple[ParsedToolCall | None, str | None]:
    """Parse interior of a `<<<TT_CALL_tok>>> ... <<<TT_END_tok>>>` block."""
    field_re = re.compile(rf"<<<TT_FIELD_{re.escape(token)}:([A-Za-z0-9_.\-]+)>>>")
    matches = list(field_re.finditer(block_body))
    if matches:
        header_raw = block_body[: matches[0].start()].strip()
    else:
        header_raw = block_body.strip()

    if not header_raw:
        return None, "empty_header"
    try:
        header = json.loads(header_raw)
    except json.JSONDecodeError as exc:
        return None, f"invalid_header_json: {exc.msg}"

    if not isinstance(header, dict):
        return None, "header_not_object"
    name = header.get("name")
    if not isinstance(name, str) or not name:
        return None, "missing_tool_name"
    if allowed_tools and name not in allowed_tools:
        return None, f"undeclared_tool:{name}"

    arguments = header.get("arguments")
    if arguments is None:
        arguments = {}
    elif isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            return None, "invalid_arguments_string"
    if not isinstance(arguments, dict):
        return None, "arguments_not_object"
    merged_args = dict(arguments)

    for idx, m in enumerate(matches):
        field_name = m.group(1)
        val_start = m.end()
        val_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(block_body)
        raw_val = _strip_single_edge_newlines(block_body[val_start:val_end])
        merged_args[field_name] = raw_val

    call_id = f"call_tt_{secrets.token_hex(6)}"
    return ParsedToolCall(call_id=call_id, name=name, arguments=merged_args), None


def _partial_prefix_len(text: str, marker: str) -> int:
    """Return longest suffix of `text` that is a proper prefix of `marker`."""
    max_k = min(len(text), len(marker) - 1)
    for k in range(max_k, 0, -1):
        if text.endswith(marker[:k]):
            return k
    return 0


@dataclass
class StreamTranslator:
    """Streaming state machine converting text sentinel blocks into OpenAI tool_calls deltas."""

    token: str
    allowed_tools: set[str]
    emit_chunk_size: int = 16384
    state: str = field(default="OUTSIDE", init=False)
    _buf: str = field(default="", init=False)
    tool_index: int = field(default=0, init=False)
    emitted_calls: list[ParsedToolCall] = field(default_factory=list, init=False)
    parse_errors: list[str] = field(default_factory=list, init=False)

    @property
    def in_tool_call(self) -> bool:
        return self.state == "IN_CALL"

    def _encode_tool_call_deltas(self, call: ParsedToolCall) -> list[dict[str, Any]]:
        idx = self.tool_index
        self.tool_index += 1
        self.emitted_calls.append(call)
        args_json = json.dumps(call.arguments, ensure_ascii=False)
        step = max(256, self.emit_chunk_size)
        deltas: list[dict[str, Any]] = []
        first_piece = args_json[:step]
        deltas.append(
            {
                "tool_calls": [
                    {
                        "index": idx,
                        "id": call.call_id,
                        "type": "function",
                        "function": {"name": call.name, "arguments": first_piece},
                    }
                ]
            }
        )
        for pos in range(step, len(args_json), step):
            deltas.append(
                {
                    "tool_calls": [
                        {
                            "index": idx,
                            "function": {"arguments": args_json[pos : pos + step]},
                        }
                    ]
                }
            )
        return deltas

    def feed_content(self, text: str) -> list[dict[str, Any]]:
        """Consume a `delta.content` string and return OpenAI `delta` dicts to emit."""
        if not text:
            return []
        self._buf += text
        out_deltas: list[dict[str, Any]] = []
        start_m = _call_start(self.token)
        end_m = _call_end(self.token)

        while self._buf:
            if self.state == "OUTSIDE":
                idx = self._buf.find(start_m)
                if idx >= 0:
                    before = self._buf[:idx]
                    if before:
                        out_deltas.append({"content": before})
                    self._buf = self._buf[idx + len(start_m) :]
                    self.state = "IN_CALL"
                    continue
                hold = _partial_prefix_len(self._buf, start_m)
                flush_len = len(self._buf) - hold
                if flush_len > 0:
                    out_deltas.append({"content": self._buf[:flush_len]})
                    self._buf = self._buf[flush_len:]
                break
            else:  # IN_CALL
                idx = self._buf.find(end_m)
                if idx < 0:
                    # Still waiting for closing sentinel; buffer completely until closed.
                    break
                block_body = self._buf[:idx]
                self._buf = self._buf[idx + len(end_m) :]
                # Strip single structural newline immediately after <<<TT_END_tok>>> so
                # consecutive tool calls do not emit spurious blank text deltas.
                if self._buf.startswith("\r\n"):
                    self._buf = self._buf[2:]
                elif self._buf.startswith("\n"):
                    self._buf = self._buf[1:]
                self.state = "OUTSIDE"
                parsed, err = parse_call_block(block_body, self.token, self.allowed_tools)
                if parsed is not None:
                    out_deltas.extend(self._encode_tool_call_deltas(parsed))
                else:
                    self.parse_errors.append(err or "unknown_parse_error")
                    # Never synthesize a corrupt tool call; surface raw block safely as plain text.
                    out_deltas.append({"content": f"{start_m}{block_body}{end_m}"})
        return out_deltas

    def finalize(
        self,
        upstream_finish_reason: str | None = "stop",
        *,
        stream_eof_clean: bool = True,
    ) -> tuple[list[dict[str, Any]], str]:
        """Flush trailing buffered text and compute final OpenAI `finish_reason`.

        Raises `IncompleteToolCallError` if a tool call block remained unterminated.
        """
        if self.state == "IN_CALL":
            raise IncompleteToolCallError(
                f"unterminated tool call block (buffered {len(self._buf)} chars, "
                f"upstream_finish_reason={upstream_finish_reason}, eof_clean={stream_eof_clean})"
            )
        if not stream_eof_clean and self.emitted_calls:
            raise IncompleteToolCallError("upstream stream ended unexpectedly after partial turn")

        out_deltas: list[dict[str, Any]] = []
        if self._buf:
            out_deltas.append({"content": self._buf})
            self._buf = ""

        if self.emitted_calls:
            return out_deltas, "tool_calls"
        return out_deltas, upstream_finish_reason or "stop"
