//! Lightweight pure-Rust radix-2 FFT and log-spaced spectrum analyzer.
//!
//! Zero external dependencies, zero `unsafe`, and zero panics on invalid inputs.

use std::f32::consts::TAU;

/// Default FFT window length (power of two).
pub const DEFAULT_FFT_SIZE: usize = 1024;

/// Default number of visualizer frequency bands.
pub const DEFAULT_SPECTRUM_BANDS: usize = 14;

/// Maximum configurable visualizer frequency bands.
pub const MAX_SPECTRUM_BANDS: usize = 32;

const MIN_FREQ_HZ: f32 = 40.0;
const MAX_FREQ_HZ: f32 = 16_000.0;
const FLOOR_DB: f32 = -60.0;
const CEIL_DB: f32 = -3.0;
const SILENCE_EPS: f32 = 1e-6;

#[inline]
fn sanitize_sample(sample: f32) -> f32 {
    if sample.is_finite() {
        sample.clamp(-1.0, 1.0)
    } else {
        0.0
    }
}

/// Computes a Hann window of length `size`.
#[must_use]
pub fn hann_window(size: usize) -> Vec<f32> {
    if size == 0 {
        return Vec::new();
    }
    if size == 1 {
        return vec![1.0];
    }
    let denom = (size - 1) as f32;
    (0..size)
        .map(|i| 0.5 * (1.0 - (TAU * i as f32 / denom).cos()))
        .collect()
}

/// Performs an in-place iterative radix-2 Cooley-Tukey complex FFT.
///
/// Returns early without panicking if `re` and `im` lengths differ, are `< 2`,
/// or are not a power of two.
pub fn fft_in_place(re: &mut [f32], im: &mut [f32]) {
    let n = re.len();
    if n < 2 || n != im.len() || !n.is_power_of_two() {
        return;
    }

    // Bit-reversal permutation.
    let mut j = 0usize;
    for i in 1..n {
        let mut bit = n >> 1;
        while (j & bit) != 0 {
            j ^= bit;
            bit >>= 1;
        }
        j ^= bit;
        if i < j {
            re.swap(i, j);
            im.swap(i, j);
        }
    }

    // Iterative butterfly stages.
    let mut len = 2usize;
    while len <= n {
        let half = len >> 1;
        let angle_step = -TAU / len as f32;
        let wlen_re = angle_step.cos();
        let wlen_im = angle_step.sin();

        let mut start = 0usize;
        while start < n {
            let mut wr = 1.0_f32;
            let mut wi = 0.0_f32;
            for offset in 0..half {
                let even = start + offset;
                let odd = even + half;

                let odd_re = re[odd];
                let odd_im = im[odd];
                let t_re = wr * odd_re - wi * odd_im;
                let t_im = wr * odd_im + wi * odd_re;

                let u_re = re[even];
                let u_im = im[even];
                re[even] = u_re + t_re;
                im[even] = u_im + t_im;
                re[odd] = u_re - t_re;
                im[odd] = u_im - t_im;

                let next_wr = wr * wlen_re - wi * wlen_im;
                wi = wr * wlen_im + wi * wlen_re;
                wr = next_wr;
            }
            start += len;
        }
        len <<= 1;
    }
}

/// Computes single-sided FFT bin magnitudes (`0..=fft_size/2`) using a Hann window.
///
/// The last `fft_size` samples of `samples` are used (zero-padded on the left if shorter).
#[must_use]
pub fn fft_magnitudes(samples: &[f32], fft_size: usize) -> Vec<f32> {
    let n = if fft_size >= 2 && fft_size.is_power_of_two() {
        fft_size
    } else {
        DEFAULT_FFT_SIZE
    };
    let half_bins = n / 2 + 1;
    if samples.is_empty() {
        return vec![0.0; half_bins];
    }

    let window = hann_window(n);
    let mut re = vec![0.0_f32; n];
    let mut im = vec![0.0_f32; n];
    let mut window_sum = 0.0_f32;

    let copy_len = samples.len().min(n);
    let src_start = samples.len() - copy_len;
    let dst_start = n - copy_len;

    for i in 0..n {
        let w = window[i];
        window_sum += w;
        if i >= dst_start {
            let s = sanitize_sample(samples[src_start + (i - dst_start)]);
            re[i] = s * w;
        }
    }

    fft_in_place(&mut re, &mut im);

    let norm = if window_sum > SILENCE_EPS {
        1.0 / window_sum
    } else {
        1.0 / n as f32
    };

    let mut mags = Vec::with_capacity(half_bins);
    for k in 0..half_bins {
        let r = re[k];
        let m = im[k];
        let raw = (r * r + m * m).sqrt();
        // DC and Nyquist bins have no mirrored negative-frequency partner.
        let scale = if k == 0 || k == n / 2 { norm } else { 2.0 * norm };
        let val = raw * scale;
        mags.push(if val.is_finite() { val } else { 0.0 });
    }
    mags
}

