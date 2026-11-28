//! Modular Lean 4 FLT extractor (`curateur-flt`) implementing Spec §2.1:
//! - Decouples `(InterfaceHeader, DependencySignatures, NaturalLanguageIntent, TacticBody)`
//! - Prunes redundant/cancelling `rw` chains and unused `have` bindings to a fixed point
//! - Packages rank-1 direct dependency signatures strictly `<= 8192` UTF-8 bytes
//! - Enforces zero-stub cleanliness via `scanner::scan_source`

use std::collections::{HashMap, HashSet};

use crate::json::{json_str, json_str_array};
use crate::scanner::{scan_source, Language, Violation};
use crate::sha256::sha256_hex;

pub const DEFAULT_MAX_PACKAGE_BYTES: usize = 8192;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FltExtractedUnit {
    pub name: String,
    pub kind: String,
    pub interface_header: String,
    pub dependency_signatures: Vec<String>,
    pub natural_language_intent: String,
    pub tactic_body: String,
    pub pruned_rw_count: usize,
    pub pruned_have_count: usize,
    pub packaged_bytes: usize,
    pub sha256_interface: String,
}

impl FltExtractedUnit {
    /// Renders the self-contained Lean 4 leaf package (rank-1 dependency signatures +
    /// interface header + pruned tactic body) guaranteed to fit in `<= max_bytes`.
    pub fn render_self_contained_package(&self) -> String {
        let mut buf = String::new();
        for dep in &self.dependency_signatures {
            buf.push_str(dep);
            buf.push('\n');
        }
        if !self.dependency_signatures.is_empty() {
            buf.push('\n');
        }
        buf.push_str(&self.interface_header);
        if !self.tactic_body.is_empty() {
            buf.push_str(" :=\n");
            buf.push_str(&self.tactic_body);
        }
        buf
    }

    pub fn to_json(&self) -> String {
        format!(
            "{{\"name\":{},\"kind\":{},\"InterfaceHeader\":{},\"DependencySignatures\":{},\"NaturalLanguageIntent\":{},\"TacticBody\":{},\"pruned_rw_count\":{},\"pruned_have_count\":{},\"packaged_bytes\":{},\"sha256_interface\":{}}}",
            json_str(&self.name),
            json_str(&self.kind),
            json_str(&self.interface_header),
            json_str_array(&self.dependency_signatures),
            json_str(&self.natural_language_intent),
            json_str(&self.tactic_body),
            self.pruned_rw_count,
            self.pruned_have_count,
            self.packaged_bytes,
            json_str(&self.sha256_interface),
        )
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CurateurError {
    StubViolation {
        decl_name: String,
        violations: Vec<Violation>,
    },
    ExceedsMaxBytes {
        decl_name: String,
        actual_bytes: usize,
        max_bytes: usize,
    },
}

impl std::fmt::Display for CurateurError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::StubViolation {
                decl_name,
                violations,
            } => write!(
                f,
                "declaration `{}` rejected with {} zero-stub violation(s)",
                decl_name,
                violations.len()
            ),
            Self::ExceedsMaxBytes {
                decl_name,
                actual_bytes,
                max_bytes,
            } => write!(
                f,
                "declaration `{}` packaged size {} bytes exceeds limit {} bytes",
                decl_name, actual_bytes, max_bytes
            ),
        }
    }
}

#[derive(Debug, Clone)]
struct RawDecl {
    kind: String,
    name: String,
    doc_comment: Option<String>,
    header: String,
    body: String,
    full_signature: String,
}

#[derive(Debug, Clone)]
pub struct PruneStats {
    pub pruned_body: String,
    pub pruned_rw_count: usize,
    pub pruned_have_count: usize,
}

