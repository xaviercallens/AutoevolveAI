//! CLI entrypoint for `hlaya-ast-guard` (`scan` and `curateur-flt`).

use std::env;
use std::fs;
use std::io::{self, Read};
use std::path::Path;
use std::process::ExitCode;
use std::time::Instant;

use hlaya_ast_guard::curateur_flt::{extract_flt_units, DEFAULT_MAX_PACKAGE_BYTES};
use hlaya_ast_guard::scanner::{
    check_lean_stub_redefinition, scan_paths, scan_source, Language, ScanReport,
};

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() {
        print_usage();
        return ExitCode::from(2);
    }

    match args[0].as_str() {
        "scan" => cmd_scan(&args[1..]),
        "curateur-flt" => cmd_curateur_flt(&args[1..]),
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
    eprintln!(
        concat!(
            "hlaya-ast-guard — sub-5ms anti-stub AST scanner & curateur-flt extractor\n",
            "Usage:\n",
            "  hlaya-ast-guard scan [--lang python|rust|lean] [--json] [--stdin] [--interface-stub <path>] <path>...\n",
            "  hlaya-ast-guard curateur-flt [--max-bytes 8192] [--out <jsonl>] <lean-file-or-dir>...\n",
        )
    );
}

fn cmd_scan(args: &[String]) -> ExitCode {
    let mut forced_lang: Option<Language> = None;
    let mut json_mode = false;
    let mut stdin_mode = false;
    let mut interface_stub_path: Option<String> = None;
    let mut paths: Vec<String> = Vec::new();

    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--lang" => {
                i += 1;
                if i >= args.len() {
                    eprintln!("error: --lang requires an argument");
                    return ExitCode::from(2);
                }
                match Language::from_name(&args[i]) {
                    Some(l) => forced_lang = Some(l),
                    None => {
                        eprintln!("error: unsupported language `{}`", args[i]);
                        return ExitCode::from(2);
                    }
                }
            }
            "--json" => json_mode = true,
            "--stdin" => stdin_mode = true,
            "--interface-stub" => {
                i += 1;
                if i >= args.len() {
                    eprintln!("error: --interface-stub requires a file path");
                    return ExitCode::from(2);
                }
                interface_stub_path = Some(args[i].clone());
            }
            other => paths.push(other.to_string()),
        }
        i += 1;
    }

    let report = if stdin_mode {
        let Some(lang) = forced_lang else {
            eprintln!("error: --stdin requires --lang python|rust|lean");
            return ExitCode::from(2);
        };
        let mut buf = String::new();
        if let Err(e) = io::stdin().read_to_string(&mut buf) {
            eprintln!("error: failed to read stdin: {}", e);
            return ExitCode::from(2);
        }
        let start = Instant::now();
        let mut violations = scan_source("<stdin>", lang, &buf);
        if let Some(stub_path) = &interface_stub_path {
            if lang == Language::Lean4 {
                match fs::read_to_string(stub_path) {
                    Ok(stub_src) => {
                        violations.extend(check_lean_stub_redefinition("<stdin>", &stub_src, &buf));
                    }
                    Err(e) => {
                        eprintln!("error: failed to read interface stub {}: {}", stub_path, e);
                        return ExitCode::from(2);
                    }
                }
            }
        }
        ScanReport {
            files_scanned: 1,
            elapsed_us: start.elapsed().as_micros() as u64,
            violations,
        }
    } else {
        if paths.is_empty() {
            eprintln!("error: scan requires at least one file/directory path or --stdin");
            return ExitCode::from(2);
        }
        match scan_paths(&paths, forced_lang) {
            Ok(mut rep) => {
                if let Some(stub_path) = &interface_stub_path {
                    match fs::read_to_string(stub_path) {
                        Ok(stub_src) => {
                            for p in &paths {
                                let path_obj = Path::new(p);
                                if path_obj.is_file()
                                    && Language::from_extension(path_obj) == Some(Language::Lean4)
                                {
                                    if let Ok(proof_src) = fs::read_to_string(path_obj) {
                                        rep.violations.extend(check_lean_stub_redefinition(
                                            p, &stub_src, &proof_src,
                                        ));
                                    }
                                }
                            }
                        }
                        Err(e) => {
                            eprintln!("error: failed to read interface stub {}: {}", stub_path, e);
                            return ExitCode::from(2);
                        }
                    }
                }
                rep
            }
            Err(e) => {
                eprintln!("error: {}", e);
                return ExitCode::from(2);
            }
        }
    };

    if json_mode {
        println!("{}", report.to_json());
    } else if report.passed() {
        println!(
            "PASS: {} file(s) scanned in {:.3} ms with 0 violations",
            report.files_scanned,
            report.elapsed_ms()
        );
    } else {
        eprintln!(
            "FAIL: {} violation(s) across {} file(s) in {:.3} ms",
            report.violations.len(),
            report.files_scanned,
            report.elapsed_ms()
        );
        for v in &report.violations {
            eprintln!(
                "  {}:{}:{} [{}] {} ({})",
                v.path, v.line, v.column, v.rule, v.message, v.token
            );
        }
    }

    if report.passed() {
        ExitCode::SUCCESS
    } else {
        ExitCode::from(1)
    }
}

