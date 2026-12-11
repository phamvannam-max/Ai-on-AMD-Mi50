# Hướng dẫn đưa dự án `mi50_ai_local_share_github` lên GitHub

Thư mục này đã được làm sạch toàn bộ thông tin cá nhân (IP nội bộ, tên miền, mật khẩu, tài khoản) và kèm sẵn `.gitignore` chặn file bí mật cục bộ (`config.local.json`, `*.env`).

---

## Cách 1 — Đẩy nhanh bằng script `PUSH_TO_GITHUB.bat` (Khuyên dùng)

1. Lên [GitHub → New repository](https://github.com/new):
   - **Repository name:** `mi50_ai_local_share_github`
   - Chọn **Public** (hoặc **Private**)
   - **KHÔNG** tick *"Add a README file"* / *".gitignore"* (vì dự án đã có sẵn).
   - Bấm **Create repository** và copy link HTTPS dạng:
     `https://github.com/<TEN_TAI_KHOAN>/mi50_ai_local_share_github.git`
2. Double-click **`PUSH_TO_GITHUB.bat`** trong thư mục `mi50_ai_local_share_github\`.
3. Dán link repository ở bước 1 → script tự động kiểm tra lại file sạch, `git init`, `git commit` và `git push -u origin main`.

*(Nếu Git hỏi đăng nhập trên Windows: chọn **Sign in with your browser** ở cửa sổ Git Credential Manager).*

---

## Cách 2 — Chạy lệnh Git thủ công (PowerShell / CMD)

```powershell
cd D:\_\ANTIGRAVITY\mi50_ai_local_share_github
git init
git branch -M main
git status   # Kiem tra khong co file config.local.json hay *.env nao lot vao
git add .
git commit -m "Initial release: MI50 AI Local Go + Python Hybrid"
git remote add origin https://github.com/<TEN_TAI_KHOAN>/mi50_ai_local_share_github.git
git push -u origin main
```

---

## Cách 3 — Dùng GitHub CLI (`gh`) (nếu đã cài `gh`)

```powershell
cd D:\_\ANTIGRAVITY\mi50_ai_local_share_github
git init
git branch -M main
git add .
git commit -m "Initial release: MI50 AI Local Go + Python Hybrid"
gh repo create mi50_ai_local_share_github --public --source=. --remote=origin --push
```

---

## Checklist bảo mật trước khi Public Repo
- Không đặt mật khẩu / API Key / Cloudflare Token thật vào `.sh`, `.py`, `.go`, `.md`.
- Nếu từng chạy `DEPLOY_TO_UBUNTU.bat` trên máy cá nhân, file `windows_deploy/config.local.json` chứa IP/SSH đã được `.gitignore` tự động bỏ qua — luôn chạy `git status` kiểm tra lại lần cuối trước khi `push`.