#[inline]
fn mag_to_normalized_level(mag: f32) -> f32 {
    if !mag.is_finite() || mag <= SILENCE_EPS {
        return 0.0;
    }
    let db = 20.0 * mag.log10();
    let span = CEIL_DB - FLOOR_DB;
    if span <= 0.0 {
        return 0.0;
    }
    ((db - FLOOR_DB) / span).clamp(0.0, 1.0)
}

/// Computes `bands` log-spaced spectrum levels clamped to `0.0..=1.0`.
///
/// `bands` is clamped to `1..=MAX_SPECTRUM_BANDS` (or returns empty when `bands == 0`).
/// Silence, empty buffers, zero sample rate, and `NaN`/`Inf` inputs return zeros safely.
#[must_use]
pub fn compute_spectrum(samples: &[f32], sample_rate: u32, bands: usize) -> Vec<f32> {
    if bands == 0 {
        return Vec::new();
    }
    let band_count = bands.clamp(1, MAX_SPECTRUM_BANDS);
    if samples.is_empty() || sample_rate == 0 {
        return vec![0.0; band_count];
    }

    let mags = fft_magnitudes(samples, DEFAULT_FFT_SIZE);
    let nyquist = sample_rate as f32 * 0.5;
    let f_min = MIN_FREQ_HZ.min((nyquist * 0.25).max(1.0));
    let f_max = MAX_FREQ_HZ.min(nyquist).max(f_min + 1.0);
    let bin_hz = sample_rate as f32 / DEFAULT_FFT_SIZE as f32;
    let max_bin = mags.len().saturating_sub(1);
    if max_bin == 0 || bin_hz <= 0.0 || !bin_hz.is_finite() {
        return vec![0.0; band_count];
    }

    let ratio = f_max / f_min;
    let mut out = Vec::with_capacity(band_count);

    for b in 0..band_count {
        let t0 = b as f32 / band_count as f32;
        let t1 = (b + 1) as f32 / band_count as f32;
        let f0 = f_min * ratio.powf(t0);
        let f1 = f_min * ratio.powf(t1);

        let low_bin = (f0 / bin_hz).floor().max(1.0) as usize;
        let high_bin = (f1 / bin_hz).ceil().max(low_bin as f32) as usize;
        let start = low_bin.min(max_bin);
        let end = high_bin.min(max_bin).max(start);

        let mut peak_mag = 0.0_f32;
        for &m in &mags[start..=end] {
            if m > peak_mag {
                peak_mag = m;
            }
        }
        out.push(mag_to_normalized_level(peak_mag));
    }

    out
}

/// Stateful spectrum analyzer with exponential smoothing and peak-hold decay.
#[derive(Debug, Clone)]
pub struct SpectrumProcessor {
    fft_size: usize,
    bands: usize,
    window: Vec<f32>,
    window_sum: f32,
    re: Vec<f32>,
    im: Vec<f32>,
    levels: Vec<f32>,
    peaks: Vec<f32>,
    peak_hold: Vec<f32>,
}

