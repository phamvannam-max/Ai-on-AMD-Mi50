@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ==========================================================
echo   CAI DAT NHANH HE THONG MI50 AI LOCAL (UBUNTU / DEBIAN)
echo ==========================================================
echo -> Dang kiem tra Python & thu vien SSH (paramiko)...
python -c "import paramiko" >nul 2>&1
if errorlevel 1 (
    python -m pip install -q paramiko
)
python "%~dp0cai_dat_he_thong_moi.py"
if errorlevel 1 (
    echo [LOI] Khong khoi dong duoc trinh cai dat. Hay kiem tra Python 3 tren Windows.
    pause
)
