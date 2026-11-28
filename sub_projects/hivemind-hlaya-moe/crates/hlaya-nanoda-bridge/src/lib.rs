//! `hlaya-nanoda-bridge`: Offline `InterfaceStub` SHA-256 comparator, standard-axiom allowlist
//! verifier, and offline `nanoda` kernel verification bridge.

pub mod axioms;
pub mod comparator;
pub mod json;
pub mod nanoda;
pub mod sha256;

#[cfg(test)]
mod tests {
    use crate::axioms::{parse_axioms_text, verify_axioms};
    use crate::comparator::compare_interface_stubs;
    use crate::nanoda::{
        parse_verification_request_json, verify_lean_export_dag, verify_olean_bytes,
        verify_proof_bundle, VerificationRequest, OLEAN_MAGIC,
    };

    #[test]
    fn test_interface_stub_sha256_exact_match_and_drift_rejection() {
        let stub = "theorem energy_monotone (e0 e1 : Nat) (h : e1 <= e0) : e1 <= e0";
        let valid_proof = concat!(
            "-- proof comment ignored in canonical mode\n",
            "theorem energy_monotone (e0 e1 : Nat)\n",
            "  (h : e1 <= e0) : e1 <= e0 := by\n",
            "  exact h\n",
        );
        let ok = compare_interface_stubs(stub, valid_proof, false);
        assert!(ok.matched, "valid proof header must match stub");
        assert_eq!(ok.expected_sha256, ok.candidate_sha256);
        assert_eq!(ok.expected_sha256.len(), 64);

        // Silent hypothesis strengthening (Navier-Stokes Type I style drift)
        let drifted_proof =
            "theorem energy_monotone (e0 e1 : Nat) (h : e1 < e0) : e1 <= e0 := by\n  exact Nat.le_of_lt h\n";
        let drifted = compare_interface_stubs(stub, drifted_proof, false);
        assert!(!drifted.matched, "strengthened hypothesis must be rejected");
        assert_ne!(drifted.expected_sha256, drifted.candidate_sha256);
        assert!(drifted.mismatch_reason.is_some());

        // Exact byte-for-byte comparison mode
        let exact_same = compare_interface_stubs(stub, &format!("{} := by exact h", stub), true);
        assert!(exact_same.matched);
        let exact_diff_ws = compare_interface_stubs(stub, valid_proof, true);
        assert!(!exact_diff_ws.matched);
    }

    #[test]
    fn test_standard_axiom_allowlist_accepts_only_three_standard_axioms() {
        let clean_out = "'flt_leaf' depends on axioms: [propext, Classical.choice, Quot.sound]";
        let parsed = parse_axioms_text(clean_out);
        let report = verify_axioms(&parsed);
        assert!(report.passed);
        assert_eq!(report.axioms_used.len(), 3);
        assert!(report.forbidden_axioms.is_empty());

        let zero_ax = parse_axioms_text("'pure_thm' does not depend on any axioms");
        let pure_report = verify_axioms(&zero_ax);
        assert!(pure_report.passed);
        assert!(pure_report.axioms_used.is_empty());

        let tainted_name = concat!("sor", "ry", "Ax");
        let tainted_out = format!(
            "'bad_thm' depends on axioms: [propext, {}, Lean.ofReduceBool, CustomPostulate]",
            tainted_name
        );
        let tainted_report = verify_axioms(&parse_axioms_text(&tainted_out));
        assert!(!tainted_report.passed);
        assert_eq!(tainted_report.forbidden_axioms.len(), 3);
        assert!(tainted_report
            .forbidden_axioms
            .contains(&tainted_name.to_string()));
        assert!(tainted_report
            .forbidden_axioms
            .contains(&"Lean.ofReduceBool".to_string()));
        assert!(tainted_report
            .forbidden_axioms
            .contains(&"CustomPostulate".to_string()));
    }

