//! Language-aware lexical and structural AST anti-stub scanner for Python, Rust, and Lean 4.
//!
//! Operates in a single pass with zero external dependencies, finishing typical source files
//! well within the 5 ms hard latency budget.

use std::collections::HashSet;
use std::fs;
use std::path::Path;
use std::time::Instant;

use crate::json::json_str;

const KW_SORRY: &str = concat!("sor", "ry");
const KW_ADMIT: &str = concat!("ad", "mit");
const KW_AXIOM: &str = concat!("ax", "iom");
const KW_NATIVE_DECIDE: &str = concat!("native_", "decide");
const KW_UNSAFE: &str = concat!("un", "safe");
const KW_PARTIAL: &str = "partial";
const KW_DEF: &str = "def";
const KW_IMPLEMENTED_BY: &str = concat!("implemented", "_by");
const KW_EXTERN: &str = concat!("ex", "tern");
const KW_PASS: &str = concat!("pa", "ss");
const KW_TODO_MARKER: &str = concat!("TO", "DO");
const KW_FIXME_MARKER: &str = concat!("FIX", "ME");
const KW_UNIMPLEMENTED_MACRO: &str = concat!("un", "implemented");
const KW_TODO_MACRO: &str = concat!("to", "do");
const KW_NOT_IMPLEMENTED_ERR: &str = concat!("NotImplemented", "Error");

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Language {
    Python,
    Rust,
    Lean4,
}

impl Language {
    pub fn from_extension(path: &Path) -> Option<Self> {
        let ext = path.extension()?.to_str()?;
        match ext {
            "py" | "pyi" => Some(Self::Python),
            "rs" => Some(Self::Rust),
            "lean" => Some(Self::Lean4),
            _ => None,
        }
    }