fn cmd_curateur_flt(args: &[String]) -> ExitCode {
    let mut max_bytes = DEFAULT_MAX_PACKAGE_BYTES;
    let mut out_path: Option<String> = None;
    let mut inputs: Vec<String> = Vec::new();

    let mut i = 0usize;
    while i < args.len() {
        match args[i].as_str() {
            "--max-bytes" => {
                i += 1;
                if i >= args.len() {
                    eprintln!("error: --max-bytes requires an integer");
                    return ExitCode::from(2);
                }
                match args[i].parse::<usize>() {
                    Ok(v) if v > 0 => max_bytes = v,
                    _ => {
                        eprintln!("error: invalid --max-bytes value `{}`", args[i]);
                        return ExitCode::from(2);
                    }
                }
            }
            "--out" => {
                i += 1;
                if i >= args.len() {
                    eprintln!("error: --out requires a file path");
                    return ExitCode::from(2);
                }
                out_path = Some(args[i].clone());
            }
            other => inputs.push(other.to_string()),
        }
        i += 1;
    }

    if inputs.is_empty() {
        eprintln!("error: curateur-flt requires at least one Lean file or directory");
        return ExitCode::from(2);
    }

    let mut lean_files = Vec::new();
    for raw in &inputs {
        let p = Path::new(raw);
        if p.is_file() {
            lean_files.push(p.to_path_buf());
        } else if p.is_dir() {
            if let Err(e) = collect_lean_files(p, &mut lean_files) {
                eprintln!("error: {}", e);
                return ExitCode::from(2);
            }
        } else {
            eprintln!("error: path does not exist: {}", raw);
            return ExitCode::from(2);
        }
    }

    let mut jsonl_lines = Vec::new();
    for file in lean_files {
        let src = match fs::read_to_string(&file) {
            Ok(s) => s,
            Err(e) => {
                eprintln!("error: failed to read {}: {}", file.display(), e);
                return ExitCode::from(2);
            }
        };
        match extract_flt_units(&src, max_bytes) {
            Ok(units) => {
                for u in units {
                    jsonl_lines.push(u.to_json());
                }
            }
            Err(e) => {
                eprintln!("error in {}: {}", file.display(), e);
                return ExitCode::from(1);
            }
        }
    }

    let output = jsonl_lines.join("\n");
    if let Some(dest) = out_path {
        if let Err(e) = fs::write(&dest, format!("{}\n", output)) {
            eprintln!("error: failed to write {}: {}", dest, e);
            return ExitCode::from(2);
        }
    } else if !output.is_empty() {
        println!("{}", output);
    }

    ExitCode::SUCCESS
}

fn collect_lean_files(dir: &Path, out: &mut Vec<std::path::PathBuf>) -> Result<(), String> {
    let mut entries: Vec<_> = fs::read_dir(dir)
        .map_err(|e| format!("failed to list {}: {}", dir.display(), e))?
        .collect::<Result<Vec<_>, _>>()
        .map_err(|e| format!("entry error in {}: {}", dir.display(), e))?;
    entries.sort_by_key(|e| e.path());
    for entry in entries {
        let p = entry.path();
        if p.is_dir() {
            collect_lean_files(&p, out)?;
        } else if p.extension().and_then(|e| e.to_str()) == Some("lean") {
            out.push(p);
        }
    }
    Ok(())
}
