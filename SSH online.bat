@echo off
chcp 65001 >nul
title MI50 AI Local - Cap nhat Code Online (Cloudflare SSH)
cd /d "%~dp0"

where python >nul 2>&1
if errorlevel 1 (
    echo [LOI] May Windows chua cai Python 3! Hay cai Python 3 (tick Add to PATH) roi mo lai file nay.
    pause
    exit /b 1
)

python "MI50_Relay_Hub\ssh_online_updater.py"
if errorlevel 1 (
    echo.
    echo [LOI] Ung dung cap nhat online ket thuc bat thuong.
    pause
)
