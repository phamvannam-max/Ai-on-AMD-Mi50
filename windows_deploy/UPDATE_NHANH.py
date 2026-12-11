#!/usr/bin/env python3
"""
UPDATE_NHANH.py - Cap nhat nhanh qua SSH tu Windows sang Ubuntu (chi gui file thay doi).
- Kiem tra cu phap Python (-B -m py_compile) truoc khi day len Ubuntu.
- Tu dong `go build` neu go_gateway/ thay doi va chi restart dung service anh huong.
"""

import argparse
import base64
import getpass
import hashlib
import json
import posixpath
import subprocess
import sys
from pathlib import Path

try:
    import paramiko
except ImportError:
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


def collect_local_files() -> dict:
    out = {}
    for p in sorted(PROJ_ROOT.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(PROJ_ROOT).as_posix()
        if rel.startswith(("windows_deploy/", ".git/")) or "__pycache__" in p.parts or p.name == "mi50-gateway" or p.suffix in (".pyc", ".bat"):
            continue
        raw = p.read_bytes()
        if p.suffix == ".sh":
            raw = raw.replace(b"\r\n", b"\n")
        out[rel] = (p, hashlib.sha256(raw).hexdigest(), raw)
    return out


def sftp_mkdir_p(sftp, remote_dir: str):
    cur = ""
    for part in [x for x in remote_dir.split("/") if x]:
        cur += "/" + part
        try:
            sftp.stat(cur)
        except IOError:
            sftp.mkdir(cur)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="")
    args = ap.parse_args()

    local_files = collect_local_files()
    py_paths = [str(v[0]) for k, v in local_files.items() if k.endswith(".py")]
    if py_paths:
        subprocess.run([sys.executable, "-B", "-m", "py_compile", *py_paths], check=True)

    ip, user, pw = load_saved()
    if args.host:
        ip = args.host
    if not pw:
        ip = input(f"IP Ubuntu [{ip}]: ").strip() or ip
        user = input(f"User SSH [{user}]: ").strip() or user
        pw = getpass.getpass("Mat khau SSH: ")

    c = paramiko.SSHClient()
    c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    c.connect(hostname=ip, username=user, password=pw, timeout=12)
    _, out, _ = c.exec_command("echo $HOME")
    r_home = out.read().decode("utf-8").strip() or f"/home/{user}"
    r_root = f"{r_home}/mi50_ai_local_share_github"

    _, h_out, _ = c.exec_command(f"cd {r_root} 2>/dev/null && find . -type f -exec sha256sum {{}} + || true")
    remote_sha = {}
    for ln in h_out.read().decode("utf-8", errors="replace").splitlines():
        parts = ln.split(None, 1)
        if len(parts) == 2:
            remote_sha[parts[1].lstrip("./")] = parts[0]

    changed = [rel for rel, (_, sha, _) in sorted(local_files.items()) if remote_sha.get(rel) != sha]
    if not changed:
        print("[OK] Ubuntu da dong bo moi nhat, khong co file thay doi.")
        c.close()
        return

    print(f"-> Dang cap nhat {len(changed)} file:")
    sftp = c.open_sftp()
    for rel in changed:
        r_path = posixpath.join(r_root, rel)
        sftp_mkdir_p(sftp, posixpath.dirname(r_path))
        with sftp.open(r_path, "wb") as rf:
            rf.write(local_files[rel][2])
        print(f"   * {rel}")
    sftp.close()

    c.exec_command(f"chmod +x {r_root}/scripts/*.sh {r_root}/python_ctrl/*.py")
    esc_pw = pw.replace("'", "'\"'\"'")
    cmds = []
    if any(r.startswith("go_gateway/") for r in changed):
        print("-> Dang build lai Go Gateway (mi50-gateway)...")
        cmds.append(f"cd {r_root}/go_gateway && go build -o mi50-gateway . && printf '%s\\n' '{esc_pw}' | sudo -S systemctl restart mi50-gateway.service")
    if "python_ctrl/hw_controller.py" in changed:
        cmds.append(f"printf '%s\\n' '{esc_pw}' | sudo -S systemctl restart mi50-hw-ctrl.service")
    if "python_ctrl/05_mi50_fan_control.py" in changed:
        cmds.append(f"printf '%s\\n' '{esc_pw}' | sudo -S systemctl restart mi50-fan.service")

    if cmds:
        _, ro, re_ = c.exec_command(" && ".join(cmds), timeout=60)
        print(ro.read().decode("utf-8", errors="replace").strip())
        err = re_.read().decode("utf-8", errors="replace").strip()
        if err and "[sudo]" not in err:
            print(err)
    print("[OK] Cap nhat thanh cong!")
    c.close()


if __name__ == "__main__":
    main()
