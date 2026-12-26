@echo off
chcp 65001 >nul
title LOCAL REMOTE FTX-1
cd /d "%~dp0"
set "VENV=%LOCALAPPDATA%\LocalRemoteFTX1\venv"

if not exist "%VENV%\Scripts\python.exe" (
    echo  Premier demarrage : installation...
    call installer.bat
    if not exist "%VENV%\Scripts\python.exe" exit /b 1
)

rem Pour proteger la page par un mot de passe, decommentez la ligne suivante :
rem set "REMOTE_TOKEN=mon-mot-de-passe"

"%VENV%\Scripts\python.exe" server.py
echo.
echo  Le serveur s'est arrete.
pause
