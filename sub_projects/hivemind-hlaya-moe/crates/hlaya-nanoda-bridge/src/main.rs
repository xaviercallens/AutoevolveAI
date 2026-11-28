//! CLI entrypoint for `hlaya-nanoda-bridge` (`compare-stub`, `check-axioms`, `verify`, `verify-json`).

use std::env;
use std::fs;
use std::io::{self, Read};
use std::process::ExitCode;

use hlaya_nanoda_bridge::axioms::{parse_axioms_text, verify_axioms};
use hlaya_nanoda_bridge::comparator::compare_interface_stubs;
use hlaya_nanoda_bridge::nanoda::{
    parse_verification_request_json, verify_proof_bundle, VerificationRequest,
};

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() {
        print_usage();
        return ExitCode::from(2);
    }

    match args[0].as_str() {
        "compare-stub" => cmd_compare_stub(&args[1..]),
        "check-axioms" => cmd_check_axioms(&args[1..]),
        "verify" => cmd_verify(&args[1..]),
        "verify-json" => cmd_verify_json(),
        "--help" | "-h" | "help" => {
            print_usage();
            ExitCode::SUCCESS
        }
        other => {
            eprintln!("error: unknown subcommand `{}`", other);
            print_usage();
            ExitCode::from(2)
        }
    }
}

fn print_usage() {
    eprintln!(concat!(
        "hlaya-nanoda-bridge — offline InterfaceStub SHA-256 comparator & nanoda verifier\n",
        "Usage:\n",
        "  hlaya-nanoda-bridge compare-stub --expected <file> --candidate <file> [--exact] [--json]\n",
        "  hlaya-nanoda-bridge check-axioms [--input <file> | --axioms <csv>] [--json]\n",
        "  hlaya-nanoda-bridge verify --expected-stub <file> --candidate <file> [--export <file>] [--olean <file>] [--axioms-file <file>] [--axioms <csv>] [--target <name>] [--nanoda-bin <path>] [--exact] [--json]\n",
        "  hlaya-nanoda-bridge verify-json   (reads JSON request from stdin, writes JSON receipt to stdout)\n",
    ));
}

