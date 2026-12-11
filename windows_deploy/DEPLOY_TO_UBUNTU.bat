@echo off
cd /d "%~dp0"
python "%~dp0deploy_to_ubuntu.py"
if errorlevel 1 pause
