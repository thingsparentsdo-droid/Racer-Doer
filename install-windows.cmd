@echo off
setlocal
if exist "%~dp0dist\racer-installer.exe" (
    "%~dp0dist\racer-installer.exe" %*
    exit /b %errorlevel%
)
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-windows.ps1" %*
