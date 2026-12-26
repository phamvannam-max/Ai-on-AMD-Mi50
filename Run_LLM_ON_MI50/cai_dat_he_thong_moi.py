#!/usr/bin/env python3
"""
cai_dat_he_thong_moi.py - Trinh cai dat nhanh he thong MI50 AI Local cho Ubuntu/Debian tu Windows.
Chay qua CAI_DAT_HE_THONG_MOI.bat:
- Nhap Ten may (Hostname/Nhan), IP may Ubuntu/Debian, User SSH, Mat khau may & Xac nhan cai dat.
- Hien thi giao dien truc quan % tien do (0-100%), danh sach tung phan dang cai va log SSH thoi gian thuc.
- Phat am thanh thong bao khi cai dat hoan tat hoac bao loi.
"""

import ipaddress
import os
import posixpath
import re
import shlex
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, scrolledtext, ttk

try:
    import winsound
except ImportError:
    winsound = None

try:
    import paramiko  # type: ignore
except ImportError:
    paramiko = None


SCRIPT_DIR = Path(__file__).resolve().parent
SKIP_NAMES = {"ac.db", "mi50_ui_config.json", "mi50-go-edge", "mi50-gateway"}
SKIP_DIRS = {"__pycache__", ".git", ".venv"}
SKIP_EXTS = {".pyc"}

STAGES = [
    (0, "Kiem tra SSH, OS (Ubuntu/Debian) & GPU MI50"),
    (1, "Truyen ma nguon he thong qua SFTP"),
    (2, "Cai goi he thong, Python3, Go & don ban cu"),
    (3, "Cau hinh GRUB PCIe/AER, Boot Guardian & ROCm"),
    (4, "Bien dich Engine llama.cpp (ROCm gfx906)"),
    (5, "Bien dich Go Edge & cai Systemd (Hub, Agent, Fan)"),
    (6, "Kiem tra he thong (:8000) & Hoan tat"),
]


def _ensure_paramiko():
    global paramiko
    if paramiko is not None:
        return paramiko
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "paramiko"])
    import paramiko as _pm  # type: ignore
    paramiko = _pm
    return paramiko


def play_notification_sound(success: bool = True):
    """Phat am thanh thong bao tren Windows (khong chan UI thread)."""
    def _worker():
        if winsound is None:
            sys.stdout.write("\a")
            sys.stdout.flush()
            return
        try:
            if success:
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
                for freq, dur in ((523, 120), (659, 120), (784, 130), (1046, 260)):
                    winsound.Beep(freq, dur)
            else:
                winsound.MessageBeep(winsound.MB_ICONHAND)
                for freq, dur in ((392, 160), (294, 280)):
                    winsound.Beep(freq, dur)
        except Exception:
            try:
                winsound.MessageBeep(-1)
            except Exception:
                pass

    threading.Thread(target=_worker, daemon=True).start()


def collect_upload_files(source_dir: Path) -> list:
    """Thu thap danh sach file sach de day sang Ubuntu/Debian (loai bo ac.db, config ca nhan, cache)."""
    items = []
    for p in sorted(source_dir.rglob("*")):
        if not p.is_file():
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        if p.name in SKIP_NAMES or p.suffix.lower() in SKIP_EXTS:
            continue
        rel = p.relative_to(source_dir).as_posix()
        items.append((p, rel))
    return items


def validate_inputs(machine_name: str, ip: str, user: str, password: str) -> str:
    """Kiem tra thong tin dau vao truoc khi xac nhan cai dat; tra ve chuoi loi hoac '' neu hop le."""
    m = (machine_name or "").strip()
    if not m or not re.match(r"^[a-zA-Z0-9._-]{2,64}$", m):
        return "Ten may phai tu 2-64 ky tu (chi gom chu, so, dau '.', '-', '_')."
    try:
        ipaddress.ip_address((ip or "").strip())
    except ValueError:
        return "Dia chi IP Ubuntu/Debian khong hop le (vd: 192.168.1.50)."
    u = (user or "").strip()
    if not u or not re.match(r"^[a-zA-Z0-9_.-]{1,32}$", u):
        return "Ten User SSH khong hop le (vd: ai, ubuntu, debian, root)."
    if not password:
        return "Vui long nhap Mat khau may (SSH & sudo)."
    return ""


def parse_cf_tunnel_input(cmd_or_token: str, public_domain: str = "") -> tuple:
    """Trich xuat Cloudflare Tunnel token (Step 2 service install, Step 3 --token, hoac token) va ten mien viet lien."""
    raw = str(cmd_or_token or "").strip()
    dom = str(public_domain or "").strip()
    if dom:
        dom = re.sub(r"^https?://", "", dom, flags=re.IGNORECASE).split("/")[0].strip().lower()
        if any(ch.isspace() for ch in dom) or not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", dom):
            raise ValueError("Ten mien cong khai phai viet lien khong dau cach (vd: llm.tenmiencuaban.com).")
    if not raw:
        return "", dom
    tok = ""
    m_ey = re.search(r"\b(eyJ[a-zA-Z0-9_=-]{16,})\b", raw)
    if m_ey:
        tok = m_ey.group(1)
    else:
        m_flag = re.search(r"--token(?:=|\s+)[\"']?([a-zA-Z0-9_=-]{20,})[\"']?", raw)
        if m_flag:
            tok = m_flag.group(1)
        else:
            parts = [x.strip("\"'") for x in raw.split() if x.strip()]
            if len(parts) == 1 and re.match(r"^[a-zA-Z0-9_=-]{20,}$", parts[0]):
                tok = parts[0]
            else:
                for i, p in enumerate(parts):
                    if p == "install" and i + 1 < len(parts) and re.match(r"^[a-zA-Z0-9_=-]{20,}$", parts[i + 1]):
                        tok = parts[i + 1]
                        break
    if not tok:
        if "pkg.cloudflare.com" in raw or "apt-get install cloudflared" in raw:
            raise ValueError("Ban moi dan Buoc 1 (Install cloudflared). Hay dan them lenh Buoc 2 ('sudo cloudflared service install ...') hoac Buoc 3 ('cloudflared tunnel run --token ...')!")
        raise ValueError("Token / cau lenh Cloudflare Tunnel khong hop le (dan lenh Buoc 2 'sudo cloudflared service install ...', Buoc 3 'cloudflared tunnel run --token ...' hoac token).")
    return tok, dom


def parse_progress_line(line: str, current_pct: int, current_stage: int):
    """Phan tich dong log SSH de cap nhat % tien do va phan dang cai."""
    m_st = re.search(r"@@MI50_STAGE:(\d+):(\d+):(.+?)@@", line)
    if m_st:
        st_idx = max(0, min(len(STAGES) - 1, int(m_st.group(1))))
        pct = max(current_pct, min(100, int(m_st.group(2))))
        desc = m_st.group(3).strip()
        return st_idx, pct, desc

    # Theo doi tien do build CMake [ 45%] trong buoc bien dich llama.cpp
    m_cm = re.match(r"^\s*\[\s*(\d{1,3})%\]", line)
    if m_cm and current_stage == 4:
        b_pct = max(0, min(100, int(m_cm.group(1))))
        mapped = 54 + int(b_pct * 0.22)
        return 4, max(current_pct, min(76, mapped)), f"Bien dich llama.cpp gfx906 ({b_pct}%)"

    low = line.lower()
    if "[1/5]" in line:
        return 2, max(current_pct, 24), "Dang cai goi he thong (apt, git, cmake, python3)..."
    if "[2/5]" in line:
        return 3, max(current_pct, 36), "Dang cau hinh GRUB chong loi PCIe AER & Boot Guardian..."
    if "[3/5]" in line:
        return 3, max(current_pct, 43), "Dang cai driver ROCm cho AMD MI50..."
    if "[4/5]" in line:
        return 4, max(current_pct, 53), "Dang tai/bien dich llama.cpp cho gfx906..."
    if "[5/5]" in line and current_stage >= 4:
        return 5, max(current_pct, 86), "Dang cai dich vu Fan PWM & Boot Guardian..."
    if "da xong go" in low or "mi50-go-edge" in low:
        return 5, max(current_pct, 83), "Dang bien dich Go Edge Gateway (:8000)..."
    if "hoan tat" in low and current_stage >= 5:
        return 6, max(current_pct, 96), "Dang kiem tra hoan tat he thong..."
    return None


