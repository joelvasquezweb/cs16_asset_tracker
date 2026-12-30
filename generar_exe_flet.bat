@echo off
chcp 65001 >nul
setlocal

set "SCRIPT_DIR=%~dp0"
cd /d "%SCRIPT_DIR%"

if not exist "requirements.txt" (
    echo [ERROR] No se encontro requirements.txt en "%SCRIPT_DIR%".
    pause
    exit /b 1
)

for %%F in (cs16_asset_tracker_flet.py cs16_core.py cs16_data.py cs16_texts.py) do (
    if not exist "%%F" (
        echo [ERROR] No se encontro %%F en "%SCRIPT_DIR%".
        pause
        exit /b 1
    )
)

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [ERROR] Python no esta disponible en el PATH del sistema.
    pause
    exit /b 1
)

python -c "import sys; sys.exit(sys.version_info < (3, 11))"
if %errorlevel% neq 0 (
    echo [ERROR] Se necesita Python 3.11 o superior.
    pause
    exit /b 1
)

echo [1/2] Instalando dependencias desde requirements.txt...
python -m pip install -r requirements.txt
if %errorlevel% neq 0 (
    echo [ERROR] Fallo la instalacion de dependencias.
    pause
    exit /b 1
)

echo [2/2] Generando el ejecutable con flet pack...
flet pack cs16_asset_tracker_flet.py --name cs16_asset_tracker --product-name "CS16 Asset Tracker" --file-version 1.0.0.0 --product-version 1.0.0.0 --file-description "CS 1.6 Asset & Server Tracker - por Joel Vasquez (pity alvarez / joelvasquezweb)" --company-name "Joel Vasquez" --copyright "(c) 2026 Joel Vasquez - GameBanana: gamebanana.com/members/1778923 - GitHub: github.com/joelvasquezweb" --yes
if %errorlevel% neq 0 (
    echo [ERROR] Fallo la generacion del ejecutable con flet pack.
    pause
    exit /b 1
)

echo.
echo Proceso finalizado. Revisa la carpeta "dist" para encontrar el .exe generado.
pause
exit /b 0