/// Extracts all decoupled theorem/lemma units from a Lean 4 module, pruning redundant `rw`
/// chains and unused `have` bindings, attaching rank-1 dependency signatures, and verifying
/// `packaged_bytes <= max_bytes` and zero stub violations.
pub fn extract_flt_units(
    lean_source: &str,
    max_bytes: usize,
) -> Result<Vec<FltExtractedUnit>, CurateurError> {
    let raw_decls = parse_top_level_decls(lean_source);

    // Index all declarations by name for rank-1 dependency resolution.
    let mut decl_signatures: HashMap<String, String> = HashMap::new();
    let mut decl_order: Vec<String> = Vec::new();
    for d in &raw_decls {
        if !decl_signatures.contains_key(&d.name) {
            decl_signatures.insert(d.name.clone(), d.full_signature.clone());
            decl_order.push(d.name.clone());
        }
    }

    let mut units = Vec::new();
    for d in &raw_decls {
        if d.kind != "theorem" && d.kind != "lemma" {
            continue;
        }

        // Verify zero stubs in header and body before emitting.
        let check_src = format!("{} :=\n{}", d.header, d.body);
        let violations = scan_source(&d.name, Language::Lean4, &check_src);
        if !violations.is_empty() {
            return Err(CurateurError::StubViolation {
                decl_name: d.name.clone(),
                violations,
            });
        }

        let prune = prune_tactic_body(&d.body);

        // Collect rank-1 direct dependency signatures referenced in header or pruned body.
        let mut referenced_idents = extract_identifiers(&d.header);
        referenced_idents.extend(extract_identifiers(&prune.pruned_body));

        let mut dep_sigs = Vec::new();
        for cand_name in &decl_order {
            if cand_name == &d.name {
                continue;
            }
            if referenced_idents.contains(cand_name) {
                if let Some(sig) = decl_signatures.get(cand_name) {
                    dep_sigs.push(sig.clone());
                }
            }
        }

        let intent = d
            .doc_comment
            .clone()
            .filter(|s| !s.trim().is_empty())
            .unwrap_or_else(|| format!("Formal {} `{}`: {}", d.kind, d.name, d.header));

        let sha256_interface = sha256_hex(canonicalize_ws(&d.header).as_bytes());
        let mut unit = FltExtractedUnit {
            name: d.name.clone(),
            kind: d.kind.clone(),
            interface_header: d.header.clone(),
            dependency_signatures: dep_sigs,
            natural_language_intent: intent,
            tactic_body: prune.pruned_body,
            pruned_rw_count: prune.pruned_rw_count,
            pruned_have_count: prune.pruned_have_count,
            packaged_bytes: 0,
            sha256_interface,
        };

        let rendered = unit.render_self_contained_package();
        let pkg_bytes = rendered.len();
        if pkg_bytes > max_bytes {
            return Err(CurateurError::ExceedsMaxBytes {
                decl_name: d.name.clone(),
                actual_bytes: pkg_bytes,
                max_bytes,
            });
        }
        unit.packaged_bytes = pkg_bytes;
        units.push(unit);
    }

    Ok(units)
}

/// Prunes degenerate tactic sequences (`rw` cancellations/duplicates and unused `have` bindings)
/// inside a Lean 4 tactic body.
pub fn prune_tactic_body(body: &str) -> PruneStats {
    let trimmed = body.trim();
    if !trimmed.starts_with("by") {
        return PruneStats {
            pruned_body: trimmed.to_string(),
            pruned_rw_count: 0,
            pruned_have_count: 0,
        };
    }

    let raw_lines: Vec<String> = trimmed.lines().map(|l| l.trim_end().to_string()).collect();
    if raw_lines.len() <= 1 {
        return PruneStats {
            pruned_body: trimmed.to_string(),
            pruned_rw_count: 0,
            pruned_have_count: 0,
        };
    }

    // Separate header line (`by`) from tactic lines.
    let head = raw_lines[0].clone();
    let mut tactic_lines: Vec<String> = raw_lines[1..].to_vec();

    let mut total_rw_pruned = 0usize;
    let mut total_have_pruned = 0usize;

    // Pass 1: Prune redundant/cancelling `rw [...]` steps.
    let (after_rw, rw_pruned) = prune_redundant_rw_lines(&tactic_lines);
    tactic_lines = after_rw;
    total_rw_pruned += rw_pruned;

    // Pass 2: Iteratively prune unused `have` bindings until fixed point.
    loop {
        let (after_have, removed) = prune_unused_have_pass(&tactic_lines);
        if removed == 0 {
            break;
        }
        total_have_pruned += removed;
        tactic_lines = after_have;
    }

    // Pass 3: Re-run `rw` pruning in case removing dead `have` blocks exposed adjacent `rw` pairs.
    let (final_lines, rw_pruned_2) = prune_redundant_rw_lines(&tactic_lines);
    total_rw_pruned += rw_pruned_2;

    let mut out = String::new();
    out.push_str(&head);
    for l in &final_lines {
        if !l.trim().is_empty() {
            out.push('\n');
            out.push_str(l);
        }
    }

    PruneStats {
        pruned_body: out,
        pruned_rw_count: total_rw_pruned,
        pruned_have_count: total_have_pruned,
    }
}

