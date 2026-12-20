//! Thin PyO3 bindings for `tidalfast_dsp_core` and optional Windows WASAPI loopback.

mod wasapi_loopback;

use pyo3::prelude::*;
use tidalfast_dsp_core as core;
use wasapi_loopback::LoopbackCapture;

/// Python-visible track DSP analysis result.
#[pyclass(get_all)]
#[derive(Debug, Clone)]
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

#[pymethods]
impl TrackAnalysis {
    fn __repr__(&self) -> String {
        format!(
            "TrackAnalysis(bpm={:.2}, bpm_confidence={:.3}, energy_mean={:.3}, intro_start_sec={:.2}, outro_tail_sec={:.2}, outro_cue_sec={:.2}, buckets={})",
            self.bpm,
            self.bpm_confidence,
            self.energy_mean,
            self.intro_start_sec,
            self.outro_tail_sec,
            self.outro_cue_sec,
            self.energy_profile.len(),
        )
    }
}

impl From<core::TrackAnalysis> for TrackAnalysis {
    fn from(value: core::TrackAnalysis) -> Self {
        Self {
            bpm: value.bpm,
            bpm_confidence: value.bpm_confidence,
            energy_mean: value.energy_mean,
            energy_profile: value.energy_profile,
            intro_start_sec: value.intro_start_sec,
            outro_tail_sec: value.outro_tail_sec,
            outro_cue_sec: value.outro_cue_sec,
            analyzed_duration_sec: value.analyzed_duration_sec,
            total_duration_sec: value.total_duration_sec,
        }
    }
}

/// Analyzes mono `f32` PCM samples and returns a `TrackAnalysis`.
#[pyfunction]
#[pyo3(signature = (samples, sample_rate=22050, total_duration_sec=0.0, buckets=16))]
fn analyze_pcm(
    samples: Vec<f32>,
    sample_rate: u32,
    total_duration_sec: f64,
    buckets: usize,
) -> TrackAnalysis {
    core::analyze_pcm(&samples, sample_rate, total_duration_sec, buckets).into()
}

/// Computes `bands` log-spaced FFT spectrum levels clamped to `0.0..=1.0`.
#[pyfunction]
#[pyo3(signature = (samples, sample_rate=48000, bands=14))]
fn compute_spectrum(samples: Vec<f32>, sample_rate: u32, bands: usize) -> Vec<f32> {
    core::compute_spectrum(&samples, sample_rate, bands)
}

/// Optional Windows WASAPI loopback spectrum reader with idempotent stop.
#[pyclass]
pub struct LoopbackSpectrum {
    inner: LoopbackCapture,
}

#[pymethods]
impl LoopbackSpectrum {
    #[new]
    #[pyo3(signature = (bands=14))]
    fn new(bands: usize) -> Self {
        Self {
            inner: LoopbackCapture::new(bands),
        }
    }

    fn start(&self) -> bool {
        self.inner.start()
    }

    fn stop(&self) {
        self.inner.stop();
    }

    #[pyo3(signature = (bands=14))]
    fn read_spectrum(&self, bands: usize) -> Option<Vec<f32>> {
        self.inner.read_spectrum(bands)
    }

    fn is_running(&self) -> bool {
        self.inner.is_running()
    }

    fn is_available(&self) -> bool {
        self.inner.is_available()
    }
}

/// Starts the module-level WASAPI loopback capture singleton.
#[pyfunction]
fn start_loopback() -> bool {
    wasapi_loopback::start_loopback()
}

/// Reads the latest smoothed FFT bands from the module-level loopback singleton.
#[pyfunction]
#[pyo3(signature = (bands=14))]
fn read_spectrum(bands: usize) -> Option<Vec<f32>> {
    wasapi_loopback::read_spectrum(bands)
}

/// Idempotently stops the module-level WASAPI loopback capture singleton.
#[pyfunction]
fn stop_loopback() {
    wasapi_loopback::stop_loopback();
}

/// Native optional DSP module for TidalFast DJ.
#[pymodule]
fn tidalfast_dsp(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<TrackAnalysis>()?;
    m.add_class::<LoopbackSpectrum>()?;
    m.add_function(wrap_pyfunction!(analyze_pcm, m)?)?;
    m.add_function(wrap_pyfunction!(compute_spectrum, m)?)?;
    m.add_function(wrap_pyfunction!(start_loopback, m)?)?;
    m.add_function(wrap_pyfunction!(read_spectrum, m)?)?;
    m.add_function(wrap_pyfunction!(stop_loopback, m)?)?;
    Ok(())
}