def _build_cf_and_share_tail(cf_token: str, cf_domain: str, auto_share_key: bool, ip_hint: str = "", run_mode: str = "service") -> str:
    """Tao doan bash cai Cloudflare (Buoc 1 APT repo + Buoc 2 service / Buoc 3 manual) & tao Link Share."""
    q_cftok = shlex.quote(cf_token or "")
    q_cfdom = shlex.quote(cf_domain or "")
    q_iphint = shlex.quote(ip_hint or "127.0.0.1")
    auto_flag = "1" if auto_share_key else "0"
    rmode = "manual" if str(run_mode or "service").strip().lower() == "manual" else "service"
    return f"""
CF_TOKEN={q_cftok}
CF_DOMAIN={q_cfdom}
CF_RUN_MODE="{rmode}"
AUTO_SHARE_KEY="{auto_flag}"
IP_HINT={q_iphint}
if [ -n "$CF_TOKEN" ]; then
  echo "@@MI50_STAGE:6:94:Dang cai & ket noi Cloudflare Tunnel qua SSH...@@"
  if ! command -v cloudflared >/dev/null 2>&1; then
    run_root mkdir -p --mode=0755 /usr/share/keyrings
    if curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | run_root tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null && \\
       echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' | run_root tee /etc/apt/sources.list.d/cloudflared.list >/dev/null && \\
       run_root apt-get update && run_root apt-get install -y cloudflared; then
      echo "[OK] Da cai cloudflared tu kho chinh thuc Cloudflare APT."
    else
      wget -q -O /tmp/cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
      run_root dpkg -i /tmp/cloudflared.deb
      rm -f /tmp/cloudflared.deb
    fi
  fi
  if [ "$CF_RUN_MODE" = "manual" ]; then
    run_root systemctl stop cloudflared.service 2>/dev/null || true
    run_root systemctl disable cloudflared.service 2>/dev/null || true
    run_root cloudflared service uninstall >/dev/null 2>&1 || true
    run_root pkill -9 -x cloudflared 2>/dev/null || true
    printf '#!/bin/bash\\nexec cloudflared tunnel --protocol http2 run --token %s\\n' "$CF_TOKEN" > "$REMOTE_HOME/mi50_cloudflared_run.sh"
    chmod 700 "$REMOTE_HOME/mi50_cloudflared_run.sh"
    nohup bash "$REMOTE_HOME/mi50_cloudflared_run.sh" >> "$REMOTE_HOME/mi50_cloudflared.log" 2>&1 &
    echo "[OK] Da chay Cloudflare Tunnel che do Manual (--token)."
  else
    run_root pkill -9 -x cloudflared 2>/dev/null || true
    run_root cloudflared service uninstall >/dev/null 2>&1 || true
    run_root cloudflared service install "$CF_TOKEN"
    run_root mkdir -p /etc/systemd/system/cloudflared.service.d
    run_root tee /etc/systemd/system/cloudflared.service.d/http2.conf >/dev/null <<'CFEOF'
[Service]
Environment="TUNNEL_TRANSPORT_PROTOCOL=http2"
Restart=always
RestartSec=3
CFEOF
    run_root systemctl daemon-reload
    run_root systemctl enable --now cloudflared.service || true
    run_root systemctl restart cloudflared.service || true
  fi
  if [ -n "$CF_DOMAIN" ]; then
    printf 'https://%s\\n' "$CF_DOMAIN" > "$REMOTE_HOME/.mi50_public_url.txt"
    echo "[OK] Da luu Public URL Cloudflare: https://$CF_DOMAIN"
  fi
else
  echo "[INFO] Bo qua Cloudflare Tunnel — he thong dung IP LAN."
fi
if [ "$AUTO_SHARE_KEY" = "1" ]; then
  SHARE_OUT=$(python3 - <<'SHPY'
import os, secrets, time
tf = os.path.expanduser("~/.mi50_api_tokens.txt")
first_key = ""
if os.path.isfile(tf):
    for ln in open(tf, "r", encoding="utf-8", errors="replace"):
        s = ln.strip()
        if not s or s.startswith("#"): continue
        ps = s.split("|")
        if len(ps) >= 8 and ps[0].strip() and ps[7].strip().lower() not in ("paused","disabled","0"):
            first_key = ps[0].strip(); break
if not first_key:
    first_key = "sk-mi50-" + secrets.token_hex(12)
    lines = []
    if os.path.isfile(tf):
        lines = [x for x in open(tf, "r", encoding="utf-8", errors="replace").read().splitlines() if x.strip()]
    if not lines:
        lines = [f"# MI50 API TOKEN LEDGER | Updated: {{time.strftime('%Y-%m-%dT%H:%M:%S')}}", "# API_KEY | TEN_GHI_CHU | INPUT_TOKEN | CACHE_TOKEN | OUTPUT_TOKEN | TONG_DA_DUNG | GIOI_HAN_TOKEN | TRANG_THAI | CAP_NHAT"]
    lines.append(f"{{first_key}} | Share Mac Dinh | 0 | 0 | 0 | 0 | 0 | active | {{time.strftime('%Y-%m-%d %H:%M:%S')}}")
    with open(tf, "w", encoding="utf-8") as f: f.write("\\n".join(lines) + "\\n")
print(first_key)
SHPY
)
  BASE_SHARE="http://${{IP_HINT}}:8000"
  [ -n "$CF_DOMAIN" ] && BASE_SHARE="https://${{CF_DOMAIN}}"
  echo "@@MI50_SHARE_LINK:${{BASE_SHARE}}/?key=${{SHARE_OUT}}|${{SHARE_OUT}}|${{BASE_SHARE}}/v1@@"
fi
"""


def build_cf_only_script(
    remote_home: str,
    password: str,
    cf_token: str,
    cf_domain: str = "",
    auto_share_key: bool = True,
    ip_hint: str = "",
    run_mode: str = "service",
) -> str:
    """Tao script SSH chi cai/ket noi rieng Cloudflare Tunnel & tao Link Share API Key."""
    q_pw = shlex.quote(password)
    q_home = shlex.quote(remote_home)
    cf_tail = _build_cf_and_share_tail(cf_token, cf_domain, auto_share_key, ip_hint, run_mode=run_mode)
    return f"""set -e
export DEBIAN_FRONTEND=noninteractive
SUDO_PW={q_pw}
REMOTE_HOME={q_home}
run_root() {{
  if [ "$(id -u)" -eq 0 ]; then "$@"; else printf '%s\\n' "$SUDO_PW" | sudo -S -p "" "$@"; fi
}}
echo "@@MI50_STAGE:6:25:Dang ket noi SSH cai rieng Cloudflare Tunnel...@@"
{cf_tail}
echo "@@MI50_STAGE:6:100:Da cai rieng Cloudflare Tunnel thanh cong!@@"
exit 0
"""


def build_cf_wipe_script(
    remote_home: str,
    password: str,
    click_count: int,
    confirm_text: str,
) -> str:
    """Tao script SSH xoa trang cai dat Cloudflare Tunnel cu (yeu cau >=5 lan bam + 'yes')."""
    if int(click_count or 0) < 5 or str(confirm_text or "").strip().lower() != "yes":
        raise ValueError("Bat buoc bam Xoa trang du 5 lan (5/5) va nhap chinh xac 'yes'!")
    q_pw = shlex.quote(password)
    q_home = shlex.quote(remote_home)
    return f"""set -e
SUDO_PW={q_pw}
REMOTE_HOME={q_home}
run_root() {{
  if [ "$(id -u)" -eq 0 ]; then "$@"; else printf '%s\\n' "$SUDO_PW" | sudo -S -p "" "$@"; fi
}}
echo "@@MI50_STAGE:6:40:Dang xoa trang cai dat Cloudflare Tunnel cu...@@"
run_root systemctl stop cloudflared.service mi50-cloudflared.service 2>/dev/null || true
run_root systemctl disable cloudflared.service mi50-cloudflared.service 2>/dev/null || true
run_root cloudflared service uninstall >/dev/null 2>&1 || true
run_root pkill -9 -x cloudflared 2>/dev/null || true
run_root rm -rf /etc/systemd/system/cloudflared.service.d /etc/systemd/system/cloudflared.service /etc/systemd/system/mi50-cloudflared.service /etc/cloudflared /etc/apt/sources.list.d/cloudflared.list /usr/share/keyrings/cloudflare-main.gpg 2>/dev/null || true
run_root systemctl daemon-reload 2>/dev/null || true
rm -rf "$REMOTE_HOME/.cloudflared" "$REMOTE_HOME/.mi50_public_url.txt" "$REMOTE_HOME/mi50_cloudflared_run.sh" "$REMOTE_HOME/mi50_cloudflared.log" 2>/dev/null || true
echo "@@MI50_STAGE:6:100:Da XOA TRANG toan bo cai dat Cloudflare Tunnel!@@"
exit 0
"""


