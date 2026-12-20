//! Optional Windows WASAPI loopback audio capture feeding `SpectrumProcessor`.
//!
//! All unavoidable Win32/COM/WASAPI `unsafe` FFI is strictly isolated inside this module
//! with explicit SAFETY comments and RAII guards ensuring deterministic teardown on every
//! exit path (including early initialization failures and device invalidation).

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Instant;

use tidalfast_dsp_core::{SpectrumProcessor, DEFAULT_FFT_SIZE, DEFAULT_SPECTRUM_BANDS, MAX_SPECTRUM_BANDS};

const RING_CAPACITY: usize = DEFAULT_FFT_SIZE * 4;

/// Fixed-capacity sample ring buffer with zero audio-thread heap allocations.
struct SampleRing {
    buf: [f32; RING_CAPACITY],
    write_pos: usize,
    filled: usize,
    sample_rate: u32,
}

impl SampleRing {
    fn new() -> Self {
        Self {
            buf: [0.0; RING_CAPACITY],
            write_pos: 0,
            filled: 0,
            sample_rate: 0,
        }
    }

    fn clear(&mut self) {
        self.buf.fill(0.0);
        self.write_pos = 0;
        self.filled = 0;
        self.sample_rate = 0;
    }

    #[cfg(windows)]
    fn set_sample_rate(&mut self, sample_rate: u32) {
        self.sample_rate = sample_rate;
    }

    #[cfg(windows)]
    fn push(&mut self, sample: f32) {
        let s = if sample.is_finite() {
            sample.clamp(-1.0, 1.0)
        } else {
            0.0
        };
        self.buf[self.write_pos] = s;
        self.write_pos = (self.write_pos + 1) % RING_CAPACITY;
        if self.filled < RING_CAPACITY {
            self.filled += 1;
        }
    }

    fn copy_latest(&self, out: &mut [f32]) -> (usize, u32) {
        let count = self.filled.min(out.len());
        if count == 0 {
            return (0, self.sample_rate);
        }
        let start = (self.write_pos + RING_CAPACITY - count) % RING_CAPACITY;
        let first_len = (RING_CAPACITY - start).min(count);
        out[..first_len].copy_from_slice(&self.buf[start..start + first_len]);
        if first_len < count {
            let rem = count - first_len;
            out[first_len..count].copy_from_slice(&self.buf[..rem]);
        }
        (count, self.sample_rate)
    }
}

struct SharedState {
    ring: Mutex<SampleRing>,
    running: AtomicBool,
    available: AtomicBool,
}

impl SharedState {
    fn new() -> Self {
        Self {
            ring: Mutex::new(SampleRing::new()),
            running: AtomicBool::new(false),
            available: AtomicBool::new(false),
        }
    }

    fn clear_ring(&self) {
        self.ring.lock().unwrap_or_else(|e| e.into_inner()).clear();
    }
}

struct ProcessorState {
    processor: SpectrumProcessor,
    last_read: Instant,
    scratch: [f32; DEFAULT_FFT_SIZE],
}

impl ProcessorState {
    fn new(bands: usize) -> Self {
        Self {
            processor: SpectrumProcessor::new(bands),
            last_read: Instant::now(),
            scratch: [0.0; DEFAULT_FFT_SIZE],
        }
    }
}

/// Thread-safe WASAPI loopback spectrum reader with idempotent start/stop.
pub struct LoopbackCapture {
    shared: Arc<SharedState>,
    proc_state: Mutex<ProcessorState>,
    inner: Mutex<InnerHandle>,
}

struct InnerHandle {
    #[cfg(windows)]
    thread: Option<std::thread::JoinHandle<()>>,
    #[cfg(windows)]
    stop_signal: Option<Arc<win::StopSignal>>,
}

impl Default for LoopbackCapture {
    fn default() -> Self {
        Self::new(DEFAULT_SPECTRUM_BANDS)
    }
}

impl LoopbackCapture {
    #[must_use]
    pub fn new(bands: usize) -> Self {
        let clamped = bands.clamp(1, MAX_SPECTRUM_BANDS);
        Self {
            shared: Arc::new(SharedState::new()),
            proc_state: Mutex::new(ProcessorState::new(clamped)),
            inner: Mutex::new(InnerHandle {
                #[cfg(windows)]
                thread: None,
                #[cfg(windows)]
                stop_signal: None,
            }),
        }
    }

