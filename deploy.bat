@echo off
setlocal EnableExtensions EnableDelayedExpansion
title Remote Screen v3 - Deploy Server

rem Usage:
rem   deploy.bat               -> deploy to default host from config.ini and connect
rem   deploy.bat ***           -> deploy to targets\***.ini and connect

set "TGT=%~1"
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

set "SSHOPT=-o BatchMode=yes -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10"
if defined SSH_KEY set "SSHOPT=%SSHOPT% -i "%SSH_KEY%" -o IdentitiesOnly=yes"
set "TARGET=%SSH_USER%@%HOST%"
set "SRC=%~dp0server"

echo.
echo  ====================================================
echo    Deploy Remote Screen v3 -> %TARGET%:%REMOTE_DIR%
echo  ====================================================
echo.

if not exist "%SRC%\screen_server.py" (
    echo  [x] "%SRC%\screen_server.py" not found
    goto :fail_pause
)

echo  [1/4] Checking SSH access ...
ssh %SSHOPT% %TARGET% "mkdir -p %REMOTE_DIR%" >nul 2>&1
if errorlevel 1 (
    echo        Cannot log in to %TARGET%.
    echo        Run client\setup-key.bat %TGT% once or check config.ini.
    goto :fail_pause
)

echo  [2/4] Uploading v3 server files ...
scp %SSHOPT% "%SRC%\screen_server.py" "%SRC%\media_encoder.py" "%SRC%\x11_input.py" "%SRC%\clipboard_sync.py" "%SRC%\ws_proto.py" "%SRC%\web_ui.html" "%SRC%\start.sh" "%SRC%\stop.sh" "%SRC%\status.sh" "%SRC%\install.sh" "%SRC%\ssh-screen.service" %TARGET%:%REMOTE_DIR%/ || goto :fail_pause
ssh %SSHOPT% %TARGET% "sed -i 's/\r$//' %REMOTE_DIR%/*.sh %REMOTE_DIR%/*.py && chmod +x %REMOTE_DIR%/*.sh" || goto :fail_pause

echo  [3/4] Running server preflight check ...
ssh %SSHOPT% %TARGET% "cd %REMOTE_DIR% && sh install.sh" > "%~dp0client\.inst.txt" 2>&1
type "%~dp0client\.inst.txt"
findstr /c:"MISSING" "%~dp0client\.inst.txt" >nul
if errorlevel 1 goto :deps_ok

echo.
echo  Some packages are missing on %HOST% (requires sudo password once).
choice /c yn /n /m "  Install missing dependencies now? [y/n] "
if errorlevel 2 goto :deps_skip
ssh -t %SSHOPT% %TARGET% "sudo apt update && sudo apt install -y python3-pil libx11-6 libxtst6 libxfixes3 libxext6 xclip && cd %REMOTE_DIR% && sh install.sh"
if errorlevel 1 goto :fail_clean
goto :deps_ok

:deps_skip
echo  [!] Skipped dependency installation. Continuing anyway ...

:deps_ok
del "%~dp0client\.inst.txt" >nul 2>&1

echo.
echo  [4/4] Restarting server and opening desktop ...
call "%~dp0connect.bat" "%TGT%"
exit /b %errorlevel%

:fail_clean
del "%~dp0client\.inst.txt" >nul 2>&1
:fail_pause
echo.
echo  [!] Deployment failed.
pause
exit /b 1
