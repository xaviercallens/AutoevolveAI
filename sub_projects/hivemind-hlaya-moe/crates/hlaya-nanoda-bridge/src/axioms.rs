//! Standard-axiom allowlist enforcement: `{propext, Quot.sound, Classical.choice}`.

use std::collections::BTreeSet;

use crate::json::json_str_array;

/// Exact set of standard mathematical axioms permitted by StrongGravity Gate 1 (Spec §5).
pub const STANDARD_AXIOM_ALLOWLIST: [&str; 3] = ["propext", "Quot.sound", "Classical.choice"];

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AxiomCheckReport {
    pub passed: bool,
    pub allowlist: Vec<String>,
    pub axioms_used: Vec<String>,
    pub forbidden_axioms: Vec<String>,
}

impl AxiomCheckReport {
    pub fn to_json(&self) -> String {
        format!(
            "{{\"passed\":{},\"allowlist\":{},\"axioms_used\":{},\"forbidden_axioms\":{}}}",
            self.passed,
            json_str_array(&self.allowlist),
            json_str_array(&self.axioms_used),
            json_str_array(&self.forbidden_axioms),
        )
    }
}

pub fn is_standard_axiom(name: &str) -> bool {
    STANDARD_AXIOM_ALLOWLIST.contains(&name)
}

/// Parses `#print axioms` output or comma/whitespace-separated axiom lists.
///
/// Supported formats:
/// - `'my_theorem' depends on axioms: [propext, Classical.choice, Quot.sound]`
/// - `'my_theorem' does not depend on any axioms`
/// - `propext, Quot.sound`
pub fn parse_axioms_text(text: &str) -> Vec<String> {
    let mut found = BTreeSet::new();
    let trimmed = text.trim();
    if trimmed.is_empty() {
        return Vec::new();
    }

    for line in trimmed.lines() {
        let l = line.trim();
        if l.is_empty() || l.contains("does not depend on any") {
            continue;
        }
        if let Some(open) = l.find('[') {
            if let Some(close) = l[open + 1..].find(']') {
                let inside = &l[open + 1..open + 1 + close];
                for part in inside.split([',', ' ', '\t']) {
                    let clean = part.trim().trim_matches('\'').trim_matches('"');
                    if !clean.is_empty() {
                        found.insert(clean.to_string());
                    }
                }
                continue;
            }
        }
        // Fallback: comma-separated list on plain line
        for part in l.split(',') {
            let clean = part.trim().trim_matches('\'').trim_matches('"');
            if !clean.is_empty() && !clean.contains(' ') {
                found.insert(clean.to_string());
            }
        }
    }

    found.into_iter().collect()
}

/// Evaluates an axiom list against `{propext, Quot.sound, Classical.choice}`.
pub fn verify_axioms(axioms: &[String]) -> AxiomCheckReport {
    let mut used = BTreeSet::new();
    let mut forbidden = BTreeSet::new();

    for ax in axioms {
        let clean = ax.trim();
        if clean.is_empty() {
            continue;
        }
        used.insert(clean.to_string());
        if !is_standard_axiom(clean) {
            forbidden.insert(clean.to_string());
        }
    }

    let axioms_used: Vec<String> = used.into_iter().collect();
    let forbidden_axioms: Vec<String> = forbidden.into_iter().collect();
    let allowlist: Vec<String> = STANDARD_AXIOM_ALLOWLIST
        .iter()
        .map(|s| s.to_string())
        .collect();

    AxiomCheckReport {
        passed: forbidden_axioms.is_empty(),
        allowlist,
        axioms_used,
        forbidden_axioms,
    }
}
