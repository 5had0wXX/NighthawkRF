@echo off
setlocal EnableExtensions
cd /d "%~dp0"
title NighthawkRF Installer
set "INSTALL_DIR=%LOCALAPPDATA%\Programs\NighthawkRF"
set "STARTMENU=%APPDATA%\Microsoft\Windows\Start Menu\Programs\NighthawkRF"

echo.
echo ================================================================
echo   NIGHTHAWKRF INSTALLER
echo ================================================================
echo Installing to:
echo   %INSTALL_DIR%
echo.

if not exist "%INSTALL_DIR%" mkdir "%INSTALL_DIR%" || goto :fail
robocopy "%~dp0" "%INSTALL_DIR%" /E /R:2 /W:1 /XD .venv installer /XF INSTALL_NIGHTHAWKRF.bat >nul
if errorlevel 8 goto :fail

if not exist "%STARTMENU%" mkdir "%STARTMENU%" >nul 2>nul
set "TARGET=%INSTALL_DIR%\START_NIGHTHAWKRF.bat"
set "DEMO=%INSTALL_DIR%\START_DEMO.bat"
set "DESKTOP=%USERPROFILE%\Desktop\NighthawkRF.lnk"
set "MENULINK=%STARTMENU%\NighthawkRF.lnk"
set "DEMOLINK=%STARTMENU%\NighthawkRF Demo.lnk"
set "UNLINK=%STARTMENU%\Uninstall NighthawkRF.lnk"

powershell -NoProfile -ExecutionPolicy Bypass -Command "$w=New-Object -ComObject WScript.Shell; $s=$w.CreateShortcut('%DESKTOP%'); $s.TargetPath='%TARGET%'; $s.WorkingDirectory='%INSTALL_DIR%'; $s.Description='NighthawkRF HackRF Aviation Receiver'; $s.Save(); $s=$w.CreateShortcut('%MENULINK%'); $s.TargetPath='%TARGET%'; $s.WorkingDirectory='%INSTALL_DIR%'; $s.Description='NighthawkRF HackRF Aviation Receiver'; $s.Save(); $s=$w.CreateShortcut('%DEMOLINK%'); $s.TargetPath='%DEMO%'; $s.WorkingDirectory='%INSTALL_DIR%'; $s.Description='NighthawkRF Demo'; $s.Save(); $s=$w.CreateShortcut('%UNLINK%'); $s.TargetPath='%INSTALL_DIR%\UNINSTALL_NIGHTHAWKRF.bat'; $s.WorkingDirectory='%INSTALL_DIR%'; $s.Description='Uninstall NighthawkRF'; $s.Save()"
if errorlevel 1 goto :fail

echo Preparing NighthawkRF runtime...
call "%INSTALL_DIR%\START_NIGHTHAWKRF.bat" --prepare-only
if errorlevel 1 goto :fail

echo.
echo NighthawkRF installed successfully.
echo A desktop shortcut and Start Menu shortcuts were created.
choice /C YN /N /M "Launch NighthawkRF now? [Y/N] "
if errorlevel 2 exit /b 0
start "" "%TARGET%"
exit /b 0

:fail
echo.
echo ERROR: NighthawkRF installation did not complete.
pause
exit /b 1