    #[must_use]
    pub fn is_running(&self) -> bool {
        self.shared.running.load(Ordering::Acquire)
    }

    #[must_use]
    pub fn is_available(&self) -> bool {
        self.shared.available.load(Ordering::Acquire)
    }

    /// Starts the background loopback capture thread. Returns `false` if unavailable or failed.
    pub fn start(&self) -> bool {
        #[cfg(windows)]
        {
            self.start_windows()
        }
        #[cfg(not(windows))]
        {
            self.shared.available.store(false, Ordering::Release);
            false
        }
    }

    /// Idempotently stops the background capture thread and resets spectrum buffers.
    pub fn stop(&self) {
        #[cfg(windows)]
        {
            let (stop_sig, handle) = {
                let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
                (inner.stop_signal.take(), inner.thread.take())
            };
            if let Some(sig) = stop_sig {
                sig.signal();
            }
            if let Some(jh) = handle {
                let _ = jh.join();
            }
        }
        #[cfg(not(windows))]
        {
            let _ = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        }
        self.shared.running.store(false, Ordering::Release);
        self.shared.clear_ring();
        let mut proc_state = self.proc_state.lock().unwrap_or_else(|e| e.into_inner());
        proc_state.processor.reset();
        proc_state.last_read = Instant::now();
    }

    /// Reads the latest smoothed FFT bands (`0.0..=1.0`), or `None` if capture is not running.
    pub fn read_spectrum(&self, bands: usize) -> Option<Vec<f32>> {
        if !self.is_running() || bands == 0 {
            return None;
        }
        let clamped = bands.clamp(1, MAX_SPECTRUM_BANDS);
        let mut proc_state = self.proc_state.lock().unwrap_or_else(|e| e.into_inner());
        proc_state.processor.set_bands(clamped);

        let now = Instant::now();
        let dt = now
            .saturating_duration_since(proc_state.last_read)
            .as_secs_f32()
            .clamp(0.0, 0.25);
        proc_state.last_read = now;

        let (count, sample_rate) = {
            let ring = self.shared.ring.lock().unwrap_or_else(|e| e.into_inner());
            ring.copy_latest(&mut proc_state.scratch)
        };

        if count == 0 || sample_rate == 0 {
            return Some(proc_state.processor.decay(dt));
        }

        // Split borrow via local slice copy to satisfy the borrow checker cleanly.
        let mut local = [0.0_f32; DEFAULT_FFT_SIZE];
        local[..count].copy_from_slice(&proc_state.scratch[..count]);
        Some(proc_state.processor.process(&local[..count], sample_rate, dt))
    }

    #[cfg(windows)]
    fn start_windows(&self) -> bool {
        let mut inner = self.inner.lock().unwrap_or_else(|e| e.into_inner());
        if self.shared.running.load(Ordering::Acquire) {
            return true;
        }
        // Clean up any finished thread handle before spawning a new one.
        if let Some(prev) = inner.thread.take() {
            if let Some(sig) = inner.stop_signal.take() {
                sig.signal();
            }
            let _ = prev.join();
        } else {
            inner.stop_signal = None;
        }

        let stop_signal = match win::StopSignal::new() {
            Some(sig) => Arc::new(sig),
            None => {
                self.shared.available.store(false, Ordering::Release);
                return false;
            }
        };

        let (init_tx, init_rx) = std::sync::mpsc::sync_channel::<bool>(1);
        let shared = Arc::clone(&self.shared);
        let thread_sig = Arc::clone(&stop_signal);

        let spawned = std::thread::Builder::new()
            .name("tidalfast-wasapi-loopback".to_string())
            .spawn(move || {
                win::capture_thread_main(shared, thread_sig, init_tx);
            });

        let jh = match spawned {
            Ok(h) => h,
            Err(_) => {
                self.shared.running.store(false, Ordering::Release);
                self.shared.available.store(false, Ordering::Release);
                return false;
            }
        };

        let ok = init_rx
            .recv_timeout(std::time::Duration::from_secs(2))
            .unwrap_or(false);
        if ok {
            inner.stop_signal = Some(stop_signal);
            inner.thread = Some(jh);
            let mut proc_state = self.proc_state.lock().unwrap_or_else(|e| e.into_inner());
            proc_state.last_read = Instant::now();
            true
        } else {
            stop_signal.signal();
            let _ = jh.join();
            self.shared.running.store(false, Ordering::Release);
            self.shared.available.store(false, Ordering::Release);
            false
        }
    }
}

