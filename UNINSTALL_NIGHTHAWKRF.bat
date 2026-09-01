@echo off
setlocal EnableExtensions
title NighthawkRF Uninstaller
set "INSTALL_DIR=%LOCALAPPDATA%\Programs\NighthawkRF"
set "STARTMENU=%APPDATA%\Microsoft\Windows\Start Menu\Programs\NighthawkRF"
del /q "%USERPROFILE%\Desktop\NighthawkRF.lnk" >nul 2>nul
rmdir /s /q "%STARTMENU%" >nul 2>nul
echo NighthawkRF program files will be removed.
rmdir /s /q "%LOCALAPPDATA%\NighthawkRF\venv" >nul 2>nul
rmdir /s /q "%LOCALAPPDATA%\NighthawkRF\python" >nul 2>nul
echo Your saved channels/settings/cache in %%LOCALAPPDATA%%\NighthawkRF are preserved.
start "" cmd /c "timeout /t 2 /nobreak >nul & rmdir /s /q \"%INSTALL_DIR%\""
exit /b 0