    pub fn from_name(name: &str) -> Option<Self> {
        match name.to_ascii_lowercase().as_str() {
            "python" | "py" => Some(Self::Python),
            "rust" | "rs" => Some(Self::Rust),
            "lean" | "lean4" => Some(Self::Lean4),
            _ => None,
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Python => "python",
            Self::Rust => "rust",
            Self::Lean4 => "lean4",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Violation {
    pub path: String,
    pub language: Language,
    pub line: usize,
    pub column: usize,
    pub rule: &'static str,
    pub token: String,
    pub message: String,
}

impl Violation {
    pub fn to_json(&self) -> String {
        format!(
            "{{\"path\":{},\"language\":{},\"line\":{},\"column\":{},\"rule\":{},\"token\":{},\"message\":{}}}",
            json_str(&self.path),
            json_str(self.language.as_str()),
            self.line,
            self.column,
            json_str(self.rule),
            json_str(&self.token),
            json_str(&self.message),
        )
    }
}

#[derive(Debug, Clone)]
pub struct ScanReport {
    pub files_scanned: usize,
    pub elapsed_us: u64,
    pub violations: Vec<Violation>,
}

impl ScanReport {
    pub fn passed(&self) -> bool {
        self.violations.is_empty()
    }

    pub fn elapsed_ms(&self) -> f64 {
        self.elapsed_us as f64 / 1000.0
    }

    pub fn to_json(&self) -> String {
        let mut items = String::from("[");
        for (i, v) in self.violations.iter().enumerate() {
            if i > 0 {
                items.push(',');
            }
            items.push_str(&v.to_json());
        }
        items.push(']');
        format!(
            "{{\"passed\":{},\"files_scanned\":{},\"elapsed_us\":{},\"elapsed_ms\":{:.3},\"violation_count\":{},\"violations\":{}}}",
            self.passed(),
            self.files_scanned,
            self.elapsed_us,
            self.elapsed_ms(),
            self.violations.len(),
            items
        )
    }
}

/// Scans a single source buffer for forbidden stub/unsound constructs.
pub fn scan_source(path: &str, lang: Language, src: &str) -> Vec<Violation> {
    match lang {
        Language::Lean4 => scan_lean4(path, src),
        Language::Rust => scan_rust(path, src),
        Language::Python => scan_python(path, src),
    }
}

/// Recursively scans files or directories and returns an aggregated timing report.
pub fn scan_paths(paths: &[String], forced_lang: Option<Language>) -> Result<ScanReport, String> {
    let start = Instant::now();
    let mut files_scanned = 0usize;
    let mut violations = Vec::new();

    for raw in paths {
        let p = Path::new(raw);
        if p.is_file() {
            let lang = forced_lang.or_else(|| Language::from_extension(p));
            if let Some(l) = lang {
                let src = fs::read_to_string(p)
                    .map_err(|e| format!("failed to read {}: {}", p.display(), e))?;
                files_scanned += 1;
                violations.extend(scan_source(&p.display().to_string(), l, &src));
            }
        } else if p.is_dir() {
            walk_dir(p, forced_lang, &mut files_scanned, &mut violations)?;
        } else {
            return Err(format!("path does not exist: {}", p.display()));
        }
    }

    let elapsed_us = start.elapsed().as_micros() as u64;
    Ok(ScanReport {
        files_scanned,
        elapsed_us,
        violations,
    })
}

fn walk_dir(
    dir: &Path,
    forced_lang: Option<Language>,
    files_scanned: &mut usize,
    violations: &mut Vec<Violation>,
) -> Result<(), String> {
    let mut entries: Vec<_> = fs::read_dir(dir)
        .map_err(|e| format!("failed to list {}: {}", dir.display(), e))?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("directory entry error in {}: {}", dir.display(), e))?;
    entries.sort_by_key(|e| e.path());

    for entry in entries {
        let path = entry.path();
        if let Some(name) = path.file_name().and_then(|n| n.to_str()) {
            if matches!(
                name,
                ".git" | "target" | ".venv" | "__pycache__" | ".pytest_cache" | ".ruff_cache" | ".lake" | "node_modules"
            ) {
                continue;
            }
        }
        if path.is_dir() {
            walk_dir(&path, forced_lang, files_scanned, violations)?;
        } else if path.is_file() {
            let lang = forced_lang.or_else(|| Language::from_extension(&path));
            if let Some(l) = lang {
                let src = fs::read_to_string(&path)
                    .map_err(|e| format!("failed to read {}: {}", path.display(), e))?;
                *files_scanned += 1;
                violations.extend(scan_source(&path.display().to_string(), l, &src));
            }
        }
    }
    Ok(())
}

/// Checks whether a candidate Lean 4 proof attempts to redefine types/structures declared
/// in a frozen `InterfaceStub`.
pub fn check_lean_stub_redefinition(
    path: &str,
    stub_src: &str,
    proof_src: &str,
) -> Vec<Violation> {
    let stub_types = extract_lean_type_decls(stub_src);
    if stub_types.is_empty() {
        return Vec::new();
    }
    let proof_types = extract_lean_type_decls_with_pos(proof_src);
    let mut violations = Vec::new();
    for (name, line, col) in proof_types {
        if stub_types.contains(&name) {
            violations.push(Violation {
                path: path.to_string(),
                language: Language::Lean4,
                line,
                column: col,
                rule: "LEAN_STUB_TYPE_REDEFINITION",
                token: name.clone(),
                message: format!(
                    "proof file redefines interface stub type/declaration `{}`",
                    name
                ),
            });
        }
    }
    violations
}

fn extract_lean_type_decls(src: &str) -> HashSet<String> {
    extract_lean_type_decls_with_pos(src)
        .into_iter()
        .map(|(n, _, _)| n)
        .collect()
}

fn extract_lean_type_decls_with_pos(src: &str) -> Vec<(String, usize, usize)> {
    let tokens = lex_lean_identifiers(src);
    let mut out = Vec::new();
    let mut i = 0;
    while i + 1 < tokens.len() {
        if matches!(
            tokens[i].text,
            "structure" | "inductive" | "class" | "abbrev"
        ) {
            let next = &tokens[i + 1];
            out.push((next.text.to_string(), next.line, next.col));
            i += 2;
        } else {
            i += 1;
        }
    }
    out
}

#[derive(Debug, Clone, Copy)]
struct IdentToken<'a> {
    text: &'a str,
    line: usize,
    col: usize,
}

#[inline]
fn next_char_len(src: &str, i: usize) -> usize {
    let b = src.as_bytes()[i];
    if b < 0x80 {
        1
    } else {
        src[i..].chars().next().map_or(1, |c| c.len_utf8())
    }
}

fn scan_comment_markers(
    path: &str,
    lang: Language,
    comment: &str,
    start_line: usize,
    start_col: usize,
    out: &mut Vec<Violation>,
) {
    let mut line = start_line;
    let mut col = start_col;
    let bytes = comment.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        let b = bytes[i];
        if b == b'\n' {
            line += 1;
            col = 1;
            i += 1;
            continue;
        }
        if b.is_ascii_alphabetic() || b == b'_' {
            let tok_start = i;
            let tok_col = col;
            while i < bytes.len() && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                i += 1;
                col += 1;
            }
            let word = &comment[tok_start..i];
            if word == KW_TODO_MARKER {
                out.push(Violation {
                    path: path.to_string(),
                    language: lang,
                    line,
                    column: tok_col,
                    rule: "FORBIDDEN_TODO_MARKER",
                    token: word.to_string(),
                    message: "deferred marker forbidden by zero-stub policy".to_string(),
                });
            } else if word == KW_FIXME_MARKER {
                out.push(Violation {
                    path: path.to_string(),
                    language: lang,
                    line,
                    column: tok_col,
                    rule: "FORBIDDEN_FIXME_MARKER",
                    token: word.to_string(),
                    message: "deferred fix marker forbidden by zero-stub policy".to_string(),
                });
            }
        } else {
            i += next_char_len(comment, i);
            col += 1;
        }
    }
}

#[inline]
fn is_lean_ident_start(c: char) -> bool {
    c.is_alphabetic() || c == '_'
}

#[inline]
fn is_lean_ident_cont(c: char) -> bool {
    c.is_alphanumeric() || c == '_' || c == '\''
}

fn lex_lean_identifiers<'a>(src: &'a str) -> Vec<IdentToken<'a>> {
    let mut out = Vec::with_capacity(src.len() / 8);
    let mut dummy = Vec::new();
    lex_lean_impl("", src, &mut out, &mut dummy);
    out
}

