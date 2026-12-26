@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ======================================================================
echo   CAI DAT NHANH HE THONG AI LOCAL DA NEN TANG (GPU & CPU + RAM)
echo ======================================================================
echo   Chon che do phan cung & he dieu hanh trien khai:
echo.
echo   [1] Ubuntu / Debian + GPU AMD MI50 (ROCm gfx906 - Mac dinh)
echo   [2] Ubuntu / Debian - CHI DUNG CPU + RAM (Khong can VGA roi)
echo   [3] Windows (Chay truc tiep tren may nay - CPU + RAM lon)
echo   [4] macOS (Apple Silicon M1-M4 / Intel - Tao bo cai 1 lenh CAI_DAT_MACOS.sh)
echo ======================================================================
set "INST_CHOICE=1"
set /p "INST_CHOICE=Nhap lua chon [1-4, mac dinh 1]: "
if "%INST_CHOICE%"=="" set "INST_CHOICE=1"

if "%INST_CHOICE%"=="3" (
    python "%~dp0cai_dat_he_thong_moi.py" --mode windows_cpu
    pause
    exit /b %errorlevel%
)
if "%INST_CHOICE%"=="4" (
    python "%~dp0cai_dat_he_thong_moi.py" --mode macos
    pause
    exit /b %errorlevel%
)

echo -> Dang kiem tra Python & thu vien SSH (paramiko)...
python -c "import paramiko" >nul 2>&1
if errorlevel 1 (
    python -m pip install -q paramiko
)

if "%INST_CHOICE%"=="2" (
    echo -> Mo trinh cai dat Ubuntu/Debian CHE DO CPU + RAM (Khong can VGA roi)...
    python "%~dp0cai_dat_he_thong_moi.py" --mode cpu
) else (
    echo -> Mo trinh cai dat Ubuntu/Debian CHE DO GPU AMD MI50 (ROCm gfx906)...
    python "%~dp0cai_dat_he_thong_moi.py" --mode gpu
)
if errorlevel 1 (
    echo [LOI] Khong khoi dong duoc trinh cai dat. Hay kiem tra Python 3 tren Windows.
    pause
)
