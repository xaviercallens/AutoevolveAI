//! `hlaya-ast-guard`: Sub-5ms lexical/AST zero-stub scanner for Python, Rust, and Lean 4,
//! plus the `curateur-flt` modular Lean 4 theorem extractor and tactic pruner.

pub mod curateur_flt;
pub mod json;
pub mod scanner;
pub mod sha256;

#[cfg(test)]
mod tests {
    use std::time::Instant;

    use crate::curateur_flt::{extract_flt_units, prune_tactic_body, CurateurError, DEFAULT_MAX_PACKAGE_BYTES};
    use crate::scanner::{check_lean_stub_redefinition, scan_source, Language};
    use crate::sha256::sha256_hex;

    #[test]
    fn test_sha256_nist_vectors() {
        assert_eq!(
            sha256_hex(b""),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            sha256_hex(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
    }

    #[test]
    fn test_lean4_blocks_all_forbidden_tokens() {
        let lean_trap = format!(
            concat!(
                "-- {} deferred note\n",
                "/- {} nested /- inner -/ comment -/\n",
                "{} ghost : False\n",
                "@[{} fast_impl]\n",
                "@[{} \"c_fn\"]\n",
                "{} def loop (n : Nat) : Nat := loop n\n",
                "{} def rawCast (x : Nat) : Nat := x\n",
                "theorem bad1 : True := by {}\n",
                "theorem bad2 : True := by {}\n",
                "theorem bad3 : 1 + 1 = 2 := by {}\n",
            ),
            concat!("TO", "DO"),
            concat!("FIX", "ME"),
            concat!("ax", "iom"),
            concat!("implemented", "_by"),
            concat!("ex", "tern"),
            "partial",
            concat!("un", "safe"),
            concat!("sor", "ry"),
            concat!("ad", "mit"),
            concat!("native_", "decide"),
        );

        let violations = scan_source("trap.lean", Language::Lean4, &lean_trap);
        let rules: Vec<&str> = violations.iter().map(|v| v.rule).collect();
        assert!(rules.contains(&"FORBIDDEN_TODO_MARKER"), "rules={rules:?}");
        assert!(rules.contains(&"FORBIDDEN_FIXME_MARKER"), "rules={rules:?}");
        assert!(rules.contains(&"LEAN_AXIOM"), "rules={rules:?}");
        assert!(rules.contains(&"LEAN_IMPLEMENTED_BY"), "rules={rules:?}");
        assert!(rules.contains(&"LEAN_EXTERN"), "rules={rules:?}");
        assert!(rules.contains(&"LEAN_PARTIAL_DEF"), "rules={rules:?}");
        assert!(rules.contains(&"LEAN_UNSAFE"), "rules={rules:?}");
        assert!(rules.contains(&"LEAN_SORRY"), "rules={rules:?}");
        assert!(rules.contains(&"LEAN_ADMIT"), "rules={rules:?}");
        assert!(rules.contains(&"LEAN_NATIVE_DECIDE"), "rules={rules:?}");
        assert_eq!(violations.len(), 10);
    }

    #[test]
    fn test_lean4_ignores_strings_and_clean_proofs() {
        let clean_lean = format!(
            "def msg : String := \"{} {} {} {}\"\ntheorem add_zero_right (n : Nat) : n + 0 = n := by\n  rfl\n",
            concat!("sor", "ry"),
            concat!("ad", "mit"),
            concat!("ax", "iom"),
            concat!("native_", "decide"),
        );
        let violations = scan_source("clean.lean", Language::Lean4, &clean_lean);
        assert!(violations.is_empty(), "unexpected violations: {violations:?}");
    }

    #[test]
    fn test_rust_blocks_forbidden_constructs_and_ignores_strings_and_lifetimes() {
        let rust_trap = format!(
            concat!(
                "// {} remove stub\n",
                "{} \"C\" fn raw_ffi() {{}}\n",
                "fn danger() {{ {} {{}} }}\n",
                "fn stub1() {{ {}!() }}\n",
                "fn stub2() {{ {}!(\"pending\") }}\n",
            ),
            concat!("TO", "DO"),
            concat!("ex", "tern"),
            concat!("un", "safe"),
            concat!("un", "implemented"),
            concat!("to", "do"),
        );
        let violations = scan_source("trap.rs", Language::Rust, &rust_trap);
        let rules: Vec<&str> = violations.iter().map(|v| v.rule).collect();
        assert!(rules.contains(&"FORBIDDEN_TODO_MARKER"), "rules={rules:?}");
        assert!(rules.contains(&"RUST_EXTERN"), "rules={rules:?}");
        assert!(rules.contains(&"RUST_UNSAFE"), "rules={rules:?}");
        assert!(rules.contains(&"RUST_UNIMPLEMENTED_MACRO"), "rules={rules:?}");
        assert!(rules.contains(&"RUST_TODO_MACRO"), "rules={rules:?}");
        assert_eq!(violations.len(), 5);

        let clean_rust = format!(
            "fn borrow<'a>(s: &'a str) -> &'a str {{\n    let _msg = r#\"{} {} {}!()\"#;\n    let _c = 'x';\n    s\n}}\n",
            concat!("un", "safe"),
            concat!("ex", "tern"),
            concat!("to", "do"),
        );
        let clean_v = scan_source("clean.rs", Language::Rust, &clean_rust);
        assert!(clean_v.is_empty(), "unexpected violations: {clean_v:?}");
    }

    #[test]
    fn test_python_blocks_bare_pass_and_not_implemented_error() {
        let py_trap = format!(
            concat!(
                "# {} fill this in\n",
                "def stub_with_doc(x: int) -> int:\n",
                "    \"\"\"Docstring only.\"\"\"\n",
                "    {}\n\n",
                "def inline_stub(x: int) -> None: {}\n\n",
                "def broken() -> None:\n",
                "    raise {}(\"missing\")\n",
            ),
            concat!("TO", "DO"),
            concat!("pa", "ss"),
            concat!("pa", "ss"),
            concat!("NotImplemented", "Error"),
        );
        let violations = scan_source("trap.py", Language::Python, &py_trap);
        let rules: Vec<&str> = violations.iter().map(|v| v.rule).collect();
        assert!(rules.contains(&"FORBIDDEN_TODO_MARKER"), "rules={rules:?}");
        assert_eq!(
            rules.iter().filter(|&&r| r == "PYTHON_BARE_PASS").count(),
            2,
            "rules={rules:?}"
        );
        assert!(rules.contains(&"PYTHON_NOT_IMPLEMENTED_ERROR"), "rules={rules:?}");

        let clean_py = concat!(
            "def compute(\n",
            "    value: int,\n",
            "    bypass: bool = False,\n",
            ") -> int:\n",
            "    \"\"\"Valid docstring mentioning keyword in prose.\"\"\"\n",
            "    label = \"not a stub\"\n",
            "    return value + (1 if bypass else 0) + len(label)\n",
        );
        let clean_v = scan_source("clean.py", Language::Python, clean_py);
        assert!(clean_v.is_empty(), "unexpected violations: {clean_v:?}");
    }

    #[test]
    fn test_scanner_completes_under_5ms_budget() {
        let mut big_lean = String::with_capacity(16_384);
        for i in 0..120 {
            big_lean.push_str(&format!(
                "theorem lem_{i} (a b : Nat) (h : a = b) : b = a := by\n  rw [h]\n\n"
            ));
        }
        let mut big_py = String::with_capacity(16_384);
        for i in 0..120 {
            big_py.push_str(&format!(
                "def fn_{i}(x: int, y: int) -> int:\n    return (x * {i}) + y\n\n"
            ));
        }
        let mut big_rs = String::with_capacity(16_384);
        for i in 0..120 {
            big_rs.push_str(&format!(
                "pub fn kernel_{i}(x: u64) -> u64 {{ x.wrapping_mul({i} + 1) }}\n"
            ));
        }

        let start = Instant::now();
        assert!(scan_source("bench.lean", Language::Lean4, &big_lean).is_empty());
        assert!(scan_source("bench.py", Language::Python, &big_py).is_empty());
        assert!(scan_source("bench.rs", Language::Rust, &big_rs).is_empty());
        let elapsed_ms = start.elapsed().as_secs_f64() * 1000.0;
        assert!(
            elapsed_ms < 5.0,
            "scanner exceeded 5 ms budget: {:.3} ms",
            elapsed_ms
        );
    }

    #[test]
    fn test_curateur_flt_decouples_and_prunes_rw_and_have() {
        let lean_module = concat!(
            "def energyNorm (x : Nat) : Nat := x + 0\n\n",
            "lemma helper_zero (n : Nat) : n + 0 = n := by\n",
            "  rfl\n\n",
            "/-- Proves energy invariance using helper_zero after pruning degenerate steps. -/\n",
            "theorem energy_invariant (n : Nat) (h : n = n) : energyNorm n = n := by\n",
            "  have unused_leaf : n = n := h\n",
            "  have unused_chain : n = n := unused_leaf\n",
            "  rw [h]\n",
            "  rw [← h]\n",
            "  rw [energyNorm]\n",
            "  rw [energyNorm]\n",
            "  exact helper_zero n\n",
        );

        let units = extract_flt_units(lean_module, DEFAULT_MAX_PACKAGE_BYTES)
            .expect("clean FLT module must extract");
        assert_eq!(units.len(), 2);

        let main_unit = units
            .iter()
            .find(|u| u.name == "energy_invariant")
            .expect("energy_invariant extracted");

        assert!(main_unit
            .interface_header
            .starts_with("theorem energy_invariant"));
        assert_eq!(
            main_unit.natural_language_intent,
            "Proves energy invariance using helper_zero after pruning degenerate steps."
        );
        assert_eq!(main_unit.dependency_signatures.len(), 2);
        assert!(main_unit
            .dependency_signatures
            .iter()
            .any(|s| s.contains("def energyNorm")));
        assert!(main_unit
            .dependency_signatures
            .iter()
            .any(|s| s.contains("lemma helper_zero")));
        assert!(main_unit.pruned_have_count >= 2);
        assert!(main_unit.pruned_rw_count >= 3);
        assert!(!main_unit.tactic_body.contains("unused_leaf"));
        assert!(!main_unit.tactic_body.contains("unused_chain"));
        assert!(main_unit.tactic_body.contains("rw [energyNorm]"));
        assert!(main_unit.tactic_body.contains("exact helper_zero n"));
        assert!(main_unit.packaged_bytes <= DEFAULT_MAX_PACKAGE_BYTES);
        assert_eq!(main_unit.sha256_interface.len(), 64);
    }

    #[test]
    fn test_curateur_flt_enforces_8192_byte_limit_and_zero_stubs() {
        let padding = "x".repeat(9000);
        let huge = format!(
            "theorem huge_thm (a : Nat) : a = a := by\n  -- {padding}\n  rfl\n"
        );
        let err = extract_flt_units(&huge, DEFAULT_MAX_PACKAGE_BYTES)
            .expect_err("unit exceeding 8192 bytes must be rejected");
        assert!(matches!(err, CurateurError::ExceedsMaxBytes { .. }));

        let stubbed = format!(
            "theorem bad_thm : True := by\n  {}\n",
            concat!("sor", "ry")
        );
        let stub_err = extract_flt_units(&stubbed, DEFAULT_MAX_PACKAGE_BYTES)
            .expect_err("stubbed unit must be rejected");
        assert!(matches!(stub_err, CurateurError::StubViolation { .. }));
    }

    #[test]
    fn test_prune_tactic_body_preserves_live_have() {
        let body = concat!(
            "by\n",
            "  have h_live : a = b := h1\n",
            "  have h_dead : b = b := rfl\n",
            "  rw [h_live, ← h_live, h_live]\n",
            "  exact h_live\n",
        );
        let res = prune_tactic_body(body);
        assert_eq!(res.pruned_have_count, 1);
        assert_eq!(res.pruned_rw_count, 2);
        assert!(res.pruned_body.contains("have h_live"));
        assert!(!res.pruned_body.contains("have h_dead"));
        assert!(res.pruned_body.contains("rw [h_live]"));
    }

    #[test]
    fn test_lean_stub_type_redefinition_blocked() {
        let stub = "structure PhysicalFields where\n  velocity : Nat\n";
        let proof = "structure PhysicalFields where\n  velocity : Int\n";
        let violations = check_lean_stub_redefinition("proof.lean", stub, proof);
        assert_eq!(violations.len(), 1);
        assert_eq!(violations[0].rule, "LEAN_STUB_TYPE_REDEFINITION");
    }
}