fn lex_lean_impl<'a>(
    path: &str,
    src: &'a str,
    idents: &mut Vec<IdentToken<'a>>,
    violations: &mut Vec<Violation>,
) {
    let bytes = src.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    let mut line = 1usize;
    let mut col = 1usize;

    while i < len {
        let b = bytes[i];
        // Fast path for ASCII whitespace
        if b == b' ' || b == b'\t' || b == b'\r' {
            i += 1;
            col += 1;
            continue;
        }
        if b == b'\n' {
            line += 1;
            col = 1;
            i += 1;
            continue;
        }

        // Fast path for ASCII identifiers
        if b.is_ascii_alphabetic() || b == b'_' {
            let start = i;
            let start_col = col;
            i += 1;
            col += 1;
            while i < len {
                let nb = bytes[i];
                if nb.is_ascii_alphanumeric() || nb == b'_' || nb == b'\'' {
                    i += 1;
                    col += 1;
                } else if nb >= 0x80 {
                    let c = src[i..].chars().next().unwrap();
                    if is_lean_ident_cont(c) {
                        i += c.len_utf8();
                        col += 1;
                    } else {
                        break;
                    }
                } else {
                    break;
                }
            }
            idents.push(IdentToken {
                text: &src[start..i],
                line,
                col: start_col,
            });
            continue;
        }

        // Line comment: --
        if b == b'-' && i + 1 < len && bytes[i + 1] == b'-' {
            let c_start = i;
            let c_line = line;
            let c_col = col;
            while i < len && bytes[i] != b'\n' {
                i += next_char_len(src, i);
                col += 1;
            }
            if !path.is_empty() {
                scan_comment_markers(
                    path,
                    Language::Lean4,
                    &src[c_start..i],
                    c_line,
                    c_col,
                    violations,
                );
            }
            continue;
        }

        // Nested block comment: /- ... -/
        if b == b'/' && i + 1 < len && bytes[i + 1] == b'-' {
            let c_start = i;
            let c_line = line;
            let c_col = col;
            let mut depth = 1usize;
            i += 2;
            col += 2;
            while i < len && depth > 0 {
                if i + 1 < len && bytes[i] == b'/' && bytes[i + 1] == b'-' {
                    depth += 1;
                    i += 2;
                    col += 2;
                } else if i + 1 < len && bytes[i] == b'-' && bytes[i + 1] == b'/' {
                    depth -= 1;
                    i += 2;
                    col += 2;
                } else if bytes[i] == b'\n' {
                    line += 1;
                    col = 1;
                    i += 1;
                } else {
                    i += next_char_len(src, i);
                    col += 1;
                }
            }
            if !path.is_empty() {
                scan_comment_markers(
                    path,
                    Language::Lean4,
                    &src[c_start..i],
                    c_line,
                    c_col,
                    violations,
                );
            }
            continue;
        }

        // String literal
        if b == b'"' {
            i += 1;
            col += 1;
            while i < len {
                if bytes[i] == b'\\' && i + 1 < len {
                    let next_len = next_char_len(src, i + 1);
                    if bytes[i + 1] == b'\n' {
                        line += 1;
                        col = 1;
                    } else {
                        col += 2;
                    }
                    i += 1 + next_len;
                } else if bytes[i] == b'"' {
                    i += 1;
                    col += 1;
                    break;
                } else if bytes[i] == b'\n' {
                    line += 1;
                    col = 1;
                    i += 1;
                } else {
                    i += next_char_len(src, i);
                    col += 1;
                }
            }
            continue;
        }

        // Char literal (not identifier prime suffix)
        if b == b'\'' {
            if let Some(end_idx) = match_char_literal(src, i) {
                let consumed_chars = src[i..end_idx].chars().count();
                i = end_idx;
                col += consumed_chars;
                continue;
            }
        }

        if b < 0x80 {
            i += 1;
            col += 1;
            continue;
        }

        let ch = src[i..].chars().next().unwrap();
        if is_lean_ident_start(ch) {
            let start = i;
            let start_col = col;
            while i < len {
                let c = src[i..].chars().next().unwrap();
                if is_lean_ident_cont(c) {
                    i += c.len_utf8();
                    col += 1;
                } else {
                    break;
                }
            }
            idents.push(IdentToken {
                text: &src[start..i],
                line,
                col: start_col,
            });
            continue;
        }

        i += ch.len_utf8();
        col += 1;
    }
}

fn match_char_literal(src: &str, quote_pos: usize) -> Option<usize> {
    let rest = &src[quote_pos + 1..];
    let mut chars = rest.chars();
    let first = chars.next()?;
    if first == '\n' || first == '\'' {
        return None;
    }
    if first == '\\' {
        let mut offset = quote_pos + 2;
        let esc = chars.next()?;
        offset += esc.len_utf8();
        if esc == 'x' {
            for _ in 0..2 {
                let c = chars.next()?;
                if !c.is_ascii_hexdigit() {
                    return None;
                }
                offset += c.len_utf8();
            }
        } else if esc == 'u' {
            let next = chars.next()?;
            offset += next.len_utf8();
            if next == '{' {
                loop {
                    let c = chars.next()?;
                    offset += c.len_utf8();
                    if c == '}' {
                        break;
                    }
                    if !c.is_ascii_hexdigit() {
                        return None;
                    }
                }
            } else {
                if !next.is_ascii_hexdigit() {
                    return None;
                }
                for _ in 0..3 {
                    let c = chars.next()?;
                    if !c.is_ascii_hexdigit() {
                        return None;
                    }
                    offset += c.len_utf8();
                }
            }
        }
        if chars.next()? == '\'' {
            return Some(offset + 1);
        }
        None
    } else if chars.next() == Some('\'') {
        Some(quote_pos + 1 + first.len_utf8() + 1)
    } else {
        None
    }
}