#[derive(Debug, Clone)]
struct ParsedRwLine {
    indent: String,
    rules: Vec<String>,
    at_clause: String,
}

fn parse_rw_line(line: &str) -> Option<ParsedRwLine> {
    let indent_len = line.len() - line.trim_start().len();
    let indent = line[..indent_len].to_string();
    let trimmed = line.trim();
    if !trimmed.starts_with("rw ") && !trimmed.starts_with("rw[") {
        return None;
    }
    let after_rw = trimmed[2..].trim_start();
    if !after_rw.starts_with('[') {
        return None;
    }
    let close_idx = find_matching_bracket(after_rw, 0)?;
    let inner = &after_rw[1..close_idx];
    let at_clause = after_rw[close_idx + 1..].trim().to_string();
    let rules = split_top_level_commas(inner);
    Some(ParsedRwLine {
        indent,
        rules,
        at_clause,
    })
}

fn find_matching_bracket(s: &str, open_idx: usize) -> Option<usize> {
    let bytes = s.as_bytes();
    let mut depth = 0usize;
    for (idx, &b) in bytes.iter().enumerate().skip(open_idx) {
        match b {
            b'[' => depth += 1,
            b']' => {
                depth = depth.saturating_sub(1);
                if depth == 0 {
                    return Some(idx);
                }
            }
            _ => {}
        }
    }
    None
}

fn split_top_level_commas(s: &str) -> Vec<String> {
    let mut parts = Vec::new();
    let mut depth = 0usize;
    let mut start = 0usize;
    for (idx, ch) in s.char_indices() {
        match ch {
            '(' | '[' | '{' => depth += 1,
            ')' | ']' | '}' => depth = depth.saturating_sub(1),
            ',' if depth == 0 => {
                let piece = s[start..idx].trim();
                if !piece.is_empty() {
                    parts.push(piece.to_string());
                }
                start = idx + 1;
            }
            _ => {}
        }
    }
    let tail = s[start..].trim();
    if !tail.is_empty() {
        parts.push(tail.to_string());
    }
    parts
}

fn normalize_rw_rule(rule: &str) -> (bool, String) {
    let t = rule.trim();
    if let Some(rest) = t.strip_prefix('←') {
        (true, canonicalize_ws(rest))
    } else if let Some(rest) = t.strip_prefix("<-") {
        (true, canonicalize_ws(rest))
    } else {
        (false, canonicalize_ws(t))
    }
}

fn simplify_rw_rules(rules: &[String]) -> (Vec<String>, usize) {
    let mut stack: Vec<String> = Vec::new();
    let mut pruned = 0usize;

    for r in rules {
        let (rev_cur, norm_cur) = normalize_rw_rule(r);
        if let Some(last) = stack.last() {
            let (rev_prev, norm_prev) = normalize_rw_rule(last);
            if norm_cur == norm_prev && rev_cur != rev_prev {
                // Cancelling inverse pair: `[h, ← h]` or `[← h, h]`.
                stack.pop();
                pruned += 2;
                continue;
            }
            if norm_cur == norm_prev && rev_cur == rev_prev {
                // Immediate duplicate rewrite rule `[h, h]`.
                pruned += 1;
                continue;
            }
        }
        stack.push(r.trim().to_string());
    }

    (stack, pruned)
}

fn prune_redundant_rw_lines(lines: &[String]) -> (Vec<String>, usize) {
    let mut pruned_count = 0usize;
    let mut items: Vec<Result<ParsedRwLine, String>> = Vec::new();

    for line in lines {
        if let Some(mut parsed) = parse_rw_line(line) {
            if parsed.rules.is_empty() {
                pruned_count += 1;
                continue;
            }
            let (simplified, p) = simplify_rw_rules(&parsed.rules);
            pruned_count += p;
            if simplified.is_empty() {
                continue;
            }
            parsed.rules = simplified;

            // Merge/cancel against immediately preceding `rw` with same indent and `at` clause.
            let can_merge = match items.last() {
                Some(Ok(prev)) => prev.indent == parsed.indent && prev.at_clause == parsed.at_clause,
                _ => false,
            };
            if can_merge {
                if let Some(Ok(mut prev)) = items.pop() {
                    let mut combined = prev.rules;
                    combined.extend(parsed.rules);
                    let (simplified2, p2) = simplify_rw_rules(&combined);
                    pruned_count += p2;
                    if !simplified2.is_empty() {
                        prev.rules = simplified2;
                        items.push(Ok(prev));
                    }
                    continue;
                }
            }
            items.push(Ok(parsed));
        } else {
            items.push(Err(line.clone()));
        }
    }

    let mut out = Vec::with_capacity(items.len());
    for item in items {
        match item {
            Ok(rw) => {
                if rw.at_clause.is_empty() {
                    out.push(format!("{}rw [{}]", rw.indent, rw.rules.join(", ")));
                } else {
                    out.push(format!(
                        "{}rw [{}] {}",
                        rw.indent,
                        rw.rules.join(", "),
                        rw.at_clause
                    ));
                }
            }
            Err(raw) => out.push(raw),
        }
    }
    (out, pruned_count)
}

