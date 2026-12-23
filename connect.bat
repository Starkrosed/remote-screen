@echo off
setlocal EnableExtensions EnableDelayedExpansion
title Remote Screen v3 - Connect

rem Usage:
rem   connect.bat              -> default host from config.ini
rem   connect.bat 60           -> default host at 60 fps
rem   connect.bat ***          -> targets\***.ini
rem   connect.bat *** 30       -> targets\***.ini at 30 fps

set "TGT="
set "GEAR_ARG="
if not "%~1"=="" (
    echo(%~1| findstr /r "^[0-9][0-9]*$" >nul
    if not errorlevel 1 (
        set "GEAR_ARG=%~1"
    ) else (
        set "TGT=%~1"
        set "GEAR_ARG=%~2"
    )
)

call "%~dp0client\_config.bat" "%TGT%"
if errorlevel 1 goto :fail_pause

set "HOST=%HOST_LAN%"
if not defined HOST set "HOST=%HOST_VPN%"
if not defined SSH_USER (
    echo  [x] SSH_USER is empty in config.ini
    goto :fail_pause
)
if not defined HOST (
    echo  [x] HOST_LAN is empty in config.ini
    goto :fail_pause
)

set "GEAR=%FPS%"
if defined GEAR_ARG set "GEAR=%GEAR_ARG%"

set "SSHOPT=-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=8"
if defined SSH_KEY set "SSHOPT=%SSHOPT% -i "%SSH_KEY%" -o IdentitiesOnly=yes"
set "TARGET=%SSH_USER%@%HOST%"
title Remote Screen v3 - %TARGET% (%GEAR% fps)

rem Locate local Python for direct physical-NIC TCP_NODELAY proxy + Windows clipboard sync
set "PYEXE="
for /f "delims=" %%p in ('where python 2^>nul') do if not defined PYEXE set "PYEXE=%%p"

rem Auto-discover active host IP (falls back from HOST_LAN -> direct cable -> hotspot -> <user>.local -> VPN)
if defined PYEXE if exist "%~dp0client\find_host.py" (
    for /f "usebackq delims=" %%h in (`call "%PYEXE%" "%~dp0client\find_host.py" "%HOST%" "%SSH_USER%" "%HOST_VPN%" 2^>nul`) do (
        if not "%%h"=="" set "HOST=%%h"
    )
)
set "TARGET=%SSH_USER%@%HOST%"
title Remote Screen v3 - %TARGET% (%GEAR% fps)

rem Persistent local random auth token so existing browser tabs auto-reconnect seamlessly
set "TOKFILE=%~dp0client\.screen_token"
set "TOKEN="
if exist "%TOKFILE%" set /p TOKEN=<"%TOKFILE%"
if not defined TOKEN (
    if defined PYEXE (
        for /f "usebackq delims=" %%t in (`call "%PYEXE%" -c "import secrets; print(secrets.token_hex(16))"`) do set "TOKEN=%%t"
    ) else (
        set "TOKEN=%RANDOM%%RANDOM%%RANDOM%%RANDOM%"
    )
    >"%TOKFILE%" echo !TOKEN!
)

echo.
echo  ====================================================
echo    Remote Screen v3  ^|  %TARGET%  ^|  %GEAR% fps
echo  ====================================================
echo.
echo  [1/4] Checking SSH access ...
ssh %SSHOPT% %TARGET% "test -f %REMOTE_DIR%/screen_server.py" >nul 2>&1
if errorlevel 1 (
    echo        screen_server.py not found on %TARGET%:%REMOTE_DIR%
    echo        Run deploy.bat %TGT% first.
    goto :fail
)

echo  [2/4] Starting v3 server ...
ssh %SSHOPT% %TARGET% "cd %REMOTE_DIR% && SSH_SCREEN_BIND=0.0.0.0 SSH_SCREEN_PORT=%PORT% SSH_SCREEN_FPS=%GEAR% SSH_SCREEN_TOKEN=%TOKEN% bash start.sh"
if errorlevel 1 goto :fail

echo  [3/4] Opening local low-latency forwarder on 127.0.0.1:%PORT% ...
for /f "tokens=5" %%p in ('netstat -ano ^| findstr /c:"127.0.0.1:%PORT%" ^| findstr /c:"LISTENING"') do (
    taskkill /f /pid %%p >nul 2>&1
)

set "MODE_USED=direct-lan"
if defined PYEXE (
    start "lan-proxy" /min "%PYEXE%" "%~dp0client\lan_proxy.py" %PORT% %HOST% %PORT% "%TOKEN%"
) else (
    set "MODE_USED=ssh-tunnel"
    start "ssh-tunnel" /min ssh %SSHOPT% -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -L %PORT%:127.0.0.1:%PORT% %TARGET%
)

set "HEALTH="
for /l %%i in (1,1,12) do (
    if not "!HEALTH!"=="ok" (
        for /f "delims=" %%h in ('curl.exe -s -m 2 "http://127.0.0.1:%PORT%/health?token=%TOKEN%" 2^>nul') do set "HEALTH=%%h"
        if not "!HEALTH!"=="ok" ping -n 2 127.0.0.1 >nul
    )
)

if not "%HEALTH%"=="ok" if "%MODE_USED%"=="direct-lan" (
    echo        Direct LAN port blocked; falling back to SSH tunnel ...
    for /f "tokens=5" %%p in ('netstat -ano ^| findstr /c:"127.0.0.1:%PORT%" ^| findstr /c:"LISTENING"') do (
        taskkill /f /pid %%p >nul 2>&1
    )
    set "MODE_USED=ssh-tunnel"
    start "ssh-tunnel" /min ssh %SSHOPT% -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 -L %PORT%:127.0.0.1:%PORT% %TARGET%
    for /l %%i in (1,1,10) do (
        if not "!HEALTH!"=="ok" (
            for /f "delims=" %%h in ('curl.exe -s -m 2 "http://127.0.0.1:%PORT%/health?token=%TOKEN%" 2^>nul') do set "HEALTH=%%h"
            if not "!HEALTH!"=="ok" ping -n 2 127.0.0.1 >nul
        )
    )
)

echo  [4/4] Transport: %MODE_USED%   Health: %HEALTH%
if not "%HEALTH%"=="ok" goto :fail

start "" "http://127.0.0.1:%PORT%/?token=%TOKEN%"
echo.
echo  Ready: http://127.0.0.1:%PORT%/?token=%TOKEN%
echo  Close the minimized "%MODE_USED%" window to disconnect.
ping -n 4 127.0.0.1 >nul
exit /b 0

:fail
echo.
echo  [x] Startup failed. Remote log:
ssh %SSHOPT% %TARGET% "tail -n 25 %REMOTE_DIR%/ssh-screen.log" 2>nul
:fail_pause
pause
exit /b 1