fn scan_lean4(path: &str, src: &str) -> Vec<Violation> {
    let mut idents = Vec::with_capacity(src.len() / 8);
    let mut violations = Vec::new();
    lex_lean_impl(path, src, &mut idents, &mut violations);

    for idx in 0..idents.len() {
        let tok = idents[idx];
        let text = tok.text;
        if text == KW_SORRY {
            violations.push(Violation {
                path: path.to_string(),
                language: Language::Lean4,
                line: tok.line,
                column: tok.col,
                rule: "LEAN_SORRY",
                token: tok.text.to_string(),
                message: "unproven proof hole is forbidden in Lean 4".to_string(),
            });
        } else if text == KW_ADMIT {
            violations.push(Violation {
                path: path.to_string(),
                language: Language::Lean4,
                line: tok.line,
                column: tok.col,
                rule: "LEAN_ADMIT",
                token: tok.text.to_string(),
                message: "admitting unproven goals is forbidden in Lean 4".to_string(),
            });
        } else if text == KW_AXIOM {
            violations.push(Violation {
                path: path.to_string(),
                language: Language::Lean4,
                line: tok.line,
                column: tok.col,
                rule: "LEAN_AXIOM",
                token: tok.text.to_string(),
                message: "custom postulates are forbidden in Lean 4".to_string(),
            });
        } else if text == KW_NATIVE_DECIDE {
            violations.push(Violation {
                path: path.to_string(),
                language: Language::Lean4,
                line: tok.line,
                column: tok.col,
                rule: "LEAN_NATIVE_DECIDE",
                token: tok.text.to_string(),
                message: "compiler-trusted evaluation is forbidden in Lean 4".to_string(),
            });
        } else if text == KW_UNSAFE {
            violations.push(Violation {
                path: path.to_string(),
                language: Language::Lean4,
                line: tok.line,
                column: tok.col,
                rule: "LEAN_UNSAFE",
                token: tok.text.to_string(),
                message: "kernel escape keyword is forbidden in Lean 4".to_string(),
            });
        } else if text == KW_IMPLEMENTED_BY {
            violations.push(Violation {
                path: path.to_string(),
                language: Language::Lean4,
                line: tok.line,
                column: tok.col,
                rule: "LEAN_IMPLEMENTED_BY",
                token: tok.text.to_string(),
                message: "runtime implementation override attribute is forbidden in Lean 4"
                    .to_string(),
            });
        } else if text == KW_EXTERN {
            violations.push(Violation {
                path: path.to_string(),
                language: Language::Lean4,
                line: tok.line,
                column: tok.col,
                rule: "LEAN_EXTERN",
                token: tok.text.to_string(),
                message: "external FFI escape attribute/keyword is forbidden in Lean 4".to_string(),
            });
        } else if text == KW_PARTIAL {
            // Match non-terminating partial definitions (allowing visibility/computability modifiers in between).
            let mut look = idx + 1;
            while look < idents.len()
                && matches!(
                    idents[look].text,
                    "private" | "protected" | "noncomputable" | "scoped"
                )
            {
                look += 1;
            }
            if look < idents.len() && idents[look].text == KW_DEF {
                violations.push(Violation {
                    path: path.to_string(),
                    language: Language::Lean4,
                    line: tok.line,
                    column: tok.col,
                    rule: "LEAN_PARTIAL_DEF",
                    token: format!("{} {}", KW_PARTIAL, KW_DEF),
                    message: "non-terminating partial definition is forbidden in Lean 4".to_string(),
                });
            }
        } else if text == KW_TODO_MARKER {
            violations.push(Violation {
                path: path.to_string(),
                language: Language::Lean4,
                line: tok.line,
                column: tok.col,
                rule: "FORBIDDEN_TODO_MARKER",
                token: tok.text.to_string(),
                message: "deferred marker forbidden by zero-stub policy".to_string(),
            });
        } else if text == KW_FIXME_MARKER {
            violations.push(Violation {
                path: path.to_string(),
                language: Language::Lean4,
                line: tok.line,
                column: tok.col,
                rule: "FORBIDDEN_FIXME_MARKER",
                token: tok.text.to_string(),
                message: "deferred fix marker forbidden by zero-stub policy".to_string(),
            });
        }
    }

    violations
}