fn cmd_compare_stub(args: &[String]) -> ExitCode {
    let mut expected_path: Option<String> = None;
    let mut candidate_path: Option<String> = None;
    let mut exact = false;
    let mut json_mode = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--expected" => {
                i += 1;
                expected_path = args.get(i).cloned();
            }
            "--candidate" => {
                i += 1;
                candidate_path = args.get(i).cloned();
            }
            "--exact" => exact = true,
            "--json" => json_mode = true,
            other => {
                eprintln!("error: unknown flag `{}`", other);
                return ExitCode::from(2);
            }
        }
        i += 1;
    }

    let (Some(exp_p), Some(cand_p)) = (expected_path, candidate_path) else {
        eprintln!("error: compare-stub requires --expected and --candidate");
        return ExitCode::from(2);
    };

    let exp = match fs::read_to_string(&exp_p) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: failed to read {}: {}", exp_p, e);
            return ExitCode::from(2);
        }
    };
    let cand = match fs::read_to_string(&cand_p) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: failed to read {}: {}", cand_p, e);
            return ExitCode::from(2);
        }
    };

    let receipt = compare_interface_stubs(&exp, &cand, exact);
    if json_mode {
        println!("{}", receipt.to_json());
    } else if receipt.matched {
        println!("MATCH: sha256={}", receipt.expected_sha256);
    } else {
        eprintln!(
            "MISMATCH: {}",
            receipt
                .mismatch_reason
                .as_deref()
                .unwrap_or("InterfaceStub differs")
        );
    }

    if receipt.matched {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

fn cmd_check_axioms(args: &[String]) -> ExitCode {
    let mut input_path: Option<String> = None;
    let mut csv: Option<String> = None;
    let mut json_mode = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--input" => {
                i += 1;
                input_path = args.get(i).cloned();
            }
            "--axioms" => {
                i += 1;
                csv = args.get(i).cloned();
            }
            "--json" => json_mode = true,
            other => {
                eprintln!("error: unknown flag `{}`", other);
                return ExitCode::from(2);
            }
        }
        i += 1;
    }

    let raw = if let Some(p) = input_path {
        match fs::read_to_string(&p) {
            Ok(s) => s,
            Err(e) => {
                eprintln!("error: failed to read {}: {}", p, e);
                return ExitCode::from(2);
            }
        }
    } else if let Some(s) = csv {
        s
    } else {
        let mut buf = String::new();
        if let Err(e) = io::stdin().read_to_string(&mut buf) {
            eprintln!("error: failed to read stdin: {}", e);
            return ExitCode::from(2);
        }
        buf
    };

    let axioms = parse_axioms_text(&raw);
    let report = verify_axioms(&axioms);
    if json_mode {
        println!("{}", report.to_json());
    } else if report.passed {
        println!("PASS: axioms={:?}", report.axioms_used);
    } else {
        eprintln!("FAIL: forbidden axioms={:?}", report.forbidden_axioms);
    }

    if report.passed {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

fn cmd_verify(args: &[String]) -> ExitCode {
    let mut expected_path: Option<String> = None;
    let mut candidate_path: Option<String> = None;
    let mut export_path: Option<String> = None;
    let mut olean_path: Option<String> = None;
    let mut axioms_file: Option<String> = None;
    let mut axioms_csv: Option<String> = None;
    let mut target_theorem: Option<String> = None;
    let mut nanoda_bin: Option<String> = env::var("HLAYA_NANODA_BIN").ok();
    let mut exact = false;
    let mut json_mode = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--expected-stub" => {
                i += 1;
                expected_path = args.get(i).cloned();
            }
            "--candidate" => {
                i += 1;
                candidate_path = args.get(i).cloned();
            }
            "--export" => {
                i += 1;
                export_path = args.get(i).cloned();
            }
            "--olean" => {
                i += 1;
                olean_path = args.get(i).cloned();
            }
            "--axioms-file" => {
                i += 1;
                axioms_file = args.get(i).cloned();
            }
            "--axioms" => {
                i += 1;
                axioms_csv = args.get(i).cloned();
            }
            "--target" => {
                i += 1;
                target_theorem = args.get(i).cloned();
            }
            "--nanoda-bin" => {
                i += 1;
                nanoda_bin = args.get(i).cloned();
            }
            "--exact" => exact = true,
            "--json" => json_mode = true,
            other => {
                eprintln!("error: unknown flag `{}`", other);
                return ExitCode::from(2);
            }
        }
        i += 1;
    }

    let (Some(exp_p), Some(cand_p)) = (expected_path, candidate_path) else {
        eprintln!("error: verify requires --expected-stub and --candidate");
        return ExitCode::from(2);
    };

    let expected_stub = match fs::read_to_string(&exp_p) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: failed to read {}: {}", exp_p, e);
            return ExitCode::from(2);
        }
    };
    let candidate_proof = match fs::read_to_string(&cand_p) {
        Ok(s) => s,
        Err(e) => {
            eprintln!("error: failed to read {}: {}", cand_p, e);
            return ExitCode::from(2);
        }
    };
    let export_dag_text = match &export_path {
        Some(p) => match fs::read_to_string(p) {
            Ok(s) => Some(s),
            Err(e) => {
                eprintln!("error: failed to read {}: {}", p, e);
                return ExitCode::from(2);
            }
        },
        None => None,
    };
    let olean_bytes = match &olean_path {
        Some(p) => match fs::read(p) {
            Ok(b) => Some(b),
            Err(e) => {
                eprintln!("error: failed to read {}: {}", p, e);
                return ExitCode::from(2);
            }
        },
        None => None,
    };
    let axioms_text = match &axioms_file {
        Some(p) => match fs::read_to_string(p) {
            Ok(s) => Some(s),
            Err(e) => {
                eprintln!("error: failed to read {}: {}", p, e);
                return ExitCode::from(2);
            }
        },
        None => None,
    };
    let explicit_axioms = axioms_csv
        .as_deref()
        .map(parse_axioms_text)
        .unwrap_or_default();

    let req = VerificationRequest {
        expected_stub,
        candidate_proof,
        exact_byte_mode: exact,
        axioms_text,
        explicit_axioms,
        export_dag_text,
        olean_bytes,
        target_theorem,
        nanoda_bin,
        export_file_path: export_path,
    };

    let report = verify_proof_bundle(&req);
    if json_mode {
        println!("{}", report.to_json());
    } else if report.passed {
        println!(
            "ACCEPT ({}): stub={} cert={}",
            report.engine, report.interface_stub_sha256, report.certificate_sha256
        );
    } else {
        eprintln!("REJECT ({}): {:?}", report.engine, report.errors);
    }

    if report.passed {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

fn cmd_verify_json() -> ExitCode {
    let mut buf = String::new();
    if let Err(e) = io::stdin().read_to_string(&mut buf) {
        eprintln!("error: failed to read stdin: {}", e);
        return ExitCode::from(2);
    }
    let req = match parse_verification_request_json(&buf) {
        Ok(r) => r,
        Err(e) => {
            eprintln!("error: invalid JSON request: {}", e);
            return ExitCode::from(2);
        }
    };
    let report = verify_proof_bundle(&req);
    println!("{}", report.to_json());
    if report.passed {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}
