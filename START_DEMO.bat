@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title NighthawkRF Demo
set "NRF_HOME=%LOCALAPPDATA%\NighthawkRF"
set "VENV=%NRF_HOME%\venv"
if exist "%VENV%\Scripts\python.exe" goto :run
call "%~dp0START_NIGHTHAWKRF.bat" --prepare-only
:run
if not exist "%VENV%\Scripts\python.exe" (
  echo Run START_NIGHTHAWKRF.bat once to prepare the private runtime.
  pause
  exit /b 1
)
"%VENV%\Scripts\python.exe" "%~dp0nighthawkrf.py" --demo
if errorlevel 1 (
  echo NighthawkRF demo stopped with an error.
  pause
  exit /b 1
)
