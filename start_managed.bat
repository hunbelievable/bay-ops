@echo off
REM Start the whole session: the health panel plus every capture service.
REM
REM   start_managed.bat              the play profile (everything, screens opened)
REM   start_managed.bat recording    another profile from [services.profiles] in
REM                                  config.toml / config.example.toml
REM
REM Nothing here leaves a window you can close by accident. The panel re-spawns
REM itself detached (--detach) and the services are detached too, so this
REM console exits as soon as everything is up. Output goes to logs\services\.
REM
REM Safe to run at any time: anything already running is adopted, never
REM restarted, and a second copy of a service is always refused. Services the
REM profile leaves out are stopped, capture services never.

cd /d "%~dp0"

REM The profile is picked on every start, so the plain shortcut always means
REM play: a recording day cannot leave the next league night half-started.
set PROFILE=%~1
if "%PROFILE%"=="" set PROFILE=play
python ops_config.py --profile %PROFILE% >nul
if errorlevel 1 (
  python ops_config.py --profile %PROFILE%
  echo.
  pause
  exit /b 1
)
echo Session profile: %PROFILE%

REM Ports come from config.toml (or config.example.toml) like everything else.
set API_PORT=7480
set SB_PORT=7485
set OPS_PORT=7481
for /f %%p in ('python ops_config.py --get ports.api') do set API_PORT=%%p
for /f %%p in ('python ops_config.py --get ports.scoreboard') do set SB_PORT=%%p
for /f %%p in ('python ops_config.py --get ports.ops') do set OPS_PORT=%%p
set OPEN_WINDOWS=yes
for /f %%v in ('python ops_config.py --profile-setting open_windows') do set OPEN_WINDOWS=%%v

python supervisor.py --start --detach
if errorlevel 1 (
  echo.
  echo The session did not start. The message above says why.
  echo.
  pause
  exit /b 1
)

if /i "%OPEN_WINDOWS%"=="no" (
  echo No screens opened for the %PROFILE% profile. Health panel: http://localhost:%OPS_PORT%/
  exit /b 0
)

REM Open the scoreboard, once api.py and the page service are actually listening -- it is spawned
REM before the panel serves but can take a few seconds to bind its port, and
REM opening it early lands on "can't reach this page". If it never comes up,
REM open the health panel instead: that is the page that says why.
REM ping, not timeout: timeout aborts with "Input redirection is not supported"
REM whenever stdin is redirected, which kills the rest of this script.
set tries=0
:wait_api
python -c "import socket; socket.create_connection(('127.0.0.1', %API_PORT%), 1)" 2>nul && python -c "import socket; socket.create_connection(('127.0.0.1', %SB_PORT%), 1)" 2>nul && goto open_scoreboard
set /a tries+=1
if %tries% geq 20 goto open_panel
ping -n 2 127.0.0.1 >nul
goto wait_api

:open_scoreboard
REM The Chrome windows set in config.toml ([[browser.windows]]), each on its
REM screen; with none configured, just the scoreboard wherever Chrome puts it.
python open_windows.py
if errorlevel 1 start "" http://localhost:%SB_PORT%/scoreboard
exit /b 0

:open_panel
echo The scoreboard (api.py or the page service) did not come up -- opening the health panel instead.
start "" http://localhost:%OPS_PORT%/
