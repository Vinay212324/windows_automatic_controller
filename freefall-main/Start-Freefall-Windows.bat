@echo off
setlocal
title Freefall for Windows Launcher

set "ROOT=%~dp0"
set "PY=%ROOT%.venv\Scripts\python.exe"
set "FF=%ROOT%.venv\Scripts\freefall.exe"
set "UI_SCRIPT=%ROOT%windows_ui\server.py"
set "UI_URL=http://127.0.0.1:8787"

if not exist "%PY%" (
    echo [ERROR] Virtual environment not found at %PY%
    pause
    exit /b 1
)

echo Checking Ollama local AI server (port 11434)...
powershell -NoProfile -Command "try { $c = New-Object Net.Sockets.TcpClient('127.0.0.1', 11434); $c.Close(); exit 0 } catch { exit 1 }" >nul 2>&1
if errorlevel 1 (
    if exist "%LOCALAPPDATA%\Programs\Ollama\ollama.exe" (
        echo Starting Ollama server...
        start "Ollama" /min "%LOCALAPPDATA%\Programs\Ollama\ollama.exe" serve
        timeout /t 2 /nobreak >nul
    )
) else (
    echo Ollama server is already running.
)

echo Checking Freefall Brain WebSocket server (port 8765)...
powershell -NoProfile -Command "try { $c = New-Object Net.Sockets.TcpClient('127.0.0.1', 8765); $c.Close(); exit 0 } catch { exit 1 }" >nul 2>&1
if errorlevel 1 (
    echo Starting Freefall Brain server on ws://127.0.0.1:8765/v1/session ...
    start "Freefall Brain" /min "%FF%" serve --provider ollama:moondream --decider local --host 127.0.0.1 --port 8765
) else (
    echo Freefall Brain server is already running.
)

echo Checking Freefall Windows UI server (port 8787)...
powershell -NoProfile -Command "try { $c = New-Object Net.Sockets.TcpClient('127.0.0.1', 8787); $c.Close(); exit 0 } catch { exit 1 }" >nul 2>&1
if errorlevel 1 (
    echo Starting Freefall for Windows UI on %UI_URL% ...
    start "Freefall Windows UI" /min "%PY%" "%UI_SCRIPT%"
    timeout /t 2 /nobreak >nul
) else (
    echo Freefall Windows UI server is already running.
)

echo Starting Freefall floating voice status popup...
powershell -NoProfile -Command "Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*overlay.py*' } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }" >nul 2>&1
if exist "%ROOT%.venv\Scripts\pythonw.exe" (
    start "" "%ROOT%.venv\Scripts\pythonw.exe" "%ROOT%windows_ui\overlay.py"
) else (
    start "Freefall Popup" /min "%PY%" "%ROOT%windows_ui\overlay.py"
)

set "EDGE=C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
if not exist "%EDGE%" set "EDGE=C:\Program Files\Microsoft\Edge\Application\msedge.exe"

if exist "%EDGE%" (
    echo Opening Freefall for Windows desktop window...
    start "" "%EDGE%" --app=%UI_URL% --window-size=1320,860
) else (
    echo Opening Freefall for Windows in default browser...
    start "" "%UI_URL%"
)

exit /b 0
