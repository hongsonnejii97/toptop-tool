@echo off
chcp 65001 >nul
cd /d "%~dp0"

set "NEED_SETUP=0"

if not exist ".venv\Scripts\python.exe" (
    set "NEED_SETUP=1"
) else (
    ".venv\Scripts\python.exe" -c "import fastapi, uvicorn, streamlink, yt_dlp, imageio_ffmpeg" >nul 2>&1
    if errorlevel 1 (
        echo [TopTop Live Studio] Phat hien .venv bi hong hoac copy tu may khac. Dang xoa va tao lai...
        rmdir /s /q ".venv" 2>nul
        set "NEED_SETUP=1"
    )
)

if "%NEED_SETUP%"=="1" goto :setup
goto :run

:setup
set "SYS_PY="

python -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1
if not errorlevel 1 set "SYS_PY=python"

if not defined SYS_PY (
    py -3 -c "import sys; assert sys.version_info >= (3, 10)" >nul 2>&1
    if not errorlevel 1 set "SYS_PY=py -3"
)

if not defined SYS_PY (
    echo.
    echo [LOI] May nay chua cai Python 3.10+ hoac chua them Python vao PATH!
    echo Hay tai Python 3.11 - 3.13 tai: https://www.python.org/downloads/
    echo Luu y: nho tick o "Add python.exe to PATH" khi cai dat, sau do chay lai start.bat.
    echo.
    pause
    exit /b 1
)

echo [TopTop Live Studio] Dang tao moi truong Python moi bang %SYS_PY%...
%SYS_PY% -m venv .venv
if errorlevel 1 (
    echo [LOI] Khong the tao moi truong .venv.
    pause
    exit /b 1
)

echo [TopTop Live Studio] Dang cai dat thu vien va FFmpeg (lan dau mat 1-2 phut)...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
    echo [LOI] Cai dat thu vien that bai. Hay kiem tra ket noi mang roi thu lai.
    pause
    exit /b 1
)

:run
".venv\Scripts\python.exe" run.py %*
pause
