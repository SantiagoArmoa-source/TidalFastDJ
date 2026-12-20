//! Onset energy envelope (~10 ms hop) and autocorrelation BPM estimator (`70..180` BPM).

/// Minimum supported tempo estimate in BPM.
pub const MIN_BPM: f64 = 70.0;

/// Maximum supported tempo estimate in BPM.
pub const MAX_BPM: f64 = 180.0;

/// Nominal onset envelope hop duration in seconds (~10 ms).
const ONSET_HOP_SECONDS: f64 = 0.010;

/// Minimum onset frames needed to yield a stable autocorrelation estimate.
const MIN_ONSET_FRAMES: usize = 64;

#[inline]
fn sanitize_sample(sample: f32) -> f32 {
    if sample.is_finite() {
        sample
    } else {
        0.0
    }
}

/// Estimates `(bpm, bpm_confidence)` using a ~10 ms onset energy envelope
/// and normalized autocorrelation over lags corresponding to `70..=180` BPM.
///
/// Returns `(0.0, 0.0)` when the input is empty, too short, or essentially silent.
#[must_use]
pub fn estimate_bpm(samples: &[f32], sample_rate: u32) -> (f64, f64) {
    if samples.is_empty() || sample_rate == 0 {
        return (0.0, 0.0);
    }

    let sr_f = f64::from(sample_rate);
    let hop_len = ((sr_f * ONSET_HOP_SECONDS).round() as usize).max(1);
    let frames_per_sec = sr_f / hop_len as f64;

    let mut frame_rms: Vec<f64> = Vec::with_capacity(samples.len().div_ceil(hop_len));
    for chunk in samples.chunks(hop_len) {
        let mut sq_sum = 0.0_f64;
        for &raw in chunk {
            let s = f64::from(sanitize_sample(raw));
            sq_sum += s * s;
        }
        let rms = (sq_sum / chunk.len() as f64).sqrt();
        frame_rms.push(if rms.is_finite() { rms } else { 0.0 });
    }

    if frame_rms.len() < MIN_ONSET_FRAMES {
        return (0.0, 0.0);
    }

    // Half-wave rectified energy rise envelope emphasizes percussive onsets.
    let mut onset: Vec<f64> = Vec::with_capacity(frame_rms.len());
    onset.push(0.0);
    let mut max_onset = 0.0_f64;
    for pair in frame_rms.windows(2) {
        let diff = (pair[1] - pair[0]).max(0.0);
        if diff > max_onset {
            max_onset = diff;
        }
        onset.push(diff);
    }

    if max_onset <= 1e-6 {
        return (0.0, 0.0);
    }

    // Normalize and subtract mean for zero-mean Pearson autocorrelation.
    let n = onset.len();
    let inv_max = 1.0 / max_onset;
    let mut mean = 0.0_f64;
    for val in &mut onset {
        *val *= inv_max;
        mean += *val;
    }
    mean /= n as f64;

    let mut variance = 0.0_f64;
    for val in &mut onset {
        *val -= mean;
        variance += *val * *val;
    }
    if variance <= 1e-9 {
        return (0.0, 0.0);
    }

    let min_lag = ((60.0 * frames_per_sec) / MAX_BPM).floor() as usize;
    let max_lag = ((60.0 * frames_per_sec) / MIN_BPM).ceil() as usize;
    let min_lag = min_lag.max(1);
    let max_lag = max_lag.min(n.saturating_sub(2) / 2);
    if min_lag >= max_lag {
        return (0.0, 0.0);
    }

    let mut scores: Vec<f64> = Vec::with_capacity(max_lag - min_lag + 1);
    let mut best_offset = 0_usize;
    let mut best_weighted = f64::NEG_INFINITY;
    let mut best_raw = 0.0_f64;

    for lag in min_lag..=max_lag {
        let overlap = n - lag;
        let mut dot = 0.0_f64;
        let mut norm_a = 0.0_f64;
        let mut norm_b = 0.0_f64;
        for i in 0..overlap {
            let a = onset[i];
            let b = onset[i + lag];
            dot += a * b;
            norm_a += a * a;
            norm_b += b * b;
        }
        let denom = (norm_a * norm_b).sqrt();
        let raw_corr = if denom > 1e-12 && dot.is_finite() {
            (dot / denom).clamp(-1.0, 1.0)
        } else {
            0.0
        };
        scores.push(raw_corr);

        // Mild Gaussian prior centered around 120 BPM breaks harmonic octave ties cleanly.
        let bpm_at_lag = 60.0 * frames_per_sec / lag as f64;
        let z = (bpm_at_lag - 120.0) / 45.0;
        let prior = (-0.5 * z * z).exp();
        let weighted = raw_corr * (0.90 + 0.10 * prior);

        if weighted > best_weighted {
            best_weighted = weighted;
            best_raw = raw_corr;
            best_offset = lag - min_lag;
        }
    }

    if best_raw <= 0.0 {
        return (0.0, 0.0);
    }

    // Parabolic interpolation around the winning autocorrelation lag for sub-frame precision.
    let mut refined_lag = (min_lag + best_offset) as f64;
    if best_offset > 0 && best_offset + 1 < scores.len() {
        let y_l = scores[best_offset - 1];
        let y_c = scores[best_offset];
        let y_r = scores[best_offset + 1];
        let denom = y_l - 2.0 * y_c + y_r;
        if denom.abs() > 1e-12 {
            let delta = (0.5 * (y_l - y_r) / denom).clamp(-0.5, 0.5);
            refined_lag += delta;
        }
    }

    if refined_lag <= 0.0 || !refined_lag.is_finite() {
        return (0.0, 0.0);
    }

    let bpm = (60.0 * frames_per_sec / refined_lag).clamp(MIN_BPM, MAX_BPM);
    let confidence = best_raw.clamp(0.0, 1.0);
    (bpm, confidence)
}