def build_remote_install_script(
    remote_root: str,
    remote_home: str,
    ssh_user: str,
    password: str,
    machine_name: str,
    apply_hostname: bool,
    install_mode: str,
    layout: str = "",
    cf_token: str = "",
    cf_domain: str = "",
    auto_share_key: bool = False,
    ip_hint: str = "",
    cf_run_mode: str = "service",
) -> str:
    """Tao script bash chay tren Ubuntu/Debian co sudo khong tuong tac va moc tien do @@MI50_STAGE@@."""
    if not layout:
        layout = "gateway" if (SCRIPT_DIR / "scripts" / "03_setup_services.sh").is_file() else "relay"
    q_pw = shlex.quote(password)
    q_host = shlex.quote(machine_name)
    q_root = shlex.quote(remote_root)
    q_home = shlex.quote(remote_home)
    q_user = shlex.quote(ssh_user)
    do_hn = "1" if apply_hostname else "0"
    mode_val = "services" if install_mode == "services" else "full"
    cf_tail = _build_cf_and_share_tail(cf_token, cf_domain, auto_share_key, ip_hint, run_mode=cf_run_mode)

    if layout == "gateway":
        return f"""set -e
export DEBIAN_FRONTEND=noninteractive
SUDO_PW={q_pw}
REMOTE_ROOT={q_root}
REMOTE_HOME={q_home}
TARGET_USER={q_user}
NEW_HOSTNAME={q_host}
APPLY_HN={do_hn}
INSTALL_MODE="{mode_val}"

run_root() {{
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  else
    printf '%s\\n' "$SUDO_PW" | sudo -S -p "" "$@"
  fi
}}

echo "@@MI50_STAGE:2:22:Don dep ban cu & cai goi he thong (Ubuntu/Debian)@@"
if [ "$APPLY_HN" = "1" ] && [ -n "$NEW_HOSTNAME" ]; then
  run_root hostnamectl set-hostname "$NEW_HOSTNAME" 2>/dev/null || echo "$NEW_HOSTNAME" | run_root tee /etc/hostname >/dev/null || true
fi

chmod +x "$REMOTE_ROOT"/scripts/*.sh "$REMOTE_ROOT"/python_ctrl/*.py 2>/dev/null || true
if [ "$(id -u)" -ne 0 ]; then
  ASKF=$(mktemp /tmp/.mi50_ask_XXXXXX.sh)
  cat <<ASK > "$ASKF"
#!/bin/sh
printf '%s\\n' "$SUDO_PW"
ASK
  chmod 700 "$ASKF"
  export SUDO_ASKPASS="$ASKF"
  sudo() {{ command sudo -A "$@"; }}
  export -f sudo
fi

if [ -f "$REMOTE_ROOT/scripts/00_clean_old_install.sh" ]; then
  bash "$REMOTE_ROOT/scripts/00_clean_old_install.sh" || true
fi

if [ "$INSTALL_MODE" = "full" ]; then
  echo "@@MI50_STAGE:3:35:Cau hinh GRUB PCIe/AER, Boot Guardian & ROCm (Ubuntu/Debian)@@"
  bash "$REMOTE_ROOT/scripts/01_setup_rocm_llamacpp.sh"
else
  echo "@@MI50_STAGE:4:75:Che do cai nhanh dich vu — bo qua bien dich ROCm/llama.cpp@@"
fi

echo "@@MI50_STAGE:5:78:Bien dich Go Gateway & cai dat Systemd (Gateway, HW Ctrl, Fan)@@"
bash "$REMOTE_ROOT/scripts/03_setup_services.sh"

echo "@@MI50_STAGE:6:92:Kiem tra card MI50, Boot Guardian & Web Setup (:8000)@@"
bash "$REMOTE_ROOT/scripts/02_check_cards_and_errors.sh" || true
systemctl is-active mi50-gateway.service mi50-hw-ctrl.service mi50-fan.service || true
curl -s -o /dev/null -w "HTTP_HUB_CHECK=%{{http_code}}\\n" http://127.0.0.1:8000/setup || true
{cf_tail}
[ -n "${{ASKF:-}}" ] && rm -f "$ASKF" || true
echo "@@MI50_STAGE:6:100:Cai dat hoan tat 100%! He thong da san sang.@@"
exit 0
"""

    return f"""set -e
export DEBIAN_FRONTEND=noninteractive
SUDO_PW={q_pw}
REMOTE_ROOT={q_root}
REMOTE_HOME={q_home}
TARGET_USER={q_user}
NEW_HOSTNAME={q_host}
APPLY_HN={do_hn}
INSTALL_MODE="{mode_val}"

run_root() {{
  if [ "$(id -u)" -eq 0 ]; then
    "$@"
  else
    printf '%s\\n' "$SUDO_PW" | sudo -S -p "" "$@"
  fi
}}

echo "@@MI50_STAGE:2:22:Don dep ban cu & cai goi he thong (Ubuntu/Debian)@@"
if [ "$APPLY_HN" = "1" ] && [ -n "$NEW_HOSTNAME" ]; then
  run_root hostnamectl set-hostname "$NEW_HOSTNAME" 2>/dev/null || echo "$NEW_HOSTNAME" | run_root tee /etc/hostname >/dev/null || true
fi

chmod +x "$REMOTE_ROOT"/*.sh "$REMOTE_ROOT"/*.py "$REMOTE_ROOT"/MI50_Relay_Hub/*.sh "$REMOTE_ROOT"/MI50_Relay_Hub/*.py 2>/dev/null || true
if [ -f "$REMOTE_ROOT/CLEAN_OLD_MI50_SETUP.sh" ]; then
  run_root bash "$REMOTE_ROOT/CLEAN_OLD_MI50_SETUP.sh" || true
fi
run_root apt-get update
run_root apt-get install -y wget curl git cmake build-essential pkg-config libcurl4-openssl-dev python3 psmisc lm-sensors golang-go sudo

if [ "$INSTALL_MODE" = "full" ]; then
  LLAMA_BIN="$REMOTE_HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-server"
  NEED_BUILD=0
  if [ ! -x "$LLAMA_BIN" ] || ! command -v hipcc >/dev/null 2>&1; then
    NEED_BUILD=1
  elif [ -f "$REMOTE_HOME/mi50_rocm_engine/llama.cpp/build/CMakeCache.txt" ] && ! grep -q "GGML_HIP:BOOL=ON" "$REMOTE_HOME/mi50_rocm_engine/llama.cpp/build/CMakeCache.txt"; then
    NEED_BUILD=1
  fi
  if [ "$NEED_BUILD" -eq 1 ]; then
    if [ "{os.environ.get('MI50_INSTALL_COMPUTE', 'gpu')}" = "cpu" ]; then
      echo "@@MI50_STAGE:3:38:Che do CPU + RAM (Khong VGA roi) — bo qua ROCm/GRUB, cai goi build C++@@"
      run_root apt-get update -y && run_root apt-get install -y build-essential cmake git libcurl4-openssl-dev
      echo "@@MI50_STAGE:4:52:Bien dich llama.cpp ban CPU thuan (AVX2/OpenMP - khong can VGA)@@"
      mkdir -p "$REMOTE_HOME/mi50_rocm_engine"
      if [ ! -d "$REMOTE_HOME/mi50_rocm_engine/llama.cpp" ]; then
        git clone --depth 1 https://github.com/ggml-org/llama.cpp.git "$REMOTE_HOME/mi50_rocm_engine/llama.cpp"
      fi
      cd "$REMOTE_HOME/mi50_rocm_engine/llama.cpp"
      cmake -B build -DGGML_HIP=OFF -DGGML_NATIVE=ON -DLLAMA_CURL=ON
      cmake --build build --config Release --target llama-server -j"$(nproc)"
      printf '{{"enabled":false,"engine_mode":"cpu_only","temperature":1.0,"top_p":0.95,"top_k":64,"reasoning_effort":"xhigh"}}\\n' > "$REMOTE_HOME/.mi50_default_model.json"
    else
      echo "@@MI50_STAGE:3:35:Cau hinh GRUB PCIe/AER, Boot Guardian & ROCm 6.3@@"
      # Nap truoc credential sudo (neu khong phai root) de script con khong hoi mat khau giua chung
      if [ "$(id -u)" -ne 0 ]; then
        ASKF=$(mktemp /tmp/.mi50_ask_XXXXXX.sh)
        cat <<ASK > "$ASKF"
#!/bin/sh
printf '%s\\n' "$SUDO_PW"
ASK
        chmod 700 "$ASKF"
        export SUDO_ASKPASS="$ASKF"
        sudo() {{ command sudo -A "$@"; }}
        export -f sudo
      fi
      bash "$REMOTE_ROOT/01_setup_driver_rocm_mi50.sh"
    fi
  else
    echo "@@MI50_STAGE:4:74:Da co san ROCm & llama-server HIP gfx906 (bo qua buoc build)@@"
  fi
else
  echo "@@MI50_STAGE:4:75:Che do cai nhanh dich vu — bo qua bien dich ROCm/llama.cpp@@"
fi

echo "@@MI50_STAGE:5:78:Bien dich Go Edge & cai dat Relay Hub, Ubuntu Agent, Fan PWM@@"
if [ "$(id -u)" -ne 0 ] && [ -z "${{SUDO_ASKPASS:-}}" ]; then
  ASKF=$(mktemp /tmp/.mi50_ask_XXXXXX.sh)
  cat <<ASK > "$ASKF"
#!/bin/sh
printf '%s\\n' "$SUDO_PW"
ASK
  chmod 700 "$ASKF"
  export SUDO_ASKPASS="$ASKF"
  sudo() {{ command sudo -A "$@"; }}
  export -f sudo
fi
if [ -f "$REMOTE_ROOT/08_auto_vram_setup.sh" ]; then
  bash "$REMOTE_ROOT/08_auto_vram_setup.sh"
fi
[ -n "${{ASKF:-}}" ] && rm -f "$ASKF" || true

echo "@@MI50_STAGE:6:92:Kiem tra card MI50, Boot Guardian & dich vu Web (:8000)@@"
bash "$REMOTE_ROOT/02_check_cards_and_errors.sh" || true
if [ -f "$REMOTE_ROOT/09_mi50_boot_guardian.py" ]; then
  run_root python3 "$REMOTE_ROOT/09_mi50_boot_guardian.py" --status || true
fi
systemctl is-active mi50-relay-hub.service mi50-ubuntu-agent.service || true
curl -s -o /dev/null -w "HTTP_HUB_CHECK=%{{http_code}}\\n" http://127.0.0.1:8000/setup || true
{cf_tail}
echo "@@MI50_STAGE:6:100:Cai dat hoan tat 100%! He thong da san sang.@@"
exit 0
"""