impl SpectrumProcessor {
    /// Creates a new processor with `DEFAULT_FFT_SIZE` (1024) and `bands` clamped to `1..=32`.
    #[must_use]
    pub fn new(bands: usize) -> Self {
        let band_count = bands.clamp(1, MAX_SPECTRUM_BANDS);
        let fft_size = DEFAULT_FFT_SIZE;
        let window = hann_window(fft_size);
        let window_sum: f32 = window.iter().copied().sum();
        Self {
            fft_size,
            bands: band_count,
            window,
            window_sum,
            re: vec![0.0; fft_size],
            im: vec![0.0; fft_size],
            levels: vec![0.0; band_count],
            peaks: vec![0.0; band_count],
            peak_hold: vec![0.0; band_count],
        }
    }

    /// Returns the configured band count.
    #[must_use]
    pub fn bands(&self) -> usize {
        self.bands
    }

    /// Current smoothed normalized levels (`0.0..=1.0`).
    #[must_use]
    pub fn levels(&self) -> &[f32] {
        &self.levels
    }

    /// Current peak-hold marker levels (`0.0..=1.0`).
    #[must_use]
    pub fn peaks(&self) -> &[f32] {
        &self.peaks
    }

    /// Resets all levels and peaks to zero.
    pub fn reset(&mut self) {
        self.levels.fill(0.0);
        self.peaks.fill(0.0);
        self.peak_hold.fill(0.0);
    }

    /// Reconfigures band count if changed, preserving zero allocations when unchanged.
    pub fn set_bands(&mut self, bands: usize) {
        let clamped = bands.clamp(1, MAX_SPECTRUM_BANDS);
        if clamped != self.bands {
            self.bands = clamped;
            self.levels.resize(clamped, 0.0);
            self.peaks.resize(clamped, 0.0);
            self.peak_hold.resize(clamped, 0.0);
            self.reset();
        }
    }

    /// Decays existing levels and peaks toward zero without reading new audio.
    pub fn decay(&mut self, dt_sec: f32) -> Vec<f32> {
        let dt = if dt_sec.is_finite() {
            dt_sec.clamp(0.0, 0.25)
        } else {
            1.0 / 60.0
        };
        let step = dt * 60.0;
        for i in 0..self.bands {
            self.levels[i] = (self.levels[i] - 0.06 * step).max(0.0);
            if self.peak_hold[i] > 0.0 {
                self.peak_hold[i] = (self.peak_hold[i] - dt).max(0.0);
            } else {
                self.peaks[i] = (self.peaks[i] - 0.015 * step).max(self.levels[i]);
            }
            if self.levels[i] < 1e-4 {
                self.levels[i] = 0.0;
            }
            if self.peaks[i] < 1e-4 {
                self.peaks[i] = 0.0;
            }
        }
        self.levels.clone()
    }

