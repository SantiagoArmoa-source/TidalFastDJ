cmake_minimum_required(VERSION 3.20)
project(tidalfast_win LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

add_library(tidalfast_win SHARED
    tidalfast_win.cpp
    tidalfast_win.h
)

target_compile_definitions(tidalfast_win PRIVATE
    TFWIN_EXPORTS
    UNICODE
    _UNICODE
)

if(MSVC)
    target_compile_options(tidalfast_win PRIVATE
        /W4
        /WX
        /utf-8
        /EHsc
        /permissive-
    )
endif()

target_link_libraries(tidalfast_win PRIVATE
    windowsapp
    ole32
    runtimeobject
    user32
)

set_target_properties(tidalfast_win PROPERTIES
    PREFIX ""
    OUTPUT_NAME "tidalfast_win"
    RUNTIME_OUTPUT_DIRECTORY "${CMAKE_SOURCE_DIR}/../../libs"
    RUNTIME_OUTPUT_DIRECTORY_RELEASE "${CMAKE_SOURCE_DIR}/../../libs"
    RUNTIME_OUTPUT_DIRECTORY_DEBUG "${CMAKE_SOURCE_DIR}/../../libs"
)
