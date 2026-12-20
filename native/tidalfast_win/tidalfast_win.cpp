#ifndef WIN32_LEAN_AND_MEAN
#define WIN32_LEAN_AND_MEAN
#endif
#ifndef NOMINMAX
#define NOMINMAX
#endif

#include "tidalfast_win.h"

#include <Windows.h>
#include <objbase.h>
#include <roapi.h>
#include <SystemMediaTransportControlsInterop.h>

#include <winrt/base.h>
#include <winrt/Windows.Foundation.h>
#include <winrt/Windows.Media.h>
#include <winrt/Windows.Storage.Streams.h>

#include <atomic>
#include <condition_variable>
#include <cstdint>
#include <cstdio>
#include <cstring>
#include <memory>
#include <mutex>
#include <string>

namespace {

using winrt::Windows::Foundation::TimeSpan;
using winrt::Windows::Foundation::Uri;
using winrt::Windows::Media::MediaPlaybackStatus;
using winrt::Windows::Media::MediaPlaybackType;
using winrt::Windows::Media::SystemMediaTransportControls;
using winrt::Windows::Media::SystemMediaTransportControlsButton;
using winrt::Windows::Media::SystemMediaTransportControlsButtonPressedEventArgs;
using winrt::Windows::Media::SystemMediaTransportControlsTimelineProperties;
using winrt::Windows::Storage::Streams::RandomAccessStreamReference;

thread_local std::string g_last_error;

void set_last_error(const char* msg) {
    g_last_error = msg ? msg : "";
}

void set_last_error_hresult(const char* prefix, HRESULT hr) {
    char buf[160];
    std::snprintf(buf, sizeof(buf), "%s (hr=0x%08lX)", prefix, static_cast<unsigned long>(hr));
    g_last_error = buf;
}

// Initializes COM on the calling thread while gracefully tolerating RPC_E_CHANGED_MODE
// (e.g. when Qt has already initialized the main thread as STA).
class ScopedComApartment {
public:
    explicit ScopedComApartment(DWORD coinit = COINIT_MULTITHREADED) noexcept {
        HRESULT hr = ::CoInitializeEx(nullptr, coinit);
        if (hr == S_OK || hr == S_FALSE) {
            owned_ = true;
            ok_ = true;
        } else if (hr == RPC_E_CHANGED_MODE) {
            owned_ = false;
            ok_ = true;
        } else {
            owned_ = false;
            ok_ = false;
        }
    }

    ~ScopedComApartment() noexcept {
        if (owned_) {
            ::CoUninitialize();
        }
    }

    ScopedComApartment(const ScopedComApartment&) = delete;
    ScopedComApartment& operator=(const ScopedComApartment&) = delete;

    bool ok() const noexcept { return ok_; }

private:
    bool owned_{false};
    bool ok_{false};
};

winrt::hstring utf8_to_hstring(const char* s) {
    if (!s || s[0] == '\0') {
        return winrt::hstring{};
    }
    int needed = ::MultiByteToWideChar(CP_UTF8, 0, s, -1, nullptr, 0);
    if (needed <= 1) {
        return winrt::hstring{};
    }
    std::wstring buf(static_cast<size_t>(needed - 1), L'\0');
    int written = ::MultiByteToWideChar(CP_UTF8, 0, s, -1, buf.data(), needed);
    if (written <= 1) {
        return winrt::hstring{};
    }
    return winrt::hstring{buf};
}

bool is_http_url(const char* s) {
    if (!s) {
        return false;
    }
    return (::strncmp(s, "https://", 8) == 0) || (::strncmp(s, "http://", 7) == 0);
}

int map_smtc_button(SystemMediaTransportControlsButton button) noexcept {
    switch (button) {
        case SystemMediaTransportControlsButton::Play:
            return TFWIN_CMD_PLAY;
        case SystemMediaTransportControlsButton::Pause:
            return TFWIN_CMD_PAUSE;
        case SystemMediaTransportControlsButton::Next:
            return TFWIN_CMD_NEXT;
        case SystemMediaTransportControlsButton::Previous:
            return TFWIN_CMD_PREVIOUS;
        case SystemMediaTransportControlsButton::Stop:
            return TFWIN_CMD_STOP;
        default:
            return 0;
    }
}

struct TfWinState {
    std::mutex mtx;
    std::condition_variable cv;
    bool destroyed{false};
    int active_callbacks{0};
    std::atomic<DWORD> active_cb_thread{0};
    tfwin_command_cb cb{nullptr};
    void* user_data{nullptr};
    SystemMediaTransportControls smtc{nullptr};
    winrt::event_token button_token{};
    bool has_button_token{false};
};

struct TfWinHandle {
    std::shared_ptr<TfWinState> state;
};

}  // namespace