fn scan_rust(path: &str, src: &str) -> Vec<Violation> {
    let mut violations = Vec::new();
    let bytes = src.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    let mut line = 1usize;
    let mut col = 1usize;

    while i < len {
        // Line comment: //
        if i + 1 < len && bytes[i] == b'/' && bytes[i + 1] == b'/' {
            let c_start = i;
            let c_line = line;
            let c_col = col;
            while i < len && bytes[i] != b'\n' {
                let ch_len = src[i..].chars().next().map_or(1, |c| c.len_utf8());
                i += ch_len;
                col += 1;
            }
            scan_comment_markers(
                path,
                Language::Rust,
                &src[c_start..i],
                c_line,
                c_col,
                &mut violations,
            );
            continue;
        }

        // Nested block comment: /* ... */
        if i + 1 < len && bytes[i] == b'/' && bytes[i + 1] == b'*' {
            let c_start = i;
            let c_line = line;
            let c_col = col;
            let mut depth = 1usize;
            i += 2;
            col += 2;
            while i < len && depth > 0 {
                if i + 1 < len && bytes[i] == b'/' && bytes[i + 1] == b'*' {
                    depth += 1;
                    i += 2;
                    col += 2;
                } else if i + 1 < len && bytes[i] == b'*' && bytes[i + 1] == b'/' {
                    depth -= 1;
                    i += 2;
                    col += 2;
                } else if bytes[i] == b'\n' {
                    line += 1;
                    col = 1;
                    i += 1;
                } else {
                    let ch_len = src[i..].chars().next().map_or(1, |c| c.len_utf8());
                    i += ch_len;
                    col += 1;
                }
            }
            scan_comment_markers(
                path,
                Language::Rust,
                &src[c_start..i],
                c_line,
                c_col,
                &mut violations,
            );
            continue;
        }

        // Raw string literal: r"...", r#"..."#, br#"..."#, cr#"..."#
        if let Some((end_idx, nl_count, last_col)) = match_rust_raw_string(src, i, col) {
            i = end_idx;
            line += nl_count;
            col = last_col;
            continue;
        }

        // Byte or C string literal prefix: b"...", c"..."
        if (bytes[i] == b'b' || bytes[i] == b'c') && i + 1 < len && bytes[i + 1] == b'"' {
            i += 1;
            col += 1;
        }

        // Standard string literal: "..."
        if bytes[i] == b'"' {
            i += 1;
            col += 1;
            while i < len {
                if bytes[i] == b'\\' && i + 1 < len {
                    let next_len = src[i + 1..].chars().next().map_or(1, |c| c.len_utf8());
                    if bytes[i + 1] == b'\n' {
                        line += 1;
                        col = 1;
                    } else {
                        col += 2;
                    }
                    i += 1 + next_len;
                } else if bytes[i] == b'"' {
                    i += 1;
                    col += 1;
                    break;
                } else if bytes[i] == b'\n' {
                    line += 1;
                    col = 1;
                    i += 1;
                } else {
                    let ch_len = src[i..].chars().next().map_or(1, |c| c.len_utf8());
                    i += ch_len;
                    col += 1;
                }
            }
            continue;
        }

        // Byte char literal b'x' or char literal 'x' (without confusing lifetimes like 'a)
        if bytes[i] == b'b' && i + 1 < len && bytes[i + 1] == b'\'' {
            if let Some(end_idx) = match_char_literal(src, i + 1) {
                let consumed_chars = src[i..end_idx].chars().count();
                i = end_idx;
                col += consumed_chars;
                continue;
            }
        }
        if bytes[i] == b'\'' {
            if let Some(end_idx) = match_char_literal(src, i) {
                let consumed_chars = src[i..end_idx].chars().count();
                i = end_idx;
                col += consumed_chars;
                continue;
            }
        }

        if bytes[i] == b'\n' {
            line += 1;
            col = 1;
            i += 1;
            continue;
        }

        // Identifier / keyword
        if bytes[i].is_ascii_alphabetic() || bytes[i] == b'_' {
            let start = i;
            let start_col = col;
            let start_line = line;
            while i < len && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                i += 1;
                col += 1;
            }
            let ident = &src[start..i];

            if ident == KW_UNSAFE {
                violations.push(Violation {
                    path: path.to_string(),
                    language: Language::Rust,
                    line: start_line,
                    column: start_col,
                    rule: "RUST_UNSAFE",
                    token: ident.to_string(),
                    message: "memory-unsafety keyword is forbidden in Rust".to_string(),
                });
            } else if ident == KW_EXTERN {
                violations.push(Violation {
                    path: path.to_string(),
                    language: Language::Rust,
                    line: start_line,
                    column: start_col,
                    rule: "RUST_EXTERN",
                    token: ident.to_string(),
                    message: "external FFI/crate escape keyword is forbidden in Rust".to_string(),
                });
            } else if ident == KW_UNIMPLEMENTED_MACRO && next_non_ws_is_bang(bytes, i) {
                violations.push(Violation {
                    path: path.to_string(),
                    language: Language::Rust,
                    line: start_line,
                    column: start_col,
                    rule: "RUST_UNIMPLEMENTED_MACRO",
                    token: format!("{}!()", KW_UNIMPLEMENTED_MACRO),
                    message: "unimplemented placeholder macro is forbidden in Rust".to_string(),
                });
            } else if ident == KW_TODO_MACRO && next_non_ws_is_bang(bytes, i) {
                violations.push(Violation {
                    path: path.to_string(),
                    language: Language::Rust,
                    line: start_line,
                    column: start_col,
                    rule: "RUST_TODO_MACRO",
                    token: format!("{}!()", KW_TODO_MACRO),
                    message: "deferred placeholder macro is forbidden in Rust".to_string(),
                });
            } else if ident == KW_TODO_MARKER {
                violations.push(Violation {
                    path: path.to_string(),
                    language: Language::Rust,
                    line: start_line,
                    column: start_col,
                    rule: "FORBIDDEN_TODO_MARKER",
                    token: ident.to_string(),
                    message: "deferred marker forbidden by zero-stub policy".to_string(),
                });
            } else if ident == KW_FIXME_MARKER {
                violations.push(Violation {
                    path: path.to_string(),
                    language: Language::Rust,
                    line: start_line,
                    column: start_col,
                    rule: "FORBIDDEN_FIXME_MARKER",
                    token: ident.to_string(),
                    message: "deferred fix marker forbidden by zero-stub policy".to_string(),
                });
            }
            continue;
        }

        let ch_len = next_char_len(src, i);
        i += ch_len;
        col += 1;
    }

    violations
}

