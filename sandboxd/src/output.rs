//! Bounded capture of command output: keeps the head and the tail, drops the middle.
//!
//! Memory use is bounded by `max` no matter how much a command prints, and agents still see
//! how the output started and how it ended (usually where the error is).

use std::collections::VecDeque;

/// Captured, possibly truncated output.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Captured {
    /// At most `max` bytes of UTF-8 text (invalid bytes replaced).
    pub text: String,
    pub truncated: bool,
    /// Bytes the command actually produced.
    pub total_bytes: u64,
}

/// Head/tail buffer with a hard byte cap.
#[derive(Debug)]
pub struct HeadTailBuffer {
    max: usize,
    head_cap: usize,
    head: Vec<u8>,
    tail: VecDeque<u8>,
    total: u64,
}

impl HeadTailBuffer {
    pub fn new(max: usize) -> Self {
        let head_cap = max / 2;
        Self {
            max,
            head_cap,
            head: Vec::with_capacity(head_cap.min(64 * 1024)),
            tail: VecDeque::new(),
            total: 0,
        }
    }

    pub fn push(&mut self, mut data: &[u8]) {
        self.total += data.len() as u64;
        if self.head.len() < self.head_cap {
            let n = (self.head_cap - self.head.len()).min(data.len());
            self.head.extend_from_slice(&data[..n]);
            data = &data[n..];
        }
        let tail_cap = self.max - self.head_cap;
        if data.len() >= tail_cap {
            self.tail.clear();
            self.tail.extend(&data[data.len() - tail_cap..]);
        } else {
            let overflow = (self.tail.len() + data.len()).saturating_sub(tail_cap);
            self.tail.drain(..overflow);
            self.tail.extend(data);
        }
    }

    pub fn finish(self) -> Captured {
        let kept = self.head.len() + self.tail.len();
        if self.total == kept as u64 {
            let mut all = self.head;
            all.extend(self.tail);
            return Captured {
                text: lossy_capped(&all, self.max),
                truncated: false,
                total_bytes: self.total,
            };
        }

        // Size the marker for the worst case (everything dropped) so the result never exceeds max.
        let worst_marker = marker(self.total).len();
        let mut out = Vec::with_capacity(self.max);
        if self.max <= worst_marker + 2 {
            // Too small for head + marker + tail: just the head.
            let n = char_floor(&self.head, self.max.min(self.head.len()));
            out.extend_from_slice(&self.head[..n]);
        } else {
            let budget = self.max - worst_marker;
            let head_n = char_floor(&self.head, (budget / 2).min(self.head.len()));
            let tail: Vec<u8> = self.tail.into_iter().collect();
            let tail_want = (budget - head_n).min(tail.len());
            let tail_start = char_ceil(&tail, tail.len() - tail_want);
            let dropped = self.total - head_n as u64 - (tail.len() - tail_start) as u64;
            out.extend_from_slice(&self.head[..head_n]);
            out.extend_from_slice(marker(dropped).as_bytes());
            out.extend_from_slice(&tail[tail_start..]);
        }
        Captured {
            text: lossy_capped(&out, self.max),
            truncated: true,
            total_bytes: self.total,
        }
    }
}

fn marker(dropped: u64) -> String {
    format!("\n...[truncated {dropped} bytes]...\n")
}

fn is_continuation(b: u8) -> bool {
    b & 0b1100_0000 == 0b1000_0000
}

/// Largest index <= i that doesn't split a UTF-8 sequence.
fn char_floor(buf: &[u8], mut i: usize) -> usize {
    while i > 0 && i < buf.len() && is_continuation(buf[i]) {
        i -= 1;
    }
    i
}

/// Smallest index >= i that doesn't split a UTF-8 sequence.
fn char_ceil(buf: &[u8], mut i: usize) -> usize {
    while i < buf.len() && is_continuation(buf[i]) {
        i += 1;
    }
    i
}

/// Lossy UTF-8 conversion that still respects the byte cap (a replaced byte grows to 3).
fn lossy_capped(bytes: &[u8], max: usize) -> String {
    let mut s = String::from_utf8_lossy(bytes).into_owned();
    if s.len() > max {
        let mut n = max;
        while !s.is_char_boundary(n) {
            n -= 1;
        }
        s.truncate(n);
    }
    s
}

#[cfg(test)]
mod tests {
    use super::*;

    fn capture(max: usize, chunks: &[&[u8]]) -> Captured {
        let mut b = HeadTailBuffer::new(max);
        for c in chunks {
            b.push(c);
        }
        b.finish()
    }

    #[test]
    fn small_output_is_untouched() {
        let c = capture(100, &[b"hello ", b"world"]);
        assert_eq!(c.text, "hello world");
        assert!(!c.truncated);
        assert_eq!(c.total_bytes, 11);
    }

    #[test]
    fn exactly_max_is_not_truncated() {
        let data = vec![b'a'; 64];
        let c = capture(64, &[&data]);
        assert_eq!(c.text.len(), 64);
        assert!(!c.truncated);
    }

    #[test]
    fn one_byte_over_max_is_truncated_and_capped() {
        let data = vec![b'a'; 65];
        let c = capture(64, &[&data]);
        assert!(c.truncated);
        assert!(c.text.len() <= 64, "{}", c.text.len());
    }

    #[test]
    fn keeps_head_and_tail_of_large_output() {
        let mut data = b"START".to_vec();
        data.extend(vec![b'x'; 10 * 1024 * 1024]);
        data.extend(b"END");
        // Feed in uneven chunks, like a real stream.
        let mut b = HeadTailBuffer::new(1000);
        for chunk in data.chunks(4093) {
            b.push(chunk);
        }
        let c = b.finish();
        assert!(c.truncated);
        assert!(c.text.len() <= 1000);
        assert!(c.text.starts_with("START"));
        assert!(c.text.ends_with("END"));
        assert!(c.text.contains("...[truncated "));
        assert_eq!(c.total_bytes, data.len() as u64);
    }

    #[test]
    fn marker_reports_exact_dropped_count() {
        let data: Vec<u8> = (0..10_000u32).map(|i| b'a' + (i % 26) as u8).collect();
        let c = capture(200, &[&data]);
        let start = c.text.find("[truncated ").expect("marker") + "[truncated ".len();
        let end = c.text[start..].find(' ').expect("space") + start;
        let dropped: u64 = c.text[start..end].parse().expect("number");
        let marker_len = marker(dropped).len() as u64;
        assert_eq!(dropped + c.text.len() as u64 - marker_len, 10_000);
    }

    #[test]
    fn never_splits_utf8_characters() {
        // 'é' is 2 bytes, '€' is 3: any cut point lands mid-character for some offsets.
        let s = "é€".repeat(5000);
        for max in [50, 51, 52, 53, 101, 333] {
            let c = capture(max, &[s.as_bytes()]);
            assert!(c.text.len() <= max);
            assert!(!c.text.contains('\u{FFFD}'), "split a char at max={max}");
        }
    }

    #[test]
    fn tiny_cap_still_respected() {
        let c = capture(10, &[&vec![b'z'; 1000]]);
        assert!(c.truncated);
        assert!(c.text.len() <= 10);
    }

    #[test]
    fn invalid_utf8_is_replaced_within_cap() {
        let c = capture(8, &[&[0xff; 8]]);
        assert!(c.text.len() <= 8);
        assert!(c.text.contains('\u{FFFD}'));
    }

    #[test]
    fn zero_cap_returns_nothing() {
        let c = capture(0, &[b"abc"]);
        assert_eq!(c.text, "");
        assert!(c.truncated);
    }
}
