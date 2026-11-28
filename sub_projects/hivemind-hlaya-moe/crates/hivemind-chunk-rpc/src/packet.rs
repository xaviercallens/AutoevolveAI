//! Binary `HiveChunkPacket` codec for WAN routing of H-Net `(3,3)-DC` macro-chunks
//! quantized in `FP8 (E4M3)` with `FP16` boundary probabilities `P_k` and SHA-256 integrity.

use std::fmt;

use crate::quant::{
    dequantize_vector_fp8, f32_to_fp16, fp16_to_f32, quantize_vector_fp8,
};
use crate::sha256::{bytes_to_hex, constant_time_eq, sha256_bytes};

pub const PACKET_MAGIC: [u8; 4] = *b"HCHK";
pub const PACKET_VERSION: u8 = 1;
pub const PACKET_HEADER_BYTES: usize = 32;
pub const PACKET_SHA256_BYTES: usize = 32;

pub const FLAG_DUAL_BOUNDARY_SELECTED: u8 = 0x01;
pub const FLAG_DEEP_THINK_BIFURCATION: u8 = 0x02;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum TargetPool {
    PoolA = 0,
    PoolB = 1,
    PoolC = 2,
    PoolD = 3,
}

impl TargetPool {
    pub fn from_u8(v: u8) -> Result<Self, PacketError> {
        match v {
            0 => Ok(Self::PoolA),
            1 => Ok(Self::PoolB),
            2 => Ok(Self::PoolC),
            3 => Ok(Self::PoolD),
            other => Err(PacketError::InvalidTargetPool(other)),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PacketError {
    TruncatedFrame { actual: usize, minimum: usize },
    InvalidMagic([u8; 4]),
    UnsupportedVersion(u8),
    InvalidTargetPool(u8),
    LengthMismatch { expected: usize, actual: usize },
    IntegrityMismatch { expected: String, actual: String },
    DimensionMismatch(String),
    InvalidProbability { index: usize, value_bits: u32 },
    NonFiniteActivation { chunk: usize, elem: usize },
}

impl fmt::Display for PacketError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::TruncatedFrame { actual, minimum } => {
                write!(f, "truncated packet: {} bytes < minimum {}", actual, minimum)
            }
            Self::InvalidMagic(m) => write!(f, "invalid packet magic: {:?}", m),
            Self::UnsupportedVersion(v) => write!(f, "unsupported packet version: {}", v),
            Self::InvalidTargetPool(p) => write!(f, "invalid target MoE pool id: {}", p),
            Self::LengthMismatch { expected, actual } => {
                write!(f, "packet length mismatch: expected {} != actual {}", expected, actual)
            }
            Self::IntegrityMismatch { expected, actual } => {
                write!(
                    f,
                    "SHA-256 integrity failure: expected {} != computed {}",
                    expected, actual
                )
            }
            Self::DimensionMismatch(msg) => write!(f, "dimension mismatch: {}", msg),
            Self::InvalidProbability { index, .. } => {
                write!(f, "routing probability P_k[{}] must be finite and in [0, 1]", index)
            }
            Self::NonFiniteActivation { chunk, elem } => {
                write!(f, "non-finite activation at chunk {} elem {}", chunk, elem)
            }
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct HiveChunkPacket {
    pub version: u8,
    pub flags: u8,
    pub stage_id: u8,
    pub target_pool: TargetPool,
    pub session_id: u64,
    pub sequence_id: u32,
    pub original_byte_len: u32,
    pub chunk_dim: u32,
    pub boundary_positions: Vec<u16>,
    pub p_k_fp16: Vec<u16>,
    pub chunk_scales_f32: Vec<f32>,
    pub chunk_payload_fp8: Vec<u8>,
}

impl HiveChunkPacket {
    /// Quantizes Stage-2 `f32` macro-chunk vectors into FP8 (E4M3) and boundary probabilities
    /// `P_k` into IEEE 754 `FP16`.
    #[allow(clippy::too_many_arguments)]
    pub fn from_f32_chunks(
        session_id: u64,
        sequence_id: u32,
        original_byte_len: u32,
        stage_id: u8,
        target_pool: TargetPool,
        flags: u8,
        boundary_positions: Vec<u16>,
        p_k: &[f32],
        chunks: &[Vec<f32>],
    ) -> Result<Self, PacketError> {
        let num_chunks = chunks.len();
        if boundary_positions.len() != num_chunks {
            return Err(PacketError::DimensionMismatch(format!(
                "boundary_positions len {} != chunks len {}",
                boundary_positions.len(),
                num_chunks
            )));
        }
        if p_k.len() != num_chunks {
            return Err(PacketError::DimensionMismatch(format!(
                "p_k len {} != chunks len {}",
                p_k.len(),
                num_chunks
            )));
        }
        if num_chunks == 0 {
            return Err(PacketError::DimensionMismatch(
                "packet must contain at least one selected macro-chunk".to_string(),
            ));
        }
        let chunk_dim = chunks[0].len();
        if chunk_dim == 0 {
            return Err(PacketError::DimensionMismatch(
                "chunk_dim must be > 0".to_string(),
            ));
        }

        let mut p_k_fp16 = Vec::with_capacity(num_chunks);
        for (idx, &prob) in p_k.iter().enumerate() {
            if !prob.is_finite() || !(0.0..=1.0).contains(&prob) {
                return Err(PacketError::InvalidProbability {
                    index: idx,
                    value_bits: prob.to_bits(),
                });
            }
            p_k_fp16.push(f32_to_fp16(prob));
        }

        let mut chunk_scales_f32 = Vec::with_capacity(num_chunks);
        let mut chunk_payload_fp8 = Vec::with_capacity(num_chunks * chunk_dim);

        for (c_idx, chunk) in chunks.iter().enumerate() {
            if chunk.len() != chunk_dim {
                return Err(PacketError::DimensionMismatch(format!(
                    "chunk {} len {} != expected dim {}",
                    c_idx,
                    chunk.len(),
                    chunk_dim
                )));
            }
            for (e_idx, &val) in chunk.iter().enumerate() {
                if !val.is_finite() {
                    return Err(PacketError::NonFiniteActivation {
                        chunk: c_idx,
                        elem: e_idx,
                    });
                }
            }
            let (scale, quantized) = quantize_vector_fp8(chunk);
            chunk_scales_f32.push(scale);
            chunk_payload_fp8.extend_from_slice(&quantized);
        }

        Ok(Self {
            version: PACKET_VERSION,
            flags,
            stage_id,
            target_pool,
            session_id,
            sequence_id,
            original_byte_len,
            chunk_dim: chunk_dim as u32,
            boundary_positions,
            p_k_fp16,
            chunk_scales_f32,
            chunk_payload_fp8,
        })
    }

    pub fn num_chunks(&self) -> usize {
        self.p_k_fp16.len()
    }

    /// Exact serialized wire byte count including header, metadata, FP8 payload, and SHA-256 trailer.
    pub fn wire_byte_len(&self) -> usize {
        let k = self.num_chunks();
        let d = self.chunk_dim as usize;
        PACKET_HEADER_BYTES + k * 2 + k * 2 + k * 4 + k * d + PACKET_SHA256_BYTES
    }

    /// Encodes the packet to big-endian binary bytes with a trailing SHA-256 integrity digest.
    pub fn encode(&self) -> Vec<u8> {
        let k = self.num_chunks();
        let total = self.wire_byte_len();
        let mut buf = Vec::with_capacity(total);

        buf.extend_from_slice(&PACKET_MAGIC);
        buf.push(self.version);
        buf.push(self.flags);
        buf.push(self.stage_id);
        buf.push(self.target_pool as u8);
        buf.extend_from_slice(&self.session_id.to_be_bytes());
        buf.extend_from_slice(&self.sequence_id.to_be_bytes());
        buf.extend_from_slice(&self.original_byte_len.to_be_bytes());
        buf.extend_from_slice(&(k as u32).to_be_bytes());
        buf.extend_from_slice(&self.chunk_dim.to_be_bytes());

        for &pos in &self.boundary_positions {
            buf.extend_from_slice(&pos.to_be_bytes());
        }
        for &pk in &self.p_k_fp16 {
            buf.extend_from_slice(&pk.to_be_bytes());
        }
        for &sc in &self.chunk_scales_f32 {
            buf.extend_from_slice(&sc.to_be_bytes());
        }
        buf.extend_from_slice(&self.chunk_payload_fp8);

        let digest = sha256_bytes(&buf);
        buf.extend_from_slice(&digest);
        buf
    }

    /// Verifies SHA-256 integrity and decodes a binary `HiveChunkPacket`.
    pub fn decode(bytes: &[u8]) -> Result<Self, PacketError> {
        let min_len = PACKET_HEADER_BYTES + PACKET_SHA256_BYTES;
        if bytes.len() < min_len {
            return Err(PacketError::TruncatedFrame {
                actual: bytes.len(),
                minimum: min_len,
            });
        }

        // Verify SHA-256 integrity first before decoding payload fields.
        let body_len = bytes.len() - PACKET_SHA256_BYTES;
        let expected_digest = &bytes[body_len..];
        let computed_digest = sha256_bytes(&bytes[..body_len]);
        if !constant_time_eq(expected_digest, &computed_digest) {
            return Err(PacketError::IntegrityMismatch {
                expected: bytes_to_hex(expected_digest),
                actual: bytes_to_hex(&computed_digest),
            });
        }

        let magic = [bytes[0], bytes[1], bytes[2], bytes[3]];
        if magic != PACKET_MAGIC {
            return Err(PacketError::InvalidMagic(magic));
        }
        let version = bytes[4];
        if version != PACKET_VERSION {
            return Err(PacketError::UnsupportedVersion(version));
        }
        let flags = bytes[5];
        let stage_id = bytes[6];
        let target_pool = TargetPool::from_u8(bytes[7])?;
        let session_id = u64::from_be_bytes([
            bytes[8], bytes[9], bytes[10], bytes[11], bytes[12], bytes[13], bytes[14], bytes[15],
        ]);
        let sequence_id = u32::from_be_bytes([bytes[16], bytes[17], bytes[18], bytes[19]]);
        let original_byte_len = u32::from_be_bytes([bytes[20], bytes[21], bytes[22], bytes[23]]);
        let num_chunks = u32::from_be_bytes([bytes[24], bytes[25], bytes[26], bytes[27]]) as usize;
        decode_body(
            bytes,
            body_len,
            version,
            flags,
            stage_id,
            target_pool,
            session_id,
            sequence_id,
            original_byte_len,
            num_chunks,
        )
    }

    pub fn dequantize_chunks(&self) -> Vec<Vec<f32>> {
        let d = self.chunk_dim as usize;
        let mut out = Vec::with_capacity(self.num_chunks());
        for (idx, &scale) in self.chunk_scales_f32.iter().enumerate() {
            let start = idx * d;
            out.push(dequantize_vector_fp8(
                scale,
                &self.chunk_payload_fp8[start..start + d],
            ));
        }
        out
    }

    pub fn dequantize_p_k(&self) -> Vec<f32> {
        self.p_k_fp16.iter().map(|&h| fp16_to_f32(h)).collect()
    }
}

#[allow(clippy::too_many_arguments)]
fn decode_body(
    bytes: &[u8],
    body_len: usize,
    version: u8,
    flags: u8,
    stage_id: u8,
    target_pool: TargetPool,
    session_id: u64,
    sequence_id: u32,
    original_byte_len: u32,
    num_chunks: usize,
) -> Result<HiveChunkPacket, PacketError> {
    let header_len = PACKET_HEADER_BYTES;
    if body_len < header_len {
        return Err(PacketError::TruncatedFrame {
            actual: bytes.len(),
            minimum: header_len + PACKET_SHA256_BYTES,
        });
    }
    let chunk_dim = u32::from_be_bytes([bytes[28], bytes[29], bytes[30], bytes[31]]) as usize;
    let payload_len = num_chunks
        .checked_mul(chunk_dim)
        .ok_or_else(|| PacketError::DimensionMismatch("payload size overflow".to_string()))?;
    let expected_body = header_len + num_chunks * 8 + payload_len;
    if body_len != expected_body {
        return Err(PacketError::LengthMismatch {
            expected: expected_body + PACKET_SHA256_BYTES,
            actual: bytes.len(),
        });
    }

    let mut cursor = header_len;
    let mut boundary_positions = Vec::with_capacity(num_chunks);
    for _ in 0..num_chunks {
        boundary_positions.push(u16::from_be_bytes([bytes[cursor], bytes[cursor + 1]]));
        cursor += 2;
    }

    let mut p_k_fp16 = Vec::with_capacity(num_chunks);
    for _ in 0..num_chunks {
        p_k_fp16.push(u16::from_be_bytes([bytes[cursor], bytes[cursor + 1]]));
        cursor += 2;
    }

    let mut chunk_scales_f32 = Vec::with_capacity(num_chunks);
    for _ in 0..num_chunks {
        chunk_scales_f32.push(f32::from_be_bytes([
            bytes[cursor],
            bytes[cursor + 1],
            bytes[cursor + 2],
            bytes[cursor + 3],
        ]));
        cursor += 4;
    }

    let chunk_payload_fp8 = bytes[cursor..cursor + payload_len].to_vec();

    Ok(HiveChunkPacket {
        version,
        flags,
        stage_id,
        target_pool,
        session_id,
        sequence_id,
        original_byte_len,
        chunk_dim: chunk_dim as u32,
        boundary_positions,
        p_k_fp16,
        chunk_scales_f32,
        chunk_payload_fp8,
    })
}

/// WAN bandwidth comparison against uncompressed token-level hidden-state serialization.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct WanReductionReport {
    pub packet_bytes: usize,
    pub token_level_fp16_bytes: usize,
    pub token_level_fp32_bytes: usize,
    pub byte_level_fp16_bytes: usize,
    pub reduction_vs_token_fp16_pct: f64,
    pub reduction_vs_token_fp32_pct: f64,
    pub reduction_vs_byte_fp16_pct: f64,
    pub effective_compression_factor: f64,
}

impl WanReductionReport {
    /// Computes WAN savings against token-level hidden-state routing.
    ///
    /// - `lean4_bpe_tokens`: number of BPE tokens for `original_byte_len` (on Lean 4 Unicode +
    ///   indentation code, BPE averages ~2.0 bytes/token, yielding ~4096 tokens for 8192 bytes).
    /// - `token_fp32_tokens`: conservative 3.0 bytes/token count for FP32 tensor RPC serialization.
    pub fn compute(
        packet: &HiveChunkPacket,
        lean4_bpe_tokens: usize,
        token_fp32_tokens: usize,
    ) -> Self {
        let k = packet.num_chunks();
        let d = packet.chunk_dim as usize;
        let packet_bytes = packet.wire_byte_len();

        // Token-level baselines include a minimal 32-byte RPC frame header + 32-byte digest.
        let framing = 64usize;
        let token_level_fp16_bytes = framing + lean4_bpe_tokens * d * 2;
        let token_level_fp32_bytes = framing + token_fp32_tokens * d * 4;
        let byte_level_fp16_bytes = framing + (packet.original_byte_len as usize) * d * 2;

        let red_tok_fp16 =
            (1.0 - (packet_bytes as f64) / (token_level_fp16_bytes as f64)) * 100.0;
        let red_tok_fp32 =
            (1.0 - (packet_bytes as f64) / (token_level_fp32_bytes as f64)) * 100.0;
        let red_byte_fp16 =
            (1.0 - (packet_bytes as f64) / (byte_level_fp16_bytes as f64)) * 100.0;
        let effective_compression_factor =
            (packet.original_byte_len as f64) / (k.max(1) as f64);

        Self {
            packet_bytes,
            token_level_fp16_bytes,
            token_level_fp32_bytes,
            byte_level_fp16_bytes,
            reduction_vs_token_fp16_pct: red_tok_fp16,
            reduction_vs_token_fp32_pct: red_tok_fp32,
            reduction_vs_byte_fp16_pct: red_byte_fp16,
            effective_compression_factor,
        }
    }

    pub fn to_json(&self) -> String {
        format!(
            "{{\"packet_bytes\":{},\"token_level_fp16_bytes\":{},\"token_level_fp32_bytes\":{},\"byte_level_fp16_bytes\":{},\"reduction_vs_token_fp16_pct\":{:.2},\"reduction_vs_token_fp32_pct\":{:.2},\"reduction_vs_byte_fp16_pct\":{:.2},\"effective_compression_factor\":{:.3}}}",
            self.packet_bytes,
            self.token_level_fp16_bytes,
            self.token_level_fp32_bytes,
            self.byte_level_fp16_bytes,
            self.reduction_vs_token_fp16_pct,
            self.reduction_vs_token_fp32_pct,
            self.reduction_vs_byte_fp16_pct,
            self.effective_compression_factor,
        )
    }
}
