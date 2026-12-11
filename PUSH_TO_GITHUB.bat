@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ==================================================================
echo   DAY DU AN MI50_AI_LOCAL_SHARE_GITHUB LEN GITHUB
echo ==================================================================

where git >nul 2>&1
if errorlevel 1 (
  echo [LOI] May chua cai Git. Tai tai: https://git-scm.com/download/win
  pause
  exit /b 1
)

if exist "windows_deploy\config.local.json" (
  echo [CANH BAO] Phat hien windows_deploy\config.local.json ^(da co trong .gitignore, khong bi day^).
)

if not exist ".git" (
  git init
)
git branch -M main

git add .
echo.
echo === Danh sach file se dua len GitHub (kiem tra khong co config.local.json / *.env) ===
git status --short
echo.

set /p CONF="Xac nhan cac file tren deu sach thong tin ca nhan? [Y/n]: "
if /i "%CONF%"=="n" (
  echo Da huy.
  pause
  exit /b 0
)

git diff --cached --quiet
if errorlevel 1 (
  set /p CMSG="Nhap noi dung commit (Enter = Update MI50 AI Local Go+Python): "
  if "%CMSG%"=="" set "CMSG=Release MI50 AI Local (Go + Python Hybrid)"
  git commit -m "%CMSG%"
) else (
  git rev-parse --verify HEAD >nul 2>&1
  if errorlevel 1 git commit --allow-empty -m "Initial release: MI50 AI Local (Go + Python Hybrid)"
)

git remote get-url origin >nul 2>&1
if errorlevel 1 (
  set /p REPO_URL="Dan link GitHub Repo (vd: https://github.com/<USER>/mi50_ai_local_share_github.git): "
  if "%REPO_URL%"=="" (
    echo [LOI] Chua nhap link Repo! Xem GITHUB_UPLOAD_GUIDE.md.
    pause
    exit /b 1
  )
  git remote add origin "%REPO_URL%"
)

echo.
echo -> Dang push len GitHub (nhanh main)...
git push -u origin main
if errorlevel 1 (
  echo [LOI] Push that bai. Kiem tra quyen dang nhap GitHub hoac link remote.
) else (
  echo [OK] Da day mi50_ai_local_share_github len GitHub thanh cong!
)
pause
