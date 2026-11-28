//! `hivemind-chunk-rpc`: Binary `HiveChunkPacket` codec with OCP FP8 (E4M3FN) activation
//! quantization, IEEE 754 FP16 `P_k` routing probabilities, and SHA-256 packet integrity.

pub mod packet;
pub mod quant;
pub mod sha256;

#[cfg(test)]
mod tests {
    use crate::packet::{
        HiveChunkPacket, PacketError, TargetPool, WanReductionReport,
        FLAG_DUAL_BOUNDARY_SELECTED,
    };
    use crate::quant::{
        dequantize_vector_fp8, f32_to_fp16, f32_to_fp8_e4m3, fp16_to_f32, fp8_e4m3_to_f32,
        measure_quantization_error, quantize_vector_fp8, FP8_E4M3_MAX_FINITE,
        FP8_E4M3_MAX_NORMAL_REL_ERR,
    };

    fn deterministic_chunk_vector(seed: u64, dim: usize) -> Vec<f32> {
        let mut x = seed ^ 0x9e37_79b9_7f4a_7c15;
        let mut out = Vec::with_capacity(dim);
        for _ in 0..dim {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            // Map to [-3.5, 3.5] resembling RMSNorm-balanced latent macro-chunk activations.
            let u = ((x & 0x00FF_FFFF) as f32) / (0x0100_0000 as f32);
            out.push((u * 2.0 - 1.0) * 3.5);
        }
        out
    }

    #[test]
    fn test_fp8_e4m3_exhaustive_finite_roundtrip_and_saturation() {
        for byte in 0u8..=255u8 {
            let exp = (byte >> 3) & 0x0F;
            let mant = byte & 0x07;
            if exp == 15 && mant == 7 {
                assert!(fp8_e4m3_to_f32(byte).is_nan());
                continue;
            }
            let val = fp8_e4m3_to_f32(byte);
            let reencoded = f32_to_fp8_e4m3(val);
            assert_eq!(
                reencoded, byte,
                "E4M3 code 0x{:02x} (val={}) failed exact roundtrip -> 0x{:02x}",
                byte, val, reencoded
            );
        }
        assert_eq!(fp8_e4m3_to_f32(0x7E), FP8_E4M3_MAX_FINITE);
        assert_eq!(f32_to_fp8_e4m3(1000.0), 0x7E);
        assert_eq!(f32_to_fp8_e4m3(-1000.0), 0xFE);
    }

    #[test]
    fn test_fp16_pk_probability_precision_bound() {
        let mut max_err = 0.0f32;
        for step in 0..=1000 {
            let p = (step as f32) / 1000.0;
            let h = f32_to_fp16(p);
            let dec = fp16_to_f32(h);
            let err = (p - dec).abs();
            if err > max_err {
                max_err = err;
            }
            assert!(
                (0.0..=1.0).contains(&dec),
                "decoded P_k={} out of [0,1]",
                dec
            );
        }
        assert!(
            max_err <= 5e-4,
            "FP16 P_k max abs error {:.6} exceeded 5e-4 bound",
            max_err
        );
    }

    #[test]
    fn test_fp8_vector_bounded_quantization_error() {
        let vec = deterministic_chunk_vector(42, 3584);
        let (scale, q) = quantize_vector_fp8(&vec);
        let recon = dequantize_vector_fp8(scale, &q);
        let stats = measure_quantization_error(&vec, &recon, scale);

        assert!(
            stats.max_rel_error_normal <= FP8_E4M3_MAX_NORMAL_REL_ERR + 1e-6,
            "max normal relative error {:.6} exceeded E4M3 2^-4 bound",
            stats.max_rel_error_normal
        );
        assert!(
            stats.nrmse < 0.04,
            "normalized RMSE {:.6} exceeded 4% bound",
            stats.nrmse
        );
        assert!(
            stats.cosine_similarity > 0.999,
            "cosine similarity {:.6} too low",
            stats.cosine_similarity
        );
    }

