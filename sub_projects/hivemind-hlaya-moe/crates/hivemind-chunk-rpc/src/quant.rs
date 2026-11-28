//! IEEE 754 binary16 (FP16) and OCP MX FP8 (E4M3FN) deterministic codecs with
//! round-to-nearest-even rounding and per-chunk absmax dynamic scaling.

/// Maximum finite representable magnitude in OCP FP8 E4M3FN: `(1 + 6/8) * 2^(15 - 7) = 448.0`.
pub const FP8_E4M3_MAX_FINITE: f32 = 448.0;

/// Minimum positive normal magnitude in OCP FP8 E4M3FN: `2^(1 - 7) = 2^-6 = 0.015625`.
pub const FP8_E4M3_MIN_NORMAL: f32 = 0.015625;

/// Theoretical upper bound on relative error for normal E4M3 values (3 mantissa bits -> `2^-4`).
pub const FP8_E4M3_MAX_NORMAL_REL_ERR: f32 = 0.0625;

/// Encodes `f32` into OCP FP8 E4M3FN (`[s:1][e:4, bias=7][m:3]`, no infinities, `0x7F`/`0xFF` = NaN)
/// using round-to-nearest-even and saturating clamping at `±448.0`.
pub fn f32_to_fp8_e4m3(x: f32) -> u8 {
    if x.is_nan() {
        return 0x7F;
    }
    let sign: u8 = if (x.to_bits() >> 31) != 0 { 0x80 } else { 0x00 };
    let ax = x.abs();
    if ax == 0.0 {
        return sign;
    }
    if ax >= FP8_E4M3_MAX_FINITE {
        return sign | 0x7E;
    }

    if ax < FP8_E4M3_MIN_NORMAL {
        // Subnormal domain: value = m * 2^-9, m in 0..=7.
        let scaled = ax * 512.0;
        let m = round_ties_even_nonneg(scaled);
        if m == 0 {
            return sign;
        }
        if m >= 8 {
            // Rounds up to minimum normal (e=1, m=0).
            return sign | 0x08;
        }
        return sign | (m as u8);
    }

    // Normal domain: 2^-6 <= ax < 448.0
    let bits = ax.to_bits();
    let f_exp = ((bits >> 23) & 0xFF) as i32 - 127;
    let f_mant = bits & 0x7F_FFFF;

    let mut e4 = f_exp + 7;
    let mut m3 = f_mant >> 20;
    let rem = f_mant & 0xF_FFFF;
    let round_up = rem > 0x8_0000 || (rem == 0x8_0000 && (m3 & 1) == 1);
    if round_up {
        m3 += 1;
        if m3 == 8 {
            m3 = 0;
            e4 += 1;
        }
    }

    if e4 > 15 || (e4 == 15 && m3 >= 7) {
        return sign | 0x7E;
    }

    sign | ((e4 as u8) << 3) | (m3 as u8)
}

/// Decodes OCP FP8 E4M3FN byte to `f32`.
pub fn fp8_e4m3_to_f32(byte: u8) -> f32 {
    let neg = (byte & 0x80) != 0;
    let exp = (byte >> 3) & 0x0F;
    let mant = byte & 0x07;

    if exp == 15 && mant == 7 {
        return f32::NAN;
    }
    let mag = if exp == 0 {
        (mant as f32) * (1.0 / 512.0)
    } else {
        let significand = 1.0 + (mant as f32) * 0.125;
        significand * pow2_i32((exp as i32) - 7)
    };
    if neg {
        -mag
    } else {
        mag
    }
}

/// Encodes `f32` into IEEE 754 binary16 (`FP16`) using round-to-nearest-even.
pub fn f32_to_fp16(x: f32) -> u16 {
    let bits = x.to_bits();
    let sign = ((bits >> 16) & 0x8000) as u16;
    let exp = ((bits >> 23) & 0xFF) as i32;
    let mant = bits & 0x7F_FFFF;

    if exp == 0xFF {
        if mant == 0 {
            return sign | 0x7C00; // Inf
        }
        let payload = ((mant >> 13) as u16).max(1);
        return sign | 0x7E00 | payload; // quiet NaN
    }

    if exp == 0 {
        return sign; // ±0.0 or f32 subnormal underflowing to ±0.0
    }

    let unbiased = exp - 127;
    if unbiased > 15 {
        return sign | 0x7C00; // Overflow to Inf
    }

    if unbiased >= -14 {
        let h_exp = (unbiased + 15) as u32;
        let h_mant = mant >> 13;
        let rem = mant & 0x1FFF;
        let round_up = rem > 0x1000 || (rem == 0x1000 && (h_mant & 1) == 1);
        let mut combined = (h_exp << 10) | h_mant;
        if round_up {
            combined += 1;
        }
        if combined >= 0x7C00 {
            return sign | 0x7C00;
        }
        return sign | (combined as u16);
    }

    if unbiased >= -25 {
        let sig = mant | 0x80_0000;
        let shift = (-1 - unbiased) as u32;
        let h_mant = sig >> shift;
        let half = 1u32 << (shift - 1);
        let mask = (1u32 << shift) - 1;
        let rem = sig & mask;
        let round_up = rem > half || (rem == half && (h_mant & 1) == 1);
        let out = h_mant + u32::from(round_up);
        return sign | (out as u16);
    }

    sign
}