fn parse_have_binding_name(line: &str) -> Option<(usize, String)> {
    let indent = line.len() - line.trim_start().len();
    let trimmed = line.trim();
    let rest = trimmed.strip_prefix("have ")?;
    let rest = rest.trim_start();
    // Skip anonymous `have : ...` bindings (those bind `this`, which can be referenced implicitly).
    if rest.starts_with(':') || rest.starts_with("_") {
        return None;
    }
    let end = rest
        .find(|c: char| !(c.is_alphanumeric() || c == '_' || c == '\''))
        .unwrap_or(rest.len());
    if end == 0 {
        return None;
    }
    let name = &rest[..end];
    if name == "this" {
        return None;
    }
    Some((indent, name.to_string()))
}

fn prune_unused_have_pass(lines: &[String]) -> (Vec<String>, usize) {
    let mut keep = vec![true; lines.len()];
    let mut removed = 0usize;
    let mut idx = 0usize;

    while idx < lines.len() {
        if let Some((have_indent, name)) = parse_have_binding_name(&lines[idx]) {
            // Find extent of this `have` block (including indented continuation lines).
            let mut end = idx + 1;
            while end < lines.len() {
                let l = &lines[end];
                if l.trim().is_empty() {
                    end += 1;
                    continue;
                }
                let ind = l.len() - l.trim_start().len();
                if ind > have_indent {
                    end += 1;
                } else {
                    break;
                }
            }

            // Check whether `name` is referenced in any subsequent line at >= have_indent
            // (stopping at the end of the enclosing block or if shadowed).
            let mut used = false;
            for look in &lines[end..] {
                if look.trim().is_empty() {
                    continue;
                }
                let look_ind = look.len() - look.trim_start().len();
                if look_ind < have_indent {
                    break;
                }
                if let Some((shadow_ind, shadow_name)) = parse_have_binding_name(look) {
                    if shadow_ind == have_indent && shadow_name == name {
                        // Check if RHS of shadowing `have` references `name` before shadowing.
                        if let Some(eq_idx) = look.find(":=") {
                            if extract_identifiers(&look[eq_idx + 2..]).contains(&name) {
                                used = true;
                            }
                        }
                        break;
                    }
                }
                if extract_identifiers(look).contains(&name) {
                    used = true;
                    break;
                }
            }

            if !used {
                for slot in &mut keep[idx..end] {
                    *slot = false;
                }
                removed += 1;
                idx = end;
                continue;
            }
        }
        idx += 1;
    }

    let out = lines
        .iter()
        .enumerate()
        .filter_map(|(i, l)| if keep[i] { Some(l.clone()) } else { None })
        .collect();
    (out, removed)
}

fn parse_top_level_decls(src: &str) -> Vec<RawDecl> {
    let lines: Vec<&str> = src.lines().collect();
    let mut decls = Vec::new();
    let mut pending_doc: Option<String> = None;
    let mut i = 0usize;

    while i < lines.len() {
        let trimmed = lines[i].trim();

        // Capture `/-- ... -/` doc comments directly preceding a declaration.
        if trimmed.starts_with("/--") {
            let mut doc = String::new();
            let mut depth = 0usize;
            while i < lines.len() {
                let l = lines[i];
                doc.push_str(l);
                doc.push('\n');
                if l.contains("/-") {
                    depth += l.matches("/-").count();
                }
                if l.contains("-/") {
                    depth = depth.saturating_sub(l.matches("-/").count());
                }
                i += 1;
                if depth == 0 {
                    break;
                }
            }
            let cleaned = doc
                .trim()
                .trim_start_matches("/--")
                .trim_end_matches("-/")
                .trim()
                .to_string();
            pending_doc = Some(cleaned);
            continue;
        }

        if let Some((kind, name)) = detect_decl_start(lines[i]) {
            let start = i;
            i += 1;
            while i < lines.len() {
                let next_trimmed = lines[i].trim();
                let is_top_level_boundary = !lines[i].starts_with(' ')
                    && !lines[i].starts_with('\t')
                    && (detect_decl_start(lines[i]).is_some()
                        || next_trimmed.starts_with("/--")
                        || next_trimmed.starts_with("end ")
                        || next_trimmed == "end"
                        || next_trimmed.starts_with("namespace ")
                        || next_trimmed.starts_with("section ")
                        || next_trimmed.starts_with("section"));
                if is_top_level_boundary {
                    break;
                }
                i += 1;
            }
            let chunk = lines[start..i].join("\n").trim().to_string();
            let (header, body) = split_header_and_body(&chunk);
            let full_signature = header.clone();
            decls.push(RawDecl {
                kind,
                name,
                doc_comment: pending_doc.take(),
                header,
                body,
                full_signature,
            });
            continue;
        }

        if !trimmed.is_empty() && !trimmed.starts_with("--") && !trimmed.starts_with("@[") {
            pending_doc = None;
        }
        i += 1;
    }

    decls
}

