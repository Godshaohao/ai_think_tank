//! Minimal zero-dependency Rust incremental DSML Argument Transcoder prototype (P2.3A).
//!
//! Inspired by MIT-licensed `deepseek-ai/deepseek-recipe` (byte-level KMP/FSM incremental matching)
//! and Apache-2.0 `vLLM v0.23.0` (`DeepSeekV32ToolParser` streaming state machine).
//! Supports DeepSeek V3.2 (`function_calls`), V4 (`tool_calls`), and V4.1 (` calls` / ` invoke` / ` parameter`).

use std::collections::HashSet;

const PARAM_CLOSERS: [&str; 4] = [
    "</\u{ff5c}DSML\u{ff5c} parameter>",
    "</\u{ff5c}DSML\u{ff5c}parameter>",
    "</|DSML| parameter>",
    "</|DSML|parameter>",
];

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum TranscoderEvent {
    Text(String),
    ToolStart { index: usize, id: String, name: String },
    ToolArgs { index: usize, arguments: String },
    ToolEnd { index: usize, name: String },
    Error { code: &'static str, reason: String },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum State {
    Outside,
    InEnvelope,
    InInvoke,
    InParamString,
    InParamNonString,
    AfterEnvelope,
    Failed,
}

/// Fast byte-level JSON string content escaper (without surrounding quotes).
/// Preserves valid UTF-8 multibyte sequences directly while escaping control chars, `"` and `\`.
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
    // Ensure safe split lands on a valid UTF-8 char boundary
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

fn parse_attr<'a>(attrs: &'a str, key: &str) -> Option<&'a str> {
    let needle_dq = format!("{key}=\"");
    if let Some(i) = attrs.find(&needle_dq) {
        let rest = &attrs[i + needle_dq.len()..];
        if let Some(end) = rest.find('"') {
            return Some(&rest[..end]);
        }
    }
    let needle_sq = format!("{key}='");
    if let Some(i) = attrs.find(&needle_sq) {
        let rest = &attrs[i + needle_sq.len()..];
        if let Some(end) = rest.find('\'') {
            return Some(&rest[..end]);
        }
    }
    None
}

pub struct IncrementalDsmlTranscoder {
    state: State,
    buf: String,
    utf8_tail: Vec<u8>,
    envelope_tag: Option<String>,
    next_tool_index: usize,
    active_tool_index: Option<usize>,
    active_tool_name: Option<String>,
    active_args_started: bool,
    seen_params: HashSet<String>,
    active_param_name: Option<String>,
    active_param_buf: String,
    pub peak_buffered_bytes: usize,
}

impl Default for IncrementalDsmlTranscoder {
    fn default() -> Self {
        Self::new()
    }
}

impl IncrementalDsmlTranscoder {
    pub fn new() -> Self {
        Self {
            state: State::Outside,
            buf: String::new(),
            utf8_tail: Vec::new(),
            envelope_tag: None,
            next_tool_index: 0,
            active_tool_index: None,
            active_tool_name: None,
            active_args_started: false,
            seen_params: HashSet::new(),
            active_param_name: None,
            active_param_buf: String::new(),
            peak_buffered_bytes: 0,
        }
    }

    /// Feed arbitrary raw UTF-8 byte chunks (even split mid-UTF-8 codepoint!).
    pub fn feed_bytes(&mut self, bytes: &[u8]) -> Vec<TranscoderEvent> {
        if self.state == State::Failed || bytes.is_empty() {
            return Vec::new();
        }
        self.utf8_tail.extend_from_slice(bytes);
        let mut valid_len = self.utf8_tail.len();
        let text = loop {
            match std::str::from_utf8(&self.utf8_tail[..valid_len]) {
                Ok(s) => break s.to_owned(),
                Err(e) => {
                    if e.error_len().is_some() {
                        self.state = State::Failed;
                        return vec![TranscoderEvent::Error {
                            code: "UPSTREAM_TRANSPORT_ERROR",
                            reason: "invalid_utf8_stream".to_string(),
                        }];
                    }
                    valid_len = e.valid_up_to();
                    if valid_len == 0 {
                        return Vec::new();
                    }
                }
            }
        };
        self.utf8_tail.drain(..valid_len);
        self.feed_str(&text)
    }

    pub fn feed_str(&mut self, text: &str) -> Vec<TranscoderEvent> {
        let mut out = Vec::new();
        if self.state == State::Failed || text.is_empty() {
            return out;
        }
        self.buf.push_str(text);
        self.drain(&mut out, false);
        let cur = self.buf.len() + self.active_param_buf.len();
        if cur > self.peak_buffered_bytes {
            self.peak_buffered_bytes = cur;
        }
        out
    }