    #[test]
    fn test_hive_chunk_packet_roundtrip_and_sha256_tamper_detection() {
        let chunks = vec![
            deterministic_chunk_vector(1, 128),
            deterministic_chunk_vector(2, 128),
            deterministic_chunk_vector(3, 128),
        ];
        let p_k = vec![1.0, 0.875, 0.5625];
        let positions = vec![0u16, 7, 15];

        let pkt = HiveChunkPacket::from_f32_chunks(
            0xCAFE_BABE_0000_0001,
            7,
            24,
            2,
            TargetPool::PoolB,
            FLAG_DUAL_BOUNDARY_SELECTED,
            positions.clone(),
            &p_k,
            &chunks,
        )
        .expect("packet creation succeeds");

        let wire = pkt.encode();
        let decoded = HiveChunkPacket::decode(&wire).expect("valid packet decodes cleanly");
        assert_eq!(decoded.session_id, 0xCAFE_BABE_0000_0001);
        assert_eq!(decoded.sequence_id, 7);
        assert_eq!(decoded.target_pool, TargetPool::PoolB);
        assert_eq!(decoded.boundary_positions, positions);
        assert_eq!(decoded.num_chunks(), 3);
        assert_eq!(decoded.chunk_dim, 128);

        let dec_pk = decoded.dequantize_p_k();
        for (a, b) in p_k.iter().zip(dec_pk.iter()) {
            assert!((a - b).abs() <= 5e-4);
        }

        let dec_chunks = decoded.dequantize_chunks();
        for (idx, (orig, rec)) in chunks.iter().zip(dec_chunks.iter()).enumerate() {
            let stats = measure_quantization_error(orig, rec, decoded.chunk_scales_f32[idx]);
            assert!(stats.nrmse < 0.04);
        }

        // Flip 1 bit in payload -> SHA-256 integrity MUST reject
        let mut tampered_payload = wire.clone();
        tampered_payload[40] ^= 0x01;
        assert!(matches!(
            HiveChunkPacket::decode(&tampered_payload),
            Err(PacketError::IntegrityMismatch { .. })
        ));

        // Flip 1 bit in header -> SHA-256 integrity MUST reject
        let mut tampered_header = wire.clone();
        tampered_header[7] ^= 0x01;
        assert!(matches!(
            HiveChunkPacket::decode(&tampered_header),
            Err(PacketError::IntegrityMismatch { .. })
        ));
    }

    #[test]
    fn test_wan_byte_reduction_exceeds_80_percent_at_spec_scale() {
        // Spec §3.1 & §4.3: L^0 = 8192 bytes, K = 1130 macro-chunks (~7.25x compression), D^2 = 3584.
        let original_byte_len = 8192u32;
        let num_chunks = 1130usize;
        let chunk_dim = 3584usize;

        let mut chunks = Vec::with_capacity(num_chunks);
        let mut p_k = Vec::with_capacity(num_chunks);
        let mut positions = Vec::with_capacity(num_chunks);
        for k in 0..num_chunks {
            chunks.push(deterministic_chunk_vector((k as u64) + 100, chunk_dim));
            p_k.push(if k == 0 { 1.0 } else { 0.72 + 0.2 * ((k % 5) as f32) / 5.0 });
            positions.push(((k * 7) as u16).min(8191));
        }

        let pkt = HiveChunkPacket::from_f32_chunks(
            1,
            1,
            original_byte_len,
            2,
            TargetPool::PoolB,
            FLAG_DUAL_BOUNDARY_SELECTED,
            positions,
            &p_k,
            &chunks,
        )
        .expect("spec-scale packet encodes cleanly");

        let wire = pkt.encode();
        let decoded = HiveChunkPacket::decode(&wire).expect("spec-scale packet verifies SHA-256");
        assert_eq!(decoded.num_chunks(), num_chunks);

        // Lean 4 BPE averages ~2.0 bytes/token (4096 tokens for 8192 bytes) due to Unicode & indentation;
        // conservative FP32 token RPC at 3.0 bytes/token is 2731 tokens.
        let wan = WanReductionReport::compute(&decoded, 4096, 2731);
        assert_eq!(wire.len(), wan.packet_bytes);
        assert!(
            wan.reduction_vs_token_fp16_pct >= 80.0,
            "WAN reduction vs token-level FP16 {:.2}% < 80% KPI",
            wan.reduction_vs_token_fp16_pct
        );
        assert!(
            wan.reduction_vs_token_fp32_pct >= 80.0,
            "WAN reduction vs token-level FP32 {:.2}% < 80% KPI",
            wan.reduction_vs_token_fp32_pct
        );
        assert!(
            wan.reduction_vs_byte_fp16_pct >= 90.0,
            "WAN reduction vs byte-level FP16 {:.2}% < 90%",
            wan.reduction_vs_byte_fp16_pct
        );
        assert!(
            (wan.effective_compression_factor - 7.25).abs() < 0.1,
            "unexpected effective compression factor {:.3}",
            wan.effective_compression_factor
        );
    }

    #[test]
    fn test_packet_rejects_invalid_probabilities_and_non_finite_values() {
        let err_p = HiveChunkPacket::from_f32_chunks(
            1,
            1,
            16,
            2,
            TargetPool::PoolA,
            FLAG_DUAL_BOUNDARY_SELECTED,
            vec![0],
            &[1.25],
            &[vec![0.1, 0.2]],
        );
        assert!(matches!(err_p, Err(PacketError::InvalidProbability { .. })));

        let err_nan = HiveChunkPacket::from_f32_chunks(
            1,
            1,
            16,
            2,
            TargetPool::PoolA,
            FLAG_DUAL_BOUNDARY_SELECTED,
            vec![0],
            &[1.0],
            &[vec![0.1, f32::NAN]],
        );
        assert!(matches!(
            err_nan,
            Err(PacketError::NonFiniteActivation { .. })
        ));
    }
}
