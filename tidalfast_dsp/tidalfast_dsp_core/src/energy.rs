//! Windowed RMS energy, normalized energy profile, and silence boundary detection.

/// Silence threshold corresponding to approximately -45 dBFS (`10^(-45/20) ~= 0.005623`).
pub const SILENCE_THRESHOLD_RMS: f32 = 0.0056;

/// Default number of buckets for the normalized energy profile.
pub const DEFAULT_BUCKETS: usize = 16;

/// Nominal RMS analysis window duration in seconds (~50 ms).
const RMS_WINDOW_SECONDS: f64 = 0.050;

/// Output of windowed RMS energy analysis.
#[derive(Debug, Clone, PartialEq)]
pub struct EnergyAnalysis {
    pub energy_mean: f32,
    pub energy_profile: Vec<f32>,
    pub intro_start_sec: f64,
    pub outro_tail_sec: f64,
    pub analyzed_duration_sec: f64,
}

impl EnergyAnalysis {
    #[must_use]
    pub fn empty(buckets: usize) -> Self {
        Self {
            energy_mean: 0.0,
            energy_profile: vec![0.0; buckets],
            intro_start_sec: 0.0,
            outro_tail_sec: 0.0,
            analyzed_duration_sec: 0.0,
        }
    }
}

#[inline]
fn sanitize_sample(sample: f32) -> f32 {
    if sample.is_finite() {
        sample
    } else {
        0.0
    }
}

/// Computes ~50 ms RMS windows, global mean energy, normalized `buckets`-bin profile,
/// and leading/trailing silence durations using `silence_threshold` (~`-45 dB`).
#[must_use]
pub fn analyze_energy(
    samples: &[f32],
    sample_rate: u32,
    buckets: usize,
    silence_threshold: f32,
) -> EnergyAnalysis {
    if samples.is_empty() || sample_rate == 0 {
        return EnergyAnalysis::empty(buckets);
    }

    let sr_f = f64::from(sample_rate);
    let analyzed_duration_sec = samples.len() as f64 / sr_f;
    let window_len = ((sr_f * RMS_WINDOW_SECONDS).round() as usize).max(1);
    let threshold = if silence_threshold.is_finite() && silence_threshold >= 0.0 {
        silence_threshold
    } else {
        SILENCE_THRESHOLD_RMS
    };

    let mut window_rms: Vec<f32> = Vec::with_capacity(samples.len().div_ceil(window_len));
    let mut rms_sum = 0.0_f64;
    let mut first_active_win: Option<usize> = None;
    let mut last_active_win: Option<usize> = None;

    for (win_idx, chunk) in samples.chunks(window_len).enumerate() {
        let mut sq_sum = 0.0_f64;
        for &raw in chunk {
            let s = f64::from(sanitize_sample(raw));
            sq_sum += s * s;
        }
        let rms = (sq_sum / chunk.len() as f64).sqrt();
        let rms_f32 = if rms.is_finite() {
            (rms as f32).clamp(0.0, 1.0)
        } else {
            0.0
        };
        rms_sum += f64::from(rms_f32);
        if rms_f32 >= threshold {
            if first_active_win.is_none() {
                first_active_win = Some(win_idx);
            }
            last_active_win = Some(win_idx);
        }
        window_rms.push(rms_f32);
    }

    let energy_mean = if window_rms.is_empty() {
        0.0
    } else {
        ((rms_sum / window_rms.len() as f64) as f32).clamp(0.0, 1.0)
    };

    let energy_profile = build_normalized_profile(&window_rms, buckets);

    let (intro_start_sec, outro_tail_sec) = match (first_active_win, last_active_win) {
        (Some(first_idx), Some(last_idx)) => {
            let intro_sample = first_idx.saturating_mul(window_len).min(samples.len());
            let active_end_sample = last_idx
                .saturating_add(1)
                .saturating_mul(window_len)
                .min(samples.len());
            let intro_sec = intro_sample as f64 / sr_f;
            let tail_sec = samples.len().saturating_sub(active_end_sample) as f64 / sr_f;
            (
                intro_sec.clamp(0.0, analyzed_duration_sec),
                tail_sec.clamp(0.0, analyzed_duration_sec),
            )
        }
        _ => (analyzed_duration_sec, analyzed_duration_sec),
    };

    EnergyAnalysis {
        energy_mean,
        energy_profile,
        intro_start_sec,
        outro_tail_sec,
        analyzed_duration_sec,
    }
}

fn build_normalized_profile(window_rms: &[f32], buckets: usize) -> Vec<f32> {
    if buckets == 0 {
        return Vec::new();
    }
    if window_rms.is_empty() {
        return vec![0.0; buckets];
    }

    let n = window_rms.len();
    let mut raw_profile = Vec::with_capacity(buckets);
    let mut max_val = 0.0_f32;

    for b in 0..buckets {
        let avg = if n >= buckets {
            let start = (b * n) / buckets;
            let end = (((b + 1) * n) / buckets).max(start + 1).min(n);
            let slice = &window_rms[start..end];
            let sum: f64 = slice.iter().map(|&v| f64::from(v)).sum();
            (sum / slice.len() as f64) as f32
        } else {
            let idx = (b * n) / buckets;
            window_rms[idx.min(n - 1)]
        };
        let safe = if avg.is_finite() { avg.max(0.0) } else { 0.0 };
        if safe > max_val {
            max_val = safe;
        }
        raw_profile.push(safe);
    }

    if max_val <= 1e-9 {
        return vec![0.0; buckets];
    }

    raw_profile
        .into_iter()
        .map(|v| (v / max_val).clamp(0.0, 1.0))
        .collect()
}
