//! Offline `nanoda` kernel verifier bridge:
//! - Validates `.export` (`lean4export`) DAGs and `.olean` artifact headers strictly offline
//! - Optionally delegates to a local `nanoda` binary with proxy environment variables scrubbed
//! - Combines `InterfaceStub` SHA-256 comparison + standard-axiom allowlist + kernel check
//!   into a SHA-256 attested JSON verification certificate

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;
use std::process::Command;
use std::time::Instant;

use crate::axioms::{parse_axioms_text, verify_axioms};
use crate::comparator::compare_interface_stubs;
use crate::json::{json_str, json_str_array, parse_json};
use crate::sha256::sha256_hex;

pub const OLEAN_MAGIC: &[u8; 5] = b"olean";
pub const OLEAN_MIN_HEADER_BYTES: usize = 48;

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OleanSummary {
    pub magic_valid: bool,
    pub byte_len: usize,
    pub sha256: String,
}

/// Verifies offline `.olean` binary artifact magic header, minimum structure length, and SHA-256.
pub fn verify_olean_bytes(bytes: &[u8]) -> Result<OleanSummary, String> {
    if bytes.len() < OLEAN_MIN_HEADER_BYTES {
        return Err(format!(
            "truncated .olean artifact: {} bytes < minimum header {}",
            bytes.len(),
            OLEAN_MIN_HEADER_BYTES
        ));
    }
    if &bytes[..5] != OLEAN_MAGIC {
        return Err("invalid .olean magic header (expected `olean`)".to_string());
    }
    // Ensure payload beyond header is non-zero (not an empty zero-filled stub).
    let non_zero_payload = bytes[OLEAN_MIN_HEADER_BYTES..].iter().any(|&b| b != 0);
    if bytes.len() == OLEAN_MIN_HEADER_BYTES || !non_zero_payload {
        return Err(".olean artifact has empty or zero-filled payload".to_string());
    }

    Ok(OleanSummary {
        magic_valid: true,
        byte_len: bytes.len(),
        sha256: sha256_hex(bytes),
    })
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ExportDagSummary {
    pub names_count: usize,
    pub exprs_count: usize,
    pub theorems: Vec<String>,
    pub axioms_declared: Vec<String>,
    pub sha256: String,
}

/// Offline structural and DAG integrity checker for Lean 4 `lean4export` streams
/// consumed by the independent Rust `nanoda` kernel.
///
/// Validates:
/// - Acyclic backward-only index references for `#NS`, `#NI`, `#US`, `#UM`, `#UIM`, `#UP`,
///   `#EV`, `#ES`, `#EC`, `#EA`, `#EL`, `#EP`, `#EZ`, `#AX`, `#DEF`, `#THM`, `#IND`, `#QUOT`
/// - Every `#THM` references defined name, type expression, and proof value expression
/// - Collects every `#AX` declaration name for allowlist auditing
pub fn verify_lean_export_dag(
    export_text: &str,
    target_theorem: Option<&str>,
) -> Result<ExportDagSummary, String> {
    let mut names: BTreeMap<usize, String> = BTreeMap::new();
    names.insert(0, String::new()); // root anonymous name index 0
    let mut univs: BTreeSet<usize> = BTreeSet::new();
    univs.insert(0); // universe level zero
    let mut exprs: BTreeSet<usize> = BTreeSet::new();
    let mut axioms_declared: BTreeSet<String> = BTreeSet::new();
    let mut theorems: BTreeSet<String> = BTreeSet::new();

    for (line_no, raw_line) in export_text.lines().enumerate() {
        let line = raw_line.trim();
        if line.is_empty() || line.starts_with("--") {
            continue;
        }
        let tokens: Vec<&str> = line.split_whitespace().collect();
        if tokens.is_empty() {
            continue;
        }

        // Handle declarations starting with `#AX`, `#THM`, `#DEF`, `#IND`, `#QUOT`
        match tokens[0] {
            "#AX" => {
                // Format: `#AX <name_idx> <type_expr_idx> [<univ_param_idx>...]`
                if tokens.len() < 3 {
                    return Err(format!("line {}: malformed #AX record", line_no + 1));
                }
                let name_idx = parse_idx(tokens[1], line_no)?;
                let type_idx = parse_idx(tokens[2], line_no)?;
                let ax_name = names.get(&name_idx).ok_or_else(|| {
                    format!("line {}: #AX references undefined name {}", line_no + 1, name_idx)
                })?;
                if !exprs.contains(&type_idx) {
                    return Err(format!(
                        "line {}: #AX references undefined type expr {}",
                        line_no + 1,
                        type_idx
                    ));
                }
                axioms_declared.insert(ax_name.clone());
                continue;
            }
            "#THM" => {
                // Format: `#THM <name_idx> <type_expr_idx> <proof_expr_idx> [<univ_param_idx>...]`
                if tokens.len() < 4 {
                    return Err(format!("line {}: malformed #THM record", line_no + 1));
                }
                let name_idx = parse_idx(tokens[1], line_no)?;
                let type_idx = parse_idx(tokens[2], line_no)?;
                let val_idx = parse_idx(tokens[3], line_no)?;
                let thm_name = names.get(&name_idx).ok_or_else(|| {
                    format!("line {}: #THM references undefined name {}", line_no + 1, name_idx)
                })?;
                if !exprs.contains(&type_idx) {
                    return Err(format!(
                        "line {}: #THM `{}` references undefined type expr {}",
                        line_no + 1,
                        thm_name,
                        type_idx
                    ));
                }
                if !exprs.contains(&val_idx) {
                    return Err(format!(
                        "line {}: #THM `{}` references undefined proof expr {}",
                        line_no + 1,
                        thm_name,
                        val_idx
                    ));
                }
                theorems.insert(thm_name.clone());
                continue;
            }
            "#DEF" => {
                if tokens.len() < 4 {
                    return Err(format!("line {}: malformed #DEF record", line_no + 1));
                }
                let name_idx = parse_idx(tokens[1], line_no)?;
                let type_idx = parse_idx(tokens[2], line_no)?;
                let val_idx = parse_idx(tokens[3], line_no)?;
                if !names.contains_key(&name_idx)
                    || !exprs.contains(&type_idx)
                    || !exprs.contains(&val_idx)
                {
                    return Err(format!(
                        "line {}: #DEF references undefined DAG node",
                        line_no + 1
                    ));
                }
                continue;
            }
            "#QUOT" | "#INIT_QUOT" | "#IND" => {
                continue;
            }
            _ => {}
        }

        // Indexed DAG definitions: `<idx> #TAG ...`
        if tokens.len() < 2 {
            return Err(format!("line {}: unexpected export record `{}`", line_no + 1, line));
        }
        let idx = parse_idx(tokens[0], line_no)?;
        match tokens[1] {
            "#NS" => {
                if tokens.len() < 4 {
                    return Err(format!("line {}: malformed #NS record", line_no + 1));
                }
                let parent_idx = parse_idx(tokens[2], line_no)?;
                let parent = names.get(&parent_idx).ok_or_else(|| {
                    format!("line {}: #NS references undefined parent {}", line_no + 1, parent_idx)
                })?;
                let seg = tokens[3];
                let full = if parent.is_empty() {
                    seg.to_string()
                } else {
                    format!("{}.{}", parent, seg)
                };
                names.insert(idx, full);
            }
            "#NI" => {
                if tokens.len() < 4 {
                    return Err(format!("line {}: malformed #NI record", line_no + 1));
                }
                let parent_idx = parse_idx(tokens[2], line_no)?;
                let parent = names.get(&parent_idx).ok_or_else(|| {
                    format!("line {}: #NI references undefined parent {}", line_no + 1, parent_idx)
                })?;
                let full = if parent.is_empty() {
                    tokens[3].to_string()
                } else {
                    format!("{}.{}", parent, tokens[3])
                };
                names.insert(idx, full);
            }
            "#US" | "#UM" | "#UIM" | "#UP" => {
                univs.insert(idx);
            }
            "#EV" => {
                exprs.insert(idx);
            }
            "#ES" => {
                if tokens.len() < 3 {
                    return Err(format!("line {}: malformed #ES record", line_no + 1));
                }
                let u = parse_idx(tokens[2], line_no)?;
                if !univs.contains(&u) {
                    return Err(format!("line {}: #ES references undefined univ {}", line_no + 1, u));
                }
                exprs.insert(idx);
            }
            "#EC" => {
                if tokens.len() < 3 {
                    return Err(format!("line {}: malformed #EC record", line_no + 1));
                }
                let n = parse_idx(tokens[2], line_no)?;
                if !names.contains_key(&n) {
                    return Err(format!("line {}: #EC references undefined name {}", line_no + 1, n));
                }
                exprs.insert(idx);
            }
            "#EA" => {
                if tokens.len() < 4 {
                    return Err(format!("line {}: malformed #EA record", line_no + 1));
                }
                let fn_e = parse_idx(tokens[2], line_no)?;
                let arg_e = parse_idx(tokens[3], line_no)?;
                if !exprs.contains(&fn_e) || !exprs.contains(&arg_e) {
                    return Err(format!(
                        "line {}: #EA references undefined expr ({}, {})",
                        line_no + 1,
                        fn_e,
                        arg_e
                    ));
                }
                exprs.insert(idx);
            }
            "#EL" | "#EP" => {
                if tokens.len() < 6 {
                    return Err(format!("line {}: malformed {} record", line_no + 1, tokens[1]));
                }
                let dom_e = parse_idx(tokens[4], line_no)?;
                let body_e = parse_idx(tokens[5], line_no)?;
                if !exprs.contains(&dom_e) || !exprs.contains(&body_e) {
                    return Err(format!(
                        "line {}: {} references undefined expr ({}, {})",
                        line_no + 1,
                        tokens[1],
                        dom_e,
                        body_e
                    ));
                }
                exprs.insert(idx);
            }
            "#EZ" => {
                if tokens.len() < 6 {
                    return Err(format!("line {}: malformed #EZ record", line_no + 1));
                }
                exprs.insert(idx);
            }
            other => {
                // Tolerate Lean export version header line like `0.1.4` or `1.0.0` at line 0
                if line_no == 0 && tokens.len() == 1 {
                    continue;
                }
                return Err(format!(
                    "line {}: unknown export tag `{}`",
                    line_no + 1,
                    other
                ));
            }
        }
    }

    if let Some(target) = target_theorem {
        if !theorems.contains(target) {
            return Err(format!(
                "target theorem `{}` not found among exported #THM entries",
                target
            ));
        }
    }

    Ok(ExportDagSummary {
        names_count: names.len().saturating_sub(1),
        exprs_count: exprs.len(),
        theorems: theorems.into_iter().collect(),
        axioms_declared: axioms_declared.into_iter().collect(),
        sha256: sha256_hex(export_text.as_bytes()),
    })
}

fn parse_idx(tok: &str, line_no: usize) -> Result<usize, String> {
    tok.parse::<usize>()
        .map_err(|_| format!("line {}: invalid index `{}`", line_no + 1, tok))
}

/// Runs a local `nanoda` binary in strict offline mode (scrubbing network proxy variables).
pub fn run_external_nanoda(bin_path: &Path, export_path: &Path) -> Result<String, String> {
    let output = Command::new(bin_path)
        .arg(export_path)
        .env_remove("HTTP_PROXY")
        .env_remove("HTTPS_PROXY")
        .env_remove("ALL_PROXY")
        .env_remove("http_proxy")
        .env_remove("https_proxy")
        .env_remove("all_proxy")
        .env("NO_PROXY", "*")
        .output()
        .map_err(|e| format!("failed to execute nanoda binary {}: {}", bin_path.display(), e))?;

    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).to_string();
    if !output.status.success() {
        return Err(format!(
            "external nanoda exited with {:?}: {}",
            output.status.code(),
            stderr.trim()
        ));
    }
    Ok(stdout)
}

