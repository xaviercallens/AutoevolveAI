//! Exact `InterfaceStub` SHA-256 comparator matching `leanprover/comparator` invariants.

use crate::json::{json_opt_str, json_str};
use crate::sha256::{constant_time_eq, sha256_bytes, sha256_hex};

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct StubComparisonReceipt {
    pub matched: bool,
    pub exact_byte_mode: bool,
    pub expected_sha256: String,
    pub candidate_sha256: String,
    pub expected_canonical: String,
    pub candidate_canonical: String,
    pub mismatch_reason: Option<String>,
}

impl StubComparisonReceipt {
    pub fn to_json(&self) -> String {
        format!(
            "{{\"matched\":{},\"exact_byte_mode\":{},\"expected_sha256\":{},\"candidate_sha256\":{},\"expected_canonical\":{},\"candidate_canonical\":{},\"mismatch_reason\":{}}}",
            self.matched,
            self.exact_byte_mode,
            json_str(&self.expected_sha256),
            json_str(&self.candidate_sha256),
            json_str(&self.expected_canonical),
            json_str(&self.candidate_canonical),
            json_opt_str(&self.mismatch_reason),
        )
    }
}

/// Strips Lean 4 line comments (`--`) and nested block comments (`/- ... -/`) while
/// preserving string literals verbatim.
pub fn strip_lean_comments(src: &str) -> String {
    let bytes = src.as_bytes();
    let len = bytes.len();
    let mut out = String::with_capacity(len);
    let mut i = 0usize;

    while i < len {
        // Line comment
        if i + 1 < len && bytes[i] == b'-' && bytes[i + 1] == b'-' {
            while i < len && bytes[i] != b'\n' {
                i += 1;
            }
            out.push(' ');
            continue;
        }
        // Nested block comment
        if i + 1 < len && bytes[i] == b'/' && bytes[i + 1] == b'-' {
            let mut depth = 1usize;
            i += 2;
            while i < len && depth > 0 {
                if i + 1 < len && bytes[i] == b'/' && bytes[i + 1] == b'-' {
                    depth += 1;
                    i += 2;
                } else if i + 1 < len && bytes[i] == b'-' && bytes[i + 1] == b'/' {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
            out.push(' ');
            continue;
        }
        // String literal
        if bytes[i] == b'"' {
            out.push('"');
            i += 1;
            while i < len {
                if bytes[i] == b'\\' && i + 1 < len {
                    let ch = src[i + 1..].chars().next().unwrap();
                    out.push('\\');
                    out.push(ch);
                    i += 1 + ch.len_utf8();
                } else if bytes[i] == b'"' {
                    out.push('"');
                    i += 1;
                    break;
                } else {
                    let ch = src[i..].chars().next().unwrap();
                    out.push(ch);
                    i += ch.len_utf8();
                }
            }
            continue;
        }
        let ch = src[i..].chars().next().unwrap();
        out.push(ch);
        i += ch.len_utf8();
    }
    out
}

/// Extracts the declaration interface header up to the first top-level `:=` (outside nested
/// delimiters and strings) and normalizes whitespace.
pub fn canonicalize_interface_stub(src: &str) -> String {
    let cleaned = strip_lean_comments(src);
    let header_slice = extract_header_before_assign(&cleaned);
    header_slice
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

fn extract_header_before_assign(src: &str) -> &str {
    let bytes = src.as_bytes();
    let len = bytes.len();
    let mut i = 0usize;
    let mut depth = 0usize;

    while i < len {
        if bytes[i] == b'"' {
            i += 1;
            while i < len {
                if bytes[i] == b'\\' && i + 1 < len {
                    i += 2;
                } else if bytes[i] == b'"' {
                    i += 1;
                    break;
                } else {
                    i += 1;
                }
            }
            continue;
        }
        match bytes[i] {
            b'(' | b'[' | b'{' => depth += 1,
            b')' | b']' | b'}' => depth = depth.saturating_sub(1),
            b':' if depth == 0 && i + 1 < len && bytes[i + 1] == b'=' => {
                return src[..i].trim();
            }
            _ => {}
        }
        i += 1;
    }
    src.trim()
}

/// Compares a frozen `expected_stub` against a `candidate_proof` (or candidate stub).
///
/// When `exact_byte_mode` is `true`, the SHA-256 is computed over the raw header bytes
/// (before `:=` on the candidate) without whitespace normalization.
/// When `exact_byte_mode` is `false`, comments are stripped and whitespace is canonicalized
/// before computing the SHA-256 digest.
pub fn compare_interface_stubs(
    expected_stub: &str,
    candidate_proof: &str,
    exact_byte_mode: bool,
) -> StubComparisonReceipt {
    let (expected_norm, candidate_norm) = if exact_byte_mode {
        (
            extract_header_before_assign(expected_stub.trim()).to_string(),
            extract_header_before_assign(candidate_proof.trim()).to_string(),
        )
    } else {
        (
            canonicalize_interface_stub(expected_stub),
            canonicalize_interface_stub(candidate_proof),
        )
    };

    let expected_digest = sha256_bytes(expected_norm.as_bytes());
    let candidate_digest = sha256_bytes(candidate_norm.as_bytes());
    let expected_sha256 = sha256_hex(expected_norm.as_bytes());
    let candidate_sha256 = sha256_hex(candidate_norm.as_bytes());

    if expected_norm.is_empty() {
        return StubComparisonReceipt {
            matched: false,
            exact_byte_mode,
            expected_sha256,
            candidate_sha256,
            expected_canonical: expected_norm,
            candidate_canonical: candidate_norm,
            mismatch_reason: Some("expected InterfaceStub is empty".to_string()),
        };
    }

    let matched = constant_time_eq(&expected_digest, &candidate_digest);
    let mismatch_reason = if matched {
        None
    } else {
        Some(format!(
            "InterfaceStub SHA-256 mismatch (expected {} != candidate {})",
            expected_sha256, candidate_sha256
        ))
    };

    StubComparisonReceipt {
        matched,
        exact_byte_mode,
        expected_sha256,
        candidate_sha256,
        expected_canonical: expected_norm,
        candidate_canonical: candidate_norm,
        mismatch_reason,
    }
}
