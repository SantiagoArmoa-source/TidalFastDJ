//! Pure Rust DSP core for TidalFast DJ.
//!
//! Computes energy profiles, silence boundaries, and BPM estimates from mono `f32` PCM samples
//! with zero Python/PyO3 dependencies so the math crate stays reusable across platforms.

pub mod bpm;
pub mod energy;
pub mod fft;

pub use bpm::{estimate_bpm, MAX_BPM, MIN_BPM};
pub use energy::{analyze_energy, EnergyAnalysis, DEFAULT_BUCKETS, SILENCE_THRESHOLD_RMS};
pub use fft::{
    compute_spectrum, fft_in_place, fft_magnitudes, hann_window, SpectrumProcessor,
    DEFAULT_FFT_SIZE, DEFAULT_SPECTRUM_BANDS, MAX_SPECTRUM_BANDS,
};

/// Complete DSP analysis result for a decoded mono PCM buffer.
#[derive(Debug, Clone, PartialEq)]
pub struct TrackAnalysis {
    pub bpm: f64,
    pub bpm_confidence: f64,
    pub energy_mean: f32,
    pub energy_profile: Vec<f32>,
    pub intro_start_sec: f64,
    pub outro_tail_sec: f64,
    pub outro_cue_sec: f64,
    pub analyzed_duration_sec: f64,
    pub total_duration_sec: f64,
}