    pub fn finish(&mut self, aborted: bool) -> Vec<TranscoderEvent> {
        let mut out = Vec::new();
        if self.state == State::Failed {
            return out;
        }
        if !self.utf8_tail.is_empty() {
            self.state = State::Failed;
            out.push(TranscoderEvent::Error {
                code: "INCOMPLETE_TOOL_CALL",
                reason: "truncated_utf8_at_eof".to_string(),
            });
            return out;
        }
        self.drain(&mut out, true);
        if self.state == State::Failed {
            return out;
        }
        if aborted || !matches!(self.state, State::Outside | State::AfterEnvelope) {
            self.state = State::Failed;
            out.push(TranscoderEvent::Error {
                code: "INCOMPLETE_TOOL_CALL",
                reason: if aborted {
                    "stream_aborted".to_string()
                } else {
                    format!("unclosed_state:{:?}", self.state)
                },
            });
        }
        out
    }

    fn emit_param_prefix(&mut self, out: &mut Vec<TranscoderEvent>, key: &str, as_string: bool) {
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
        out.push(TranscoderEvent::ToolArgs {
            index: self.active_tool_index.unwrap(),
            arguments: piece,
        });
    }

    fn drain(&mut self, out: &mut Vec<TranscoderEvent>, is_eof: bool) {
        const OPEN_TRIGGERS: [&str; 2] = ["<\u{ff5c}DSML\u{ff5c}", "<|DSML|"];
        loop {
            match self.state {
                State::Failed => return,
                State::Outside | State::AfterEnvelope => {
                    if let Some((idx, _)) = find_earliest(&self.buf, &OPEN_TRIGGERS) {
                        if idx > 0 {
                            let plain = self.buf[..idx].to_owned();
                            self.buf.drain(..idx);
                            out.push(TranscoderEvent::Text(plain));
                        }
                        let Some(gt) = self.buf.find('>') else {
                            return;
                        };
                        let tag = self.buf[..=gt].to_owned();
                        let inner = &tag[..tag.len() - 1];
                        if let Some((false, rest)) = strip_dsml_prefix(inner) {
                            let tag_name = rest.trim().to_ascii_lowercase();
                            if matches!(tag_name.as_str(), "function_calls" | "tool_calls" | "calls") {
                                self.envelope_tag = Some(tag_name);
                                self.buf.drain(..=gt);
                                self.state = State::InEnvelope;
                                continue;
                            }
                        }
                        self.state = State::Failed;
                        out.push(TranscoderEvent::Error {
                            code: "TOOL_PROTOCOL_MISMATCH",
                            reason: "invalid_dsml_envelope_open".to_string(),
                        });
                        return;
                    }
                    if is_eof {
                        if !self.buf.is_empty() {
                            out.push(TranscoderEvent::Text(std::mem::take(&mut self.buf)));
                        }
                        return;
                    }
                    let hold = partial_overlap_bytes(&self.buf, &OPEN_TRIGGERS);
                    let safe = self.buf.len().saturating_sub(hold);
                    if safe > 0 {
                        let plain = self.buf[..safe].to_owned();
                        self.buf.drain(..safe);
                        out.push(TranscoderEvent::Text(plain));
                    }
                    return;
                }
                State::InEnvelope => {
                    let trimmed = self.buf.trim_start();
                    let ws = self.buf.len() - trimmed.len();
                    if ws > 0 {
                        self.buf.drain(..ws);
                    }
                    let Some(gt) = self.buf.find('>') else {
                        return;
                    };
                    let tag = self.buf[..=gt].to_owned();
                    let inner = &tag[..tag.len() - 1];
                    match strip_dsml_prefix(inner) {
                        Some((true, rest)) => {
                            let tn = rest.trim().to_ascii_lowercase();
                            if self.envelope_tag.as_deref() == Some(tn.as_str()) {
                                self.buf.drain(..=gt);
                                self.envelope_tag = None;
                                self.state = State::AfterEnvelope;
                                continue;
                            }
                            self.state = State::Failed;
                            out.push(TranscoderEvent::Error {
                                code: "TOOL_PROTOCOL_MISMATCH",
                                reason: "mismatched_envelope_close".to_string(),
                            });
                            return;
                        }
                        Some((false, rest)) if rest.starts_with("invoke") => {
                            let attrs = rest["invoke".len()..].trim();
                            let Some(name) = parse_attr(attrs, "name") else {
                                self.state = State::Failed;
                                out.push(TranscoderEvent::Error {
                                    code: "TOOL_PROTOCOL_MISMATCH",
                                    reason: "missing_invoke_name".to_string(),
                                });
                                return;
                            };
                            let idx = self.next_tool_index;
                            self.next_tool_index += 1;
                            self.active_tool_index = Some(idx);
                            self.active_tool_name = Some(name.to_owned());
                            self.active_args_started = false;
                            self.seen_params.clear();
                            self.buf.drain(..=gt);
                            self.state = State::InInvoke;
                            out.push(TranscoderEvent::ToolStart {
                                index: idx,
                                id: format!("call_rs_{idx}"),
                                name: name.to_owned(),
                            });
                            continue;
                        }
                        _ => {
                            self.state = State::Failed;
                            out.push(TranscoderEvent::Error {
                                code: "TOOL_PROTOCOL_MISMATCH",
                                reason: "unexpected_tag_in_envelope".to_string(),
                            });
                            return;
                        }
                    }
                }
                State::InInvoke => {
                    let trimmed = self.buf.trim_start();
                    let ws = self.buf.len() - trimmed.len();
                    if ws > 0 {
                        self.buf.drain(..ws);
                    }
                    let Some(gt) = self.buf.find('>') else {
                        return;
                    };
                    let tag = self.buf[..=gt].to_owned();
                    let inner = &tag[..tag.len() - 1];
                    match strip_dsml_prefix(inner) {
                        Some((true, rest)) if rest.trim() == "invoke" => {
                            let idx = self.active_tool_index.take().unwrap();
                            let name = self.active_tool_name.take().unwrap();
                            let closer = if self.active_args_started { "}" } else { "{}" };
                            out.push(TranscoderEvent::ToolArgs {
                                index: idx,
                                arguments: closer.to_string(),
                            });
                            out.push(TranscoderEvent::ToolEnd { index: idx, name });
                            self.active_args_started = false;
                            self.seen_params.clear();
                            self.buf.drain(..=gt);
                            self.state = State::InEnvelope;
                            continue;
                        }
                        Some((false, rest)) if rest.starts_with("parameter") => {
                            let attrs = rest["parameter".len()..].trim();
                            let Some(pname) = parse_attr(attrs, "name") else {
                                self.state = State::Failed;
                                out.push(TranscoderEvent::Error {
                                    code: "TOOL_PROTOCOL_MISMATCH",
                                    reason: "missing_param_name".to_string(),
                                });
                                return;
                            };
                            let sflag = parse_attr(attrs, "string").unwrap_or("true");
                            if sflag != "true" && sflag != "false" {
                                self.state = State::Failed;
                                out.push(TranscoderEvent::Error {
                                    code: "TOOL_PROTOCOL_MISMATCH",
                                    reason: "invalid_string_attr".to_string(),
                                });
                                return;
                            }
                            if !self.seen_params.insert(pname.to_owned()) {
                                self.state = State::Failed;
                                out.push(TranscoderEvent::Error {
                                    code: "TOOL_PROTOCOL_MISMATCH",
                                    reason: format!("duplicate_param:{pname}"),
                                });
                                return;
                            }
                            let pname_owned = pname.to_owned();
                            let is_str = sflag == "true";
                            self.buf.drain(..=gt);
                            self.active_param_name = Some(pname_owned.clone());
                            self.active_param_buf.clear();
                            if is_str {
                                self.emit_param_prefix(out, &pname_owned, true);
                                self.state = State::InParamString;
                            } else {
                                self.state = State::InParamNonString;
                            }
                            continue;
                        }
                        _ => {
                            self.state = State::Failed;
                            out.push(TranscoderEvent::Error {
                                code: "TOOL_PROTOCOL_MISMATCH",
                                reason: "unexpected_tag_in_invoke".to_string(),
                            });
                            return;
                        }
                    }
                }
                State::InParamString => {
                    if let Some((idx, marker)) = find_earliest(&self.buf, &PARAM_CLOSERS) {
                        let mut piece = escape_json_string_content(&self.buf[..idx]);
                        piece.push('"');
                        self.buf.drain(..idx + marker.len());
                        out.push(TranscoderEvent::ToolArgs {
                            index: self.active_tool_index.unwrap(),
                            arguments: piece,
                        });
                        self.active_param_name = None;
                        self.state = State::InInvoke;
                        continue;
                    }
                    if is_eof {
                        return;
                    }
                    let hold = partial_overlap_bytes(&self.buf, &PARAM_CLOSERS);
                    let safe = self.buf.len().saturating_sub(hold);
                    if safe > 0 {
                        let escaped = escape_json_string_content(&self.buf[..safe]);
                        self.buf.drain(..safe);
                        out.push(TranscoderEvent::ToolArgs {
                            index: self.active_tool_index.unwrap(),
                            arguments: escaped,
                        });
                    }
                    return;
                }
                State::InParamNonString => {
                    if let Some((idx, marker)) = find_earliest(&self.buf, &PARAM_CLOSERS) {
                        self.active_param_buf.push_str(&self.buf[..idx]);
                        self.buf.drain(..idx + marker.len());
                        let val = self.active_param_buf.trim().to_owned();
                        let pname = self.active_param_name.take().unwrap();
                        self.active_param_buf.clear();
                        self.emit_param_prefix(out, &pname, false);
                        out.push(TranscoderEvent::ToolArgs {
                            index: self.active_tool_index.unwrap(),
                            arguments: val,
                        });
                        self.state = State::InInvoke;
                        continue;
                    }
                    if is_eof {
                        return;
                    }
                    let hold = partial_overlap_bytes(&self.buf, &PARAM_CLOSERS);
                    let safe = self.buf.len().saturating_sub(hold);
                    if safe > 0 {
                        self.active_param_buf.push_str(&self.buf[..safe]);
                        self.buf.drain(..safe);
                    }
                    return;
                }
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn collect(wire: &str, chunk_bytes: usize) -> (String, Vec<(usize, String, String)>, usize, bool) {
        let mut tx = IncrementalDsmlTranscoder::new();
        let mut plain = String::new();
        let mut calls: Vec<(usize, String, String)> = Vec::new();
        let mut had_err = false;
        for chunk in wire.as_bytes().chunks(chunk_bytes) {
            for ev in tx.feed_bytes(chunk) {
                match ev {
                    TranscoderEvent::Text(t) => plain.push_str(&t),
                    TranscoderEvent::ToolStart { index, name, .. } => calls.push((index, name, String::new())),
                    TranscoderEvent::ToolArgs { index, arguments } => calls[index].2.push_str(&arguments),
                    TranscoderEvent::Error { .. } => had_err = true,
                    TranscoderEvent::ToolEnd { .. } => {}
                }
            }
        }
        for ev in tx.finish(false) {
            if let TranscoderEvent::Error { .. } = ev {
                had_err = true;
            }
        }
        (plain, calls, tx.peak_buffered_bytes, had_err)
    }

    #[test]
    fn v41_1byte_utf8_split_and_chunk_equivalence() {
        let wire = "你好\n<\u{ff5c}DSML\u{ff5c} calls>\n<\u{ff5c}DSML\u{ff5c} invoke name=\"write\">\n<\u{ff5c}DSML\u{ff5c} parameter name=\"path\" string=\"true\">doc.md</\u{ff5c}DSML\u{ff5c} parameter>\n<\u{ff5c}DSML\u{ff5c} parameter name=\"content\" string=\"true\">```py\n\"中文\" \\ `ok` 🚀\n```</\u{ff5c}DSML\u{ff5c} parameter>\n<\u{ff5c}DSML\u{ff5c} parameter name=\"n\" string=\"false\">42</\u{ff5c}DSML\u{ff5c} parameter>\n</\u{ff5c}DSML\u{ff5c} invoke>\n</\u{ff5c}DSML\u{ff5c} calls>";
        let (p1, c1, peak1, e1) = collect(wire, 1);
        let (p7, c7, _, e7) = collect(wire, 7);
        let (pf, cf, _, ef) = collect(wire, wire.len());
        assert!(!e1 && !e7 && !ef);
        assert_eq!(p1, "你好\n");
        assert_eq!(p1, p7);
        assert_eq!(p1, pf);
        assert_eq!(c1, c7);
        assert_eq!(c1, cf);
        assert_eq!(c1[0].2, r#"{"path":"doc.md","content":"```py\n\"中文\" \\ `ok` 🚀\n```","n":42}"#);
        assert!(peak1 < 128, "expected O(1) peak buffer, got {peak1}");
    }

    #[test]
    fn aborted_stream_fails_closed() {
        let wire = "<\u{ff5c}DSML\u{ff5c} calls><\u{ff5c}DSML\u{ff5c} invoke name=\"write\"><\u{ff5c}DSML\u{ff5c} parameter name=\"path\" string=\"true\">x.txt</\u{ff5c}DSML\u{ff5c} parameter><\u{ff5c}DSML\u{ff5c} parameter name=\"content\" string=\"true\">PARTIAL";
        let mut tx = IncrementalDsmlTranscoder::new();
        let _ = tx.feed_bytes(wire.as_bytes());
        let end = tx.finish(true);
        assert!(matches!(end.first(), Some(TranscoderEvent::Error { code: "INCOMPLETE_TOOL_CALL", .. })));
    }
}
