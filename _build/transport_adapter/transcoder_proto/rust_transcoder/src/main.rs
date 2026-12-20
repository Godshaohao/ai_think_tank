use std::time::Instant;
use dsml_transcoder_proto::{IncrementalDsmlTranscoder, TranscoderEvent};

fn main() {
    let b = "\u{ff5c}";
    println!("[");
    let sizes = [50usize, 500, 5000];
    for (idx, &size_kb) in sizes.iter().enumerate() {
        let unit = "a\"b\\c\nd\t中文🚀";
        let mut payload = String::with_capacity(size_kb * 1024 + 32);
        while payload.len() < size_kb * 1024 {
            payload.push_str(unit);
        }
        while !payload.is_char_boundary(size_kb * 1024) && payload.len() > size_kb * 1024 {
            payload.pop();
        }
        let wire = format!(
            "<{b}DSML{b} calls><{b}DSML{b} invoke name=\"write\"><{b}DSML{b} parameter name=\"path\" string=\"true\">b.txt</{b}DSML{b} parameter><{b}DSML{b} parameter name=\"content\" string=\"true\">{payload}</{b}DSML{b} parameter></{b}DSML{b} invoke></{b}DSML{b} calls>"
        );
        let t0 = Instant::now();
        let mut tx = IncrementalDsmlTranscoder::new();
        let mut out_bytes = 0usize;
        for chunk in wire.as_bytes().chunks(64) {
            for ev in tx.feed_bytes(chunk) {
                if let TranscoderEvent::ToolArgs { arguments, .. } = ev {
                    out_bytes += arguments.len();
                }
            }
        }
        let end = tx.finish(false);
        assert!(end.is_empty());
        let dt_ms = t0.elapsed().as_secs_f64() * 1000.0;
        let mb_s = (wire.len() as f64 / (1024.0 * 1024.0)) / (dt_ms / 1000.0);
        let comma = if idx + 1 < sizes.len() { "," } else { "" };
        println!(
            "  {{\"size_kb\": {size_kb}, \"rust_ms\": {:.2}, \"rust_mb_s\": {:.1}, \"peak_buf_bytes\": {}, \"out_bytes\": {}}}{comma}",
            dt_ms, mb_s, tx.peak_buffered_bytes, out_bytes
        );
    }
    println!("]");
}
