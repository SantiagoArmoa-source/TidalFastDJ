@echo off
setlocal
set "ROOT=%~dp0"
set "UV_PYTHON_INSTALL_DIR=%ROOT%.runtime\python"
set "UV_CACHE_DIR=%ROOT%.runtime\uv-cache"
set "LIBMPV_DIR=%ROOT%libs"
set "TMP=%ROOT%.runtime\tmp"
set "TEMP=%ROOT%.runtime\tmp"
set "PATH=%ROOT%.venv\Scripts;%ROOT%libs;%ROOT%.runtime\uv;%PATH%"
start "" "%ROOT%.venv\Scripts\pythonw.exe" "%ROOT%main_qt.py" %*