impl Drop for LoopbackCapture {
    fn drop(&mut self) {
        self.stop();
    }
}

static GLOBAL_LOOPBACK: OnceLock<LoopbackCapture> = OnceLock::new();

fn global_loopback() -> &'static LoopbackCapture {
    GLOBAL_LOOPBACK.get_or_init(LoopbackCapture::default)
}

/// Starts the module-level WASAPI loopback capture singleton.
pub fn start_loopback() -> bool {
    global_loopback().start()
}

/// Reads spectrum bands from the module-level WASAPI loopback singleton.
pub fn read_spectrum(bands: usize) -> Option<Vec<f32>> {
    global_loopback().read_spectrum(bands)
}

/// Idempotently stops the module-level WASAPI loopback singleton.
pub fn stop_loopback() {
    if let Some(cap) = GLOBAL_LOOPBACK.get() {
        cap.stop();
    }
}

#[cfg(windows)]
mod win {
    use std::sync::atomic::Ordering;
    use std::sync::mpsc::SyncSender;
    use std::sync::Arc;

    use windows::core::GUID;
    use windows::Win32::Foundation::{
        CloseHandle, HANDLE, RPC_E_CHANGED_MODE, WAIT_OBJECT_0,
    };
    use windows::Win32::Media::Audio::{
        eConsole, eRender, IAudioCaptureClient, IAudioClient, IMMDeviceEnumerator,
        MMDeviceEnumerator, AUDCLNT_BUFFERFLAGS_SILENT, AUDCLNT_E_DEVICE_INVALIDATED,
        AUDCLNT_E_RESOURCES_INVALIDATED, AUDCLNT_E_SERVICE_NOT_RUNNING, AUDCLNT_SHAREMODE_SHARED,
        AUDCLNT_STREAMFLAGS_LOOPBACK, WAVEFORMATEX,
    };
    use windows::Win32::System::Com::{
        CoCreateInstance, CoInitializeEx, CoTaskMemFree, CoUninitialize, CLSCTX_ALL,
        COINIT_MULTITHREADED,
    };
    use windows::Win32::System::Threading::{CreateEventW, SetEvent, WaitForSingleObject};

    use super::SharedState;

    const WAVE_FORMAT_PCM: u16 = 1;
    const WAVE_FORMAT_IEEE_FLOAT: u16 = 3;
    const WAVE_FORMAT_EXTENSIBLE: u16 = 0xFFFE;
    const WAIT_POLL_MS: u32 = 15;
    const BUFFER_DURATION_100NS: i64 = 1_000_000; // 100 ms

    const KSDATAFORMAT_SUBTYPE_PCM: GUID = GUID::from_values(
        0x0000_0001,
        0x0000,
        0x0010,
        [0x80, 0x00, 0x00, 0xaa, 0x00, 0x38, 0x9b, 0x71],
    );
    const KSDATAFORMAT_SUBTYPE_IEEE_FLOAT: GUID = GUID::from_values(
        0x0000_0003,
        0x0000,
        0x0010,
        [0x80, 0x00, 0x00, 0xaa, 0x00, 0x38, 0x9b, 0x71],
    );

    #[derive(Clone, Copy)]
    enum SampleFormat {
        Float32,
        Pcm16,
        Pcm24,
        Pcm32,
    }

    /// RAII wrapper around a Win32 manual-reset event `HANDLE`.
    /// Guarantees `CloseHandle` executes on every exit path once no waiters remain.
    pub(super) struct StopSignal {
        handle: HANDLE,
    }

    // SAFETY: Win32 event HANDLEs are kernel objects safe to signal/wait across threads.
    unsafe impl Send for StopSignal {}
    unsafe impl Sync for StopSignal {}

    impl StopSignal {
        pub(super) fn new() -> Option<Self> {
            // SAFETY: Passing `None` attributes and unnamed manual-reset event creates an owned HANDLE.
            let handle = unsafe { CreateEventW(None, true, false, None) }.ok()?;
            if handle.is_invalid() {
                return None;
            }
            Some(Self { handle })
        }

        pub(super) fn signal(&self) {
            // SAFETY: `self.handle` is a valid owned event HANDLE until `Drop`.
            let _ = unsafe { SetEvent(self.handle) };
        }

