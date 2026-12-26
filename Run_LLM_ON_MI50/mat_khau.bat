@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ==========================================================
echo   CAI DAT / DOI MAT KHAU QUAN TRI MI50 AI LOCAL (ac.db)
echo ==========================================================
python "%~dp0mat_khau.py" %*
if errorlevel 1 (
    echo [LOI] Khong mo duoc app mat_khau.py. Hay kiem tra Python 3 tren Windows.
    pause
)