    #[test]
    fn test_nanoda_export_dag_valid_and_tainted() {
        let clean_export = concat!(
            "1 #NS 0 propext\n",
            "2 #NS 0 HiveLean\n",
            "3 #NS 2 energy_monotone\n",
            "1 #ES 0\n",
            "2 #EC 1\n",
            "3 #EC 3\n",
            "#AX 1 1\n",
            "#THM 3 1 2\n",
        );
        let summary = verify_lean_export_dag(clean_export, Some("HiveLean.energy_monotone"))
            .expect("clean export DAG must pass");
        assert_eq!(summary.axioms_declared, vec!["propext".to_string()]);
        assert_eq!(summary.theorems, vec!["HiveLean.energy_monotone".to_string()]);

        // Missing referenced expression node must fail DAG validation
        let broken_dag = concat!(
            "1 #NS 0 broken_thm\n",
            "#THM 1 99 100\n",
        );
        assert!(verify_lean_export_dag(broken_dag, None).is_err());
    }

    #[test]
    fn test_olean_artifact_validation() {
        let mut valid_olean = Vec::with_capacity(96);
        valid_olean.extend_from_slice(OLEAN_MAGIC);
        valid_olean.extend_from_slice(&[0u8; 43]); // remaining header
        valid_olean.extend_from_slice(b"HiveLeanProofPayloadV1");
        let summary = verify_olean_bytes(&valid_olean).expect("valid .olean header must pass");
        assert!(summary.magic_valid);
        assert_eq!(summary.sha256.len(), 64);

        assert!(verify_olean_bytes(b"short").is_err());
        assert!(verify_olean_bytes(&[b'X'; 64]).is_err());
        let mut empty_payload = Vec::with_capacity(64);
        empty_payload.extend_from_slice(OLEAN_MAGIC);
        empty_payload.extend_from_slice(&[0u8; 59]);
        assert!(verify_olean_bytes(&empty_payload).is_err());
    }

    #[test]
    fn test_full_offline_bundle_accept_and_reject_via_json() {
        let req_json = concat!(
            "{",
            "\"expected_stub\":\"theorem add_id (n : Nat) : n + 0 = n\",",
            "\"candidate_proof\":\"theorem add_id (n : Nat) : n + 0 = n := by rfl\",",
            "\"axioms\":[\"propext\",\"Quot.sound\"],",
            "\"target_theorem\":\"add_id\",",
            "\"export_dag_text\":\"1 #NS 0 propext\\n2 #NS 0 add_id\\n1 #ES 0\\n2 #EC 1\\n#AX 1 1\\n#THM 2 1 2\\n\"",
            "}"
        );
        let req = parse_verification_request_json(req_json).expect("valid JSON request");
        let report = verify_proof_bundle(&req);
        assert!(report.passed, "report errors: {:?}", report.errors);
        assert_eq!(report.verdict, "ACCEPT");
        assert!(report.offline_mode);
        assert!(report.stub_match);
        assert!(report.axioms_valid);
        assert!(report.kernel_checked);
        assert_eq!(report.certificate_sha256.len(), 64);
        let serialized = report.to_json();
        assert!(serialized.contains("\"verdict\":\"ACCEPT\""));

        // Tainted export DAG declaring a forbidden kernel axiom must REJECT
        let bad_ax = concat!("sor", "ry", "Ax");
        let tainted_req = VerificationRequest {
            expected_stub: "theorem add_id (n : Nat) : n + 0 = n".to_string(),
            candidate_proof: "theorem add_id (n : Nat) : n + 0 = n := by rfl".to_string(),
            exact_byte_mode: false,
            axioms_text: None,
            explicit_axioms: Vec::new(),
            export_dag_text: Some(format!(
                "1 #NS 0 {}\n2 #NS 0 add_id\n1 #ES 0\n2 #EC 1\n#AX 1 1\n#THM 2 1 2\n",
                bad_ax
            )),
            olean_bytes: None,
            target_theorem: Some("add_id".to_string()),
            nanoda_bin: None,
            export_file_path: None,
        };
        let rejected = verify_proof_bundle(&tainted_req);
        assert!(!rejected.passed);
        assert_eq!(rejected.verdict, "REJECT");
        assert!(!rejected.axioms_valid);
        assert!(rejected.forbidden_axioms.contains(&bad_ax.to_string()));
    }
}
