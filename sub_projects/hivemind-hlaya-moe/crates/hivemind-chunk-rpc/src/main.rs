//! CLI entrypoint for `hivemind-chunk-rpc` (`benchmark`).

use std::env;
use std::process::ExitCode;

use hivemind_chunk_rpc::packet::{
    HiveChunkPacket, TargetPool, WanReductionReport, FLAG_DUAL_BOUNDARY_SELECTED,
};
use hivemind_chunk_rpc::quant::measure_quantization_error;

fn main() -> ExitCode {
    let args: Vec<String> = env::args().skip(1).collect();
    if args.is_empty() || matches!(args[0].as_str(), "--help" | "-h" | "help") {
        print_usage();
        return if args.is_empty() {
            ExitCode::from(2)
        } else {
            ExitCode::SUCCESS
        };
    }

    match args[0].as_str() {
        "benchmark" => cmd_benchmark(&args[1..]),
        other => {
            eprintln!("error: unknown subcommand `{}`", other);
            print_usage();
            ExitCode::from(2)
        }
    }
}

fn print_usage() {
    eprintln!(concat!(
        "hivemind-chunk-rpc — FP8 (E4M3) + FP16 P_k HiveChunkPacket WAN codec\n",
        "Usage:\n",
        "  hivemind-chunk-rpc benchmark [--bytes 8192] [--chunks 1130] [--dim 3584] [--lean-tokens 4096] [--json]\n",
    ));
}

fn cmd_benchmark(args: &[String]) -> ExitCode {
    let mut original_bytes = 8192u32;
    let mut num_chunks = 1130usize;
    let mut dim = 3584usize;
    let mut lean_tokens = 4096usize;
    let mut json_mode = false;

    let mut i = 0;
    while i < args.len() {
        match args[i].as_str() {
            "--bytes" => {
                i += 1;
                if let Some(v) = args.get(i).and_then(|s| s.parse::<u32>().ok()) {
                    original_bytes = v;
                } else {
                    eprintln!("error: invalid --bytes");
                    return ExitCode::from(2);
                }
            }
            "--chunks" => {
                i += 1;
                if let Some(v) = args.get(i).and_then(|s| s.parse::<usize>().ok()) {
                    num_chunks = v;
                } else {
                    eprintln!("error: invalid --chunks");
                    return ExitCode::from(2);
                }
            }
            "--dim" => {
                i += 1;
                if let Some(v) = args.get(i).and_then(|s| s.parse::<usize>().ok()) {
                    dim = v;
                } else {
                    eprintln!("error: invalid --dim");
                    return ExitCode::from(2);
                }
            }
            "--lean-tokens" => {
                i += 1;
                if let Some(v) = args.get(i).and_then(|s| s.parse::<usize>().ok()) {
                    lean_tokens = v;
                } else {
                    eprintln!("error: invalid --lean-tokens");
                    return ExitCode::from(2);
                }
            }
            "--json" => json_mode = true,
            other => {
                eprintln!("error: unknown flag `{}`", other);
                return ExitCode::from(2);
            }
        }
        i += 1;
    }

    let mut chunks = Vec::with_capacity(num_chunks);
    let mut p_k = Vec::with_capacity(num_chunks);
    let mut positions = Vec::with_capacity(num_chunks);
    let stride = (original_bytes as usize / num_chunks.max(1)).max(1);

    for k in 0..num_chunks {
        let mut x = (k as u64 + 1) ^ 0x9e37_79b9_7f4a_7c15;
        let mut v = Vec::with_capacity(dim);
        for _ in 0..dim {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            let u = ((x & 0x00FF_FFFF) as f32) / (0x0100_0000 as f32);
            v.push((u * 2.0 - 1.0) * 3.0);
        }
        chunks.push(v);
        p_k.push(if k == 0 { 1.0 } else { 0.8 });
        positions.push(((k * stride).min(original_bytes.saturating_sub(1) as usize)) as u16);
    }

    let pkt = match HiveChunkPacket::from_f32_chunks(
        1,
        1,
        original_bytes,
        2,
        TargetPool::PoolB,
        FLAG_DUAL_BOUNDARY_SELECTED,
        positions,
        &p_k,
        &chunks,
    ) {
        Ok(p) => p,
        Err(e) => {
            eprintln!("error: {}", e);
            return ExitCode::from(1);
        }
    };

    let wire = pkt.encode();
    let decoded = match HiveChunkPacket::decode(&wire) {
        Ok(d) => d,
        Err(e) => {
            eprintln!("error: {}", e);
            return ExitCode::from(1);
        }
    };

    let recon = decoded.dequantize_chunks();
    let stats = measure_quantization_error(&chunks[0], &recon[0], decoded.chunk_scales_f32[0]);
    let token_fp32 = ((original_bytes as usize) / 3).max(1);
    let wan = WanReductionReport::compute(&decoded, lean_tokens, token_fp32);

    if json_mode {
        println!(
            "{{\"wan\":{},\"sample_chunk_nrmse\":{:.6},\"sample_chunk_max_rel_error\":{:.6},\"sample_chunk_cosine\":{:.6},\"sha256_verified\":true}}",
            wan.to_json(),
            stats.nrmse,
            stats.max_rel_error_normal,
            stats.cosine_similarity
        );
    } else {
        println!(
            "OK: wire={} B | token_fp16={} B (-{:.2}%) | token_fp32={} B (-{:.2}%) | NRMSE={:.4} | cos={:.6}",
            wan.packet_bytes,
            wan.token_level_fp16_bytes,
            wan.reduction_vs_token_fp16_pct,
            wan.token_level_fp32_bytes,
            wan.reduction_vs_token_fp32_pct,
            stats.nrmse,
            stats.cosine_similarity,
        );
    }

    ExitCode::SUCCESS
}
