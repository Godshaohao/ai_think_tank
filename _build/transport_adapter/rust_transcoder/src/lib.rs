//! Zero-dependency Rust Incremental DSML Argument Transcoder (P2.4).
//!
//! Compiles to BOTH native (`cargo test` / CLI / proxy) AND `wasm32-unknown-unknown`
//! (`codecs/dsml_transcoder.wasm`, ~40 KB, zero glibc/ABI dependency, runs identically
//! in OpenCode Bun and Node.js via standard `WebAssembly.Instance`).
//!
//! Core guarantees:
//! 1. Protocol-First / Markdown-Outside-Only scanning: Markdown fences (``` / ~~~) and inline
//!    backticks (`...`) are skipped ONLY outside DSML envelopes; once inside an un-fenced
//!    DSML trigger, parameter values are read verbatim byte-for-byte with zero Markdown mutation.
//! 2. Full 3-generation DeepSeek DSML dialect support:
//!    - V3.2: `<｜DSML｜function_calls>`, `<｜DSML｜invoke>`, `<｜DSML｜parameter>`
//!    - V4:   `<｜DSML｜tool_calls>`, `<｜DSML｜invoke>`, `<｜DSML｜parameter>`
//!    - V4.1: `<｜DSML｜ calls>`, `<｜DSML｜ invoke>`, `<｜DSML｜ parameter>`
//!    (plus ASCII `|` fallback and mixed spacing tolerance between open/close).
//! 3. Deferred JSON Close: emits `ToolStart` at Name-Lock and streams `string="true"`
//!    arguments progressively with O(1) holdback (<=20 bytes), while withholding the final
//!    JSON `}` / `{}` for ALL invokes until clean stream EOF (`clean_stop=true`).
//!    If ANY later invoke aborts, truncates (`length`), or fails, ZERO closing `}` are emitted!
//! 4. Safe handling of omitted outer `</｜DSML｜ calls>` at clean `finish_reason="stop"`:
//!    When `allow_omitted_outer_close=true` AND `clean_stop=true` AND state is `InEnvelope`
//!    with >=1 cleanly closed `</｜DSML｜ invoke>` (zero unclosed inner invoke/parameter!),
//!    matches DeepSeek official `deepseek-recipe` & `vLLM v0.23.0` behavior safely.
//!    Inner unclosed `</parameter>` or `</invoke>` ALWAYS fails closed (`INCOMPLETE_TOOL_CALL`).
//! 5. Strict buffer enforcement on ALL input paths (including single oversized chunks).

use std::collections::HashSet;

pub const DEFAULT_MAX_PLAIN_LINE_BYTES: usize = 64 * 1024;
pub const DEFAULT_MAX_NON_STRING_BYTES: usize = 4 * 1024 * 1024;
pub const DEFAULT_MAX_TAG_BYTES: usize = 8192;

const OPEN_TRIGGERS: [&str; 4] = [
    "<\u{ff5c}DSML\u{ff5c}",
    "<|DSML|",
    "</\u{ff5c}DSML\u{ff5c}",
    "</|DSML|",
];

const HOLD_OUTSIDE_MARKERS: [&str; 6] = [
    "<\u{ff5c}DSML\u{ff5c}",
    "<|DSML|",
    "</\u{ff5c}DSML\u{ff5c}",
    "</|DSML|",
    "```",
    "~~~",
];

const PARAM_CLOSERS: [&str; 4] = [
    "</\u{ff5c}DSML\u{ff5c} parameter>",
    "</\u{ff5c}DSML\u{ff5c}parameter>",
    "</|DSML| parameter>",
    "</|DSML|parameter>",
];