/// Decodes IEEE 754 binary16 (`FP16`) into `f32`.
pub fn fp16_to_f32(h: u16) -> f32 {
    let sign = ((h as u32) & 0x8000) << 16;
    let exp = ((h >> 10) & 0x1F) as u32;
    let mant = (h & 0x03FF) as u32;

    if exp == 0 {
        if mant == 0 {
            return f32::from_bits(sign);
        }
        let mag = (mant as f32) * pow2_i32(-24);
        return if sign != 0 { -mag } else { mag };
    }
    if exp == 31 {
        if mant == 0 {
            return f32::from_bits(sign | 0x7F80_0000);
        }
        return f32::from_bits(sign | 0x7FC0_0000 | (mant << 13));
    }

    let f_exp = (exp + 112) << 23;
    let f_mant = mant << 13;
    f32::from_bits(sign | f_exp | f_mant)
}

/// Quantizes a single macro-chunk vector to FP8 E4M3 with per-chunk absmax scaling.
/// Returns `(scale, quantized_bytes)`.
pub fn quantize_vector_fp8(vec: &[f32]) -> (f32, Vec<u8>) {
    let mut absmax = 0.0f32;
    for &v in vec {
        let a = v.abs();
        if a > absmax {
            absmax = a;
        }
    }
    let scale = if absmax == 0.0 {
        1.0
    } else {
        absmax / FP8_E4M3_MAX_FINITE
    };
    let inv_scale = 1.0 / scale;
    let mut out = Vec::with_capacity(vec.len());
    for &v in vec {
        out.push(f32_to_fp8_e4m3(v * inv_scale));
    }
    (scale, out)
}

/// Dequantizes a single FP8 E4M3 macro-chunk vector back to `f32`.
pub fn dequantize_vector_fp8(scale: f32, quantized: &[u8]) -> Vec<f32> {
    let mut out = Vec::with_capacity(quantized.len());
    for &q in quantized {
        out.push(fp8_e4m3_to_f32(q) * scale);
    }
    out
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct QuantizationErrorStats {
    pub max_abs_error: f32,
    pub max_rel_error_normal: f32,
    pub rmse: f32,
    pub nrmse: f32,
    pub cosine_similarity: f64,
}

/// Evaluates bounded FP8 quantization error between original and reconstructed chunk vectors.
pub fn measure_quantization_error(
    original: &[f32],
    reconstructed: &[f32],
    scale: f32,
) -> QuantizationErrorStats {
    assert_eq!(original.len(), reconstructed.len());
    let mut max_abs = 0.0f32;
    let mut max_rel_normal = 0.0f32;
    let mut sq_err = 0.0f64;
    let mut sq_norm_a = 0.0f64;
    let mut sq_norm_b = 0.0f64;
    let mut dot = 0.0f64;

    let normal_floor = FP8_E4M3_MIN_NORMAL * scale;

    for (&a, &b) in original.iter().zip(reconstructed.iter()) {
        let err = (a - b).abs();
        if err > max_abs {
            max_abs = err;
        }
        if a.abs() >= normal_floor {
            let rel = err / a.abs();
            if rel > max_rel_normal {
                max_rel_normal = rel;
            }
        }
        let da = a as f64;
        let db = b as f64;
        let de = da - db;
        sq_err += de * de;
        sq_norm_a += da * da;
        sq_norm_b += db * db;
        dot += da * db;
    }

    let n = original.len().max(1) as f64;
    let rmse = (sq_err / n).sqrt() as f32;
    let nrmse = if sq_norm_a > 0.0 {
        (sq_err / sq_norm_a).sqrt() as f32
    } else {
        0.0
    };
    let cosine_similarity = if sq_norm_a > 0.0 && sq_norm_b > 0.0 {
        dot / (sq_norm_a.sqrt() * sq_norm_b.sqrt())
    } else {
        1.0
    };

    QuantizationErrorStats {
        max_abs_error: max_abs,
        max_rel_error_normal: max_rel_normal,
        rmse,
        nrmse,
        cosine_similarity,
    }
}

fn round_ties_even_nonneg(x: f32) -> u32 {
    let floor = x.floor();
    let frac = x - floor;
    let base = floor as u32;
    if frac > 0.5 || (frac == 0.5 && (base & 1) == 1) {
        base + 1
    } else {
        base
    }
}

fn pow2_i32(exp: i32) -> f32 {
    let biased = ((exp + 127) as u32) << 23;
    f32::from_bits(biased)
}