        fn wait_ms(&self, timeout_ms: u32) -> bool {
            // SAFETY: `self.handle` is a valid owned event HANDLE until `Drop`.
            let res = unsafe { WaitForSingleObject(self.handle, timeout_ms) };
            res == WAIT_OBJECT_0
        }
    }

    impl Drop for StopSignal {
        fn drop(&mut self) {
            if !self.handle.is_invalid() {
                // SAFETY: We exclusively own `self.handle` and release it exactly once here.
                let _ = unsafe { CloseHandle(self.handle) };
            }
        }
    }

    /// RAII guard for COM initialization on the capture thread.
    /// Correctly skips `CoUninitialize` when `CoInitializeEx` returns `RPC_E_CHANGED_MODE`.
    struct ComGuard {
        should_uninit: bool,
    }

    impl ComGuard {
        fn init_mta() -> Result<Self, ()> {
            // SAFETY: Initializes COM apartment for the current background thread only.
            let hr = unsafe { CoInitializeEx(None, COINIT_MULTITHREADED) };
            if hr.is_ok() {
                Ok(Self {
                    should_uninit: true,
                })
            } else if hr == RPC_E_CHANGED_MODE {
                // Thread apartment was already initialized (e.g. STA); must NOT uninitialize it.
                Ok(Self {
                    should_uninit: false,
                })
            } else {
                Err(())
            }
        }
    }

    impl Drop for ComGuard {
        fn drop(&mut self) {
            if self.should_uninit {
                // SAFETY: Balances the successful `CoInitializeEx` call on this same thread.
                unsafe { CoUninitialize() };
            }
        }
    }

    /// RAII guard for `WAVEFORMATEX*` allocated by `IAudioClient::GetMixFormat`.
    struct MixFormatGuard(*mut WAVEFORMATEX);

    impl Drop for MixFormatGuard {
        fn drop(&mut self) {
            if !self.0.is_null() {
                // SAFETY: `GetMixFormat` allocates with COM task allocator; freed exactly once here.
                unsafe { CoTaskMemFree(Some(self.0.cast())) };
            }
        }
    }

