@echo off
setlocal EnableExtensions EnableDelayedExpansion
title ssh-screen - create an SSH key

rem   setup-key.bat             -> target from config.ini
rem   setup-key.bat ***         -> targets\***.ini
set "TGT=%~1"
if /i "%TGT%"=="lan" set "TGT="
if /i "%TGT%"=="vpn" set "TGT="

call "%~dp0_config.bat" "%TGT%"
if errorlevel 1 goto :pause
if not defined SSH_USER (
    echo [x] SSH_USER is empty in config.ini
    goto :pause
)
if not defined HOST_LAN if not defined HOST_VPN (
    echo [x] set HOST_LAN and/or HOST_VPN in config.ini
    goto :pause
)

set "KEY=%USERPROFILE%\.ssh\ssh_screen_ed25519"
if exist "%KEY%" (
    echo Using the existing key %KEY%
) else (
    echo Creating %KEY%
    if not exist "%USERPROFILE%\.ssh" mkdir "%USERPROFILE%\.ssh"
    ssh-keygen -t ed25519 -N "" -C "ssh-screen" -f "%KEY%"
    if errorlevel 1 goto :pause
)

set "ROUTE=%~2"
set "HOST=%HOST_LAN%"
if /i "%ROUTE%"=="vpn" set "HOST=%HOST_VPN%"
if not defined HOST set "HOST=%HOST_VPN%"
echo.
echo Copying the public key to %SSH_USER%@%HOST%   (password asked once)
type "%KEY%.pub" | ssh -o StrictHostKeyChecking=accept-new %SSH_USER%@%HOST% "mkdir -p ~/.ssh && chmod 700 ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && echo key-added"
if errorlevel 1 (
    echo.
    echo [x] could not log in to %HOST%.  Check the address and the password.
    goto :pause
)

echo.
echo Done.  Leave SSH_KEY empty in config.ini - the launcher picks this key up.
if defined TARGET_NAME (
    echo Remember to do the same for the other target:  setup-key.bat ^<other target^>
)

:pause
pause
exit /b 0