class InstallerGUI:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("CAI_DAT_HE_THONG_MOI — MI50 AI Local (Ubuntu / Debian)")
        self.root.geometry("900x790")
        self.root.minsize(800, 660)
        self.root.configure(bg="#0f172a")

        self.installing = False
        self.current_pct = 0
        self.current_stage = -1
        self.stage_labels = []
        self.stage_badges = []
        self.last_ip = ""
        self.share_info = None
        self.cf_visible = False
        self.cf_skipped = True
        self.cf_wipe_clicks = 0

        self._setup_styles()
        self._build_ui()

    def _setup_styles(self):
        st = ttk.Style()
        try:
            st.theme_use("clam")
        except Exception:
            pass
        st.configure("MI50.Horizontal.TProgressbar", troughcolor="#1e293b", background="#22c55e", bordercolor="#334155", lightcolor="#22c55e", darkcolor="#16a34a", thickness=22)

    def _build_ui(self):
        bg = "#0f172a"
        card = "#1e293b"
        bd = "#334155"
        fg = "#f1f5f9"
        mu = "#94a3b8"

        outer = tk.Frame(self.root, bg=bg, padx=16, pady=12)
        outer.pack(fill="both", expand=True)

        hdr = tk.Frame(outer, bg=card, highlightbackground=bd, highlightthickness=1, padx=14, pady=10)
        hdr.pack(fill="x", pady=(0, 10))
        tk.Label(hdr, text="CAI DAT NHANH HE THONG MI50 AI LOCAL MOI", font=("Segoe UI", 14, "bold"), fg="#38bdf8", bg=card).pack(anchor="w")
        tk.Label(hdr, text="Ho tro Ubuntu & Debian qua SSH/SFTP | Theo doi % tien do thoi gian thuc | Phat am thanh khi xong", font=("Segoe UI", 9), fg=mu, bg=card).pack(anchor="w", pady=(2, 0))

        # Khung nhap thong tin may
        f_cfg = tk.Frame(outer, bg=card, highlightbackground=bd, highlightthickness=1, padx=14, pady=10)
        f_cfg.pack(fill="x", pady=(0, 10))
        f_cfg.columnconfigure(1, weight=1)
        f_cfg.columnconfigure(3, weight=1)

        tk.Label(f_cfg, text="Ten may (Hostname / Nhan):", fg=mu, bg=card, font=("Segoe UI", 9, "bold")).grid(row=0, column=0, sticky="w", padx=(0, 8), pady=4)
        self.v_machine = tk.StringVar(value="mi50-server-01")
        tk.Entry(f_cfg, textvariable=self.v_machine, bg="#0b1220", fg=fg, insertbackground=fg, relief="flat", font=("Consolas", 10)).grid(row=0, column=1, sticky="ew", padx=(0, 14), pady=4, ipady=4)

        tk.Label(f_cfg, text="IP Ubuntu / Debian:", fg=mu, bg=card, font=("Segoe UI", 9, "bold")).grid(row=0, column=2, sticky="w", padx=(0, 8), pady=4)
        self.v_ip = tk.StringVar(value="")
        tk.Entry(f_cfg, textvariable=self.v_ip, bg="#0b1220", fg=fg, insertbackground=fg, relief="flat", font=("Consolas", 10)).grid(row=0, column=3, sticky="ew", pady=4, ipady=4)

        tk.Label(f_cfg, text="User SSH (ai/ubuntu/debian):", fg=mu, bg=card, font=("Segoe UI", 9, "bold")).grid(row=1, column=0, sticky="w", padx=(0, 8), pady=4)
        self.v_user = tk.StringVar(value="ai")
        tk.Entry(f_cfg, textvariable=self.v_user, bg="#0b1220", fg=fg, insertbackground=fg, relief="flat", font=("Consolas", 10)).grid(row=1, column=1, sticky="ew", padx=(0, 14), pady=4, ipady=4)

        tk.Label(f_cfg, text="Mat khau may (SSH/Sudo):", fg=mu, bg=card, font=("Segoe UI", 9, "bold")).grid(row=1, column=2, sticky="w", padx=(0, 8), pady=4)
        self.v_pass = tk.StringVar(value="")
        self.ent_pass = tk.Entry(f_cfg, textvariable=self.v_pass, show="*", bg="#0b1220", fg=fg, insertbackground=fg, relief="flat", font=("Consolas", 10))
        self.ent_pass.grid(row=1, column=3, sticky="ew", pady=4, ipady=4)

        opt_row = tk.Frame(f_cfg, bg=card)
        opt_row.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(6, 4))
        self.v_show_pw = tk.BooleanVar(value=False)
        tk.Checkbutton(opt_row, text="Hien mat khau", variable=self.v_show_pw, command=self._toggle_pw, bg=card, fg=fg, selectcolor="#0b1220", activebackground=card, activeforeground=fg).pack(side="left", padx=(0, 14))
        self.v_apply_hn = tk.BooleanVar(value=True)
        tk.Checkbutton(opt_row, text="Dat hostname Linux theo Ten may", variable=self.v_apply_hn, bg=card, fg=fg, selectcolor="#0b1220", activebackground=card, activeforeground=fg).pack(side="left", padx=(0, 16))
        self.v_mode = tk.StringVar(value="full")
        tk.Radiobutton(opt_row, text="Cai tron bo tu dau (ROCm + llama.cpp + Hub + Fan)", variable=self.v_mode, value="full", bg=card, fg="#7dd3fc", selectcolor="#0b1220", activebackground=card, activeforeground="#7dd3fc").pack(side="left", padx=(0, 10))
        tk.Radiobutton(opt_row, text="Chi cai nhanh Services (da co ROCm)", variable=self.v_mode, value="services", bg=card, fg=mu, selectcolor="#0b1220", activebackground=card, activeforeground=fg).pack(side="left")

        btn_row = tk.Frame(f_cfg, bg=card)
        btn_row.grid(row=3, column=0, columnspan=4, sticky="ew", pady=(6, 0))
        self.btn_test = tk.Button(btn_row, text="Kiem tra ket noi SSH", command=self.on_test_ssh, bg="#0284c7", fg="#ffffff", relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=6, cursor="hand2")
        self.btn_test.pack(side="left", padx=(0, 8))
        self.btn_start = tk.Button(btn_row, text="Xac nhan & Bat dau Cai dat", command=self.on_start_install, bg="#16a34a", fg="#ffffff", relief="flat", font=("Segoe UI", 10, "bold"), padx=16, pady=6, cursor="hand2")
        self.btn_start.pack(side="left", padx=(0, 8))
        self.btn_beep = tk.Button(btn_row, text="Thu am thanh bao", command=lambda: play_notification_sound(True), bg="#334155", fg="#ffffff", relief="flat", font=("Segoe UI", 9), padx=10, pady=6, cursor="hand2")
        self.btn_beep.pack(side="left", padx=(0, 8))
        self.btn_copy_share = tk.Button(btn_row, text="Copy Link Share API Key", command=self.on_copy_share, state="disabled", bg="#15803d", fg="#ffffff", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=6)
        self.btn_copy_share.pack(side="right", padx=(6, 0))
        self.btn_open_web = tk.Button(btn_row, text="Mo Web Hub (:8000)", command=self.on_open_web, state="disabled", bg="#0ea5e9", fg="#ffffff", relief="flat", font=("Segoe UI", 9, "bold"), padx=10, pady=6)
        self.btn_open_web.pack(side="right")

        # Khung Cloudflare Tunnel (An/Hien & nut Bo qua neu khong co tai khoan)
        self.f_cf = tk.Frame(outer, bg=card, highlightbackground=bd, highlightthickness=1, padx=14, pady=8)
        self.f_cf.pack(fill="x", pady=(0, 10))
        cf_top = tk.Frame(self.f_cf, bg=card)
        cf_top.pack(fill="x")
        self.lbl_cf_st = tk.Label(cf_top, text="Cloudflare Tunnel (Tuy chon): DANG BO QUA (Chi dung IP LAN)", font=("Segoe UI", 9, "bold"), fg="#94a3b8", bg=card)
        self.lbl_cf_st.pack(side="left")
        self.btn_cf_skip = tk.Button(cf_top, text="Bo qua (Khong co tai khoan Cloudflare)", command=self._skip_cloudflare, bg="#334155", fg="#ffffff", relief="flat", font=("Segoe UI", 8, "bold"), padx=10, pady=3, cursor="hand2")
        self.btn_cf_skip.pack(side="right", padx=(6, 0))
        self.btn_cf_toggle = tk.Button(cf_top, text="Hien Cloudflare Tunnel", command=self._toggle_cf_panel, bg="#0284c7", fg="#ffffff", relief="flat", font=("Segoe UI", 8, "bold"), padx=10, pady=3, cursor="hand2")
        self.btn_cf_toggle.pack(side="right")

        self.f_cf_body = tk.Frame(self.f_cf, bg="#0b1220", highlightbackground=bd, highlightthickness=1, padx=10, pady=8)
        self.f_cf_body.columnconfigure(1, weight=1)
        guide_txt = (
            "Huong dan Cloudflare 2026 (Protect & connect -> Networking -> Tunnels -> Create Tunnel -> Debian 64-bit):\n"
            "• Buoc 1 (1. Install cloudflared - He thong tu cai APT repo pkg.cloudflare.com + fallback .deb):\n"
            "  sudo mkdir -p --mode=0755 /usr/share/keyrings && curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null\n"
            "  echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' | sudo tee /etc/apt/sources.list.d/cloudflared.list && sudo apt-get update && sudo apt-get install cloudflared\n"
            "• Buoc 2 (2. Install as service): dan 'sudo cloudflared service install <TOKEN>'  |  Buoc 3 (3. Or, run tunnel manual): 'cloudflared tunnel run --token <TOKEN>'\n"
            "• Buoc 4 (Add route -> Published application): Subdomain (vd: llm), Domain (cua ban), Path DE TRONG (khong dien /v1), Service URL: http://127.0.0.1:8000 (dung http://, KHONG https://)."
        )
        tk.Label(self.f_cf_body, text=guide_txt, justify="left", anchor="w", font=("Segoe UI", 8), fg="#bae6fd", bg="#0b1220").grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        tk.Label(self.f_cf_body, text="Ten mien cong khai (viet lien):", fg=mu, bg="#0b1220", font=("Segoe UI", 9, "bold")).grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)
        self.v_cf_domain = tk.StringVar(value="")
        self.v_cf_domain.trace_add("write", lambda *_: self._refresh_cf_badge())
        tk.Entry(self.f_cf_body, textvariable=self.v_cf_domain, bg="#0f172a", fg=fg, insertbackground=fg, relief="flat", font=("Consolas", 9)).grid(row=1, column=1, sticky="ew", pady=3, ipady=3)
        tk.Label(self.f_cf_body, text="Lenh Buoc 2/3 hoac Token:", fg=mu, bg="#0b1220", font=("Segoe UI", 9, "bold")).grid(row=2, column=0, sticky="w", padx=(0, 8), pady=3)
        self.v_cf_cmd = tk.StringVar(value="")
        self.v_cf_cmd.trace_add("write", lambda *_: self._refresh_cf_badge())
        tk.Entry(self.f_cf_body, textvariable=self.v_cf_cmd, bg="#0f172a", fg=fg, insertbackground=fg, relief="flat", font=("Consolas", 9)).grid(row=2, column=1, sticky="ew", pady=3, ipady=3)
        self.v_cf_mode = tk.StringVar(value="service")
        mode_cf_fr = tk.Frame(self.f_cf_body, bg="#0b1220")
        mode_cf_fr.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(2, 2))
        tk.Label(mode_cf_fr, text="Che do ket noi:", fg=mu, bg="#0b1220", font=("Segoe UI", 8, "bold")).pack(side="left", padx=(0, 8))
        tk.Radiobutton(mode_cf_fr, text="2: Install as service (systemd - Khuyen dung)", variable=self.v_cf_mode, value="service", bg="#0b1220", fg="#e2e8f0", selectcolor="#0f172a", activebackground="#0b1220").pack(side="left", padx=(0, 12))
        tk.Radiobutton(mode_cf_fr, text="3: Or, run tunnel (manual --token)", variable=self.v_cf_mode, value="manual", bg="#0b1220", fg="#e2e8f0", selectcolor="#0f172a", activebackground="#0b1220").pack(side="left")
        self.v_auto_share = tk.BooleanVar(value=True)
        tk.Checkbutton(self.f_cf_body, text="Tu dong tao 1 API Key (.txt) sau khi cai de co ngay Link Share API Key", variable=self.v_auto_share, bg="#0b1220", fg="#4ade80", selectcolor="#0f172a", activebackground="#0b1220", activeforeground="#4ade80").grid(row=4, column=0, columnspan=2, sticky="w", pady=(2, 4))

        cf_act_row = tk.Frame(self.f_cf_body, bg="#0b1220")
        cf_act_row.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(2, 2))
        self.btn_cf_only = tk.Button(cf_act_row, text="Cai rieng Cloudflare qua SSH", command=self.on_install_cf_only, bg="#16a34a", fg="#ffffff", relief="flat", font=("Segoe UI", 8, "bold"), padx=10, pady=4, cursor="hand2")
        self.btn_cf_only.pack(side="left", padx=(0, 8))
        self.btn_cf_wipe_step = tk.Button(cf_act_row, text="Xoa trang Cloudflare (0/5)", command=self._step_wipe_cf, bg="#dc2626", fg="#ffffff", relief="flat", font=("Segoe UI", 8, "bold"), padx=10, pady=4, cursor="hand2")
        self.btn_cf_wipe_step.pack(side="left", padx=(0, 6))
        self.btn_cf_wipe_cancel = tk.Button(cf_act_row, text="Huy xoa", command=self._reset_wipe_cf, bg="#334155", fg="#ffffff", relief="flat", font=("Segoe UI", 8), padx=8, pady=4, cursor="hand2")
        self.btn_cf_wipe_cancel.pack(side="left")

        self.f_cf_wipe = tk.Frame(self.f_cf_body, bg="#1e1b2e", highlightbackground="#ef4444", highlightthickness=1, padx=8, pady=6)
        self.f_cf_wipe.columnconfigure(1, weight=1)
        tk.Label(self.f_cf_wipe, text="Nhap 'yes' xac nhan xoa trang Cloudflare:", fg="#fca5a5", bg="#1e1b2e", font=("Segoe UI", 8, "bold")).grid(row=0, column=0, sticky="w", padx=(0, 6))
        self.v_cf_wipe_yes = tk.StringVar(value="")
        tk.Entry(self.f_cf_wipe, textvariable=self.v_cf_wipe_yes, bg="#0f172a", fg="#ffffff", insertbackground="#ffffff", relief="flat", font=("Consolas", 9), width=16).grid(row=0, column=1, sticky="ew", padx=(0, 8), ipady=2)
        tk.Button(self.f_cf_wipe, text="Thuc thi XOA TRANG Cloudflare", command=self.on_exec_wipe_cf, bg="#b91c1c", fg="#ffffff", relief="flat", font=("Segoe UI", 8, "bold"), padx=10, pady=3, cursor="hand2").grid(row=0, column=2)

        # Khung tien do % & danh sach phan dang cai
        f_prog = tk.Frame(outer, bg=card, highlightbackground=bd, highlightthickness=1, padx=14, pady=10)
        f_prog.pack(fill="x", pady=(0, 10))

        top_p = tk.Frame(f_prog, bg=card)
        top_p.pack(fill="x")
        self.lbl_active = tk.Label(top_p, text="Trang thai: Cho nhap thong tin may & xac nhan cai dat...", font=("Segoe UI", 10, "bold"), fg="#fbbf24", bg=card)
        self.lbl_active.pack(side="left", anchor="w")
        self.lbl_pct = tk.Label(top_p, text="0%", font=("Segoe UI", 15, "bold"), fg="#4ade80", bg=card)
        self.lbl_pct.pack(side="right", anchor="e")

        self.pbar = ttk.Progressbar(f_prog, style="MI50.Horizontal.TProgressbar", orient="horizontal", mode="determinate", maximum=100, value=0)
        self.pbar.pack(fill="x", pady=(6, 8))

        grid_st = tk.Frame(f_prog, bg="#0b1220", highlightbackground=bd, highlightthickness=1, padx=10, pady=6)
        grid_st.pack(fill="x")
        grid_st.columnconfigure(1, weight=1)
        for idx, title in STAGES:
            bdg = tk.Label(grid_st, text="[CHO]", width=10, font=("Consolas", 9, "bold"), fg=mu, bg="#0b1220", anchor="w")
            bdg.grid(row=idx, column=0, sticky="w", pady=1)
            lbl = tk.Label(grid_st, text=f"{idx + 1}. {title}", font=("Segoe UI", 9), fg=mu, bg="#0b1220", anchor="w")
            lbl.grid(row=idx, column=1, sticky="w", pady=1)
            self.stage_badges.append(bdg)
            self.stage_labels.append(lbl)

        # Khung Nhat ky SSH thoi gian thuc
        f_log = tk.Frame(outer, bg=card, highlightbackground=bd, highlightthickness=1, padx=14, pady=8)
        f_log.pack(fill="both", expand=True)
        tk.Label(f_log, text="Nhat ky cai dat truc tiep (Ubuntu / Debian SSH Log):", font=("Segoe UI", 9, "bold"), fg=mu, bg=card).pack(anchor="w", pady=(0, 4))
        self.txt_log = scrolledtext.ScrolledText(f_log, height=11, bg="#020617", fg="#cbd5e1", insertbackground=fg, font=("Consolas", 9), relief="flat", state="disabled")
        self.txt_log.pack(fill="both", expand=True)

    def _toggle_pw(self):
        self.ent_pass.config(show="" if self.v_show_pw.get() else "*")

    def _toggle_cf_panel(self):
        self.cf_visible = not self.cf_visible
        if self.cf_visible:
            self.f_cf_body.pack(fill="x", pady=(6, 0))
            self.btn_cf_toggle.config(text="An Cloudflare Tunnel")
        else:
            self.f_cf_body.pack_forget()
            self.btn_cf_toggle.config(text="Hien Cloudflare Tunnel")

    def _skip_cloudflare(self):
        self.v_cf_domain.set("")
        self.v_cf_cmd.set("")
        self.cf_skipped = True
        if self.cf_visible:
            self._toggle_cf_panel()
        self.lbl_cf_st.config(text="Cloudflare Tunnel: DA BO QUA (Khong dung tai khoan Cloudflare)", fg="#94a3b8")

    def _refresh_cf_badge(self):
        cmd_v = self.v_cf_cmd.get().strip()
        dom_v = self.v_cf_domain.get().strip()
        if cmd_v or dom_v:
            self.cf_skipped = False
            self.lbl_cf_st.config(text=f"Cloudflare Tunnel: SE CAI QUA SSH ({dom_v or 'Token da nhap'})", fg="#4ade80")
        else:
            self.cf_skipped = True
            self.lbl_cf_st.config(text="Cloudflare Tunnel (Tuy chon): DANG BO QUA (Chi dung IP LAN)", fg="#94a3b8")

    def on_copy_share(self):
        if not self.share_info:
            return
        share_url, _, _ = self.share_info
        self.root.clipboard_clear()
        self.root.clipboard_append(share_url)
        messagebox.showinfo("Da Copy Link Share", f"Da copy vao clipboard:\n{share_url}")

    def _reset_wipe_cf(self):
        self.cf_wipe_clicks = 0
        self.v_cf_wipe_yes.set("")
        if hasattr(self, "btn_cf_wipe_step"):
            self.btn_cf_wipe_step.config(text="Xoa trang Cloudflare (0/5)")
        if hasattr(self, "f_cf_wipe"):
            self.f_cf_wipe.grid_forget()

    def _step_wipe_cf(self):
        if self.cf_wipe_clicks < 5:
            self.cf_wipe_clicks += 1
        self.btn_cf_wipe_step.config(text=f"Xoa trang Cloudflare ({self.cf_wipe_clicks}/5)")
        if self.cf_wipe_clicks >= 5:
            self.f_cf_wipe.grid(row=6, column=0, columnspan=2, sticky="ew", pady=(4, 0))
            self.log_line("[!] Da an du 5/5! Hay nhap chinh xac 'yes' va bam 'Thuc thi XOA TRANG Cloudflare'.")
        else:
            self.log_line(f"[!] Xoa trang Cloudflare: can bam them {5 - self.cf_wipe_clicks} lan nua...")

    def _run_standalone_cf_ssh(self, mode_kind: str, ip: str, user: str, pw: str, cf_tok: str = "", cf_dom: str = "", clicks: int = 0, yes_txt: str = ""):
        cli = None
        try:
            pm = _ensure_paramiko()
            cli = pm.SSHClient()
            cli.set_missing_host_key_policy(pm.AutoAddPolicy())
            cli.connect(hostname=ip, username=user, password=pw, timeout=15)
            _, out_h, _ = cli.exec_command("echo $HOME", timeout=8)
            r_home = out_h.read().decode("utf-8", "replace").strip() or (f"/root" if user == "root" else f"/home/{user}")
            if mode_kind == "wipe":
                script_txt = build_cf_wipe_script(r_home, pw, clicks, yes_txt)
            else:
                script_txt = build_cf_only_script(r_home, pw, cf_tok, cf_dom, bool(self.v_auto_share.get()), ip_hint=ip, run_mode=self.v_cf_mode.get())
            chan = cli.get_transport().open_session()
            chan.get_pty(width=140, height=40)
            chan.set_combine_stderr(True)
            chan.exec_command("bash -s")
            chan.sendall((script_txt + "\n").encode("utf-8"))
            chan.shutdown_write()
            buf = ""
            while True:
                if chan.recv_ready():
                    buf += chan.recv(4096).decode("utf-8", "replace").replace("\r", "\n")
                    while "\n" in buf:
                        ln, buf = buf.split("\n", 1)
                        ln_s = ln.rstrip()
                        if not ln_s:
                            continue
                        m_sh = re.search(r"@@MI50_SHARE_LINK:(.+?)@@", ln_s)
                        if m_sh:
                            ps = m_sh.group(1).split("|")
                            if len(ps) >= 3:
                                self.share_info = (ps[0].strip(), ps[1].strip(), ps[2].strip())
                                self.log_line(f"[OK] LINK SHARE API KEY: {self.share_info[0]}")
                                continue
                        self.log_line(ln_s)
                        parsed = parse_progress_line(ln_s, self.current_pct, self.current_stage)
                        if parsed:
                            self.set_progress(*parsed)
                elif chan.exit_status_ready():
                    break
                else:
                    time.sleep(0.15)
            rc = chan.recv_exit_status()
            if rc != 0:
                raise RuntimeError(f"Thao tac Cloudflare tra ve ma loi exit={rc}.")
            play_notification_sound(True)
            if mode_kind == "wipe":
                self.root.after(0, lambda: (self._reset_wipe_cf(), self._skip_cloudflare()))
                self.set_progress(6, 100, "[OK] Da XOA TRANG cai dat Cloudflare Tunnel!")
                self.root.after(0, lambda: messagebox.showinfo("Da xoa trang Cloudflare", "Da xoa sach toan bo cai dat Cloudflare Tunnel tren may Linux! Ban co the cai Tunnel moi bat ky luc nao."))
            else:
                self.set_progress(6, 100, "[OK 100%] Da cai rieng Cloudflare Tunnel thanh cong!")
                self.root.after(0, lambda: self.btn_open_web.config(state="normal"))
                if self.share_info:
                    self.root.after(0, lambda: self.btn_copy_share.config(state="normal"))
                extra = f"\n- Link Share API Key: {self.share_info[0]}\n- API Key: {self.share_info[1]}" if self.share_info else ""
                self.root.after(0, lambda: messagebox.showinfo("Cai rieng Cloudflare thanh cong", f"Da cai & bat Cloudflare Tunnel qua SSH!{extra}"))
        except Exception as ex:
            self.log_line(f"[LOI CLOUDFLARE] {ex}")
            self.set_progress(max(0, self.current_stage), self.current_pct, f"[LOI] {ex}", err_mode=True)
            play_notification_sound(False)
            self.root.after(0, lambda m=str(ex): messagebox.showerror("Loi Cloudflare Tunnel", m))
        finally:
            if cli is not None:
                try: cli.close()
                except Exception: pass
            self.installing = False
            self.root.after(0, lambda: (self.btn_start.config(state="normal"), self.btn_test.config(state="normal"), self.btn_cf_only.config(state="normal")))

    def on_install_cf_only(self):
        if self.installing:
            return
        err = validate_inputs(self.v_machine.get(), self.v_ip.get(), self.v_user.get(), self.v_pass.get())
        if err:
            messagebox.showwarning("Thieu thong tin SSH", err)
            return
        try:
            cf_tok, cf_dom = parse_cf_tunnel_input(self.v_cf_cmd.get(), self.v_cf_domain.get())
        except ValueError as ex:
            messagebox.showwarning("Thong tin Cloudflare chua hop le", str(ex))
            return
        if not cf_tok:
            messagebox.showwarning("Thieu Token / Lenh Cloudflare", "Hay dan Token (eyJ...) hoac cau lenh 'sudo cloudflared service install ...' truoc khi cai rieng!")
            return
        ip, user, pw = self.v_ip.get().strip(), self.v_user.get().strip(), self.v_pass.get()
        if not messagebox.askyesno("Cai rieng Cloudflare Tunnel", f"Ket noi SSH toi {user}@{ip} de cai rieng Cloudflare Tunnel ({cf_dom or 'HTTP2'}) va tao Link Share API Key?"):
            return
        self.installing = True
        self.last_ip = ip
        self.current_pct = 0
        self.current_stage = 5
        self.btn_start.config(state="disabled")
        self.btn_test.config(state="disabled")
        self.btn_cf_only.config(state="disabled")
        self.set_progress(6, 15, f"Dang cai rieng Cloudflare Tunnel len {ip}...")
        threading.Thread(target=self._run_standalone_cf_ssh, args=("setup", ip, user, pw, cf_tok, cf_dom), daemon=True).start()

    def on_exec_wipe_cf(self):
        if self.installing:
            return
        if self.cf_wipe_clicks < 5:
            messagebox.showwarning("Chua du 5 lan", "Phai bam nut 'Xoa trang Cloudflare' du 5 lan (5/5)!")
            return
        yes_txt = self.v_cf_wipe_yes.get().strip()
        if yes_txt.lower() != "yes":
            messagebox.showwarning("Sai xac nhan", "Bat buoc nhap chinh xac chuoi 'yes' de xoa trang Cloudflare Tunnel!")
            return
        err = validate_inputs(self.v_machine.get(), self.v_ip.get(), self.v_user.get(), self.v_pass.get())
        if err:
            messagebox.showwarning("Thieu thong tin SSH", err)
            return
        ip, user, pw = self.v_ip.get().strip(), self.v_user.get().strip(), self.v_pass.get()
        self.installing = True
        self.current_pct = 0
        self.current_stage = 5
        self.btn_start.config(state="disabled")
        self.btn_test.config(state="disabled")
        self.btn_cf_only.config(state="disabled")
        self.set_progress(6, 20, f"Dang xoa trang Cloudflare Tunnel tren {ip}...")
        threading.Thread(target=self._run_standalone_cf_ssh, args=("wipe", ip, user, pw, "", "", self.cf_wipe_clicks, yes_txt), daemon=True).start()

    def log_line(self, text: str):
        def _append():
            self.txt_log.config(state="normal")
            self.txt_log.insert("end", text.rstrip("\n") + "\n")
            self.txt_log.see("end")
            self.txt_log.config(state="disabled")
        self.root.after(0, _append)

    def set_progress(self, stage_idx: int, pct: int, active_desc: str, err_mode: bool = False):
        def _upd():
            self.current_pct = max(0, min(100, int(pct)))
            self.current_stage = stage_idx
            self.pbar["value"] = self.current_pct
            self.lbl_pct.config(text=f"{self.current_pct}%", fg="#f87171" if err_mode else "#4ade80")
            self.lbl_active.config(text=active_desc, fg="#f87171" if err_mode else ("#4ade80" if self.current_pct >= 100 and not err_mode else "#fbbf24"))
            for i in range(len(STAGES)):
                if err_mode and i == stage_idx:
                    self.stage_badges[i].config(text="[LOI]", fg="#f87171")
                    self.stage_labels[i].config(fg="#fca5a5")
                elif i < stage_idx or (self.current_pct >= 100 and not err_mode):
                    self.stage_badges[i].config(text="[XONG]", fg="#4ade80")
                    self.stage_labels[i].config(fg="#e2e8f0")
                elif i == stage_idx:
                    self.stage_badges[i].config(text="[DANG CAI]", fg="#38bdf8")
                    self.stage_labels[i].config(fg="#ffffff")
                else:
                    self.stage_badges[i].config(text="[CHO]", fg="#64748b")
                    self.stage_labels[i].config(fg="#94a3b8")
        self.root.after(0, _upd)

    def on_test_ssh(self):
        err = validate_inputs(self.v_machine.get(), self.v_ip.get(), self.v_user.get(), self.v_pass.get())
        if err:
            messagebox.showwarning("Thong tin chua hop le", err)
            return
        ip = self.v_ip.get().strip()
        user = self.v_user.get().strip()
        pw = self.v_pass.get()
        self.btn_test.config(state="disabled")
        self.log_line(f"-> Dang kiem tra ket noi SSH toi {user}@{ip} ...")

        def _probe():
            try:
                pm = _ensure_paramiko()
                cli = pm.SSHClient()
                cli.set_missing_host_key_policy(pm.AutoAddPolicy())
                cli.connect(hostname=ip, username=user, password=pw, timeout=10)
                cmd = "cat /etc/os-release | grep -E '^(PRETTY_NAME|ID|VERSION_CODENAME)='; hostname; lspci -nn | grep -i 66a1 | wc -l"
                _, out, _ = cli.exec_command(cmd, timeout=10)
                info = out.read().decode("utf-8", "replace").strip()
                cli.close()
                self.log_line("[OK] Ket noi SSH thanh cong!\n" + info)
                self.root.after(0, lambda: messagebox.showinfo("Ket noi thanh cong", f"Da ket noi SSH toi {user}@{ip}!\n\n{info}"))
            except Exception as ex:
                self.log_line(f"[LOI] Khong ket noi duoc SSH: {ex}")
                self.root.after(0, lambda m=str(ex): messagebox.showerror("Loi ket noi SSH", f"Khong ket noi duoc toi {user}@{ip}:\n{m}"))
            finally:
                self.root.after(0, lambda: self.btn_test.config(state="normal"))

        threading.Thread(target=_probe, daemon=True).start()

    def on_start_install(self):
        if self.installing:
            return
        mname = self.v_machine.get().strip()
        ip = self.v_ip.get().strip()
        user = self.v_user.get().strip()
        pw = self.v_pass.get()
        err = validate_inputs(mname, ip, user, pw)
        if err:
            messagebox.showwarning("Thong tin chua hop le", err)
            return
        cf_tok, cf_dom = "", ""
        raw_cf_cmd = self.v_cf_cmd.get().strip()
        raw_cf_dom = self.v_cf_domain.get().strip()
        if not self.cf_skipped and (raw_cf_cmd or raw_cf_dom):
            try:
                cf_tok, cf_dom = parse_cf_tunnel_input(raw_cf_cmd, raw_cf_dom)
            except ValueError as ex:
                messagebox.showwarning("Thong tin Cloudflare chua hop le", str(ex))
                return
            if raw_cf_dom and not cf_tok:
                messagebox.showwarning("Thieu Token Cloudflare", "Hay dan cau lenh 'sudo cloudflared service install ...' hoac bam 'Bo qua'.")
                return
        mode_lbl = "Cai dat TRON BO tu dau (ROCm + llama.cpp + Hub + Fan)" if self.v_mode.get() == "full" else "Cai nhanh Dich vu Go+Python Hub + Fan"
        cf_lbl = f"Bat Cloudflare ({cf_dom or 'HTTP2'})" if cf_tok else "Bo qua (Chi dung LAN)"
        ok_confirm = messagebox.askyesno(
            "Xac nhan Cai dat He thong moi",
            f"Ban co chac chan muon cai dat len may sau?\n\n"
            f"- Ten may     : {mname}\n"
            f"- IP may      : {ip}\n"
            f"- User SSH    : {user}\n"
            f"- Che do      : {mode_lbl}\n"
            f"- Cloudflare  : {cf_lbl}\n\n"
            f"Nhan YES de bat dau truyen file & cai dat tu dong.",
        )
        if not ok_confirm:
            return

        self.installing = True
        self.last_ip = ip
        self.share_info = None
        self.btn_start.config(state="disabled")
        self.btn_test.config(state="disabled")
        self.btn_open_web.config(state="disabled")
        self.btn_copy_share.config(state="disabled")
        self.set_progress(0, 2, f"Dang ket noi SSH toi {mname} ({ip})...")
        threading.Thread(
            target=self._install_worker,
            args=(mname, ip, user, pw, self.v_apply_hn.get(), self.v_mode.get(), cf_tok, cf_dom, bool(cf_tok or self.v_auto_share.get())),
            daemon=True,
        ).start()

    def on_open_web(self):
        if self.share_info:
            import webbrowser
            webbrowser.open(self.share_info[0])
        elif self.last_ip:
            import webbrowser
            webbrowser.open(f"http://{self.last_ip}:8000/setup")

    def _sftp_mkdir_p(self, sftp, remote_dir: str):
        cur = ""
        for part in [x for x in remote_dir.split("/") if x]:
            cur += "/" + part
            try:
                sftp.stat(cur)
            except IOError:
                sftp.mkdir(cur)

    def _install_worker(self, mname: str, ip: str, user: str, pw: str, apply_hn: bool, mode: str, cf_tok: str = "", cf_dom: str = "", auto_share: bool = True):
        cli = None
        try:
            pm = _ensure_paramiko()
            cli = pm.SSHClient()
            cli.set_missing_host_key_policy(pm.AutoAddPolicy())
            self.log_line(f"=== BAT DAU CAI DAT: {mname} ({user}@{ip}) ===")
            cli.connect(hostname=ip, username=user, password=pw, timeout=15)

            _, out_i, _ = cli.exec_command("echo $HOME; . /etc/os-release 2>/dev/null; echo \"OS=${ID:-unknown}:${VERSION_CODENAME:-}\"; lspci -nn 2>/dev/null | grep -ic 66a1 || true", timeout=10)
            lines_i = out_i.read().decode("utf-8", "replace").splitlines()
            r_home = (lines_i[0].strip() if lines_i else "") or (f"/root" if user == "root" else f"/home/{user}")
            os_info = lines_i[1].strip() if len(lines_i) > 1 else "OS=linux"
            gpu_cnt = lines_i[2].strip() if len(lines_i) > 2 else "?"
            layout = "gateway" if (SCRIPT_DIR / "scripts" / "03_setup_services.sh").is_file() else "relay"
            remote_folder = "mi50_ai_local" if layout == "gateway" else "Run_LLM_ON_MI50"
            r_root = posixpath.join(r_home, remote_folder)
            self.log_line(f"[OK] Ket noi {ip} | {os_info} | MI50 GPU phat hien: {gpu_cnt}")
            self.set_progress(1, 8, f"Dang chuan bi truyen ma nguon sang {r_root}...")

            files = collect_upload_files(SCRIPT_DIR)
            total_f = max(1, len(files))
            sftp = cli.open_sftp()
            made_dirs = set()
            for idx, (local_p, rel) in enumerate(files, 1):
                r_path = posixpath.join(r_root, rel)
                r_dir = posixpath.dirname(r_path)
                if r_dir not in made_dirs:
                    self._sftp_mkdir_p(sftp, r_dir)
                    made_dirs.add(r_dir)
                if local_p.suffix.lower() in (".sh", ".py"):
                    raw_b = local_p.read_bytes().replace(b"\r\n", b"\n")
                    with sftp.open(r_path, "wb") as rf:
                        rf.write(raw_b)
                else:
                    sftp.put(str(local_p), r_path)
                pct_f = 8 + int((idx / total_f) * 12)
                if idx == 1 or idx % 5 == 0 or idx == total_f:
                    self.set_progress(1, pct_f, f"Dang truyen file ({idx}/{total_f}): {rel}")
                    self.log_line(f"  [SFTP {idx}/{total_f}] {rel}")
            sftp.close()
            self.set_progress(2, 20, "Da chep xong ma nguon! Dang chuan bi cai dat tren Linux...")

            script_txt = build_remote_install_script(r_root, r_home, user, pw, mname, apply_hn, mode, cf_token=cf_tok, cf_domain=cf_dom, auto_share_key=auto_share, ip_hint=ip, cf_run_mode=self.v_cf_mode.get())
            chan = cli.get_transport().open_session()
            chan.get_pty(width=140, height=40)
            chan.set_combine_stderr(True)
            chan.exec_command("bash -s")
            chan.sendall((script_txt + "\n").encode("utf-8"))
            chan.shutdown_write()

            buf = ""
            while True:
                if chan.recv_ready():
                    chunk = chan.recv(4096).decode("utf-8", "replace")
                    buf += chunk.replace("\r", "\n")
                    while "\n" in buf:
                        ln, buf = buf.split("\n", 1)
                        ln_s = ln.rstrip()
                        if not ln_s:
                            continue
                        m_sh = re.search(r"@@MI50_SHARE_LINK:(.+?)@@", ln_s)
                        if m_sh:
                            parts_sh = m_sh.group(1).split("|")
                            if len(parts_sh) >= 3:
                                self.share_info = (parts_sh[0].strip(), parts_sh[1].strip(), parts_sh[2].strip())
                                self.log_line(f"[OK] LINK SHARE API KEY: {self.share_info[0]} | API: {self.share_info[2]}")
                                continue
                        self.log_line(ln_s)
                        parsed = parse_progress_line(ln_s, self.current_pct, self.current_stage)
                        if parsed:
                            st_i, pct_n, desc_n = parsed
                            self.set_progress(st_i, pct_n, desc_n)
                elif chan.exit_status_ready():
                    break
                else:
                    time.sleep(0.15)
            if buf.strip():
                self.log_line(buf.strip())
            rc = chan.recv_exit_status()
            if rc != 0:
                raise RuntimeError(f"Lenh cai dat tren {mname} ({ip}) tra ve ma loi exit={rc}. Kiem tra nhat ky phia tren.")

            self.set_progress(6, 100, f"[HOAN TAT 100%] Da cai xong {mname} ({ip})!")
            play_notification_sound(True)
            self.root.after(0, lambda: self.btn_open_web.config(state="normal"))
            if self.share_info:
                self.root.after(0, lambda: self.btn_copy_share.config(state="normal"))
            pub_base = f"https://{cf_dom}" if cf_dom else f"http://{ip}:8000"
            extra_share = f"\n- Link Share API Key: {self.share_info[0]}\n- API Key: {self.share_info[1]}\n- Base URL API: {self.share_info[2]}" if self.share_info else ""
            self.root.after(
                0,
                lambda: messagebox.showinfo(
                    "Cai dat Hoan tat 100%",
                    f"He thong {mname} ({ip}) da duoc cai dat thanh cong!\n\n"
                    f"- Web Quan tri / Khoi tao lan dau: {pub_base}/setup{extra_share}\n"
                    f"- Hoac mo Run_NEW_LLM.bat de dieu khien tu xa tu Windows.\n"
                    f"- Luu y: Neu day la lan dau cai ROCm/GRUB, hay reboot Ubuntu/Debian 1 lan (sudo poweroff 10s roi bat lai).",
                ),
            )
        except Exception as ex:
            self.log_line(f"[LOI CAI DAT] {ex}")
            self.set_progress(max(0, self.current_stage), self.current_pct, f"[LOI] {ex}", err_mode=True)
            play_notification_sound(False)
            self.root.after(0, lambda m=str(ex): messagebox.showerror("Cai dat that bai", f"Qua trinh cai dat gap loi:\n{m}"))
        finally:
            if cli is not None:
                try:
                    cli.close()
                except Exception:
                    pass
            self.installing = False
            self.root.after(0, lambda: (self.btn_start.config(state="normal"), self.btn_test.config(state="normal")))