/// Analyzes mono `f32` PCM samples and returns BPM, energy profile, and silence cue metrics.
///
/// Never panics on empty, short, zero sample-rate, or non-finite (`NaN`/`Inf`) inputs.
#[must_use]
pub fn analyze_pcm(
    samples: &[f32],
    sample_rate: u32,
    total_duration_sec: f64,
    buckets: usize,
) -> TrackAnalysis {
    let safe_total_dur = if total_duration_sec.is_finite() && total_duration_sec > 0.0 {
        total_duration_sec
    } else {
        0.0
    };

    if samples.is_empty() || sample_rate == 0 {
        return TrackAnalysis {
            bpm: 0.0,
            bpm_confidence: 0.0,
            energy_mean: 0.0,
            energy_profile: vec![0.0; buckets],
            intro_start_sec: 0.0,
            outro_tail_sec: 0.0,
            outro_cue_sec: 0.0,
            analyzed_duration_sec: 0.0,
            total_duration_sec: safe_total_dur,
        };
    }

    let energy = analyze_energy(samples, sample_rate, buckets, SILENCE_THRESHOLD_RMS);
    let (bpm, bpm_confidence) = estimate_bpm(samples, sample_rate);

    let effective_total = if safe_total_dur > 0.0 {
        safe_total_dur
    } else {
        energy.analyzed_duration_sec
    };

    let all_silent = energy.intro_start_sec >= energy.analyzed_duration_sec
        && energy.outro_tail_sec >= energy.analyzed_duration_sec;
    let outro_cue_sec = if !all_silent && effective_total > 0.0 {
        (effective_total - energy.outro_tail_sec).clamp(0.0, effective_total)
    } else {
        0.0
    };

    TrackAnalysis {
        bpm,
        bpm_confidence,
        energy_mean: energy.energy_mean,
        energy_profile: energy.energy_profile,
        intro_start_sec: energy.intro_start_sec,
        outro_tail_sec: energy.outro_tail_sec,
        outro_cue_sec,
        analyzed_duration_sec: energy.analyzed_duration_sec,
        total_duration_sec: effective_total,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::f32::consts::TAU;

    fn synth_pulse_track(sample_rate: u32, duration_sec: f64, bpm: f64) -> Vec<f32> {
        let total = (f64::from(sample_rate) * duration_sec).round() as usize;
        let beat_sec = 60.0 / bpm;
        let mut out = Vec::with_capacity(total);
        for i in 0..total {
            let t = i as f64 / f64::from(sample_rate);
            let phase_in_beat = t % beat_sec;
            let env = (-phase_in_beat / 0.045).exp() as f32;
            let carrier = ((TAU as f64 * 110.0 * t).sin()) as f32;
            out.push((env * carrier * 0.85).clamp(-1.0, 1.0));
        }
        out
    }

    #[test]
    fn detects_synthetic_120_bpm_pulse() {
        let sr = 22_050_u32;
        let samples = synth_pulse_track(sr, 12.0, 120.0);
        let res = analyze_pcm(&samples, sr, 12.0, DEFAULT_BUCKETS);

        assert!(
            (res.bpm - 120.0).abs() <= 2.0,
            "expected ~120 BPM, got {} (conf={})",
            res.bpm,
            res.bpm_confidence
        );
        assert!(
            res.bpm_confidence >= 0.45,
            "expected high confidence, got {}",
            res.bpm_confidence
        );
        assert_eq!(res.energy_profile.len(), DEFAULT_BUCKETS);
        assert!(res.energy_mean > 0.05 && res.energy_mean <= 1.0);
    }

    #[test]
    fn detects_leading_and_trailing_silence() {
        let sr = 22_050_u32;
        let lead = vec![0.0_f32; (sr as f64 * 1.5) as usize];
        let body_len = (sr as f64 * 3.0) as usize;
        let tail = vec![0.0_f32; (sr as f64 * 2.0) as usize];

        let mut samples = Vec::with_capacity(lead.len() + body_len + tail.len());
        samples.extend_from_slice(&lead);
        for i in 0..body_len {
            let t = i as f32 / sr as f32;
            samples.push(0.5 * (TAU * 440.0 * t).sin());
        }
        samples.extend_from_slice(&tail);

        let total_dur = samples.len() as f64 / f64::from(sr);
        let res = analyze_pcm(&samples, sr, total_dur, DEFAULT_BUCKETS);

        assert!(
            (res.intro_start_sec - 1.5).abs() <= 0.12,
            "expected intro ~1.5s, got {}",
            res.intro_start_sec
        );
        assert!(
            (res.outro_tail_sec - 2.0).abs() <= 0.12,
            "expected outro tail ~2.0s, got {}",
            res.outro_tail_sec
        );
        assert!(
            (res.outro_cue_sec - (total_dur - 2.0)).abs() <= 0.12,
            "expected outro cue ~{}, got {}",
            total_dur - 2.0,
            res.outro_cue_sec
        );
        assert_eq!(res.energy_profile.len(), DEFAULT_BUCKETS);
        assert!(res.energy_profile[0] < 0.01);
        assert!(res.energy_profile[DEFAULT_BUCKETS - 1] < 0.01);
        assert!(res.energy_profile[DEFAULT_BUCKETS / 2] > 0.5);
    }

    #[test]
    fn handles_empty_nan_inf_and_short_inputs_without_panicking() {
        let empty = analyze_pcm(&[], 22_050, 0.0, DEFAULT_BUCKETS);
        assert_eq!(empty.bpm, 0.0);
        assert_eq!(empty.energy_mean, 0.0);
        assert_eq!(empty.energy_profile.len(), DEFAULT_BUCKETS);

        let zero_sr = analyze_pcm(&[0.1, 0.2, 0.3], 0, 10.0, DEFAULT_BUCKETS);
        assert_eq!(zero_sr.bpm, 0.0);
        assert_eq!(zero_sr.total_duration_sec, 10.0);

        let bad = vec![f32::NAN, f32::INFINITY, f32::NEG_INFINITY, 0.0, f32::NAN];
        let bad_res = analyze_pcm(&bad, 22_050, f64::NAN, DEFAULT_BUCKETS);
        assert!(bad_res.bpm.is_finite());
        assert!(bad_res.bpm_confidence.is_finite());
        assert!(bad_res.energy_mean.is_finite());
        assert!(bad_res.intro_start_sec.is_finite());
        assert!(bad_res.outro_tail_sec.is_finite());
        assert!(bad_res.outro_cue_sec.is_finite());
        assert_eq!(bad_res.energy_profile.len(), DEFAULT_BUCKETS);
        assert!(bad_res.energy_profile.iter().all(|v| v.is_finite()));

        let short = vec![0.4_f32; 16];
        let short_res = analyze_pcm(&short, 22_050, -5.0, 0);
        assert_eq!(short_res.bpm, 0.0);
        assert_eq!(short_res.energy_profile.len(), 0);
        assert!(short_res.energy_mean > 0.0);
    }
}