extern "C" {

TFWIN_API const char* TFWIN_CALL tfwin_last_error(void) {
    return g_last_error.c_str();
}

TFWIN_API void* TFWIN_CALL tfwin_create(uintptr_t hwnd_val, tfwin_command_cb cb, void* user_data) {
    set_last_error("");
    if (hwnd_val == 0) {
        set_last_error("Invalid HWND (0)");
        return nullptr;
    }
    HWND hwnd = reinterpret_cast<HWND>(hwnd_val);
    if (!::IsWindow(hwnd)) {
        set_last_error("Handle is not a valid window");
        return nullptr;
    }

    ScopedComApartment com;
    if (!com.ok()) {
        set_last_error("CoInitializeEx failed");
        return nullptr;
    }

    try {
        auto interop = winrt::get_activation_factory<
            SystemMediaTransportControls,
            ISystemMediaTransportControlsInterop>();

        SystemMediaTransportControls smtc{nullptr};
        HRESULT hr = interop->GetForWindow(
            hwnd,
            winrt::guid_of<SystemMediaTransportControls>(),
            winrt::put_abi(smtc));
        if (FAILED(hr) || !smtc) {
            set_last_error_hresult("ISystemMediaTransportControlsInterop::GetForWindow failed", hr);
            return nullptr;
        }

        auto state = std::make_shared<TfWinState>();
        state->cb = cb;
        state->user_data = user_data;
        state->smtc = smtc;

        smtc.IsEnabled(true);
        smtc.IsPlayEnabled(true);
        smtc.IsPauseEnabled(true);
        smtc.IsNextEnabled(true);
        smtc.IsPreviousEnabled(true);
        smtc.IsStopEnabled(true);
        smtc.PlaybackStatus(MediaPlaybackStatus::Stopped);

        std::weak_ptr<TfWinState> weak_state = state;
        winrt::event_token token = smtc.ButtonPressed(
            [weak_state](
                SystemMediaTransportControls const&,
                SystemMediaTransportControlsButtonPressedEventArgs const& args) noexcept {
                int cmd = 0;
                try {
                    cmd = map_smtc_button(args.Button());
                } catch (...) {
                    return;
                }
                if (cmd == 0) {
                    return;
                }
                std::shared_ptr<TfWinState> s = weak_state.lock();
                if (!s) {
                    return;
                }
                tfwin_command_cb local_cb = nullptr;
                void* local_ud = nullptr;
                {
                    std::lock_guard<std::mutex> lock(s->mtx);
                    if (s->destroyed || !s->cb) {
                        return;
                    }
                    local_cb = s->cb;
                    local_ud = s->user_data;
                    ++s->active_callbacks;
                    s->active_cb_thread.store(::GetCurrentThreadId(), std::memory_order_release);
                }

                // Never hold internal mutex while calling into Python / host callback.
                try {
                    local_cb(cmd, local_ud);
                } catch (...) {
                }

                {
                    std::lock_guard<std::mutex> lock(s->mtx);
                    --s->active_callbacks;
                    if (s->active_callbacks == 0) {
                        s->active_cb_thread.store(0, std::memory_order_release);
                        s->cv.notify_all();
                    }
                }
            });

        state->button_token = token;
        state->has_button_token = true;

        auto* box = new TfWinHandle{std::move(state)};
        return static_cast<void*>(box);
    } catch (winrt::hresult_error const& err) {
        set_last_error_hresult("WinRT error in tfwin_create", static_cast<HRESULT>(err.code()));
        return nullptr;
    } catch (...) {
        set_last_error("Unexpected error in tfwin_create");
        return nullptr;
    }
}

TFWIN_API int TFWIN_CALL tfwin_set_metadata(
    void* handle,
    const char* title,
    const char* artist,
    const char* album,
    const char* cover_url) {
    if (!handle) {
        return 0;
    }
    ScopedComApartment com;
    if (!com.ok()) {
        return 0;
    }
    auto* box = static_cast<TfWinHandle*>(handle);
    SystemMediaTransportControls smtc{nullptr};
    {
        std::lock_guard<std::mutex> lock(box->state->mtx);
        if (box->state->destroyed || !box->state->smtc) {
            return 0;
        }
        smtc = box->state->smtc;
    }

    try {
        auto updater = smtc.DisplayUpdater();
        updater.Type(MediaPlaybackType::Music);
        auto music = updater.MusicProperties();
        music.Title(utf8_to_hstring(title));
        music.Artist(utf8_to_hstring(artist));
        music.AlbumTitle(utf8_to_hstring(album));

        // Isolate thumbnail failures so invalid/offline cover URLs never block metadata updates.
        if (is_http_url(cover_url)) {
            try {
                Uri uri{utf8_to_hstring(cover_url)};
                updater.Thumbnail(RandomAccessStreamReference::CreateFromUri(uri));
            } catch (...) {
                try {
                    updater.Thumbnail(nullptr);
                } catch (...) {
                }
            }
        } else {
            try {
                updater.Thumbnail(nullptr);
            } catch (...) {
            }
        }

        updater.Update();
        return 1;
    } catch (winrt::hresult_error const& err) {
        set_last_error_hresult("WinRT error in tfwin_set_metadata", static_cast<HRESULT>(err.code()));
        return 0;
    } catch (...) {
        set_last_error("Unexpected error in tfwin_set_metadata");
        return 0;
    }
}

TFWIN_API int TFWIN_CALL tfwin_set_playback_state(void* handle, int state) {
    if (!handle) {
        return 0;
    }
    ScopedComApartment com;
    if (!com.ok()) {
        return 0;
    }
    auto* box = static_cast<TfWinHandle*>(handle);
    SystemMediaTransportControls smtc{nullptr};
    {
        std::lock_guard<std::mutex> lock(box->state->mtx);
        if (box->state->destroyed || !box->state->smtc) {
            return 0;
        }
        smtc = box->state->smtc;
    }

    MediaPlaybackStatus status = MediaPlaybackStatus::Stopped;
    if (state == TFWIN_STATE_PLAYING) {
        status = MediaPlaybackStatus::Playing;
    } else if (state == TFWIN_STATE_PAUSED) {
        status = MediaPlaybackStatus::Paused;
    }

    try {
        smtc.PlaybackStatus(status);
        return 1;
    } catch (winrt::hresult_error const& err) {
        set_last_error_hresult("WinRT error in tfwin_set_playback_state", static_cast<HRESULT>(err.code()));
        return 0;
    } catch (...) {
        set_last_error("Unexpected error in tfwin_set_playback_state");
        return 0;
    }
}

TFWIN_API int TFWIN_CALL tfwin_set_timeline(void* handle, int64_t position_ms, int64_t duration_ms) {
    if (!handle) {
        return 0;
    }
    ScopedComApartment com;
    if (!com.ok()) {
        return 0;
    }
    auto* box = static_cast<TfWinHandle*>(handle);
    SystemMediaTransportControls smtc{nullptr};
    {
        std::lock_guard<std::mutex> lock(box->state->mtx);
        if (box->state->destroyed || !box->state->smtc) {
            return 0;
        }
        smtc = box->state->smtc;
    }

    if (position_ms < 0) {
        position_ms = 0;
    }
    if (duration_ms < 0) {
        duration_ms = 0;
    }
    if (duration_ms > 0 && position_ms > duration_ms) {
        position_ms = duration_ms;
    }

    try {
        SystemMediaTransportControlsTimelineProperties timeline;
        // WinRT TimeSpan ticks are 100ns units (1ms = 10,000 ticks).
        constexpr int64_t kTicksPerMs = 10000;
        timeline.StartTime(TimeSpan{0});
        timeline.MinSeekTime(TimeSpan{0});
        timeline.Position(TimeSpan{position_ms * kTicksPerMs});
        timeline.EndTime(TimeSpan{duration_ms * kTicksPerMs});
        timeline.MaxSeekTime(TimeSpan{duration_ms * kTicksPerMs});
        smtc.UpdateTimelineProperties(timeline);
        return 1;
    } catch (winrt::hresult_error const& err) {
        set_last_error_hresult("WinRT error in tfwin_set_timeline", static_cast<HRESULT>(err.code()));
        return 0;
    } catch (...) {
        set_last_error("Unexpected error in tfwin_set_timeline");
        return 0;
    }
}

TFWIN_API void TFWIN_CALL tfwin_destroy(void* handle) {
    if (!handle) {
        return;
    }
    std::unique_ptr<TfWinHandle> box(static_cast<TfWinHandle*>(handle));
    std::shared_ptr<TfWinState> state = std::move(box->state);
    if (!state) {
        return;
    }

    SystemMediaTransportControls smtc{nullptr};
    winrt::event_token token{};
    bool has_token = false;
    {
        std::lock_guard<std::mutex> lock(state->mtx);
        if (state->destroyed) {
            return;
        }
        state->destroyed = true;
        state->cb = nullptr;
        state->user_data = nullptr;
        smtc = std::move(state->smtc);
        token = state->button_token;
        has_token = state->has_button_token;
        state->has_button_token = false;
    }

    ScopedComApartment com;
    if (smtc) {
        try {
            if (has_token) {
                smtc.ButtonPressed(token);
            }
        } catch (...) {
        }
        try {
            auto updater = smtc.DisplayUpdater();
            updater.ClearAll();
            updater.Update();
        } catch (...) {
        }
        try {
            smtc.PlaybackStatus(MediaPlaybackStatus::Stopped);
            smtc.IsEnabled(false);
        } catch (...) {
        }
    }

    // Wait for any in-flight callback to exit unless called re-entrantly on the same thread.
    DWORD cur_tid = ::GetCurrentThreadId();
    if (state->active_cb_thread.load(std::memory_order_acquire) != cur_tid) {
        std::unique_lock<std::mutex> lock(state->mtx);
        state->cv.wait(lock, [&state]() { return state->active_callbacks == 0; });
    }
}

}  // extern "C"