def generate_macos_installer(out_dir: Path) -> Path:
    """Tao script cai dat 1 lenh cho macOS (Apple Silicon M1-M4 Unified RAM hoac Intel Mac CPU+RAM)."""
    sh_path = out_dir / "CAI_DAT_MACOS.sh"
    sh_body = """#!/bin/bash
set -e
echo "=================================================================="
echo "  CAI DAT HE THONG AI LOCAL TREN macOS (Apple Silicon / Intel CPU)"
echo "=================================================================="
if ! command -v brew >/dev/null 2>&1; then
  echo "[!] Chua co Homebrew. Hay cai Homebrew truoc:"
  echo '    /bin/bash -c "$(curl -fsSL https://raw.githubusercontent.com/Homebrew/install/HEAD/install.sh)"'
  exit 1
fi
echo "[1/3] Cai dat llama.cpp & Python 3 qua Homebrew..."
brew install llama.cpp python3 || true
mkdir -p "$HOME/models"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
echo "[2/3] Cau hinh che do mac dinh CPU/Unified RAM..."
cat <<'EOF' > "$HOME/.mi50_default_model.json"
{
  "enabled": false,
  "engine_mode": "cpu_only",
  "temperature": 1.0,
  "top_p": 0.95,
  "top_k": 64,
  "reasoning_effort": "xhigh"
}
EOF
echo "[3/3] Khoi chay Web Hub (:8001) & Agent cuc bo..."
pkill -f "relay_server.py" 2>/dev/null || true
pkill -f "ubuntu_agent.py" 2>/dev/null || true
nohup python3 -u "$SCRIPT_DIR/MI50_Relay_Hub/relay_server.py" > "$HOME/mi50_hub_mac.log" 2>&1 &
sleep 2
nohup python3 -u "$SCRIPT_DIR/MI50_Relay_Hub/ubuntu_agent.py" "http://127.0.0.1:8001" > "$HOME/mi50_agent_mac.log" 2>&1 &
echo "=================================================================="
echo "[OK] HOAN TAT! Mo trinh duyet truy cap: http://127.0.0.1:8001/setup"
echo "     Thu muc chua model .gguf: $HOME/models"
echo "=================================================================="
"""
    sh_path.write_text(sh_body, encoding="utf-8", newline="\n")
    return sh_path


