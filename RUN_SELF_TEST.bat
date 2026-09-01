@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title NighthawkRF Self-Test
call "%~dp0START_NIGHTHAWKRF.bat" --self-test
if errorlevel 1 (
  echo.
  echo NighthawkRF self-test FAILED.
  pause
  exit /b 1
)
echo.
echo NighthawkRF DSP, network ADS-B, configuration, and UI startup tests passed.
pause
