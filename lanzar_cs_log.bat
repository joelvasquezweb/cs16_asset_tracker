@echo off
chcp 65001 >nul

set "CS_DIR=%~dp0"
set "EXE_PATH=%CS_DIR%hl.exe"

if not exist "%EXE_PATH%" (
    echo [ERROR] No se encontro hl.exe en: "%EXE_PATH%"
    pause
    exit /b 1
)

echo Iniciando Counter-Strike 1.6 y guardando la consola en qconsole.log...
start "" "%EXE_PATH%" -game cstrike -console -condebug
exit /b 0