def setup_windows_cpu_local(out_dir: Path):
    """Cai dat nhanh & tao launcher chay truc tiep tren Windows bang CPU + RAM (khong can VGA roi)."""
    models_dir = Path.home() / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    bat_path = out_dir / "CHAY_WEB_WINDOWS_CPU.bat"
    bat_body = (
        "@echo off\r\n"
        "chcp 65001 >nul\r\n"
        "cd /d \"%~dp0\"\r\n"
        "echo ============================================================\r\n"
        "echo   CHAY AI LOCAL TREN WINDOWS (CPU + RAM - KHONG CAN VGA ROI)\r\n"
        "echo ============================================================\r\n"
        "echo -> Khoi chay Web Hub (:8001) va Local Agent...\r\n"
        "start \"MI50 Web Hub\" /min python -u \"%~dp0MI50_Relay_Hub\\relay_server.py\"\r\n"
        "timeout /t 2 /nobreak >nul\r\n"
        "start \"MI50 CPU Agent\" /min python -u \"%~dp0MI50_Relay_Hub\\ubuntu_agent.py\" http://127.0.0.1:8001\r\n"
        "timeout /t 2 /nobreak >nul\r\n"
        "start http://127.0.0.1:8001/setup\r\n"
        "echo [OK] Da mo Web Quan Tri tai http://127.0.0.1:8001\r\n"
        "echo      Bo file .gguf vao: %USERPROFILE%\\models\r\n"
        "echo      Luu y: Dat llama-server.exe vao PATH hoac thu muc %USERPROFILE%\\llama.cpp\\\r\n"
        "pause\r\n"
    )
    bat_path.write_text(bat_body, encoding="utf-8")
    print("==================================================================")
    print("[OK] DA TAO BO CHAY WINDOWS CPU + RAM (KHONG CAN VGA ROI)!")
    print(f" - File khoi chay: {bat_path}")
    print(f" - Thu muc chua model .gguf: {models_dir}")
    print(" - Tai ban llama.cpp Windows CPU (bin-win-cpu-x64.zip) tai:")
    print("   https://github.com/ggml-org/llama.cpp/releases")
    print("   giai nen llama-server.exe vao %USERPROFILE%\\llama.cpp\\ (hoac PATH)")
    print(" - Sau do mo CHAY_WEB_WINDOWS_CPU.bat va chon Che do 4 (Chay CPU + RAM)!")
    print("==================================================================")