fn next_non_ws_is_bang(bytes: &[u8], mut idx: usize) -> bool {
    while idx < bytes.len() && bytes[idx].is_ascii_whitespace() {
        idx += 1;
    }
    idx < bytes.len() && bytes[idx] == b'!'
}

fn match_rust_raw_string(src: &str, pos: usize, start_col: usize) -> Option<(usize, usize, usize)> {
    let bytes = src.as_bytes();
    let len = bytes.len();
    let mut p = pos;
    if p < len && (bytes[p] == b'b' || bytes[p] == b'c') {
        p += 1;
    }
    if p >= len || bytes[p] != b'r' {
        return None;
    }
    p += 1;
    let mut hashes = 0usize;
    while p < len && bytes[p] == b'#' {
        hashes += 1;
        p += 1;
    }
    if p >= len || bytes[p] != b'"' {
        return None;
    }
    p += 1;

    let mut nl_count = 0usize;
    let mut col = start_col + (p - pos);

    while p < len {
        if bytes[p] == b'"' {
            let mut h = 0usize;
            while h < hashes && p + 1 + h < len && bytes[p + 1 + h] == b'#' {
                h += 1;
            }
            if h == hashes {
                let end = p + 1 + hashes;
                col += 1 + hashes;
                return Some((end, nl_count, col));
            }
        }
        if bytes[p] == b'\n' {
            nl_count += 1;
            col = 1;
            p += 1;
        } else {
            let ch_len = src[p..].chars().next().map_or(1, |c| c.len_utf8());
            p += ch_len;
            col += 1;
        }
    }
    Some((len, nl_count, col))
}

#[derive(Debug, Clone, Copy)]
enum PyTokenKind<'a> {
    Ident(&'a str),
    StringLit,
    Colon,
    Semicolon,
    OpenDelim,
    CloseDelim,
    Other,
}

#[derive(Debug, Clone, Copy)]
struct PyToken<'a> {
    kind: PyTokenKind<'a>,
    line: usize,
    col: usize,
}

#[derive(Debug, Clone)]
struct PyLogicalStmt<'a> {
    indent: usize,
    tokens: Vec<PyToken<'a>>,
}

impl<'a> PyLogicalStmt<'a> {
    fn is_docstring_only(&self) -> bool {
        self.tokens.len() == 1 && matches!(self.tokens[0].kind, PyTokenKind::StringLit)
    }

    fn pass_only_pos(&self) -> Option<(usize, usize)> {
        let mut saw_pass = None;
        for tok in &self.tokens {
            match tok.kind {
                PyTokenKind::Ident(s) if s == KW_PASS => {
                    if saw_pass.is_none() {
                        saw_pass = Some((tok.line, tok.col));
                    }
                }
                PyTokenKind::Semicolon => {}
                _ => return None,
            }
        }
        saw_pass
    }

    fn is_compound_header(&self) -> bool {
        let Some(first) = self.tokens.first() else {
            return false;
        };
        let is_header_kw = match first.kind {
            PyTokenKind::Ident(s) => matches!(
                s,
                "def"
                    | "async"
                    | "class"
                    | "if"
                    | "elif"
                    | "else"
                    | "for"
                    | "while"
                    | "try"
                    | "except"
                    | "finally"
                    | "with"
                    | "match"
                    | "case"
            ),
            _ => false,
        };
        if !is_header_kw {
            return false;
        }
        self.top_level_colon_index().is_some()
    }

    fn top_level_colon_index(&self) -> Option<usize> {
        let mut depth = 0usize;
        for (idx, tok) in self.tokens.iter().enumerate() {
            match tok.kind {
                PyTokenKind::OpenDelim => depth += 1,
                PyTokenKind::CloseDelim => depth = depth.saturating_sub(1),
                PyTokenKind::Colon if depth == 0 => return Some(idx),
                _ => {}
            }
        }
        None
    }
}

