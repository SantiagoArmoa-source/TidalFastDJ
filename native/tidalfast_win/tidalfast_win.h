#pragma once

#include <stdint.h>

#ifdef _WIN32
  #ifdef TFWIN_EXPORTS
    #define TFWIN_API __declspec(dllexport)
  #else
    #define TFWIN_API __declspec(dllimport)
  #endif
  #define TFWIN_CALL __cdecl
#else
  #define TFWIN_API
  #define TFWIN_CALL
#endif

#ifdef __cplusplus
extern "C" {
#endif

enum TfWinPlaybackState {
    TFWIN_STATE_STOPPED = 0,
    TFWIN_STATE_PAUSED = 1,
    TFWIN_STATE_PLAYING = 2
};

enum TfWinCommand {
    TFWIN_CMD_PLAY = 1,
    TFWIN_CMD_PAUSE = 2,
    TFWIN_CMD_PLAY_PAUSE = 3,
    TFWIN_CMD_NEXT = 4,
    TFWIN_CMD_PREVIOUS = 5,
    TFWIN_CMD_STOP = 6
};

typedef void (TFWIN_CALL *tfwin_command_cb)(int command, void* user_data);

TFWIN_API void* TFWIN_CALL tfwin_create(uintptr_t hwnd, tfwin_command_cb cb, void* user_data);
TFWIN_API int TFWIN_CALL tfwin_set_metadata(
    void* handle,
    const char* title,
    const char* artist,
    const char* album,
    const char* cover_url
);
TFWIN_API int TFWIN_CALL tfwin_set_playback_state(void* handle, int state);
TFWIN_API int TFWIN_CALL tfwin_set_timeline(void* handle, int64_t position_ms, int64_t duration_ms);
TFWIN_API void TFWIN_CALL tfwin_destroy(void* handle);
TFWIN_API const char* TFWIN_CALL tfwin_last_error(void);

#ifdef __cplusplus
}
#endif