fn detect_decl_start(line: &str) -> Option<(String, String)> {
    if line.starts_with(' ') || line.starts_with('\t') {
        return None;
    }
    let mut rest = line.trim();
    // Allow optional visibility/computability modifiers.
    loop {
        if let Some(r) = rest.strip_prefix("private ") {
            rest = r.trim_start();
        } else if let Some(r) = rest.strip_prefix("protected ") {
            rest = r.trim_start();
        } else if let Some(r) = rest.strip_prefix("noncomputable ") {
            rest = r.trim_start();
        } else if let Some(r) = rest.strip_prefix("scoped ") {
            rest = r.trim_start();
        } else {
            break;
        }
    }

    for kw in ["theorem", "lemma", "def", "structure", "abbrev", "inductive", "class"] {
        if let Some(after) = rest.strip_prefix(kw) {
            if after.starts_with(char::is_whitespace) {
                let after = after.trim_start();
                let name_end = after
                    .find(|c: char| !(c.is_alphanumeric() || c == '_' || c == '.' || c == '\''))
                    .unwrap_or(after.len());
                if name_end > 0 {
                    return Some((kw.to_string(), after[..name_end].to_string()));
                }
            }
        }
    }
    None
}

/// Splits a Lean 4 declaration into `(header, body)` at the first top-level `:=`
/// outside comments, strings, and nested delimiters.
pub fn split_header_and_body(decl: &str) -> (String, String) {
    let bytes = decl.as_bytes();
    let len = bytes.len();
    let mut i = 0usize;
    let mut depth = 0usize;
    let mut block_comment = 0usize;

    while i < len {
        if block_comment > 0 {
            if i + 1 < len && bytes[i] == b'/' && bytes[i + 1] == b'-' {
                block_comment += 1;
                i += 2;
            } else if i + 1 < len && bytes[i] == b'-' && bytes[i + 1] == b'/' {
                block_comment -= 1;
                i += 2;
            } else {
                i += 1;
            }
            continue;
        }
        if i + 1 < len && bytes[i] == b'-' && bytes[i + 1] == b'-' {
            while i < len && bytes[i] != b'\n' {
                i += 1;
            }
            continue;
        }
        if i + 1 < len && bytes[i] == b'/' && bytes[i + 1] == b'-' {
            block_comment = 1;
            i += 2;
            continue;
        }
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
                let header = decl[..i].trim().to_string();
                let body = decl[i + 2..].trim().to_string();
                return (header, body);
            }
            _ => {}
        }
        i += 1;
    }
    (decl.trim().to_string(), String::new())
}

fn extract_identifiers(text: &str) -> HashSet<String> {
    let mut set = HashSet::new();
    let mut i = 0usize;
    let bytes = text.as_bytes();
    while i < bytes.len() {
        let ch = text[i..].chars().next().unwrap();
        if ch.is_alphabetic() || ch == '_' {
            let start = i;
            while i < bytes.len() {
                let c = text[i..].chars().next().unwrap();
                if c.is_alphanumeric() || c == '_' || c == '\'' {
                    i += c.len_utf8();
                } else {
                    break;
                }
            }
            set.insert(text[start..i].to_string());
        } else {
            i += ch.len_utf8();
        }
    }
    set
}

fn canonicalize_ws(s: &str) -> String {
    s.split_whitespace().collect::<Vec<_>>().join(" ")
}