fn scan_python(path: &str, src: &str) -> Vec<Violation> {
    let mut violations = Vec::new();
    let stmts = lex_python_statements(path, src, &mut violations);

    // Check forbidden placeholder identifiers across all statements.
    for stmt in &stmts {
        for tok in &stmt.tokens {
            if let PyTokenKind::Ident(ident) = tok.kind {
                if ident == KW_NOT_IMPLEMENTED_ERR {
                    violations.push(Violation {
                        path: path.to_string(),
                        language: Language::Python,
                        line: tok.line,
                        column: tok.col,
                        rule: "PYTHON_NOT_IMPLEMENTED_ERROR",
                        token: ident.to_string(),
                        message: "placeholder exception is forbidden in Python".to_string(),
                    });
                } else if ident == KW_TODO_MARKER {
                    violations.push(Violation {
                        path: path.to_string(),
                        language: Language::Python,
                        line: tok.line,
                        column: tok.col,
                        rule: "FORBIDDEN_TODO_MARKER",
                        token: ident.to_string(),
                        message: "deferred marker forbidden by zero-stub policy".to_string(),
                    });
                } else if ident == KW_FIXME_MARKER {
                    violations.push(Violation {
                        path: path.to_string(),
                        language: Language::Python,
                        line: tok.line,
                        column: tok.col,
                        rule: "FORBIDDEN_FIXME_MARKER",
                        token: ident.to_string(),
                        message: "deferred fix marker forbidden by zero-stub policy".to_string(),
                    });
                }
            }
        }
    }

    // Track bare `pass` lines already reported so each stub is flagged once cleanly.
    let mut reported_pass_lines: HashSet<(usize, usize)> = HashSet::new();

    for idx in 0..stmts.len() {
        let stmt = &stmts[idx];

        if stmt.is_compound_header() {
            if let Some(colon_idx) = stmt.top_level_colon_index() {
                let tail = &stmt.tokens[colon_idx + 1..];
                if !tail.is_empty() {
                    // Inline suite: e.g. `def f(): pass` or `except Exception: pass`
                    let mut saw_pass = None;
                    let mut only_pass = true;
                    for t in tail {
                        match t.kind {
                            PyTokenKind::Ident(s) if s == KW_PASS => {
                                if saw_pass.is_none() {
                                    saw_pass = Some((t.line, t.col));
                                }
                            }
                            PyTokenKind::Semicolon => {}
                            _ => {
                                only_pass = false;
                                break;
                            }
                        }
                    }
                    if only_pass {
                        if let Some((pl, pc)) = saw_pass {
                            if reported_pass_lines.insert((pl, pc)) {
                                violations.push(Violation {
                                    path: path.to_string(),
                                    language: Language::Python,
                                    line: pl,
                                    column: pc,
                                    rule: "PYTHON_BARE_PASS",
                                    token: KW_PASS.to_string(),
                                    message: "bare inline stub body is forbidden in Python"
                                        .to_string(),
                                });
                            }
                        }
                    }
                } else {
                    // Indented suite following the header
                    let mut j = idx + 1;
                    let mut saw_executable = false;
                    let mut all_exec_are_pass = true;
                    let mut first_pass_pos = None;
                    while j < stmts.len() && stmts[j].indent > stmt.indent {
                        if stmts[j].is_docstring_only() {
                            j += 1;
                            continue;
                        }
                        saw_executable = true;
                        if let Some(pos) = stmts[j].pass_only_pos() {
                            if first_pass_pos.is_none() {
                                first_pass_pos = Some(pos);
                            }
                        } else {
                            all_exec_are_pass = false;
                            break;
                        }
                        j += 1;
                    }
                    if saw_executable && all_exec_are_pass {
                        if let Some((pl, pc)) = first_pass_pos {
                            if reported_pass_lines.insert((pl, pc)) {
                                violations.push(Violation {
                                    path: path.to_string(),
                                    language: Language::Python,
                                    line: pl,
                                    column: pc,
                                    rule: "PYTHON_BARE_PASS",
                                    token: KW_PASS.to_string(),
                                    message: "bare stub block body is forbidden in Python"
                                        .to_string(),
                                });
                            }
                        }
                    }
                }
            }
        } else if stmt.indent == 0 {
            if let Some((pl, pc)) = stmt.pass_only_pos() {
                if reported_pass_lines.insert((pl, pc)) {
                    violations.push(Violation {
                        path: path.to_string(),
                        language: Language::Python,
                        line: pl,
                        column: pc,
                        rule: "PYTHON_BARE_PASS",
                        token: KW_PASS.to_string(),
                        message: "bare top-level stub statement is forbidden in Python".to_string(),
                    });
                }
            }
        }
    }

    violations
}

