@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title NighthawkRF - HackRF Aviation Receiver

set "NRF_HOME=%LOCALAPPDATA%\NighthawkRF"
set "VENV=%NRF_HOME%\venv"
set "PRIVATEPY=%NRF_HOME%\python"
set "PYVER=3.11.9"
set "PYSETUP=%TEMP%\NighthawkRF-python-%PYVER%-amd64.exe"
set "PYURL=https://www.python.org/ftp/python/%PYVER%/python-%PYVER%-amd64.exe"

if not exist "%NRF_HOME%" mkdir "%NRF_HOME%" >nul 2>nul

echo.
echo ================================================================
echo   NIGHTHAWKRF  //  HACKRF AVIATION RECEIVER
echo ================================================================
echo.

set "PY="
where py >nul 2>nul
if not errorlevel 1 set "PY=py -3"
if not defined PY (
  where python >nul 2>nul
  if not errorlevel 1 set "PY=python"
)
if not defined PY if exist "%PRIVATEPY%\python.exe" set "PY=%PRIVATEPY%\python.exe"

if defined PY (
  %PY% -c "import sys; raise SystemExit(0 if sys.version_info >= (3,10) else 1)" >nul 2>nul
  if errorlevel 1 set "PY="
)

if not defined PY (
  echo Python was not found. Installing a private NighthawkRF runtime...
  powershell -NoProfile -ExecutionPolicy Bypass -Command "$ProgressPreference='SilentlyContinue'; [Net.ServicePointManager]::SecurityProtocol=[Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -UseBasicParsing '%PYURL%' -OutFile '%PYSETUP%'"
  if errorlevel 1 goto :bootstrapfail
  "%PYSETUP%" /quiet InstallAllUsers=0 TargetDir="%PRIVATEPY%" Include_launcher=0 Include_test=0 Include_doc=0 Include_tcltk=0 Include_pip=1 PrependPath=0 Shortcuts=0 AssociateFiles=0
  if errorlevel 1 goto :bootstrapfail
  if not exist "%PRIVATEPY%\python.exe" goto :bootstrapfail
  set "PY=%PRIVATEPY%\python.exe"
)

if not exist "%VENV%\Scripts\python.exe" (
  echo Creating private NighthawkRF environment...
  %PY% -m venv "%VENV%"
  if errorlevel 1 goto :fail
)

set "VPY=%VENV%\Scripts\python.exe"
"%VPY%" -c "import numpy" >nul 2>nul
if errorlevel 1 (
  echo Installing NighthawkRF Python dependencies...
  "%VPY%" -m pip install --disable-pip-version-check -r "%~dp0requirements.txt"
  if errorlevel 1 goto :deps
)

if /I "%~1"=="--prepare-only" exit /b 0

echo Starting NighthawkRF...
"%VPY%" "%~dp0nighthawkrf.py" %*
if errorlevel 1 goto :fail
exit /b 0

:bootstrapfail
echo.
echo ERROR: NighthawkRF could not install its private Python runtime.
echo Check your internet connection, then run this launcher again.
pause
exit /b 1

:deps
echo.
echo ERROR: NighthawkRF could not install its Python dependency.
echo Internet is needed on first setup if NumPy is not already cached.
pause
exit /b 1

:fail
echo.
echo NighthawkRF stopped with an error. Read the message above.
pause
exit /b 1