    /// Analyzes the latest samples, applies smoothing and peak-hold/decay, and returns
    /// normalized levels in `0.0..=1.0`.
    pub fn process(&mut self, samples: &[f32], sample_rate: u32, dt_sec: f32) -> Vec<f32> {
        if samples.is_empty() || sample_rate == 0 {
            return self.decay(dt_sec);
        }

        let n = self.fft_size;
        let copy_len = samples.len().min(n);
        let src_start = samples.len() - copy_len;
        let dst_start = n - copy_len;

        self.re.fill(0.0);
        self.im.fill(0.0);
        for i in 0..copy_len {
            let dst = dst_start + i;
            self.re[dst] = sanitize_sample(samples[src_start + i]) * self.window[dst];
        }

        fft_in_place(&mut self.re, &mut self.im);

        let norm = if self.window_sum > SILENCE_EPS {
            1.0 / self.window_sum
        } else {
            1.0 / n as f32
        };
        let half_bins = n / 2;
        let nyquist = sample_rate as f32 * 0.5;
        let f_min = MIN_FREQ_HZ.min((nyquist * 0.25).max(1.0));
        let f_max = MAX_FREQ_HZ.min(nyquist).max(f_min + 1.0);
        let bin_hz = sample_rate as f32 / n as f32;
        let ratio = f_max / f_min;

        let dt = if dt_sec.is_finite() {
            dt_sec.clamp(0.0, 0.25)
        } else {
            1.0 / 60.0
        };
        let step = dt * 60.0;
        let attack_alpha = 0.45_f32.powf(step);
        let release_alpha = 0.80_f32.powf(step);

        for b in 0..self.bands {
            let t0 = b as f32 / self.bands as f32;
            let t1 = (b + 1) as f32 / self.bands as f32;
            let f0 = f_min * ratio.powf(t0);
            let f1 = f_min * ratio.powf(t1);

            let low_bin = (f0 / bin_hz).floor().max(1.0) as usize;
            let high_bin = (f1 / bin_hz).ceil().max(low_bin as f32) as usize;
            let start = low_bin.min(half_bins);
            let end = high_bin.min(half_bins).max(start);

            let mut peak_mag = 0.0_f32;
            for k in start..=end {
                let r = self.re[k];
                let m = self.im[k];
                let scale = if k == 0 || k == half_bins {
                    norm
                } else {
                    2.0 * norm
                };
                let mag = (r * r + m * m).sqrt() * scale;
                if mag.is_finite() && mag > peak_mag {
                    peak_mag = mag;
                }
            }

            let target = mag_to_normalized_level(peak_mag);
            let current = self.levels[b];
            let alpha = if target >= current {
                attack_alpha
            } else {
                release_alpha
            };
            let next = (current * alpha + target * (1.0 - alpha)).clamp(0.0, 1.0);
            self.levels[b] = if next < 1e-4 && target == 0.0 {
                0.0
            } else {
                next
            };

            if self.levels[b] >= self.peaks[b] {
                self.peaks[b] = self.levels[b];
                self.peak_hold[b] = 0.25;
            } else if self.peak_hold[b] > 0.0 {
                self.peak_hold[b] = (self.peak_hold[b] - dt).max(0.0);
            } else {
                self.peaks[b] = (self.peaks[b] - 0.018 * step).max(self.levels[b]);
            }
        }

        self.levels.clone()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn peak_index(values: &[f32]) -> usize {
        let mut best_i = 0usize;
        let mut best_v = f32::NEG_INFINITY;
        for (i, &v) in values.iter().enumerate() {
            if v > best_v {
                best_v = v;
                best_i = i;
            }
        }
        best_i
    }

    #[test]
    fn dc_signal_peaks_at_bin_zero() {
        // Exact unwindowed FFT of constant DC places all energy in bin 0.
        let mut re = vec![0.6_f32; DEFAULT_FFT_SIZE];
        let mut im = vec![0.0_f32; DEFAULT_FFT_SIZE];
        fft_in_place(&mut re, &mut im);
        let raw_mags: Vec<f32> = (0..=DEFAULT_FFT_SIZE / 2)
            .map(|k| (re[k] * re[k] + im[k] * im[k]).sqrt() / DEFAULT_FFT_SIZE as f32)
            .collect();
        assert_eq!(peak_index(&raw_mags), 0);
        assert!(
            (raw_mags[0] - 0.6).abs() < 1e-4,
            "expected DC ~0.6, got {}",
            raw_mags[0]
        );
        let non_dc_max = raw_mags[1..].iter().copied().fold(0.0_f32, f32::max);
        assert!(non_dc_max < 1e-4, "unexpected non-DC energy: {non_dc_max}");

        // Hann-windowed magnitudes calibrate DC bin 0 to ~0.6 and suppress bins >= 4.
        let samples = vec![0.6_f32; DEFAULT_FFT_SIZE];
        let mags = fft_magnitudes(&samples, DEFAULT_FFT_SIZE);
        assert_eq!(mags.len(), DEFAULT_FFT_SIZE / 2 + 1);
        assert!((mags[0] - 0.6).abs() < 0.01, "expected DC ~0.6, got {}", mags[0]);
        let ac_max = mags[4..].iter().copied().fold(0.0_f32, f32::max);
        assert!(ac_max < 0.01, "unexpected AC leakage: {ac_max}");
    }

    #[test]
    fn sine_tone_peaks_at_expected_bin_and_band() {
        let sr = 44_100_u32;
        let low_freq = 440.0_f32;
        let high_freq = 4_000.0_f32;

        let make_sine = |freq: f32| -> Vec<f32> {
            (0..DEFAULT_FFT_SIZE)
                .map(|i| 0.8 * (TAU * freq * i as f32 / sr as f32).sin())
                .collect()
        };

        let low = make_sine(low_freq);
        let low_mags = fft_magnitudes(&low, DEFAULT_FFT_SIZE);
        let expected_low_bin = (low_freq * DEFAULT_FFT_SIZE as f32 / sr as f32).round() as usize;
        assert!(
            peak_index(&low_mags).abs_diff(expected_low_bin) <= 1,
            "low tone expected near bin {expected_low_bin}, got {}",
            peak_index(&low_mags)
        );

        let high = make_sine(high_freq);
        let high_mags = fft_magnitudes(&high, DEFAULT_FFT_SIZE);
        let expected_high_bin = (high_freq * DEFAULT_FFT_SIZE as f32 / sr as f32).round() as usize;
        assert!(
            peak_index(&high_mags).abs_diff(expected_high_bin) <= 1,
            "high tone expected near bin {expected_high_bin}, got {}",
            peak_index(&high_mags)
        );

        let low_bands = compute_spectrum(&low, sr, DEFAULT_SPECTRUM_BANDS);
        let high_bands = compute_spectrum(&high, sr, DEFAULT_SPECTRUM_BANDS);
        assert_eq!(low_bands.len(), DEFAULT_SPECTRUM_BANDS);
        assert_eq!(high_bands.len(), DEFAULT_SPECTRUM_BANDS);
        let low_peak = peak_index(&low_bands);
        let high_peak = peak_index(&high_bands);
        assert!(
            low_peak < high_peak,
            "expected low band ({low_peak}) < high band ({high_peak})"
        );
        assert!(low_bands[low_peak] > 0.7);
        assert!(high_bands[high_peak] > 0.7);
    }

    #[test]
    fn silence_yields_zeros() {
        let silent = vec![0.0_f32; DEFAULT_FFT_SIZE * 2];
        let bands = compute_spectrum(&silent, 48_000, DEFAULT_SPECTRUM_BANDS);
        assert_eq!(bands.len(), DEFAULT_SPECTRUM_BANDS);
        assert!(bands.iter().all(|&v| v == 0.0));
    }

    #[test]
    fn empty_short_zero_sr_and_nan_inputs_are_safe() {
        assert_eq!(compute_spectrum(&[], 48_000, 14), vec![0.0; 14]);
        assert_eq!(compute_spectrum(&[0.5; 16], 0, 14), vec![0.0; 14]);
        assert!(compute_spectrum(&[0.5; 16], 48_000, 0).is_empty());
        assert_eq!(compute_spectrum(&[0.5; 16], 48_000, 99).len(), MAX_SPECTRUM_BANDS);

        let bad = vec![f32::NAN, f32::INFINITY, f32::NEG_INFINITY, 0.0, f32::NAN];
        let out = compute_spectrum(&bad, 44_100, 14);
        assert_eq!(out.len(), 14);
        assert!(out.iter().all(|v| v.is_finite() && (0.0..=1.0).contains(v)));

        let mut short_tone = vec![0.0_f32; 128];
        for (i, s) in short_tone.iter_mut().enumerate() {
            *s = 0.5 * (TAU * 1_000.0 * i as f32 / 48_000.0).sin();
        }
        let short_out = compute_spectrum(&short_tone, 48_000, 14);
        assert_eq!(short_out.len(), 14);
        assert!(short_out.iter().all(|v| v.is_finite() && (0.0..=1.0).contains(v)));
    }

    #[test]
    fn spectrum_processor_smooths_and_decays() {
        let sr = 48_000_u32;
        let tone: Vec<f32> = (0..DEFAULT_FFT_SIZE)
            .map(|i| 0.8 * (TAU * 1_000.0 * i as f32 / sr as f32).sin())
            .collect();

        let mut proc = SpectrumProcessor::new(14);
        let levels = proc.process(&tone, sr, 1.0 / 30.0);
        let peak_val = levels.iter().copied().fold(0.0_f32, f32::max);
        assert!(peak_val > 0.2, "expected rising spectrum level, got {peak_val}");

        for _ in 0..120 {
            proc.process(&[], sr, 1.0 / 30.0);
        }
        assert!(proc.levels().iter().all(|&v| v == 0.0));
        assert!(proc.peaks().iter().all(|&v| v == 0.0));
    }
}