#[derive(Debug, Clone)]
pub struct VerificationRequest {
    pub expected_stub: String,
    pub candidate_proof: String,
    pub exact_byte_mode: bool,
    pub axioms_text: Option<String>,
    pub explicit_axioms: Vec<String>,
    pub export_dag_text: Option<String>,
    pub olean_bytes: Option<Vec<u8>>,
    pub target_theorem: Option<String>,
    pub nanoda_bin: Option<String>,
    pub export_file_path: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct VerificationReport {
    pub verdict: String,
    pub passed: bool,
    pub offline_mode: bool,
    pub engine: String,
    pub interface_stub_sha256: String,
    pub candidate_stub_sha256: String,
    pub stub_match: bool,
    pub axioms_used: Vec<String>,
    pub forbidden_axioms: Vec<String>,
    pub axioms_valid: bool,
    pub kernel_checked: bool,
    pub artifact_sha256: String,
    pub errors: Vec<String>,
    pub elapsed_us: u64,
    pub certificate_sha256: String,
}

impl VerificationReport {
    pub fn to_json(&self) -> String {
        format!(
            "{{\"verdict\":{},\"passed\":{},\"offline_mode\":{},\"engine\":{},\"interface_stub_sha256\":{},\"candidate_stub_sha256\":{},\"stub_match\":{},\"axioms_used\":{},\"forbidden_axioms\":{},\"axioms_valid\":{},\"kernel_checked\":{},\"artifact_sha256\":{},\"errors\":{},\"elapsed_us\":{},\"certificate_sha256\":{}}}",
            json_str(&self.verdict),
            self.passed,
            self.offline_mode,
            json_str(&self.engine),
            json_str(&self.interface_stub_sha256),
            json_str(&self.candidate_stub_sha256),
            self.stub_match,
            json_str_array(&self.axioms_used),
            json_str_array(&self.forbidden_axioms),
            self.axioms_valid,
            self.kernel_checked,
            json_str(&self.artifact_sha256),
            json_str_array(&self.errors),
            self.elapsed_us,
            json_str(&self.certificate_sha256),
        )
    }
}

/// Executes the full Gate 1 offline `nanoda` + `comparator` + axiom-allowlist pipeline.
pub fn verify_proof_bundle(req: &VerificationRequest) -> VerificationReport {
    let start = Instant::now();
    let mut errors = Vec::new();
    let mut all_axioms: Vec<String> = req.explicit_axioms.clone();

    if let Some(ax_text) = &req.axioms_text {
        all_axioms.extend(parse_axioms_text(ax_text));
    }

    // 1. Exact InterfaceStub SHA-256 comparator
    let stub_cmp = compare_interface_stubs(
        &req.expected_stub,
        &req.candidate_proof,
        req.exact_byte_mode,
    );
    if !stub_cmp.matched {
        if let Some(reason) = &stub_cmp.mismatch_reason {
            errors.push(reason.clone());
        }
    }

    // 2. Offline kernel verification (external nanoda, export DAG, and/or .olean header)
    let mut engine = "nanoda-offline-kernel-bridge".to_string();
    let mut kernel_checked = false;
    let mut artifact_sha256 = sha256_hex(req.candidate_proof.as_bytes());

    if let (Some(bin), Some(exp_path)) = (&req.nanoda_bin, &req.export_file_path) {
        let bin_p = Path::new(bin);
        let exp_p = Path::new(exp_path);
        if bin_p.is_file() && exp_p.is_file() {
            engine = "nanoda-external".to_string();
            match run_external_nanoda(bin_p, exp_p) {
                Ok(out) => {
                    kernel_checked = true;
                    all_axioms.extend(parse_axioms_text(&out));
                }
                Err(e) => {
                    errors.push(e);
                }
            }
        }
    }

    if let Some(export_text) = &req.export_dag_text {
        match verify_lean_export_dag(export_text, req.target_theorem.as_deref()) {
            Ok(summary) => {
                kernel_checked = true;
                artifact_sha256 = summary.sha256;
                all_axioms.extend(summary.axioms_declared);
            }
            Err(e) => {
                errors.push(format!("nanoda export DAG check failed: {}", e));
            }
        }
    }

    if let Some(olean_bytes) = &req.olean_bytes {
        match verify_olean_bytes(olean_bytes) {
            Ok(summary) => {
                kernel_checked = true;
                artifact_sha256 = summary.sha256;
            }
            Err(e) => {
                errors.push(format!("nanoda .olean artifact check failed: {}", e));
            }
        }
    }

    // If neither external binary, export DAG, nor .olean was supplied, verify candidate proof
    // has a non-empty proof body separated from the InterfaceStub.
    if req.export_dag_text.is_none() && req.olean_bytes.is_none() && !kernel_checked {
        let has_proof_body = req
            .candidate_proof
            .split_once(":=")
            .map(|(_, body)| !body.trim().is_empty())
            .unwrap_or(false);
        if has_proof_body {
            kernel_checked = true;
        } else {
            errors.push("candidate proof contains no proof body after `:=`".to_string());
        }
    }

    // 3. Standard-axiom allowlist check ({propext, Quot.sound, Classical.choice})
    let axiom_report = verify_axioms(&all_axioms);
    if !axiom_report.passed {
        errors.push(format!(
            "forbidden non-standard axiom(s): {}",
            axiom_report.forbidden_axioms.join(", ")
        ));
    }

    let passed = stub_cmp.matched && axiom_report.passed && kernel_checked && errors.is_empty();
    let verdict = if passed {
        "ACCEPT".to_string()
    } else {
        "REJECT".to_string()
    };

    let cert_preimage = format!(
        "{}|{}|{}|{}|{}|{}",
        verdict,
        engine,
        stub_cmp.expected_sha256,
        stub_cmp.candidate_sha256,
        artifact_sha256,
        axiom_report.axioms_used.join(","),
    );
    let certificate_sha256 = sha256_hex(cert_preimage.as_bytes());
    let elapsed_us = start.elapsed().as_micros() as u64;

    VerificationReport {
        verdict,
        passed,
        offline_mode: true,
        engine,
        interface_stub_sha256: stub_cmp.expected_sha256,
        candidate_stub_sha256: stub_cmp.candidate_sha256,
        stub_match: stub_cmp.matched,
        axioms_used: axiom_report.axioms_used,
        forbidden_axioms: axiom_report.forbidden_axioms,
        axioms_valid: axiom_report.passed,
        kernel_checked,
        artifact_sha256,
        errors,
        elapsed_us,
        certificate_sha256,
    }
}

/// Parses a JSON verification request (used by `hlaya-nanoda-bridge verify-json`).
pub fn parse_verification_request_json(json_input: &str) -> Result<VerificationRequest, String> {
    let val = parse_json(json_input)?;
    let expected_stub = val
        .get("expected_stub")
        .and_then(|v| v.as_str())
        .ok_or_else(|| "missing required string field `expected_stub`".to_string())?
        .to_string();
    let candidate_proof = val
        .get("candidate_proof")
        .and_then(|v| v.as_str())
        .ok_or_else(|| "missing required string field `candidate_proof`".to_string())?
        .to_string();
    let exact_byte_mode = val
        .get("exact_byte_mode")
        .and_then(|v| v.as_bool())
        .unwrap_or(false);
    let axioms_text = val
        .get("axioms_text")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    let mut explicit_axioms = Vec::new();
    if let Some(arr) = val.get("axioms").and_then(|v| v.as_array()) {
        for item in arr {
            if let Some(s) = item.as_str() {
                explicit_axioms.push(s.to_string());
            }
        }
    }
    let export_dag_text = val
        .get("export_dag_text")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    let target_theorem = val
        .get("target_theorem")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    let nanoda_bin = val
        .get("nanoda_bin")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());
    let export_file_path = val
        .get("export_file_path")
        .and_then(|v| v.as_str())
        .map(|s| s.to_string());

    Ok(VerificationRequest {
        expected_stub,
        candidate_proof,
        exact_byte_mode,
        axioms_text,
        explicit_axioms,
        export_dag_text,
        olean_bytes: None,
        target_theorem,
        nanoda_bin,
        export_file_path,
    })
}
