@echo off
cd /d "%~dp0"
python "%~dp0UPDATE_NHANH.py" %*
if "%~1"=="" pause