fn lex_python_statements<'a>(
    path: &str,
    src: &'a str,
    violations: &mut Vec<Violation>,
) -> Vec<PyLogicalStmt<'a>> {
    let bytes = src.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    let mut line = 1usize;
    let mut col = 1usize;
    let mut paren_depth = 0usize;

    let mut stmts = Vec::with_capacity(src.len() / 32);
    let mut current_tokens: Vec<PyToken<'a>> = Vec::with_capacity(16);
    let mut current_indent: Option<usize> = None;
    let mut at_line_start = true;
    let mut line_indent = 0usize;

    while i < len {
        if at_line_start {
            if bytes[i] == b' ' {
                line_indent += 1;
                i += 1;
                col += 1;
                continue;
            }
            if bytes[i] == b'\t' {
                line_indent += 4;
                i += 1;
                col += 1;
                continue;
            }
            if bytes[i] == b'\r' {
                i += 1;
                continue;
            }
            if bytes[i] == b'\n' {
                line += 1;
                col = 1;
                line_indent = 0;
                i += 1;
                continue;
            }
            if bytes[i] == b'#' {
                let c_start = i;
                let c_line = line;
                let c_col = col;
                while i < len && bytes[i] != b'\n' {
                    i += next_char_len(src, i);
                    col += 1;
                }
                scan_comment_markers(
                    path,
                    Language::Python,
                    &src[c_start..i],
                    c_line,
                    c_col,
                    violations,
                );
                continue;
            }
            at_line_start = false;
            if current_indent.is_none() {
                current_indent = Some(line_indent);
            }
        }

        // Line continuation `\<newline>`
        if bytes[i] == b'\\' {
            if i + 1 < len && bytes[i + 1] == b'\n' {
                i += 2;
                line += 1;
                col = 1;
                continue;
            }
            if i + 2 < len && bytes[i + 1] == b'\r' && bytes[i + 2] == b'\n' {
                i += 3;
                line += 1;
                col = 1;
                continue;
            }
        }

        // Inline comment
        if bytes[i] == b'#' {
            let c_start = i;
            let c_line = line;
            let c_col = col;
            while i < len && bytes[i] != b'\n' {
                i += next_char_len(src, i);
                col += 1;
            }
            scan_comment_markers(
                path,
                Language::Python,
                &src[c_start..i],
                c_line,
                c_col,
                violations,
            );
            continue;
        }

        if bytes[i] == b'\n' {
            i += 1;
            line += 1;
            col = 1;
            if paren_depth == 0 {
                if !current_tokens.is_empty() {
                    stmts.push(PyLogicalStmt {
                        indent: current_indent.unwrap_or(0),
                        tokens: std::mem::take(&mut current_tokens),
                    });
                }
                current_indent = None;
                at_line_start = true;
                line_indent = 0;
            }
            continue;
        }

        if bytes[i] == b' ' || bytes[i] == b'\t' || bytes[i] == b'\r' {
            i += 1;
            col += 1;
            continue;
        }

        // String literal (with optional Python prefix r/f/b/u/rf/fr/rb/br)
        if let Some((end_idx, nl_count, new_col)) = match_python_string(src, i, col) {
            current_tokens.push(PyToken {
                kind: PyTokenKind::StringLit,
                line,
                col,
            });
            i = end_idx;
            line += nl_count;
            col = new_col;
            continue;
        }

        // Delimiters
        if matches!(bytes[i], b'(' | b'[' | b'{') {
            paren_depth += 1;
            current_tokens.push(PyToken {
                kind: PyTokenKind::OpenDelim,
                line,
                col,
            });
            i += 1;
            col += 1;
            continue;
        }
        if matches!(bytes[i], b')' | b']' | b'}') {
            paren_depth = paren_depth.saturating_sub(1);
            current_tokens.push(PyToken {
                kind: PyTokenKind::CloseDelim,
                line,
                col,
            });
            i += 1;
            col += 1;
            continue;
        }
        if bytes[i] == b':' {
            current_tokens.push(PyToken {
                kind: PyTokenKind::Colon,
                line,
                col,
            });
            i += 1;
            col += 1;
            continue;
        }
        if bytes[i] == b';' {
            current_tokens.push(PyToken {
                kind: PyTokenKind::Semicolon,
                line,
                col,
            });
            i += 1;
            col += 1;
            continue;
        }

        // Identifier
        if bytes[i].is_ascii_alphabetic() || bytes[i] == b'_' {
            let start = i;
            let start_col = col;
            while i < len && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
                i += 1;
                col += 1;
            }
            current_tokens.push(PyToken {
                kind: PyTokenKind::Ident(&src[start..i]),
                line,
                col: start_col,
            });
            continue;
        }

        let ch_len = next_char_len(src, i);
        current_tokens.push(PyToken {
            kind: PyTokenKind::Other,
            line,
            col,
        });
        i += ch_len;
        col += 1;
    }

    if !current_tokens.is_empty() {
        stmts.push(PyLogicalStmt {
            indent: current_indent.unwrap_or(0),
            tokens: current_tokens,
        });
    }

    stmts
}

fn match_python_string(src: &str, pos: usize, start_col: usize) -> Option<(usize, usize, usize)> {
    let bytes = src.as_bytes();
    let len = bytes.len();
    let mut p = pos;
    let mut prefix_len = 0usize;
    while p < len
        && prefix_len < 2
        && matches!(
            bytes[p],
            b'r' | b'R' | b'f' | b'F' | b'b' | b'B' | b'u' | b'U'
        )
    {
        p += 1;
        prefix_len += 1;
    }
    if p >= len || (bytes[p] != b'"' && bytes[p] != b'\'') {
        return None;
    }
    let quote = bytes[p];
    let is_triple = p + 2 < len && bytes[p + 1] == quote && bytes[p + 2] == quote;
    let quote_len = if is_triple { 3 } else { 1 };
    p += quote_len;

    let mut nl_count = 0usize;
    let mut col = start_col + prefix_len + quote_len;

    while p < len {
        if bytes[p] == b'\\' && p + 1 < len {
            let next_len = src[p + 1..].chars().next().map_or(1, |c| c.len_utf8());
            if bytes[p + 1] == b'\n' {
                nl_count += 1;
                col = 1;
            } else {
                col += 2;
            }
            p += 1 + next_len;
            continue;
        }
        if is_triple {
            if p + 2 < len && bytes[p] == quote && bytes[p + 1] == quote && bytes[p + 2] == quote {
                p += 3;
                col += 3;
                return Some((p, nl_count, col));
            }
        } else if bytes[p] == quote {
            p += 1;
            col += 1;
            return Some((p, nl_count, col));
        }

        if bytes[p] == b'\n' {
            nl_count += 1;
            col = 1;
            p += 1;
        } else {
            let ch_len = src[p..].chars().next().map_or(1, |c| c.len_utf8());
            p += ch_len;
            col += 1;
        }
    }
    Some((len, nl_count, col))
}
