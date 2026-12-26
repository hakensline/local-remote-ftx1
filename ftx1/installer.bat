@echo off
chcp 65001 >nul
title LOCAL REMOTE FTX-1 - installation
cd /d "%~dp0"

rem L'environnement Python est créé HORS de OneDrive (des milliers de petits fichiers à ne pas synchroniser)
set "VENV=%LOCALAPPDATA%\LocalRemoteFTX1\venv"

echo.
echo  === LOCAL REMOTE FTX-1 : installation ===
echo.

rem Choisir une version de Python compatible (ft8lib existe pour 3.11 a 3.14)
set "PYV="
for %%v in (3.14 3.13 3.12 3.11) do (
    if not defined PYV (
        py -%%v -c "import sys" >nul 2>&1 && set "PYV=%%v"
    )
)
if not defined PYV (
    echo  Aucun Python 3.11 a 3.14 trouve sur ce PC.
    echo.
    echo  Installez Python 3.14 : https://www.python.org/downloads/windows/
    echo  ou dans une invite de commandes :  winget install Python.Python.3.14
    echo  Puis relancez installer.bat
    echo.
    pause
    exit /b 1
)
echo  Python %PYV% trouve.

if exist "%VENV%\Scripts\python.exe" (
    "%VENV%\Scripts\python.exe" -c "import sys; sys.exit(0 if sys.version.startswith('%PYV%') else 1)" >nul 2>&1
    if errorlevel 1 (
        echo  Ancien environnement avec une autre version de Python : on le recree.
        rmdir /s /q "%VENV%"
    )
)
if not exist "%VENV%\Scripts\python.exe" (
    echo  Creation de l'environnement dans %VENV% ...
    py -%PYV% -m venv "%VENV%"
    if errorlevel 1 (
        echo  Echec de la creation de l'environnement.
        pause
        exit /b 1
    )
)

echo  Installation des bibliotheques (quelques minutes la premiere fois)...
"%VENV%\Scripts\python.exe" -m pip install --upgrade pip --disable-pip-version-check -q
"%VENV%\Scripts\python.exe" -m pip install -r requirements.txt --disable-pip-version-check
if errorlevel 1 (
    echo.
    echo  Une bibliotheque n'a pas pu s'installer : voir le message ci-dessus.
    pause
    exit /b 1
)

echo.
echo  === Verification ===
"%VENV%\Scripts\python.exe" verifier.py
echo.
echo  Installation terminee. Pour demarrer : double-clic sur lancer.bat
pause
