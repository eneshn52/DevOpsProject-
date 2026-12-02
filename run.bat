@echo off
rem Start the Django workspace locally: database, Ollama, web server and specialist worker.
rem Usage: run.bat           (PostgreSQL in Docker, settings from .env if present)
rem        run.bat sqlite    (local SQLite database, no Docker needed)
setlocal
cd /d "%~dp0"
if "%~1"==":worker" goto :worker

rem Only one server can own port 8000; reuse it instead of starting a second copy.
netstat -ano | findstr /r /c:"127\.0\.0\.1:8000 .*LISTENING" >nul
if not errorlevel 1 (
    echo The server is already running at http://127.0.0.1:8000/
    start "" "http://127.0.0.1:8000/"
    exit /b 0
)

if not exist "venv\Scripts\python.exe" (
    echo Creating virtual environment...
    python -m venv venv || goto :error
)
set "PYTHON=venv\Scripts\python.exe"

echo Installing requirements...
"%PYTHON%" -m pip install --quiet --disable-pip-version-check -r requirements.txt || goto :error

rem Settings read environment variables only, so load KEY=VALUE pairs from .env.
if exist ".env" (
    for /f "usebackq eol=# tokens=1,* delims==" %%A in (".env") do set "%%A=%%B"
)
if /i "%~1"=="sqlite" (
    set "USE_SQLITE=True"
) else (
    call :database || goto :error
)

call :ollama

echo Applying migrations...
"%PYTHON%" manage.py migrate || goto :error

if exist "worker\config.json" (
    echo Starting the specialist worker in its own window...
    start "Specialist worker" cmd /k ""%~f0" :worker"
) else (
    echo No worker\config.json found; copy worker\config.example.json to enable heartbeats.
)

echo Starting server at http://127.0.0.1:8000/  (press Ctrl+C to stop)
start "" "http://127.0.0.1:8000/"
"%PYTHON%" manage.py runserver 127.0.0.1:8000
goto :eof

:database
rem Start Docker Desktop when needed, then the PostgreSQL container, and wait until it is healthy.
docker info >nul 2>&1
if not errorlevel 1 goto :compose
if not exist "%ProgramFiles%\Docker\Docker\Docker Desktop.exe" (
    echo Docker Desktop is not installed. Install it, or run: run.bat sqlite
    exit /b 1
)
echo Starting Docker Desktop...
start "" "%ProgramFiles%\Docker\Docker\Docker Desktop.exe"
set /a TRIES=0
:wait_docker
timeout /t 3 /nobreak >nul
docker info >nul 2>&1
if not errorlevel 1 goto :compose
set /a TRIES+=1
if %TRIES% lss 60 goto :wait_docker
echo Docker did not start within 3 minutes.
exit /b 1
:compose
echo Starting PostgreSQL container...
set "ENV_FILE="
if exist ".env.docker" set "ENV_FILE=--env-file .env.docker"
docker compose %ENV_FILE% up -d --wait db || exit /b 1
exit /b 0

:ollama
rem The worker only sends heartbeats while Ollama answers, so start it if it is not running.
tasklist /fi "imagename eq ollama.exe" | find /i "ollama.exe" >nul
if not errorlevel 1 exit /b 0
where ollama >nul 2>&1
if errorlevel 1 (
    echo Ollama is not installed; the agent will show Offline until it is available.
    exit /b 0
)
echo Starting Ollama...
start "Ollama" /min ollama serve
exit /b 0

:worker
rem Runs in its own window: wait for the web server, then send heartbeats until the window is closed.
title Specialist worker
echo Waiting for the server at http://127.0.0.1:8000/ ...
:wait_server
curl -s -o nul -m 5 http://127.0.0.1:8000/api/agents/ || (timeout /t 2 /nobreak >nul & goto :wait_server)
venv\Scripts\python.exe worker\worker.py --config worker\config.json --sign-off
goto :eof

:error
echo.
echo Startup failed. If PostgreSQL is not running, try: run.bat sqlite
pause
exit /b 1
