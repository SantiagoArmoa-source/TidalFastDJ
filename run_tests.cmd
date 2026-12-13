@echo off
call "%~dp0python.cmd" -m unittest discover -s "%~dp0tests" -v %*