// Event binary frame tags for zero-JSON-overhead WASM bridge:
// [tag: u8][index: u32 LE][a_len: u32 LE][b_len: u32 LE][a_bytes][b_bytes]
pub const EV_TEXT: u8 = 1;
pub const EV_TOOL_START: u8 = 2; // index, a=name
pub const EV_TOOL_ARGS: u8 = 3; // index, a=json_fragment
pub const EV_INVOKE_READY: u8 = 4; // index, a=name, b=closing("}" or "{}")
pub const EV_NON_STRING_PARAM: u8 = 5; // index, a=param_name, b=raw_value (JS coerces & emits)
pub const EV_DEFERRED_CLOSE: u8 = 6; // index, a=name, b=closing("}" or "{}")
pub const EV_ERROR: u8 = 7; // a=code, b=reason

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Event {
    Text(String),
    ToolStart { index: usize, name: String },
    ToolArgs { index: usize, arguments: String },
    NonStringParam { index: usize, param_name: String, raw_value: String },
    InvokeReady { index: usize, name: String, closing: &'static str },
    DeferredClose { index: usize, name: String, closing: &'static str },
    Error { code: &'static str, reason: String },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ProtoState {
    Outside,
    InspectCandidate,
    InEnvelope,
    InInvoke,
    InParamString,
    InParamNonString,
    Failed,
}

/// Fast JSON string content escaper (without surrounding quotes).
pub fn escape_json_string_content(input: &str) -> String {
    let mut out = String::with_capacity(input.len() + 8);
    for ch in input.chars() {
        match ch {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{08}' => out.push_str("\\b"),
            '\u{0c}' => out.push_str("\\f"),
            c if (c as u32) < 0x20 => {
                use std::fmt::Write;
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c => out.push(c),
        }
    }
    out
}

fn partial_overlap_bytes(buf: &str, markers: &[&str]) -> usize {
    let bytes = buf.as_bytes();
    let mut max_hold = 0usize;
    for marker in markers {
        let mb = marker.as_bytes();
        let cap = bytes.len().min(mb.len().saturating_sub(1));
        for len in (max_hold + 1..=cap).rev() {
            if bytes[bytes.len() - len..] == mb[..len] {
                max_hold = len;
                break;
            }
        }
    }
    let mut safe = bytes.len().saturating_sub(max_hold);
    while safe > 0 && !buf.is_char_boundary(safe) {
        safe -= 1;
    }
    bytes.len() - safe
}

fn find_earliest<'a>(buf: &str, markers: &[&'a str]) -> Option<(usize, &'a str)> {
    let mut best: Option<(usize, &'a str)> = None;
    for &m in markers {
        if let Some(idx) = buf.find(m) {
            if best.is_none_or(|(bidx, _)| idx < bidx) {
                best = Some((idx, m));
            }
        }
    }
    best
}

fn strip_dsml_prefix(tag_inner: &str) -> Option<(bool, &str)> {
    let (closing, rest) = if let Some(r) = tag_inner.strip_prefix("</") {
        (true, r)
    } else if let Some(r) = tag_inner.strip_prefix('<') {
        (false, r)
    } else {
        return None;
    };
    let rest = rest
        .strip_prefix("\u{ff5c}DSML\u{ff5c}")
        .or_else(|| rest.strip_prefix("|DSML|"))?;
    Some((closing, rest.trim_start()))
}

fn parse_attrs_strict(raw: &str) -> Result<Vec<(String, String)>, String> {
    let bytes = raw.as_bytes();
    let mut i = 0usize;
    let mut out: Vec<(String, String)> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();

    while i < bytes.len() {
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() {
            break;
        }
        // Key: [A-Za-z_][A-Za-z0-9_-]*
        let k_start = i;
        if !(bytes[i].is_ascii_alphabetic() || bytes[i] == b'_') {
            return Err("malformed_dsml_attr_syntax".to_string());
        }
        i += 1;
        while i < bytes.len()
            && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_' || bytes[i] == b'-')
        {
            i += 1;
        }
        let key = raw[k_start..i].to_string();
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() || bytes[i] != b'=' {
            return Err("malformed_dsml_attr_syntax".to_string());
        }
        i += 1;
        while i < bytes.len() && bytes[i].is_ascii_whitespace() {
            i += 1;
        }
        if i >= bytes.len() || (bytes[i] != b'"' && bytes[i] != b'\'') {
            return Err("malformed_dsml_attr_syntax".to_string());
        }
        let quote = bytes[i];
        i += 1;
        let v_start = i;
        while i < bytes.len() && bytes[i] != quote {
            i += 1;
        }
        if i >= bytes.len() {
            return Err("malformed_dsml_attr_tail".to_string());
        }
        let val = raw[v_start..i].to_string();
        i += 1;
        if !seen.insert(key.clone()) {
            return Err(format!("duplicate_dsml_attr:{key}"));
        }
        out.push((key, val));
    }
    Ok(out)
}

fn is_envelope_tag(name: &str) -> bool {
    matches!(name, "function_calls" | "tool_calls" | "calls")
}

fn matching_close_quote(open: Option<char>) -> Option<char> {
    match open? {
        '"' => Some('"'),
        '\'' => Some('\''),
        '\u{201c}' => Some('\u{201d}'), // “ ”
        '\u{2018}' => Some('\u{2019}'), // ‘ ’
        '\u{300c}' => Some('\u{300d}'), // 「 」
        '\u{300e}' => Some('\u{300f}'), // 『 』
        '\u{3010}' => Some('\u{3011}'), // 【 】
        '(' => Some(')'),
        '\u{ff08}' => Some('\u{ff09}'), // （ ）
        _ => None,
    }
}

fn is_placeholder_name(name: &str) -> bool {
    let t = name.trim();
    t.is_empty()
        || t == "..."
        || t.contains('<')
        || t.contains('>')
        || t.contains("...")
}

fn split_tag_word(rest: &str) -> (&str, &str) {
    let b = rest.as_bytes();
    let mut i = 0;
    while i < b.len() && (b[i].is_ascii_alphabetic() || b[i] == b'_') {
        i += 1;
    }
    (&rest[..i], &rest[i..])
}

fn starts_with_any_trigger(s: &str) -> bool {
    OPEN_TRIGGERS.iter().any(|t| s.starts_with(t))
}

fn is_prefix_of_any_trigger(s: &str) -> bool {
    !s.is_empty() && OPEN_TRIGGERS.iter().any(|t| t.starts_with(s))
}

fn leading_blockquote_match(s: &str) -> bool {
    let b = s.as_bytes();
    let mut i = 0;
    while i < b.len() && i < 3 && b[i] == b' ' {
        i += 1;
    }
    i < b.len() && b[i] == b'>'
}

fn leading_fence_match(s: &str) -> Option<(usize, u8, usize)> {
    let b = s.as_bytes();
    let mut i = 0;
    while i < b.len() && i < 3 && b[i] == b' ' {
        i += 1;
    }
    if i >= b.len() || (b[i] != b'`' && b[i] != b'~') {
        return None;
    }
    let ch = b[i];
    let run_start = i;
    while i < b.len() && b[i] == ch {
        i += 1;
    }
    Some((i, ch, i - run_start))
}

fn is_closing_fence_line(line: &str, ch: u8, min_len: usize) -> bool {
    let trimmed_nl = line.trim_end_matches(['\r', '\n']);
    let b = trimmed_nl.as_bytes();
    let mut i = 0;
    while i < b.len() && i < 3 && b[i] == b' ' {
        i += 1;
    }
    let run_start = i;
    while i < b.len() && b[i] == ch {
        i += 1;
    }
    let run_len = i - run_start;
    if run_len < min_len {
        return false;
    }
    trimmed_nl[i..].trim().is_empty()
}

pub struct DsmlTranscoder {
    // Config
    max_plain_line_bytes: usize,
    max_non_string_bytes: usize,
    max_tag_bytes: usize,
    allow_omitted_outer_close: bool,
    deferred_close: bool,
    allow_bare_invoke: bool,

    // UTF-8 incremental byte buffer
    utf8_tail: Vec<u8>,

    // Outside-protocol Markdown & prose-citation scanner state
    outside_buf: String,
    at_line_start: bool,
    line_has_prose: bool,
    in_blockquote_line: bool,
    prev_outside_char: Option<char>,
    in_fence_char: Option<u8>,
    in_fence_len: usize,
    in_inline_ticks: usize,

    // Candidate tag lookahead state (P2.6 prose vs live DSML discrimination)
    candidate_buf: String,
    candidate_prev_char: Option<char>,
    candidate_line_has_prose: bool,

    // Protocol FSM state
    state: ProtoState,
    proto_buf: String,
    envelope_tag: Option<String>,
    envelope_call_count: usize,
    in_bare_invoke: bool,
    next_tool_index: usize,
    active_tool_index: Option<usize>,
    active_tool_name: Option<String>,
    active_args_started: bool,
    seen_params: HashSet<String>,
    active_param_name: Option<String>,
    active_param_buf: String,

    // Deferred closes: (index, name, closing_str)
    pending_closes: Vec<(usize, String, &'static str)>,

    // Telemetry
    pub peak_buffered_bytes: usize,
    pub total_calls_completed: usize,
    pub used_bare_invoke: bool,
}

impl DsmlTranscoder {
    pub fn new(
        max_non_string_bytes: usize,
        max_tag_bytes: usize,
        allow_omitted_outer_close: bool,
        deferred_close: bool,
    ) -> Self {
        Self::new_with_options(
            max_non_string_bytes,
            max_tag_bytes,
            allow_omitted_outer_close,
            deferred_close,
            true,
        )
    }

    pub fn new_with_options(
        max_non_string_bytes: usize,
        max_tag_bytes: usize,
        allow_omitted_outer_close: bool,
        deferred_close: bool,
        allow_bare_invoke: bool,
    ) -> Self {
        Self {
            max_plain_line_bytes: DEFAULT_MAX_PLAIN_LINE_BYTES,
            max_non_string_bytes: max_non_string_bytes.max(1024),
            max_tag_bytes: max_tag_bytes.max(256),
            allow_omitted_outer_close,
            deferred_close,
            allow_bare_invoke,
            utf8_tail: Vec::new(),
            outside_buf: String::new(),
            at_line_start: true,
            line_has_prose: false,
            in_blockquote_line: false,
            prev_outside_char: None,
            in_fence_char: None,
            in_fence_len: 0,
            in_inline_ticks: 0,
            candidate_buf: String::new(),
            candidate_prev_char: None,
            candidate_line_has_prose: false,
            state: ProtoState::Outside,
            proto_buf: String::new(),
            envelope_tag: None,
            envelope_call_count: 0,
            in_bare_invoke: false,
            next_tool_index: 0,
            active_tool_index: None,
            active_tool_name: None,
            active_args_started: false,
            seen_params: HashSet::new(),
            active_param_name: None,
            active_param_buf: String::new(),
            pending_closes: Vec::new(),
            peak_buffered_bytes: 0,
            total_calls_completed: 0,
            used_bare_invoke: false,
        }
    }

    fn track_peak(&mut self) {
        let cur = self.proto_buf.len() + self.active_param_buf.len() + self.candidate_buf.len();
        if cur > self.peak_buffered_bytes {
            self.peak_buffered_bytes = cur;
        }
    }

    fn fail(&mut self, out: &mut Vec<Event>, code: &'static str, reason: String) {
        if self.state == ProtoState::Failed {
            return;
        }
        self.state = ProtoState::Failed;
        self.proto_buf.clear();
        self.candidate_buf.clear();
        self.active_param_buf.clear();
        self.pending_closes.clear();
        out.push(Event::Error { code, reason });
    }

    pub fn feed_bytes(&mut self, bytes: &[u8]) -> Vec<Event> {
        let mut out = Vec::new();
        if self.state == ProtoState::Failed || bytes.is_empty() {
            return out;
        }
        self.utf8_tail.extend_from_slice(bytes);
        let mut valid_len = self.utf8_tail.len();
        let text = loop {
            match std::str::from_utf8(&self.utf8_tail[..valid_len]) {
                Ok(s) => break s.to_owned(),
                Err(e) => {
                    if e.error_len().is_some() {
                        self.fail(&mut out, "UPSTREAM_TRANSPORT_ERROR", "invalid_utf8_stream".to_string());
                        return out;
                    }
                    valid_len = e.valid_up_to();
                    if valid_len == 0 {
                        return out;
                    }
                }
            }
        };
        self.utf8_tail.drain(..valid_len);
        self.feed_str_into(&text, &mut out);
        out
    }

    pub fn feed_str(&mut self, text: &str) -> Vec<Event> {
        let mut out = Vec::new();
        self.feed_str_into(text, &mut out);
        out
    }

    fn feed_str_into(&mut self, text: &str, out: &mut Vec<Event>) {
        if self.state == ProtoState::Failed || text.is_empty() {
            return;
        }
        match self.state {
            ProtoState::Outside => {
                self.outside_buf.push_str(text);
                self.drain_outside(out, false);
            }
            ProtoState::InspectCandidate => {
                self.candidate_buf.push_str(text);
                self.drain_candidate(out, false);
            }
            _ => {
                self.proto_buf.push_str(text);
                self.drain_protocol(out, false);
            }
        }
        self.track_peak();
    }

    /// Finalize stream.
    /// `clean_stop`: true ONLY when upstream ended cleanly with `[DONE]`, no truncated line,
    /// and `finish_reason` is `stop` / `tool_calls` / `None`.
    pub fn finish(&mut self, clean_stop: bool) -> Vec<Event> {
        let mut out = Vec::new();
        if self.state == ProtoState::Failed {
            return out;
        }
        if !self.utf8_tail.is_empty() {
            self.fail(&mut out, "INCOMPLETE_TOOL_CALL", "INCOMPLETE_TOOL_ARGUMENT:truncated_utf8_at_eof".to_string());
            return out;
        }
        if self.state == ProtoState::Outside {
            self.drain_outside(&mut out, true);
        }
        if self.state == ProtoState::InspectCandidate {
            self.drain_candidate(&mut out, true);
        }
        if self.state != ProtoState::Outside && self.state != ProtoState::InspectCandidate && self.state != ProtoState::Failed {
            self.drain_protocol(&mut out, true);
        }
        if self.state == ProtoState::Failed {
            return out;
        }

        if !clean_stop {
            if self.state != ProtoState::Outside || !self.pending_closes.is_empty() || self.total_calls_completed > 0 {
                self.fail(
                    &mut out,
                    "INCOMPLETE_TOOL_CALL",
                    format!("INCOMPLETE_TOOL_ARGUMENT:aborted_or_non_stop_finish:{:?}", self.state),
                );
            }
            return out;
        }

        match self.state {
            ProtoState::Outside => {
                // Clean end outside any protocol block -> release all deferred closes!
                self.release_deferred_closes(&mut out);
            }
            ProtoState::InspectCandidate => {
                // Unresolved candidate at EOF shouldn't remain after drain_candidate(true),
                // but fail safe by flushing as plain prose if any residual exists.
                let rest = std::mem::take(&mut self.candidate_buf);
                self.state = ProtoState::Outside;
                self.emit_plain(&mut out, &rest);
                self.release_deferred_closes(&mut out);
            }
            ProtoState::InEnvelope => {
                // Check if all inner invokes/parameters were cleanly closed and ONLY outer
                // `</｜DSML｜ calls>` wrapper was omitted before clean EOS (`finish_reason="stop"`).
                let only_ws = self.proto_buf.trim().is_empty();
                if self.allow_omitted_outer_close && only_ws && self.envelope_call_count > 0 {
                    self.envelope_tag = None;
                    self.proto_buf.clear();
                    self.state = ProtoState::Outside;
                    self.release_deferred_closes(&mut out);
                } else if !only_ws {
                    self.fail(
                        &mut out,
                        "TOOL_PROTOCOL_MISMATCH",
                        "UNSUPPORTED_TOOL_SYNTAX:malformed_dsml_envelope_tail".to_string(),
                    );
                } else {
                    let tag = self.envelope_tag.as_deref().unwrap_or("calls");
                    self.fail(
                        &mut out,
                        "INCOMPLETE_TOOL_CALL",
                        format!("INCOMPLETE_TOOL_ARGUMENT:unclosed_dsml_{tag}"),
                    );
                }
            }
            ProtoState::InInvoke => {
                let name = self.active_tool_name.clone().unwrap_or_else(|| "unknown".to_string());
                self.fail(
                    &mut out,
                    "INCOMPLETE_TOOL_CALL",
                    format!("INCOMPLETE_TOOL_ARGUMENT:unclosed_dsml_invoke:{name}"),
                );
            }
            ProtoState::InParamString | ProtoState::InParamNonString => {
                let pname = self.active_param_name.clone().unwrap_or_else(|| "unknown".to_string());
                self.fail(
                    &mut out,
                    "INCOMPLETE_TOOL_CALL",
                    format!("INCOMPLETE_TOOL_ARGUMENT:unclosed_dsml_parameter:{pname}"),
                );
            }
            ProtoState::Failed => {}
        }
        out
    }

    fn release_deferred_closes(&mut self, out: &mut Vec<Event>) {
        let pending = std::mem::take(&mut self.pending_closes);
        for (index, name, closing) in pending {
            out.push(Event::DeferredClose { index, name, closing });
        }
    }

    fn emit_plain(&mut self, out: &mut Vec<Event>, s: &str) {
        if !s.is_empty() {
            if let Some(ch) = s.chars().last() {
                self.prev_outside_char = Some(ch);
            }
            for ch in s.chars() {
                if ch == '\n' {
                    self.line_has_prose = false;
                } else if ch != ' ' && ch != '\t' && ch != '\r' {
                    self.line_has_prose = true;
                }
            }
            out.push(Event::Text(s.to_owned()));
        }
    }

    fn return_candidate_as_plain(&mut self, out: &mut Vec<Event>, plain_len: usize, is_eof: bool) {
        let emit_part = self.candidate_buf[..plain_len].to_owned();
        let rest = self.candidate_buf[plain_len..].to_owned();
        self.candidate_buf.clear();
        self.state = ProtoState::Outside;
        self.at_line_start = emit_part.ends_with('\n');
        self.emit_plain(out, &emit_part);
        if !rest.is_empty() {
            self.outside_buf.push_str(&rest);
            self.drain_outside(out, is_eof);
        }
    }

    fn drain_candidate(&mut self, out: &mut Vec<Event>, is_eof: bool) {
        if self.state != ProtoState::InspectCandidate {
            return;
        }
        // Check if newline appears before any `>` -> incomplete non-tag prefix like "前缀 <｜DSML｜\n"
        let gt_pos = self.candidate_buf.find('>');
        if let Some(nl) = self.candidate_buf.find('\n') {
            if gt_pos.is_none_or(|g| nl < g) {
                let len = self.candidate_buf.len();
                self.return_candidate_as_plain(out, len, is_eof);
                return;
            }
        }
        let Some(gt) = gt_pos else {
            if self.candidate_buf.len() > self.max_tag_bytes {
                self.fail(out, "TOOL_PROTOCOL_MISMATCH", "UNSUPPORTED_TOOL_SYNTAX:oversized_dsml_tag".to_string());
                return;
            }
            if is_eof {
                if self.candidate_line_has_prose {
                    let len = self.candidate_buf.len();
                    self.return_candidate_as_plain(out, len, true);
                } else {
                    self.fail(out, "INCOMPLETE_TOOL_CALL", "INCOMPLETE_TOOL_ARGUMENT:truncated_dsml_tag".to_string());
                }
            }
            return;
        };
        if gt + 1 > self.max_tag_bytes {
            self.fail(out, "TOOL_PROTOCOL_MISMATCH", "UNSUPPORTED_TOOL_SYNTAX:oversized_dsml_tag".to_string());
            return;
        }

        // 1. Quote-wrapped DSML tag on the same line: e.g. "<｜DSML｜ calls>" / '<｜DSML｜ invoke>' / 「</｜DSML｜ calls>」
        if let Some(close_q) = matching_close_quote(self.candidate_prev_char) {
            let after_gt = &self.candidate_buf[gt + 1..];
            if after_gt.is_empty() && !is_eof {
                return; // Wait for 1 char to confirm closing quote
            }
            if after_gt.starts_with(close_q) {
                let plain_len = gt + 1 + close_q.len_utf8();
                self.return_candidate_as_plain(out, plain_len, is_eof);
                return;
            }
        }

        let tag = self.candidate_buf[..=gt].to_owned();
        let inner = &tag[..tag.len() - 1];
        let Some((closing, rest)) = strip_dsml_prefix(inner) else {
            let plain_len = gt + 1;
            self.return_candidate_as_plain(out, plain_len, is_eof);
            return;
        };
        let (raw_word, after_word) = split_tag_word(rest);
        let word = raw_word.to_ascii_lowercase();

        // 2. Non-DSML tag keyword (e.g. `<｜DSML｜>` or `<｜DSML｜example>`):
        if !matches!(word.as_str(), "function_calls" | "tool_calls" | "calls" | "invoke" | "parameter") {
            if self.candidate_line_has_prose {
                self.return_candidate_as_plain(out, gt + 1, is_eof);
            } else {
                self.fail(out, "TOOL_PROTOCOL_MISMATCH", "UNSUPPORTED_TOOL_SYNTAX:unknown_dsml_tag".to_string());
            }
            return;
        }

        // 3. Closing tag outside any envelope (`</｜DSML｜ calls>` / `</｜DSML｜ invoke>` / `</｜DSML｜ parameter>`):
        if closing {
            if self.candidate_line_has_prose {
                // Preceded by prose on the same line -> unmistakable prose mention (e.g. "缺少 </｜DSML｜ calls> 标签")
                self.return_candidate_as_plain(out, gt + 1, is_eof);
                return;
            }
            // At line start: check if followed by prose on the SAME line before newline
            let after_gt = &self.candidate_buf[gt + 1..];
            let trimmed_same_line = after_gt.trim_start_matches([' ', '\t', '\r']);
            if trimmed_same_line.is_empty() && !is_eof {
                return; // Wait for next char or newline
            }
            if !trimmed_same_line.is_empty() && !trimmed_same_line.starts_with('\n') {
                // Followed by text on same line -> e.g. "</｜DSML｜ calls> 表示块结束" -> prose mention
                self.return_candidate_as_plain(out, gt + 1, is_eof);
                return;
            }
            // Standalone stray closing tag on its own line -> protocol error
            self.fail(out, "TOOL_PROTOCOL_MISMATCH", "UNSUPPORTED_TOOL_SYNTAX:stray_closing_dsml_tag".to_string());
            return;
        }

        // 4. Opening envelope tag (`<｜DSML｜ calls>` / `<｜DSML｜tool_calls>` / `<｜DSML｜function_calls>`):
        if is_envelope_tag(&word) && after_word.trim().is_empty() {
            if !self.candidate_line_has_prose {
                // Clean line-start envelope -> enter InEnvelope immediately!
                let handoff = std::mem::take(&mut self.candidate_buf);
                self.proto_buf.push_str(&handoff);
                self.state = ProtoState::InEnvelope;
                self.envelope_tag = None;
                self.envelope_call_count = 0;
                self.in_bare_invoke = false;
                self.drain_protocol(out, is_eof);
                return;
            }
            // Inline envelope mention after prose on same line: peek past whitespace for a DSML tag
            let after_gt = &self.candidate_buf[gt + 1..];
            let next_non_ws = after_gt.trim_start();
            if next_non_ws.is_empty() {
                if is_eof {
                    // Sentence ended with `<｜DSML｜ calls>` -> prose mention!
                    self.return_candidate_as_plain(out, gt + 1, true);
                }
                return;
            }
            if starts_with_any_trigger(next_non_ws) {
                // Real live envelope immediately following intro sentence (e.g. "我来检查。<｜DSML｜ calls>\n<｜DSML｜ invoke ...>")
                let handoff = std::mem::take(&mut self.candidate_buf);
                self.proto_buf.push_str(&handoff);
                self.state = ProtoState::InEnvelope;
                self.envelope_tag = None;
                self.envelope_call_count = 0;
                self.in_bare_invoke = false;
                self.drain_protocol(out, is_eof);
                return;
            }
            if is_prefix_of_any_trigger(next_non_ws) && !is_eof {
                return; // Wait for more bytes to decide if next token is a DSML trigger
            }
            // Next non-ws is ordinary prose (e.g. "请用 <｜DSML｜ calls> 包裹工具调用") -> prose mention!
            self.return_candidate_as_plain(out, gt + 1, is_eof);
            return;
        }

        // 5. Bare `<｜DSML｜ invoke ...>` outside any `<calls>` envelope:
        if word == "invoke" {
            let after_trim = after_word.trim();
            // Attribute-less `<｜DSML｜ invoke>`
            if after_trim.is_empty() {
                if self.candidate_line_has_prose {
                    self.return_candidate_as_plain(out, gt + 1, is_eof);
                    return;
                }
                let next_non_ws = self.candidate_buf[gt + 1..].trim_start();
                if next_non_ws.is_empty() && !is_eof {
                    return;
                }
                if starts_with_any_trigger(next_non_ws) {
                    self.fail(out, "TOOL_PROTOCOL_MISMATCH", "UNSUPPORTED_TOOL_SYNTAX:missing_dsml_invoke_name".to_string());
                    return;
                }
                if is_prefix_of_any_trigger(next_non_ws) && !is_eof {
                    return;
                }
                self.return_candidate_as_plain(out, gt + 1, is_eof);
                return;
            }
            if !after_word.as_bytes()[0].is_ascii_whitespace() {
                if self.candidate_line_has_prose {
                    self.return_candidate_as_plain(out, gt + 1, is_eof);
                } else {
                    self.fail(out, "TOOL_PROTOCOL_MISMATCH", "UNSUPPORTED_TOOL_SYNTAX:malformed_dsml_invoke_tag".to_string());
                }
                return;
            }
            let attrs = match parse_attrs_strict(after_word) {
                Ok(a) => a,
                Err(reason) => {
                    if self.candidate_line_has_prose {
                        self.return_candidate_as_plain(out, gt + 1, is_eof);
                    } else {
                        self.fail(out, "TOOL_PROTOCOL_MISMATCH", format!("UNSUPPORTED_TOOL_SYNTAX:{reason}"));
                    }
                    return;
                }
            };
            let mut tool_name: Option<String> = None;
            for (k, v) in &attrs {
                if k != "name" {
                    self.fail(out, "TOOL_PROTOCOL_MISMATCH", format!("UNSUPPORTED_TOOL_SYNTAX:unknown_dsml_invoke_attr:{k}"));
                    return;
                }
                tool_name = Some(v.clone());
            }
            let Some(tname) = tool_name else {
                self.fail(out, "TOOL_PROTOCOL_MISMATCH", "UNSUPPORTED_TOOL_SYNTAX:missing_dsml_invoke_name".to_string());
                return;
            };
            // Documentation placeholder like `name="..."` or `name="<declared_tool_name>"` -> prose citation!
            if is_placeholder_name(&tname) {
                self.return_candidate_as_plain(out, gt + 1, is_eof);
                return;
            }
            // Peek past whitespace after bare `<invoke name="...">` to confirm a real action body follows
            let next_non_ws = self.candidate_buf[gt + 1..].trim_start();
            if next_non_ws.is_empty() {
                if is_eof {
                    if self.candidate_line_has_prose {
                        // Sentence ended mentioning `<｜DSML｜ invoke name="read">` -> prose!
                        self.return_candidate_as_plain(out, gt + 1, true);
                    } else {
                        // Line-start truncated bare invoke at EOF -> incomplete tool call!
                        self.fail(out, "INCOMPLETE_TOOL_CALL", format!("INCOMPLETE_TOOL_ARGUMENT:unclosed_dsml_invoke:{tname}"));
                    }
                }
                return;
            }
            if is_prefix_of_any_trigger(next_non_ws) && !starts_with_any_trigger(next_non_ws) && !is_eof {
                return;
            }
            if !starts_with_any_trigger(next_non_ws) {
                // Followed by ordinary prose text (e.g. "格式 <｜DSML｜ invoke name=\"read\"> 用于读文件") -> prose mention!
                self.return_candidate_as_plain(out, gt + 1, is_eof);
                return;
            }
            // Confirmed live bare invoke followed by DSML parameter/close!
            if !self.allow_bare_invoke {
                self.fail(out, "TOOL_PROTOCOL_MISMATCH", "MISSING_CALLS_ENVELOPE".to_string());
                return;
            }
            // Deterministically compatible bare invoke: enter InInvoke with in_bare_invoke = true!
            let rest_after_tag = self.candidate_buf[gt + 1..].to_owned();
            self.candidate_buf.clear();
            let idx = self.next_tool_index;
            self.next_tool_index += 1;
            self.active_tool_index = Some(idx);
            self.active_tool_name = Some(tname.clone());
            self.active_args_started = false;
            self.seen_params.clear();
            self.in_bare_invoke = true;
            self.used_bare_invoke = true;
            self.proto_buf.push_str(&rest_after_tag);
            self.state = ProtoState::InInvoke;
            out.push(Event::ToolStart { index: idx, name: tname });
            self.drain_protocol(out, is_eof);
            return;
        }

        // 6. Orphan `<｜DSML｜ parameter ...>` outside any `<invoke>`:
        if word == "parameter" {
            let after_trim = after_word.trim();
            if after_trim.is_empty() {
                // Attribute-less `<｜DSML｜ parameter>` in prose (e.g. "只有 <｜DSML｜parameter> 没有 invoke")
                self.return_candidate_as_plain(out, gt + 1, is_eof);
                return;
            }
            if after_word.as_bytes()[0].is_ascii_whitespace() {
                if let Ok(attrs) = parse_attrs_strict(after_word) {
                    let pname = attrs.iter().find(|(k, _)| k == "name").map(|(_, v)| v.as_str()).unwrap_or("");
                    if is_placeholder_name(pname) {
                        self.return_candidate_as_plain(out, gt + 1, is_eof);
                        return;
                    }
                    // Real orphan parameter with concrete name -> reject strictly (zero execution, recoverable!)
                    self.fail(out, "TOOL_PROTOCOL_MISMATCH", format!("ORPHAN_PARAMETER:{pname}"));
                    return;
                }
            }
            if self.candidate_line_has_prose {
                self.return_candidate_as_plain(out, gt + 1, is_eof);
            } else {
                self.fail(out, "TOOL_PROTOCOL_MISMATCH", "ORPHAN_PARAMETER:malformed".to_string());
            }
            return;
        }

        // Fallback (e.g. envelope tag with unexpected attributes)
        if self.candidate_line_has_prose {
            self.return_candidate_as_plain(out, gt + 1, is_eof);
        } else {
            self.fail(out, "TOOL_PROTOCOL_MISMATCH", "UNSUPPORTED_TOOL_SYNTAX:malformed_dsml_tag".to_string());
        }
    }

    fn drain_outside(&mut self, out: &mut Vec<Event>, is_eof: bool) {
        while !self.outside_buf.is_empty() && self.state == ProtoState::Outside {
            // 0. Inside Markdown blockquote line (`> ...`) -> emit verbatim as plain text until newline
            if self.in_blockquote_line {
                if let Some(nl) = self.outside_buf.find('\n') {
                    let line = self.outside_buf[..=nl].to_owned();
                    self.outside_buf.drain(..=nl);
                    self.in_blockquote_line = false;
                    self.at_line_start = true;
                    self.emit_plain(out, &line);
                    continue;
                }
                if is_eof || self.outside_buf.len() >= self.max_plain_line_bytes {
                    let mut safe = if is_eof {
                        self.outside_buf.len()
                    } else {
                        self.outside_buf.len().saturating_sub(16)
                    };
                    while safe > 0 && !self.outside_buf.is_char_boundary(safe) {
                        safe -= 1;
                    }
                    if safe > 0 {
                        let piece = self.outside_buf[..safe].to_owned();
                        self.outside_buf.drain(..safe);
                        self.at_line_start = false;
                        self.emit_plain(out, &piece);
                    }
                }
                return;
            }

            // 1. Inside Markdown fenced code block (``` or ~~~)
            if let Some(fch) = self.in_fence_char {
                if let Some(nl) = self.outside_buf.find('\n') {
                    let line = self.outside_buf[..=nl].to_owned();
                    self.outside_buf.drain(..=nl);
                    if self.at_line_start && is_closing_fence_line(&line, fch, self.in_fence_len) {
                        self.in_fence_char = None;
                        self.in_fence_len = 0;
                    }
                    self.at_line_start = true;
                    self.emit_plain(out, &line);
                    continue;
                }
                if is_eof || self.outside_buf.len() >= self.max_plain_line_bytes {
                    let mut safe = if is_eof {
                        self.outside_buf.len()
                    } else {
                        self.outside_buf.len().saturating_sub(16)
                    };
                    while safe > 0 && !self.outside_buf.is_char_boundary(safe) {
                        safe -= 1;
                    }
                    if safe > 0 {
                        let piece = self.outside_buf[..safe].to_owned();
                        self.outside_buf.drain(..safe);
                        self.at_line_start = false;
                        self.emit_plain(out, &piece);
                    }
                }
                return;
            }

            // 2. Inside inline backtick code span (`...`)
            if self.in_inline_ticks > 0 {
                let delim = "`".repeat(self.in_inline_ticks);
                let mut search = 0usize;
                let mut close_idx: Option<usize> = None;
                while search < self.outside_buf.len() {
                    let Some(rel) = self.outside_buf[search..].find(&delim) else {
                        break;
                    };
                    let hit = search + rel;
                    let before_ok = hit == 0 || self.outside_buf.as_bytes()[hit - 1] != b'`';
                    let after_pos = hit + delim.len();
                    if after_pos >= self.outside_buf.len() && !is_eof {
                        break;
                    }
                    let after_ok =
                        after_pos >= self.outside_buf.len() || self.outside_buf.as_bytes()[after_pos] != b'`';
                    if before_ok && after_ok {
                        close_idx = Some(after_pos);
                        break;
                    }
                    search = hit + 1;
                }
                if let Some(cidx) = close_idx {
                    let piece = self.outside_buf[..cidx].to_owned();
                    self.outside_buf.drain(..cidx);
                    self.in_inline_ticks = 0;
                    self.at_line_start = piece.ends_with('\n');
                    self.emit_plain(out, &piece);
                    continue;
                }
                if is_eof {
                    let rest = std::mem::take(&mut self.outside_buf);
                    self.in_inline_ticks = 0;
                    self.at_line_start = rest.ends_with('\n');
                    self.emit_plain(out, &rest);
                    return;
                }
                let hold = self.outside_buf.len().min(self.in_inline_ticks + 1);
                let mut safe = self.outside_buf.len().saturating_sub(hold);
                while safe > 0 && !self.outside_buf.is_char_boundary(safe) {
                    safe -= 1;
                }
                if safe > 0 {
                    let piece = self.outside_buf[..safe].to_owned();
                    self.outside_buf.drain(..safe);
                    self.at_line_start = piece.ends_with('\n');
                    self.emit_plain(out, &piece);
                }
                return;
            }

            // 3. Normal prose outside fences & inline backticks
            if self.at_line_start {
                if leading_blockquote_match(&self.outside_buf) {
                    self.in_blockquote_line = true;
                    continue;
                }
                if let Some((end_run, ch, run_len)) = leading_fence_match(&self.outside_buf) {
                    if run_len < 3 && end_run == self.outside_buf.len() && !is_eof {
                        return;
                    }
                    if run_len >= 3 {
                        let nl = self.outside_buf.find('\n');
                        if nl.is_none() && !is_eof && self.outside_buf.len() < self.max_plain_line_bytes {
                            return;
                        }
                        let end_line = nl.map(|p| p + 1).unwrap_or(self.outside_buf.len());
                        let info = self.outside_buf[end_run..end_line].trim_end_matches(['\r', '\n']);
                        if ch == b'~' || !info.contains('`') {
                            let line = self.outside_buf[..end_line].to_owned();
                            self.outside_buf.drain(..end_line);
                            self.in_fence_char = Some(ch);
                            self.in_fence_len = run_len;
                            self.at_line_start = nl.is_some();
                            self.emit_plain(out, &line);
                            continue;
                        }
                    }
                } else if self.outside_buf.len() <= 3
                    && self.outside_buf.bytes().all(|b| b == b' ')
                    && !is_eof
                {
                    return;
                }
            }

            let trig_hit = find_earliest(&self.outside_buf, &OPEN_TRIGGERS).map(|(i, _)| i);
            let tick_hit = self.outside_buf.find('`');
            let nl_hit = self.outside_buf.find('\n');

            // Earliest event among trigger, inline backtick, and newline
            let mut next_pos: Option<usize> = None;
            let mut kind = 0u8; // 1=trig, 2=tick, 3=nl
            for (p, k) in [(trig_hit, 1u8), (tick_hit, 2u8), (nl_hit, 3u8)] {
                if let Some(pos) = p {
                    if next_pos.is_none_or(|cur| pos < cur) {
                        next_pos = Some(pos);
                        kind = k;
                    }
                }
            }

            if let Some(pos) = next_pos {
                if kind == 1 {
                    if pos > 0 {
                        let before = self.outside_buf[..pos].to_owned();
                        self.outside_buf.drain(..pos);
                        self.at_line_start = before.ends_with('\n');
                        self.emit_plain(out, &before);
                    }
                    // Enter tag-level candidate inspection (prose citation vs live envelope vs bare invoke vs orphan param)
                    let handoff = std::mem::take(&mut self.outside_buf);
                    self.candidate_buf.push_str(&handoff);
                    self.candidate_prev_char = self.prev_outside_char;
                    self.candidate_line_has_prose = self.line_has_prose;
                    self.state = ProtoState::InspectCandidate;
                    self.drain_candidate(out, is_eof);
                    return;
                } else if kind == 2 {
                    if pos > 0 {
                        let before = self.outside_buf[..pos].to_owned();
                        self.outside_buf.drain(..pos);
                        self.at_line_start = before.ends_with('\n');
                        self.emit_plain(out, &before);
                    }
                    // Count run of backticks
                    let mut run = 0;
                    while run < self.outside_buf.len() && self.outside_buf.as_bytes()[run] == b'`' {
                        run += 1;
                    }
                    if run == self.outside_buf.len() && !is_eof {
                        return;
                    }
                    let ticks = self.outside_buf[..run].to_owned();
                    self.outside_buf.drain(..run);
                    self.in_inline_ticks = run;
                    self.at_line_start = false;
                    self.emit_plain(out, &ticks);
                    continue;
                } else {
                    let line = self.outside_buf[..=pos].to_owned();
                    self.outside_buf.drain(..=pos);
                    self.at_line_start = true;
                    self.emit_plain(out, &line);
                    continue;
                }
            }

            // No trigger/tick/newline found
            if is_eof {
                let rest = std::mem::take(&mut self.outside_buf);
                self.at_line_start = rest.ends_with('\n');
                self.emit_plain(out, &rest);
                return;
            }
            let hold = partial_overlap_bytes(&self.outside_buf, &HOLD_OUTSIDE_MARKERS);
            let safe = self.outside_buf.len().saturating_sub(hold);
            if safe > 0 {
                let piece = self.outside_buf[..safe].to_owned();
                self.outside_buf.drain(..safe);
                self.at_line_start = false;
                self.emit_plain(out, &piece);
            }
            return;
        }
    }

    fn emit_param_prefix(&mut self, out: &mut Vec<Event>, key: &str, as_string: bool) {
        let prefix = if self.active_args_started { "," } else { "{" };
        self.active_args_started = true;
        let mut piece = String::with_capacity(key.len() + 6);
        piece.push_str(prefix);
        piece.push('"');
        piece.push_str(&escape_json_string_content(key));
        piece.push_str("\":");
        if as_string {
            piece.push('"');
        }
        out.push(Event::ToolArgs {
            index: self.active_tool_index.unwrap(),
            arguments: piece,
        });
    }

    fn drain_protocol(&mut self, out: &mut Vec<Event>, is_eof: bool) {
        loop {
            match self.state {
                ProtoState::Failed | ProtoState::Outside | ProtoState::InspectCandidate => return,
                ProtoState::InEnvelope => {
                    let trimmed_len = self.proto_buf.len() - self.proto_buf.trim_start().len();
                    if trimmed_len > 0 {
                        self.proto_buf.drain(..trimmed_len);
                    }
                    if self.proto_buf.is_empty() {
                        return;
                    }
                    let Some(gt) = self.proto_buf.find('>') else {
                        if self.proto_buf.len() > self.max_tag_bytes {
                            self.fail(out, "TOOL_PROTOCOL_MISMATCH", "oversized_dsml_tag".to_string());
                        }
                        return;
                    };
                    if gt + 1 > self.max_tag_bytes {
                        self.fail(out, "TOOL_PROTOCOL_MISMATCH", "oversized_dsml_tag".to_string());
                        return;
                    }
                    let tag = self.proto_buf[..=gt].to_owned();
                    let inner = &tag[..tag.len() - 1];

                    // If we haven't opened an envelope yet, require `<｜DSML｜ ?(function_calls|tool_calls|calls)>`
                    if self.envelope_tag.is_none() {
                        if let Some((false, rest)) = strip_dsml_prefix(inner) {
                            let tn = rest.trim().to_ascii_lowercase();
                            if is_envelope_tag(&tn) {
                                self.envelope_tag = Some(tn);
                                self.envelope_call_count = 0;
                                self.proto_buf.drain(..=gt);
                                continue;
                            }
                        }
                        self.fail(
                            out,
                            "TOOL_PROTOCOL_MISMATCH",
                            "stray_or_unwrapped_dsml_marker".to_string(),
                        );
                        return;
                    }

                    // Already inside an envelope: expect `</｜DSML｜ ?(calls|tool_calls|function_calls)>` or `<｜DSML｜ ?invoke ...>`
                    match strip_dsml_prefix(inner) {
                        Some((true, rest)) => {
                            let tn = rest.trim().to_ascii_lowercase();
                            if is_envelope_tag(&tn) {
                                if self.envelope_call_count == 0 {
                                    self.fail(
                                        out,
                                        "TOOL_PROTOCOL_MISMATCH",
                                        "empty_dsml_envelope".to_string(),
                                    );
                                    return;
                                }
                                self.proto_buf.drain(..=gt);
                                self.envelope_tag = None;
                                // Return trailing text back to OutsideProtocolScanner!
                                let tail = std::mem::take(&mut self.proto_buf);
                                self.state = ProtoState::Outside;
                                if !tail.is_empty() {
                                    self.outside_buf.push_str(&tail);
                                    self.drain_outside(out, is_eof);
                                }
                                return;
                            }
                            self.fail(
                                out,
                                "TOOL_PROTOCOL_MISMATCH",
                                "unexpected_closing_tag_in_envelope".to_string(),
                            );
                            return;
                        }
                        Some((false, rest)) if rest.starts_with("invoke") => {
                            let after = &rest["invoke".len()..];
                            if !after.is_empty() && !after.as_bytes()[0].is_ascii_whitespace() {
                                self.fail(
                                    out,
                                    "TOOL_PROTOCOL_MISMATCH",
                                    "malformed_dsml_invoke_tag".to_string(),
                                );
                                return;
                            }
                            let attrs = match parse_attrs_strict(after) {
                                Ok(a) => a,
                                Err(reason) => {
                                    self.fail(out, "TOOL_PROTOCOL_MISMATCH", reason);
                                    return;
                                }
                            };
                            let mut tool_name: Option<String> = None;
                            for (k, v) in attrs {
                                if k != "name" {
                                    self.fail(
                                        out,
                                        "TOOL_PROTOCOL_MISMATCH",
                                        format!("unknown_dsml_invoke_attr:{k}"),
                                    );
                                    return;
                                }
                                tool_name = Some(v);
                            }
                            let Some(name) = tool_name.filter(|s| !s.is_empty()) else {
                                self.fail(
                                    out,
                                    "TOOL_PROTOCOL_MISMATCH",
                                    "missing_dsml_invoke_name".to_string(),
                                );
                                return;
                            };
                            let idx = self.next_tool_index;
                            self.next_tool_index += 1;
                            self.active_tool_index = Some(idx);
                            self.active_tool_name = Some(name.clone());
                            self.active_args_started = false;
                            self.seen_params.clear();
                            self.proto_buf.drain(..=gt);
                            self.state = ProtoState::InInvoke;
                            out.push(Event::ToolStart { index: idx, name });
                            continue;
                        }
                        _ => {
                            self.fail(
                                out,
                                "TOOL_PROTOCOL_MISMATCH",
                                "unexpected_content_inside_dsml_envelope".to_string(),
                            );
                            return;
                        }
                    }
                }
                ProtoState::InInvoke => {
                    let trimmed_len = self.proto_buf.len() - self.proto_buf.trim_start().len();
                    if trimmed_len > 0 {
                        self.proto_buf.drain(..trimmed_len);
                    }
                    if self.proto_buf.is_empty() {
                        return;
                    }
                    let Some(gt) = self.proto_buf.find('>') else {
                        if self.proto_buf.len() > self.max_tag_bytes {
                            self.fail(out, "TOOL_PROTOCOL_MISMATCH", "oversized_dsml_tag".to_string());
                        }
                        return;
                    };
                    if gt + 1 > self.max_tag_bytes {
                        self.fail(out, "TOOL_PROTOCOL_MISMATCH", "oversized_dsml_tag".to_string());
                        return;
                    }
                    let tag = self.proto_buf[..=gt].to_owned();
                    let inner = &tag[..tag.len() - 1];
                    match strip_dsml_prefix(inner) {
                        Some((true, rest)) if rest.trim() == "invoke" => {
                            let idx = self.active_tool_index.take().unwrap();
                            let name = self.active_tool_name.take().unwrap();
                            let closing = if self.active_args_started { "}" } else { "{}" };
                            self.active_args_started = false;
                            self.seen_params.clear();
                            self.total_calls_completed += 1;
                            self.proto_buf.drain(..=gt);
                            out.push(Event::InvokeReady {
                                index: idx,
                                name: name.clone(),
                                closing,
                            });
                            if self.deferred_close {
                                self.pending_closes.push((idx, name, closing));
                            } else {
                                out.push(Event::DeferredClose { index: idx, name, closing });
                            }
                            if self.in_bare_invoke {
                                self.in_bare_invoke = false;
                                let tail = std::mem::take(&mut self.proto_buf);
                                self.state = ProtoState::Outside;
                                if !tail.is_empty() {
                                    self.outside_buf.push_str(&tail);
                                    self.drain_outside(out, is_eof);
                                }
                                return;
                            }
                            self.envelope_call_count += 1;
                            self.state = ProtoState::InEnvelope;
                            continue;
                        }
                        Some((false, rest)) if rest.starts_with("parameter") => {
                            let after = &rest["parameter".len()..];
                            if !after.is_empty() && !after.as_bytes()[0].is_ascii_whitespace() {
                                self.fail(
                                    out,
                                    "TOOL_PROTOCOL_MISMATCH",
                                    "malformed_dsml_parameter_tag".to_string(),
                                );
                                return;
                            }
                            let attrs = match parse_attrs_strict(after) {
                                Ok(a) => a,
                                Err(reason) => {
                                    self.fail(out, "TOOL_PROTOCOL_MISMATCH", reason);
                                    return;
                                }
                            };
                            let mut pname: Option<String> = None;
                            let mut sflag: Option<String> = None;
                            for (k, v) in attrs {
                                match k.as_str() {
                                    "name" => pname = Some(v),
                                    "string" => sflag = Some(v),
                                    _ => {
                                        self.fail(
                                            out,
                                            "TOOL_PROTOCOL_MISMATCH",
                                            format!("unknown_dsml_parameter_attr:{k}"),
                                        );
                                        return;
                                    }
                                }
                            }
                            let Some(pname) = pname.filter(|s| !s.is_empty()) else {
                                self.fail(
                                    out,
                                    "TOOL_PROTOCOL_MISMATCH",
                                    "missing_dsml_parameter_name".to_string(),
                                );
                                return;
                            };
                            let is_str = match sflag.as_deref().unwrap_or("true") {
                                "true" => true,
                                "false" => false,
                                other => {
                                    self.fail(
                                        out,
                                        "TOOL_PROTOCOL_MISMATCH",
                                        format!("invalid_dsml_string_attr:{other}"),
                                    );
                                    return;
                                }
                            };
                            if !self.seen_params.insert(pname.clone()) {
                                self.fail(
                                    out,
                                    "TOOL_SCHEMA_INVALID",
                                    format!("duplicate_parameter:{pname}"),
                                );
                                return;
                            }
                            self.proto_buf.drain(..=gt);
                            self.active_param_name = Some(pname.clone());
                            self.active_param_buf.clear();
                            if is_str {
                                self.emit_param_prefix(out, &pname, true);
                                self.state = ProtoState::InParamString;
                            } else {
                                self.state = ProtoState::InParamNonString;
                            }
                            continue;
                        }
                        _ => {
                            self.fail(
                                out,
                                "TOOL_PROTOCOL_MISMATCH",
                                "unexpected_text_or_tag_inside_dsml_invoke".to_string(),
                            );
                            return;
                        }
                    }
                }
                ProtoState::InParamString => {
                    if let Some((idx, marker)) = find_earliest(&self.proto_buf, &PARAM_CLOSERS) {
                        let mut piece = escape_json_string_content(&self.proto_buf[..idx]);
                        piece.push('"');
                        self.proto_buf.drain(..idx + marker.len());
                        out.push(Event::ToolArgs {
                            index: self.active_tool_index.unwrap(),
                            arguments: piece,
                        });
                        self.active_param_name = None;
                        self.state = ProtoState::InInvoke;
                        continue;
                    }
                    if is_eof {
                        return;
                    }
                    let hold = partial_overlap_bytes(&self.proto_buf, &PARAM_CLOSERS);
                    let safe = self.proto_buf.len().saturating_sub(hold);
                    if safe > 0 {
                        let escaped = escape_json_string_content(&self.proto_buf[..safe]);
                        self.proto_buf.drain(..safe);
                        out.push(Event::ToolArgs {
                            index: self.active_tool_index.unwrap(),
                            arguments: escaped,
                        });
                    }
                    return;
                }
                ProtoState::InParamNonString => {
                    // Enforce non-string buffer limit BEFORE finding closer so a single huge chunk CANNOT bypass!
                    if let Some((idx, marker)) = find_earliest(&self.proto_buf, &PARAM_CLOSERS) {
                        if self.active_param_buf.len() + idx > self.max_non_string_bytes {
                            self.fail(
                                out,
                                "BUFFER_LIMIT_EXCEEDED",
                                "non_string_param_buffer_exceeded".to_string(),
                            );
                            return;
                        }
                        self.active_param_buf.push_str(&self.proto_buf[..idx]);
                        self.proto_buf.drain(..idx + marker.len());
                        let raw_val = std::mem::take(&mut self.active_param_buf);
                        let pname = self.active_param_name.take().unwrap();
                        let t_idx = self.active_tool_index.unwrap();
                        // Emit prefix here so active_args_started stays in sync in Rust,
                        // while letting host JS validate/coerce the scalar JSON value!
                        self.emit_param_prefix(out, &pname, false);
                        out.push(Event::NonStringParam {
                            index: t_idx,
                            param_name: pname,
                            raw_value: raw_val,
                        });
                        self.state = ProtoState::InInvoke;
                        continue;
                    }
                    if self.active_param_buf.len() + self.proto_buf.len() > self.max_non_string_bytes {
                        self.fail(
                            out,
                            "BUFFER_LIMIT_EXCEEDED",
                            "non_string_param_buffer_exceeded".to_string(),
                        );
                        return;
                    }
                    if is_eof {
                        return;
                    }
                    let hold = partial_overlap_bytes(&self.proto_buf, &PARAM_CLOSERS);
                    let safe = self.proto_buf.len().saturating_sub(hold);
                    if safe > 0 {
                        self.active_param_buf.push_str(&self.proto_buf[..safe]);
                        self.proto_buf.drain(..safe);
                    }
                    return;
                }
            }
        }
    }
}

/// Encode events into compact binary frames for zero-JSON-overhead WASM transport.
pub fn encode_events(events: &[Event], out: &mut Vec<u8>) {
    out.clear();
    for ev in events {
        let (tag, index, a, b): (u8, u32, &[u8], &[u8]) = match ev {
            Event::Text(s) => (EV_TEXT, 0, s.as_bytes(), &[]),
            Event::ToolStart { index, name } => (EV_TOOL_START, *index as u32, name.as_bytes(), &[]),
            Event::ToolArgs { index, arguments } => {
                (EV_TOOL_ARGS, *index as u32, arguments.as_bytes(), &[])
            }
            Event::InvokeReady { index, name, closing } => {
                (EV_INVOKE_READY, *index as u32, name.as_bytes(), closing.as_bytes())
            }
            Event::NonStringParam { index, param_name, raw_value } => (
                EV_NON_STRING_PARAM,
                *index as u32,
                param_name.as_bytes(),
                raw_value.as_bytes(),
            ),
            Event::DeferredClose { index, name, closing } => {
                (EV_DEFERRED_CLOSE, *index as u32, name.as_bytes(), closing.as_bytes())
            }
            Event::Error { code, reason } => (EV_ERROR, 0, code.as_bytes(), reason.as_bytes()),
        };
        out.push(tag);
        out.extend_from_slice(&index.to_le_bytes());
        out.extend_from_slice(&(a.len() as u32).to_le_bytes());
        out.extend_from_slice(&(b.len() as u32).to_le_bytes());
        out.extend_from_slice(a);
        out.extend_from_slice(b);
    }
}

// ============================================================
// WASM C-ABI Exports (single-threaded linear memory, zero deps)
// ============================================================
#[cfg(target_arch = "wasm32")]
mod wasm_abi {
    use super::*;
    use std::cell::RefCell;

    struct WasmHost {
        slots: Vec<Option<DsmlTranscoder>>,
        in_buf: Vec<u8>,
        out_buf: Vec<u8>,
    }

    thread_local! {
        static HOST: RefCell<WasmHost> = RefCell::new(WasmHost {
            slots: Vec::new(),
            in_buf: Vec::new(),
            out_buf: Vec::new(),
        });
    }

    #[unsafe(no_mangle)]
    pub extern "C" fn tx_alloc_in(cap: u32) -> u32 {
        HOST.with(|h| {
            let mut h = h.borrow_mut();
            let need = cap as usize;
            if h.in_buf.len() < need {
                h.in_buf.resize(need, 0);
            }
            h.in_buf.as_mut_ptr() as u32
        })
    }

    #[unsafe(no_mangle)]
    pub extern "C" fn tx_out_ptr() -> u32 {
        HOST.with(|h| h.borrow().out_buf.as_ptr() as u32)
    }

    #[unsafe(no_mangle)]
    pub extern "C" fn tx_new(
        max_non_string_bytes: u32,
        max_tag_bytes: u32,
        flags: u32, // bit 0: allow_omitted_outer_close, bit 1: deferred_close, bit 2: allow_bare_invoke
    ) -> u32 {
        HOST.with(|h| {
            let mut h = h.borrow_mut();
            let allow_outer = (flags & 1) != 0;
            let deferred = (flags & 2) != 0;
            let allow_bare = (flags & 4) != 0;
            let tx = DsmlTranscoder::new_with_options(
                max_non_string_bytes as usize,
                max_tag_bytes as usize,
                allow_outer,
                deferred,
                allow_bare,
            );
            for (idx, slot) in h.slots.iter_mut().enumerate() {
                if slot.is_none() {
                    *slot = Some(tx);
                    return (idx + 1) as u32;
                }
            }
            h.slots.push(Some(tx));
            h.slots.len() as u32
        })
    }

    #[unsafe(no_mangle)]
    pub extern "C" fn tx_feed(handle: u32, len: u32) -> u32 {
        HOST.with(|h| {
            let mut h = h.borrow_mut();
            let idx = (handle as usize).checked_sub(1);
            let Some(i) = idx else { return 0 };
            let input = h.in_buf[..(len as usize).min(h.in_buf.len())].to_vec();
            let events = match h.slots.get_mut(i).and_then(|s| s.as_mut()) {
                Some(tx) => tx.feed_bytes(&input),
                None => Vec::new(),
            };
            encode_events(&events, &mut h.out_buf);
            h.out_buf.len() as u32
        })
    }

    #[unsafe(no_mangle)]
    pub extern "C" fn tx_finish(handle: u32, clean_stop: u32) -> u32 {
        HOST.with(|h| {
            let mut h = h.borrow_mut();
            let idx = (handle as usize).checked_sub(1);
            let Some(i) = idx else { return 0 };
            let events = match h.slots.get_mut(i).and_then(|s| s.as_mut()) {
                Some(tx) => tx.finish(clean_stop != 0),
                None => Vec::new(),
            };
            encode_events(&events, &mut h.out_buf);
            h.out_buf.len() as u32
        })
    }

    #[unsafe(no_mangle)]
    pub extern "C" fn tx_peak_buf(handle: u32) -> u32 {
        HOST.with(|h| {
            let h = h.borrow();
            let Some(i) = (handle as usize).checked_sub(1) else {
                return 0;
            };
            h.slots
                .get(i)
                .and_then(|s| s.as_ref())
                .map(|tx| tx.peak_buffered_bytes as u32)
                .unwrap_or(0)
        })
    }

    #[unsafe(no_mangle)]
    pub extern "C" fn tx_used_bare_invoke(handle: u32) -> u32 {
        HOST.with(|h| {
            let h = h.borrow();
            let Some(i) = (handle as usize).checked_sub(1) else {
                return 0;
            };
            h.slots
                .get(i)
                .and_then(|s| s.as_ref())
                .map(|tx| if tx.used_bare_invoke { 1 } else { 0 })
                .unwrap_or(0)
        })
    }

    #[unsafe(no_mangle)]
    pub extern "C" fn tx_active_handles() -> u32 {
        HOST.with(|h| h.borrow().slots.iter().filter(|s| s.is_some()).count() as u32)
    }

    #[unsafe(no_mangle)]
    pub extern "C" fn tx_free(handle: u32) {
        HOST.with(|h| {
            let mut h = h.borrow_mut();
            if let Some(i) = (handle as usize).checked_sub(1) {
                if let Some(slot) = h.slots.get_mut(i) {
                    *slot = None;
                }
            }
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn run_chunks(wire: &str, step: usize, clean_stop: bool, allow_outer: bool) -> (String, Vec<(usize, String, String, bool)>, Vec<(&'static str, String)>, usize) {
        let mut tx = DsmlTranscoder::new(DEFAULT_MAX_NON_STRING_BYTES, DEFAULT_MAX_TAG_BYTES, allow_outer, true);
        let mut plain = String::new();
        let mut calls: Vec<(usize, String, String, bool)> = Vec::new();
        let mut errs = Vec::new();
        let mut handle = |ev: Event| match ev {
            Event::Text(t) => plain.push_str(&t),
            Event::ToolStart { index, name } => calls.push((index, name, String::new(), false)),
            Event::ToolArgs { index, arguments } => calls[index].2.push_str(&arguments),
            Event::NonStringParam { index, raw_value, .. } => calls[index].2.push_str(raw_value.trim()),
            Event::InvokeReady { .. } => {}
            Event::DeferredClose { index, closing, .. } => {
                calls[index].2.push_str(closing);
                calls[index].3 = true;
            }
            Event::Error { code, reason } => errs.push((code, reason)),
        };
        for chunk in wire.as_bytes().chunks(step) {
            for ev in tx.feed_bytes(chunk) {
                handle(ev);
            }
        }
        for ev in tx.finish(clean_stop) {
            handle(ev);
        }
        (plain, calls, errs, tx.peak_buffered_bytes)
    }

    #[test]
    fn v41_markdown_in_body_and_markdown_outside_example() {
        let b = "\u{ff5c}";
        let wire = format!(
            "Example:\n```xml\n<{b}DSML{b} calls><{b}DSML{b} invoke name=\"nope\"></{b}DSML{b} invoke></{b}DSML{b} calls>\n```\nNow real:\n<{b}DSML{b} calls>\n<{b}DSML{b} invoke name=\"write\">\n<{b}DSML{b} parameter name=\"path\" string=\"true\">a.md</{b}DSML{b} parameter>\n<{b}DSML{b} parameter name=\"content\" string=\"true\">````md\n```py\n\"中文\" \\ `ok`\n```\n````</{b}DSML{b} parameter>\n</{b}DSML{b} invoke>\n</{b}DSML{b} calls>\nTail."
        );
        let (p1, c1, e1, peak1) = run_chunks(&wire, 1, true, true);
        let (pf, cf, ef, _) = run_chunks(&wire, wire.len(), true, true);
        assert!(e1.is_empty() && ef.is_empty(), "errs={e1:?}");
        assert_eq!(p1, pf);
        assert!(p1.contains("```xml") && p1.ends_with("\nTail."));
        assert_eq!(c1, cf);
        assert_eq!(c1.len(), 1);
        assert!(c1[0].3);
        assert!(peak1 < 128, "peak={peak1}");
    }

    #[test]
    fn omitted_outer_calls_closer_safe_only_when_inner_invoke_closed_at_clean_stop() {
        let b = "\u{ff5c}";
        // Case B: inner </parameter> & </invoke> cleanly closed, ONLY outer </｜DSML｜ calls> omitted at clean stop
        let wire_ok = format!(
            "<{b}DSML{b} calls>\n<{b}DSML{b} invoke name=\"write\">\n<{b}DSML{b} parameter name=\"path\" string=\"true\">x.txt</{b}DSML{b} parameter>\n<{b}DSML{b} parameter name=\"content\" string=\"true\">COMPLETE</{b}DSML{b} parameter>\n</{b}DSML{b} invoke>\n"
        );
        let (_, calls, errs, _) = run_chunks(&wire_ok, 7, true, true);
        assert!(errs.is_empty(), "expected clean acceptance: {errs:?}");
        assert_eq!(calls.len(), 1);
        assert!(calls[0].3);
        assert_eq!(calls[0].2, r#"{"path":"x.txt","content":"COMPLETE"}"#);

        // Same wire on non-stop (e.g. finish_reason="length" or disconnect) MUST FAIL CLOSED!
        let (_, calls_len, errs_len, _) = run_chunks(&wire_ok, 7, false, true);
        assert_eq!(errs_len[0].0, "INCOMPLETE_TOOL_CALL");
        assert!(!calls_len[0].3);

        // Case C: inner </parameter> omitted even at clean stop MUST FAIL CLOSED with exact param diagnostic!
        let wire_unclosed_param = format!(
            "<{b}DSML{b} calls>\n<{b}DSML{b} invoke name=\"write\">\n<{b}DSML{b} parameter name=\"path\" string=\"true\">x.txt</{b}DSML{b} parameter>\n<{b}DSML{b} parameter name=\"content\" string=\"true\">HALF_CONTENT"
        );
        let (_, calls_bad, errs_bad, _) = run_chunks(&wire_unclosed_param, 7, true, true);
        assert_eq!(errs_bad[0].0, "INCOMPLETE_TOOL_CALL");
        assert_eq!(errs_bad[0].1, "INCOMPLETE_TOOL_ARGUMENT:unclosed_dsml_parameter:content");
        assert!(!calls_bad[0].3);
    }

    #[test]
    fn p26_prose_dsml_citations_never_false_fail_or_execute() {
        let b = "\u{ff5c}";
        let prose = format!(
            "分析日志：\n\
             1. 引号包裹 \"<{b}DSML{b} calls>\" 与 '</{b}DSML{b} invoke>' 以及「<{b}DSML{b} parameter name=\"x\">」。\n\
             2. 正文提及：当前协议用 <{b}DSML{b} calls> 包裹工具调用，若省略 </{b}DSML{b} calls> 或只有 <{b}DSML{b} parameter> 没有 <{b}DSML{b} invoke> 会报错。\n\
             3. 占位与说明：格式 <{b}DSML{b} invoke name=\"read\"> 用于读取文件，或 <{b}DSML{b} invoke name=\"...\">。\n\
             > <{b}DSML{b} invoke name=\"write\"><{b}DSML{b} parameter name=\"path\" string=\"true\">never.txt</{b}DSML{b} parameter></{b}DSML{b} invoke>\n\
             结论正常输出。"
        );
        let (p1, c1, e1, _) = run_chunks(&prose, 1, true, true);
        let (pf, cf, ef, _) = run_chunks(&prose, prose.len(), true, true);
        assert!(e1.is_empty() && ef.is_empty(), "prose errors: 1B={e1:?} full={ef:?}");
        assert!(c1.is_empty() && cf.is_empty(), "prose must execute 0 tools");
        assert_eq!(p1, prose);
        assert_eq!(pf, prose);
    }

    #[test]
    fn p26_bare_invoke_deterministic_compat_and_strict_gates() {
        let b = "\u{ff5c}";
        let bare = format!(
            "先读取文件：\n<{b}DSML{b} invoke name=\"read\">\n<{b}DSML{b} parameter name=\"filePath\" string=\"true\">probe.txt</{b}DSML{b} parameter>\n</{b}DSML{b} invoke>\n"
        );
        // Allowed by default when complete + clean stop
        let (p1, c1, e1, _) = run_chunks(&bare, 1, true, true);
        let (pf, cf, ef, _) = run_chunks(&bare, bare.len(), true, true);
        assert!(e1.is_empty() && ef.is_empty(), "bare errs: {e1:?}");
        assert_eq!(p1, pf);
        assert_eq!(c1, cf);
        assert_eq!(c1.len(), 1);
        assert_eq!(c1[0].1, "read");
        assert!(c1[0].3);
        assert_eq!(c1[0].2, r#"{"filePath":"probe.txt"}"#);

        // Aborted bare invoke MUST release 0 deferred closers
        let (_, c_ab, e_ab, _) = run_chunks(&bare, 5, false, true);
        assert_eq!(e_ab[0].0, "INCOMPLETE_TOOL_CALL");
        assert!(!c_ab[0].3);

        // Disabled allow_bare_invoke MUST fail with MISSING_CALLS_ENVELOPE
        let mut tx_strict = DsmlTranscoder::new_with_options(DEFAULT_MAX_NON_STRING_BYTES, DEFAULT_MAX_TAG_BYTES, true, true, false);
        let evs = tx_strict.feed_str(&bare);
        assert!(evs.iter().any(|e| matches!(e, Event::Error { code: "TOOL_PROTOCOL_MISMATCH", reason } if reason == "MISSING_CALLS_ENVELOPE")));
    }

    #[test]
    fn p26_orphan_parameter_rejected_with_exact_reason() {
        let b = "\u{ff5c}";
        let orphan = format!(
            "<{b}DSML{b} parameter name=\"filePath\" string=\"true\">probe.txt</{b}DSML{b} parameter>"
        );
        let (_, c1, e1, _) = run_chunks(&orphan, 1, true, true);
        let (_, cf, ef, _) = run_chunks(&orphan, orphan.len(), true, true);
        assert!(c1.is_empty() && cf.is_empty());
        assert_eq!(e1.len(), 1);
        assert_eq!(e1, ef);
        assert_eq!(e1[0].0, "TOOL_PROTOCOL_MISMATCH");
        assert_eq!(e1[0].1, "ORPHAN_PARAMETER:filePath");
    }

    #[test]
    fn deferred_close_multi_tool_abort_releases_zero_closers() {
        let b = "\u{ff5c}";
        let wire = format!(
            "<{b}DSML{b} calls>\n<{b}DSML{b} invoke name=\"write\"><{b}DSML{b} parameter name=\"path\" string=\"true\">a.txt</{b}DSML{b} parameter></{b}DSML{b} invoke>\n<{b}DSML{b} invoke name=\"write\"><{b}DSML{b} parameter name=\"path\" string=\"true\">b.txt"
        );
        let (_, calls, errs, _) = run_chunks(&wire, 11, false, true);
        assert_eq!(errs[0].0, "INCOMPLETE_TOOL_CALL");
        assert_eq!(calls.len(), 2);
        assert!(!calls[0].3, "First invoke MUST NOT have closing brace released when second aborts!");
        assert!(!calls[1].3);
    }

    #[test]
    fn single_chunk_non_string_overflow_blocked() {
        let b = "\u{ff5c}";
        let big = "1".repeat(2048);
        let wire = format!(
            "<{b}DSML{b} calls><{b}DSML{b} invoke name=\"x\"><{b}DSML{b} parameter name=\"arr\" string=\"false\">[{big}]</{b}DSML{b} parameter></{b}DSML{b} invoke></{b}DSML{b} calls>"
        );
        let mut tx = DsmlTranscoder::new(1024, 512, true, true);
        let evs = tx.feed_str(&wire);
        assert!(evs.iter().any(|e| matches!(e, Event::Error { code: "BUFFER_LIMIT_EXCEEDED", .. })));
    }
}
