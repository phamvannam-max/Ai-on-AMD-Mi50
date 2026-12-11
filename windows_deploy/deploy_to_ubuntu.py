#!/usr/bin/env python3
"""
deploy_to_ubuntu.py - Day toan bo du an mi50_ai_local_share_github sang may Ubuntu qua SSH/SFTP.
Khong gan san IP hay mat khau ca nhan; luu cau hinh rieng vao windows_deploy/config.local.json.
"""

import base64
import getpass
import json
import os
import posixpath
import subprocess
import sys
from pathlib import Path

try:
    import paramiko
except ImportError:
    print("-> Dang cai thu vien paramiko...")
    subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "paramiko"])
    import paramiko

DEPLOY_DIR = Path(__file__).resolve().parent
PROJ_ROOT = DEPLOY_DIR.parent
CFG_FILE = DEPLOY_DIR / "config.local.json"


def load_saved():
    ip, user, pw = "192.168.1.100", "ubuntu", ""
    if CFG_FILE.exists():
        try:
            d = json.loads(CFG_FILE.read_text(encoding="utf-8"))
            ip = d.get("ssh_host") or ip
            user = d.get("ssh_user") or user
            if d.get("remember_pass") and d.get("saved_pass_b64"):
                pw = base64.b64decode(d["saved_pass_b64"].encode("ascii")).decode("utf-8")
        except Exception:
            pass
    return ip, user, pw


def save_cfg(ip: str, user: str, pw: str, remember: bool):
    data = {
        "ssh_host": ip,
        "ssh_user": user,
        "remember_pass": remember,
        "saved_pass_b64": base64.b64encode(pw.encode("utf-8")).decode("ascii") if (remember and pw) else "",
    }
    CFG_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def sftp_mkdir_p(sftp, remote_dir: str):
    cur = ""
    for part in [x for x in remote_dir.split("/") if x]:
        cur += "/" + part
        try:
            sftp.stat(cur)
        except IOError:
            sftp.mkdir(cur)


def main():
    print("==========================================================")
    print("  TRIEN KHAI MI50_AI_LOCAL_SHARE_GITHUB SANG MAY UBUNTU QUA SSH")
    print("==========================================================")
    def_ip, def_user, def_pw = load_saved()
    ip = input(f"Nhap IP Ubuntu (Enter = {def_ip}): ").strip() or def_ip
    user = input(f"Nhap User SSH (Enter = {def_user}): ").strip() or def_user
    if def_pw and ip == def_ip and user == def_user:
        pw_in = getpass.getpass("Nhap Mat khau SSH (Enter = dung pass da luu): ")
        pw = pw_in if pw_in else def_pw
    else:
        pw = getpass.getpass("Nhap Mat khau SSH: ")

    remember = bool(def_pw)
    if not def_pw or ip != def_ip or user != def_user:
        ans = input("Ghi nho IP/Mat khau cho UPDATE_NHANH lan sau? [Y/n]: ").strip().lower()
        remember = ans != "n"

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    print(f"-> Dang ket noi {user}@{ip} ...")
    try:
        client.connect(hostname=ip, username=user, password=pw, timeout=12)
    except Exception as e:
        print(f"[LOI] Khong ket noi duoc SSH: {e}")
        sys.exit(1)

    save_cfg(ip, user, pw, remember)
    _, out, _ = client.exec_command("echo $HOME")
    r_home = out.read().decode("utf-8").strip() or f"/home/{user}"
    r_root = f"{r_home}/mi50_ai_local_share_github"

    sftp = client.open_sftp()
    cnt = 0
    for p in sorted(PROJ_ROOT.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(PROJ_ROOT).as_posix()
        if rel.startswith(".git/") or "__pycache__" in p.parts or p.name in ("config.local.json", "mi50-gateway"):
            continue
        if p.suffix in (".pyc",):
            continue
        r_path = posixpath.join(r_root, rel)
        sftp_mkdir_p(sftp, posixpath.dirname(r_path))
        if p.suffix == ".sh":
            txt = p.read_bytes().replace(b"\r\n", b"\n")
            with sftp.open(r_path, "wb") as rf:
                rf.write(txt)
        else:
            sftp.put(str(p), r_path)
        cnt += 1
        print(f"  [{cnt}] {rel}")
    sftp.close()
    client.exec_command(f"chmod +x {r_root}/scripts/*.sh {r_root}/python_ctrl/*.py")
    print(f"\n[OK] Da chep {cnt} file sang {r_root}!")

    print("\nChon hanh dong:")
    print("  [1] Build Go + Cai tat ca systemd services (03_setup_services.sh)")
    print("  [2] Cai ROCm 6.3 + Build llama.cpp gfx906 + Go (01_setup_rocm_llamacpp.sh)")
    print("  [3] Cai TOAN BO tu con so 0 (INSTALL_ALL_ON_UBUNTU.sh)")
    print("  [4] Kiem tra card MI50 (02_check_cards_and_errors.sh)")
    print("  [0] Thoat (chi chep file)")
    act = input("Chon [0-4] (mac dinh 1): ").strip() or "1"

    script_map = {
        "1": f"bash {r_root}/scripts/03_setup_services.sh",
        "2": f"bash {r_root}/scripts/01_setup_rocm_llamacpp.sh",
        "3": f"bash {r_root}/scripts/INSTALL_ALL_ON_UBUNTU.sh",
        "4": f"bash {r_root}/scripts/02_check_cards_and_errors.sh",
    }
    if act in script_map:
        esc_pw = pw.replace("'", "'\"'\"'")
        cmd = f"printf '%s\\n' '{esc_pw}' | sudo -S -v >/dev/null 2>&1; {script_map[act]}"
        _, s_out, s_err = client.exec_command(cmd, get_pty=True)
        for line in iter(s_out.readline, ""):
            print(line, end="")
    client.close()


if __name__ == "__main__":
    main()