    /// RAII guard ensuring `IAudioClient::Stop` runs on every exit path after `Start`.
    struct AudioClientStopGuard<'a>(&'a IAudioClient);

    impl Drop for AudioClientStopGuard<'_> {
        fn drop(&mut self) {
            // SAFETY: `self.0` is a live `IAudioClient` COM interface reference.
            let _ = unsafe { self.0.Stop() };
        }
    }

    fn detect_sample_format(pwfx: *const WAVEFORMATEX) -> Option<(SampleFormat, u16, u32)> {
        if pwfx.is_null() {
            return None;
        }
        // SAFETY: `pwfx` came from a successful `GetMixFormat` call and stays alive via `MixFormatGuard`.
        let wfx = unsafe { &*pwfx };
        let channels = wfx.nChannels;
        let sample_rate = wfx.nSamplesPerSec;
        let bits = wfx.wBitsPerSample;
        if channels == 0 || sample_rate == 0 {
            return None;
        }

        let fmt = match wfx.wFormatTag {
            WAVE_FORMAT_IEEE_FLOAT if bits == 32 => SampleFormat::Float32,
            WAVE_FORMAT_PCM if bits == 16 => SampleFormat::Pcm16,
            WAVE_FORMAT_PCM if bits == 24 => SampleFormat::Pcm24,
            WAVE_FORMAT_PCM if bits == 32 => SampleFormat::Pcm32,
            WAVE_FORMAT_EXTENSIBLE if wfx.cbSize >= 22 => {
                // SAFETY: `cbSize >= 22` guarantees the 16-byte `SubFormat` GUID follows `WAVEFORMATEX`
                // after the 2-byte union + 4-byte channel mask (offset 24 bytes from start).
                let base = pwfx.cast::<u8>();
                let guid_ptr = unsafe { base.add(std::mem::size_of::<WAVEFORMATEX>() + 6) };
                let sub_format = unsafe { std::ptr::read_unaligned(guid_ptr.cast::<GUID>()) };
                if sub_format == KSDATAFORMAT_SUBTYPE_IEEE_FLOAT && bits == 32 {
                    SampleFormat::Float32
                } else if sub_format == KSDATAFORMAT_SUBTYPE_PCM {
                    match bits {
                        16 => SampleFormat::Pcm16,
                        24 => SampleFormat::Pcm24,
                        32 => SampleFormat::Pcm32,
                        _ => return None,
                    }
                } else {
                    return None;
                }
            }
            _ => return None,
        };

        Some((fmt, channels, sample_rate))
    }

    fn is_device_lost_error(hr: windows::core::HRESULT) -> bool {
        hr == AUDCLNT_E_DEVICE_INVALIDATED
            || hr == AUDCLNT_E_SERVICE_NOT_RUNNING
            || hr == AUDCLNT_E_RESOURCES_INVALIDATED
    }

    pub(super) fn capture_thread_main(
        shared: Arc<SharedState>,
        stop_signal: Arc<StopSignal>,
        init_tx: SyncSender<bool>,
    ) {
        let mut notified = false;
        let notify = |sent: &mut bool, ok: bool| {
            if !*sent {
                *sent = true;
                let _ = init_tx.send(ok);
            }
        };

        let _com = match ComGuard::init_mta() {
            Ok(g) => g,
            Err(()) => {
                shared.available.store(false, Ordering::Release);
                shared.running.store(false, Ordering::Release);
                notify(&mut notified, false);
                return;
            }
        };

        // SAFETY: COM is initialized on this thread; instantiates standard OS device enumerator.
        let enumerator: IMMDeviceEnumerator =
            match unsafe { CoCreateInstance(&MMDeviceEnumerator, None, CLSCTX_ALL) } {
                Ok(e) => e,
                Err(_) => {
                    shared.available.store(false, Ordering::Release);
                    shared.running.store(false, Ordering::Release);
                    notify(&mut notified, false);
                    return;
                }
            };

        // SAFETY: Queries default render audio endpoint on valid enumerator.
        let device = match unsafe { enumerator.GetDefaultAudioEndpoint(eRender, eConsole) } {
            Ok(d) => d,
            Err(_) => {
                shared.available.store(false, Ordering::Release);
                shared.running.store(false, Ordering::Release);
                notify(&mut notified, false);
                return;
            }
        };

        // SAFETY: Activates `IAudioClient` COM interface on the valid endpoint device.
        let audio_client: IAudioClient = match unsafe { device.Activate(CLSCTX_ALL, None) } {
            Ok(c) => c,
            Err(_) => {
                shared.available.store(false, Ordering::Release);
                shared.running.store(false, Ordering::Release);
                notify(&mut notified, false);
                return;
            }
        };

        // SAFETY: `GetMixFormat` returns a COM-allocated `WAVEFORMATEX*` immediately owned by `MixFormatGuard`.
        let mix_fmt_raw = match unsafe { audio_client.GetMixFormat() } {
            Ok(ptr) => ptr,
            Err(_) => {
                shared.available.store(false, Ordering::Release);
                shared.running.store(false, Ordering::Release);
                notify(&mut notified, false);
                return;
            }
        };
        let _mix_guard = MixFormatGuard(mix_fmt_raw);

        let (sample_fmt, channels, sample_rate) = match detect_sample_format(mix_fmt_raw) {
            Some(info) => info,
            None => {
                shared.available.store(false, Ordering::Release);
                shared.running.store(false, Ordering::Release);
                notify(&mut notified, false);
                return;
            }
        };

        // SAFETY: Initializes shared-mode loopback stream using the exact mix format returned above.
        if unsafe {
            audio_client.Initialize(
                AUDCLNT_SHAREMODE_SHARED,
                AUDCLNT_STREAMFLAGS_LOOPBACK,
                BUFFER_DURATION_100NS,
                0,
                mix_fmt_raw,
                None,
            )
        }
        .is_err()
        {
            shared.available.store(false, Ordering::Release);
            shared.running.store(false, Ordering::Release);
            notify(&mut notified, false);
            return;
        }

        // SAFETY: Requests capture client from the successfully initialized `IAudioClient`.
        let capture_client: IAudioCaptureClient = match unsafe { audio_client.GetService() } {
            Ok(c) => c,
            Err(_) => {
                shared.available.store(false, Ordering::Release);
                shared.running.store(false, Ordering::Release);
                notify(&mut notified, false);
                return;
            }
        };

        // SAFETY: Starts the initialized loopback stream; `AudioClientStopGuard` guarantees `Stop()`.
        if unsafe { audio_client.Start() }.is_err() {
            shared.available.store(false, Ordering::Release);
            shared.running.store(false, Ordering::Release);
            notify(&mut notified, false);
            return;
        }
        let _stop_guard = AudioClientStopGuard(&audio_client);

        {
            let mut ring = shared.ring.lock().unwrap_or_else(|e| e.into_inner());
            ring.clear();
            ring.set_sample_rate(sample_rate);
        }
        shared.available.store(true, Ordering::Release);
        shared.running.store(true, Ordering::Release);
        notify(&mut notified, true);

        let bytes_per_sample = match sample_fmt {
            SampleFormat::Float32 | SampleFormat::Pcm32 => 4usize,
            SampleFormat::Pcm24 => 3usize,
            SampleFormat::Pcm16 => 2usize,
        };
        let frame_bytes = bytes_per_sample.saturating_mul(usize::from(channels));
        let ch_count = usize::from(channels);
        let inv_ch = 1.0_f32 / ch_count.max(1) as f32;

        loop {
            if stop_signal.wait_ms(WAIT_POLL_MS) {
                break;
            }

            let mut device_lost = false;
            loop {
                // SAFETY: Queries next available packet size from the active capture client.
                let packet_frames = match unsafe { capture_client.GetNextPacketSize() } {
                    Ok(n) => n,
                    Err(e) => {
                        if is_device_lost_error(e.code()) {
                            device_lost = true;
                        }
                        break;
                    }
                };
                if packet_frames == 0 {
                    break;
                }

                let mut data_ptr: *mut u8 = std::ptr::null_mut();
                let mut frames_to_read: u32 = 0;
                let mut flags: u32 = 0;

                // SAFETY: Reads the next WASAPI loopback packet; matched by `ReleaseBuffer` below.
                if let Err(e) = unsafe {
                    capture_client.GetBuffer(
                        &mut data_ptr,
                        &mut frames_to_read,
                        &mut flags,
                        None,
                        None,
                    )
                } {
                    if is_device_lost_error(e.code()) {
                        device_lost = true;
                    }
                    break;
                }

                let silent = (flags & (AUDCLNT_BUFFERFLAGS_SILENT.0 as u32)) != 0;
                let frames = frames_to_read as usize;
                {
                    let mut ring = shared.ring.lock().unwrap_or_else(|e| e.into_inner());
                    if silent || data_ptr.is_null() {
                        for _ in 0..frames {
                            ring.push(0.0);
                        }
                    } else if frame_bytes > 0 {
                        let total_bytes = frames.saturating_mul(frame_bytes);
                        // SAFETY: WASAPI guarantees `data_ptr` is valid for `frames_to_read * frame_bytes`
                        // bytes until `ReleaseBuffer` is called immediately below.
                        let bytes = unsafe { std::slice::from_raw_parts(data_ptr, total_bytes) };
                        for frame in bytes.chunks_exact(frame_bytes) {
                            let mut sum = 0.0_f32;
                            for chunk in frame.chunks_exact(bytes_per_sample) {
                                let sample = match (sample_fmt, chunk) {
                                    (SampleFormat::Float32, [b0, b1, b2, b3]) => {
                                        f32::from_le_bytes([*b0, *b1, *b2, *b3])
                                    }
                                    (SampleFormat::Pcm16, [b0, b1]) => {
                                        i16::from_le_bytes([*b0, *b1]) as f32 / 32_768.0
                                    }
                                    (SampleFormat::Pcm24, [b0, b1, b2]) => {
                                        let raw = ((*b2 as i8 as i32) << 16)
                                            | ((*b1 as i32) << 8)
                                            | (*b0 as i32);
                                        raw as f32 / 8_388_608.0
                                    }
                                    (SampleFormat::Pcm32, [b0, b1, b2, b3]) => {
                                        i32::from_le_bytes([*b0, *b1, *b2, *b3]) as f32
                                            / 2_147_483_648.0
                                    }
                                    _ => 0.0,
                                };
                                sum += sample;
                            }
                            ring.push(sum * inv_ch);
                        }
                    }
                }

                // SAFETY: Releases the exact buffer obtained from `GetBuffer`.
                if let Err(e) = unsafe { capture_client.ReleaseBuffer(frames_to_read) } {
                    if is_device_lost_error(e.code()) {
                        device_lost = true;
                        break;
                    }
                }
            }

            if device_lost {
                shared.available.store(false, Ordering::Release);
                shared.clear_ring();
                break;
            }
        }

        shared.running.store(false, Ordering::Release);
    }
}
