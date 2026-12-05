@echo off
cd /d "%~dp0"

rem setup.bat drops cloudflared.exe next to this file rather than installing it, so look
rem here first; an installed copy on PATH still wins if there is no local one.
set "PATH=%~dp0;%PATH%"
rem The installer puts a private Git in .mingit\ when the machine has none.
if exist "%~dp0.mingit\cmd\git.exe" set "PATH=%~dp0.mingit\cmd;%PATH%"

rem --- update from GitHub -----------------------------------------------------------
rem Pulls the latest main before starting, so a copy on another machine stays current
rem without anyone opening a terminal. Fast-forward only: a local edit in the way, no
rem network, or no git at all just says so and starts the version already here. Keys
rem (.env), cloudflared.exe and outputs are untracked, so a pull never touches them.
if not exist .git goto :noUpdate
where git >nul 2>&1 || goto :noUpdate
echo Checking GitHub for updates...
git pull --ff-only origin main
if errorlevel 1 echo Could not update - starting the version already here.
:noUpdate

if not exist .env (
  echo No .env found - run setup.bat first.
  pause & exit /b 1
)

rem The installer's private Python (.python\) wins; otherwise a system one from setup.bat.
set PY=
if exist "%~dp0.python\python.exe" set PY="%~dp0.python\python.exe"
if not defined PY (py -3 --version >nul 2>&1 && set "PY=py -3")
if not defined PY (python --version >nul 2>&1 && set "PY=python")
if not defined PY (
  echo Python not found - run setup.bat first.
  pause & exit /b 1
)

rem open the browser a few seconds in, once the port is actually bound
start "" /b cmd /c "timeout /t 4 /nobreak >nul & start "" http://127.0.0.1:8787"
%PY% server.py
pause