def main():
    if "--smoke-test" in sys.argv:
        assert validate_inputs("mi50-node", "192.168.1.50", "ai", "pass123") == ""
        assert validate_inputs("", "bad-ip", "ai", "") != ""
        sc = build_remote_install_script("/home/ai/Run_LLM_ON_MI50", "/home/ai", "ai", "pw", "mi50-node", True, "full")
        assert "@@MI50_STAGE:2:22:" in sc and "@@MI50_STAGE:6:100:" in sc
        print("SMOKE_TEST_OK")
        return
    if "--mode" in sys.argv:
        idx = sys.argv.index("--mode")
        mode_arg = sys.argv[idx + 1].strip().lower() if idx + 1 < len(sys.argv) else "gpu"
        if mode_arg == "windows_cpu":
            setup_windows_cpu_local(SCRIPT_DIR)
            return
        if mode_arg == "macos":
            p = generate_macos_installer(SCRIPT_DIR)
            print("==================================================================")
            print(f"[OK] Da tao script cai 1 lenh cho macOS: {p}")
            print("Copy thu muc Run_LLM_ON_MI50 sang may Mac va chay dung 1 lenh:")
            print("    bash ~/Run_LLM_ON_MI50/CAI_DAT_MACOS.sh")
            print("==================================================================")
            return
        if mode_arg == "cpu":
            os.environ["MI50_INSTALL_COMPUTE"] = "cpu"
    root = tk.Tk()
    InstallerGUI(root)
    root.mainloop()


if __name__ == "__main__":
    main()
