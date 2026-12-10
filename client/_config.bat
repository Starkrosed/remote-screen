@echo off
rem Shared config reader. Called from connect.bat / setup-server.bat with
rem delayed expansion enabled; leaves the values in the caller's environment.
rem No setlocal here on purpose.
rem
rem Optional argument: a target name, i.e. targets\<name>.ini.  It is parsed
rem after config.ini, so it only has to override the fields that differ.

set "TGT=%~1"
set "TARGET_NAME="
set "CFG=%~dp0..\config.ini"
if not exist "%CFG%" (
    echo [x] config.ini not found at "%CFG%" - copy config.example.ini to config.ini first
    exit /b 1
)

set "HOST_LAN="
set "HOST_VPN="
set "SSH_USER="
set "PORT=8000"
set "SSH_KEY="
set "REMOTE_DIR=~/ssh-screen"
set "FPS=15"

call :parse "%CFG%"

if not "%TGT%"=="" (
    if not exist "%~dp0..\targets\%TGT%.ini" (
        echo [x] no targets\%TGT%.ini  -  available targets:
        if exist "%~dp0..\targets\*.ini" (
            for %%f in ("%~dp0..\targets\*.ini") do echo       %%~nf
        )
        exit /b 1
    )
    call :parse "%~dp0..\targets\%TGT%.ini"
    set "TARGET_NAME=%TGT%"
)

rem fall back to the key created by setup-key.bat
if not defined SSH_KEY if exist "%USERPROFILE%\.ssh\ssh_screen_ed25519" (
    set "SSH_KEY=%USERPROFILE%\.ssh\ssh_screen_ed25519"
)
exit /b 0

:parse
rem delims== : "KEY=value", no spaces around '=' (documented in config.ini)
for /f "usebackq eol=# tokens=1,* delims==" %%a in ("%~1") do (
    if /i "%%a"=="HOST_LAN"   set "HOST_LAN=%%b"
    if /i "%%a"=="HOST_VPN"   set "HOST_VPN=%%b"
    if /i "%%a"=="SSH_USER"   set "SSH_USER=%%b"
    if /i "%%a"=="PORT"       set "PORT=%%b"
    if /i "%%a"=="SSH_KEY"    set "SSH_KEY=%%b"
    if /i "%%a"=="REMOTE_DIR" set "REMOTE_DIR=%%b"
    if /i "%%a"=="FPS"        set "FPS=%%b"
)
exit /b 0
