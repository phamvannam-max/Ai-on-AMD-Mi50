#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mi50_golden_backup.py - Dong bang ban chuan (Golden Backup), Khoi phuc (Auto-Rollback) & Kiem chung suc khoe MI50.

Cach dung:
  python scripts/mi50_golden_backup.py backup --local-only
  python scripts/mi50_golden_backup.py backup --remote          # Can MI50_SSH_PASS hoac nhap tay
  python scripts/mi50_golden_backup.py restore --local-only
  python scripts/mi50_golden_backup.py restore --remote
  python scripts/mi50_golden_backup.py verify --local-only
  python scripts/mi50_golden_backup.py verify --remote

Bao ve cung (Section 0):
  - Khong bao gio luu/xoa ac.db, model .gguf, hay thong tin mat khau trong ban sao luu.
  - Khong bao gio vuot nguong cong suat 190W/card hoac cham GRUB/display-manager.
"""
import argparse
import datetime
import getpass
import json
import os
import shutil
import socket
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BACKUPS_DIR = os.path.join(ROOT, "backups")
LATEST_PTR = os.path.join(BACKUPS_DIR, "LATEST_GOLDEN.json")
CFG_LOCAL = os.path.join(ROOT, "mi50_ssh_online_local.json")
TOOLS_DIR = os.path.join(ROOT, "tools")

# Danh sach file loi duoc dong bang trong Golden Snapshot cuc bo
CORE_BACKUP_FILES = [
    "MI50_Relay_Hub/relay_server.py",
    "MI50_Relay_Hub/ubuntu_agent.py",
    "MI50_Relay_Hub/ssh_online_updater.py",
    "MI50_Relay_Hub/go_edge/main.go",
    "MI50_Relay_Hub/go_edge/ac_db.go",
    "MI50_Relay_Hub/go_edge/token_ledger.go",
    "09_mi50_boot_guardian.py",
    "08_auto_vram_setup.sh",
    "05_mi50_fan_control.py",
    "scripts/upgrade_llama_cpp_gfx906.sh",
    "scripts/check_mi50_p2p.sh",
    "scripts/run_mi50.sh",
    "scripts/bench_mi50_p2p.sh",
    "tests/test_mi50_core.py",
]

MAX_SAFE_POWER_W = 190.0
MAX_SAFE_TEMP_C = 82.0


def load_ssh_defaults() -> dict:
    cfg = {"conn_mode": "online", "ssh_host": "", "local_ip": "", "ssh_user": "ai", "remote_dir": "/home/ai/Run_LLM_ON_MI50"}
    try:
        if os.path.isfile(CFG_LOCAL):
            cfg.update(json.load(open(CFG_LOCAL, encoding="utf-8")))
    except Exception:
        pass
    return cfg


def open_ssh_connection(mode: str = "", host: str = "", user: str = "", password: str = ""):
    """Mo ket noi SSH (LAN truc tiep hoac Cloudflare Access TCP). Khong bao gio hardcode mat khau."""
    import paramiko

    cfg = load_ssh_defaults()
    mode = (mode or os.environ.get("MI50_CONN_MODE") or cfg.get("conn_mode") or "online").strip().lower()
    if not host:
        host = os.environ.get("MI50_SSH_HOST") or (cfg.get("local_ip") if mode == "local" else cfg.get("ssh_host")) or ""
    user = user or os.environ.get("MI50_SSH_USER") or cfg.get("ssh_user") or "ai"
    password = password or os.environ.get("MI50_SSH_PASS") or ""
    if not host:
        raise RuntimeError("Chua co host/IP Ubuntu. Hay cau hinh trong SSH online.bat hoac truyen --host / MI50_SSH_HOST.")
    if not password:
        if sys.stdin.isatty():
            password = getpass.getpass(f"Nhap mat khau SSH ({user}@{host}): ")
        else:
            raise RuntimeError("Thieu mat khau SSH! Hay dat bien moi truong MI50_SSH_PASS truoc khi chay che do tu dong.")

    cli = paramiko.SSHClient()
    cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    if mode == "local":
        ip_part, ssh_port = host, 22
        if ":" in host:
            ip_part, p_str = host.rsplit(":", 1)
            ssh_port = int(p_str)
        cli.connect(ip_part, port=ssh_port, username=user, password=password, timeout=15, banner_timeout=20)
        if cli.get_transport():
            cli.get_transport().set_keepalive(20)
        return None, cli, user, password

    cf_cands = [
        os.path.join(TOOLS_DIR, "cloudflared.exe"),
        os.path.join(ROOT, "cloudflared.exe"),
        shutil.which("cloudflared") or "",
    ]
    cf_bin = next((p for p in cf_cands if p and os.path.isfile(p)), "")
    if not cf_bin:
        raise RuntimeError("Khong tim thay cloudflared.exe! Hay mo SSH online.bat 1 lan de tai tu dong.")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    proc = subprocess.Popen(
        [cf_bin, "access", "tcp", "--hostname", host, "--url", f"127.0.0.1:{port}"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    last_err = None
    for _ in range(3):
        time.sleep(2.5)
        try:
            cli.connect("127.0.0.1", port=port, username=user, password=password, timeout=20, banner_timeout=25)
            if cli.get_transport():
                cli.get_transport().set_keepalive(20)
            return proc, cli, user, password
        except Exception as e:
            last_err = e
    proc.terminate()
    raise RuntimeError(f"Khong ket noi duoc Cloudflare SSH {host}: {last_err}")


def ssh_run(cli, cmd: str, timeout: int = 60) -> tuple:
    _, stdout, stderr = cli.exec_command(cmd, timeout=timeout)
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    rc = stdout.channel.recv_exit_status()
    return rc, out, err


def create_local_golden_backup(tag: str = "", backups_dir: str = "") -> dict:
    backups_dir = backups_dir or BACKUPS_DIR
    os.makedirs(backups_dir, exist_ok=True)
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"golden_{ts}" + (f"_{tag}" if tag else "")
    dst = os.path.join(backups_dir, name)
    os.makedirs(dst, exist_ok=True)

    copied = []
    for rel in CORE_BACKUP_FILES:
        src = os.path.join(ROOT, rel.replace("/", os.sep))
        if os.path.isfile(src):
            out_p = os.path.join(dst, rel.replace("/", os.sep))
            os.makedirs(os.path.dirname(out_p), exist_ok=True)
            shutil.copy2(src, out_p)
            copied.append(rel)

    meta = {
        "name": name,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "local_dir": dst,
        "files": copied,
        "remote_dir": "",
    }
    open(os.path.join(dst, "manifest.json"), "w", encoding="utf-8").write(json.dumps(meta, indent=2, ensure_ascii=False))
    ptr_file = os.path.join(backups_dir, "LATEST_GOLDEN.json")
    open(ptr_file, "w", encoding="utf-8").write(json.dumps(meta, indent=2, ensure_ascii=False))
    return meta


def restore_local_golden_backup(snapshot_name: str = "", backups_dir: str = "") -> dict:
    backups_dir = backups_dir or BACKUPS_DIR
    ptr_file = os.path.join(backups_dir, "LATEST_GOLDEN.json")
    if snapshot_name:
        snap_dir = os.path.join(backups_dir, snapshot_name)
    elif os.path.isfile(ptr_file):
        meta = json.load(open(ptr_file, encoding="utf-8"))
        snap_dir = meta.get("local_dir", "")
    else:
        raise RuntimeError("Chua co Golden Backup nao tren may cuc bo!")
    if not os.path.isdir(snap_dir):
        raise RuntimeError(f"Khong tim thay thu muc Golden Backup: {snap_dir}")

    manifest_p = os.path.join(snap_dir, "manifest.json")
    files = json.load(open(manifest_p, encoding="utf-8")).get("files", CORE_BACKUP_FILES) if os.path.isfile(manifest_p) else CORE_BACKUP_FILES
    restored = []
    for rel in files:
        src = os.path.join(snap_dir, rel.replace("/", os.sep))
        dst = os.path.join(ROOT, rel.replace("/", os.sep))
        if os.path.isfile(src):
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            restored.append(rel)
    return {"snapshot": os.path.basename(snap_dir), "restored_count": len(restored), "files": restored}


def create_remote_golden_backup(cli, remote_dir: str, tag: str = "") -> str:
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    name = f"golden_{ts}" + (f"_{tag}" if tag else "")
    cmd = f"""set -e
BDIR="$HOME/mi50_golden_backup/{name}"
mkdir -p "$BDIR/MI50_Relay_Hub" "$BDIR/scripts" "$BDIR/bin"
for f in MI50_Relay_Hub/relay_server.py MI50_Relay_Hub/ubuntu_agent.py 09_mi50_boot_guardian.py 08_auto_vram_setup.sh; do
  [ -f "{remote_dir}/$f" ] && cp -a "{remote_dir}/$f" "$BDIR/$f" || true
done
cp -a "{remote_dir}/scripts/"*.sh "$BDIR/scripts/" 2>/dev/null || true
if [ -x "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-server" ]; then
  cp -a "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-server" "$BDIR/bin/llama-server"
fi
ln -sfn "$BDIR" "$HOME/mi50_golden_backup/LATEST"
echo "$BDIR"
"""
    rc, out, err = ssh_run(cli, cmd, timeout=60)
    if rc != 0:
        raise RuntimeError(f"Tao Golden Backup tren Ubuntu that bai (rc={rc}): {err or out}")
    return out.strip().splitlines()[-1]


def restore_remote_golden_backup(cli, remote_dir: str, password: str) -> str:
    safe_pw = password.replace("'", "'\\''")
    cmd = f"""set -e
BDIR="$(readlink -f "$HOME/mi50_golden_backup/LATEST")"
[ -d "$BDIR" ] || {{ echo "KHONG TIM THAY GOLDEN BACKUP TREN UBUNTU"; exit 1; }}
for f in MI50_Relay_Hub/relay_server.py MI50_Relay_Hub/ubuntu_agent.py 09_mi50_boot_guardian.py 08_auto_vram_setup.sh; do
  [ -f "$BDIR/$f" ] && cp -f "$BDIR/$f" "{remote_dir}/$f" || true
done
cp -f "$BDIR/scripts/"*.sh "{remote_dir}/scripts/" 2>/dev/null || true
chmod +x "{remote_dir}/scripts/"*.sh 2>/dev/null || true
if [ -x "$BDIR/bin/llama-server" ]; then
  mkdir -p "$HOME/mi50_rocm_engine/llama.cpp/build/bin"
  cp -f "$BDIR/bin/llama-server" "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-server"
fi
(systemctl list-unit-files mi50-py-hub.service | grep -q enabled && echo '{safe_pw}' | sudo -S systemctl restart mi50-py-hub.service || true)
echo '{safe_pw}' | sudo -S systemctl restart mi50-relay-hub.service mi50-ubuntu-agent.service
sleep 2
curl -sS -m 5 http://127.0.0.1:8000/health
echo ""
echo "RESTORED_FROM=$BDIR"
"""
    rc, out, err = ssh_run(cli, cmd, timeout=90)
    if rc != 0:
        raise RuntimeError(f"Khoi phuc Golden Backup tren Ubuntu that bai (rc={rc}): {err or out}")
    return out.strip()


def verify_local_health() -> dict:
    res = subprocess.run([sys.executable, os.path.join(ROOT, "tests", "test_mi50_core.py")], capture_output=True, text=True)
    return {"ok": res.returncode == 0, "returncode": res.returncode, "output": (res.stdout + "\n" + res.stderr).strip()}


def verify_remote_health(cli) -> dict:
    cmd = r"""
python3 - <<'PY'
import glob, json, os, subprocess, urllib.request
res = {"services": {}, "health_http": False, "gpus": [], "safety_ok": True, "warnings": []}
for svc in ("mi50-relay-hub.service", "mi50-ubuntu-agent.service", "mi50-py-hub.service"):
    r = subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True)
    res["services"][svc] = r.stdout.strip() or r.stderr.strip()
try:
    with urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=4) as r:
        res["health_http"] = (r.status == 200)
except Exception as e:
    res["warnings"].append(f"health_http_err: {e}")
for idx, hw in enumerate(sorted(glob.glob("/sys/class/drm/card*/device/hwmon/hwmon*"))):
    def _rd(fn):
        p = os.path.join(hw, fn)
        try: return int(open(p).read().strip())
        except Exception: return 0
    temp_c = round(_rd("temp1_input") / 1000.0, 1)
    junc_c = round(_rd("temp2_input") / 1000.0, 1)
    pwr_w = round(_rd("power1_average") / 1e6, 1) if _rd("power1_average") else round(_rd("power1_input") / 1e6, 1)
    cap_w = round(_rd("power1_cap") / 1e6, 1)
    if cap_w > 191.0 or pwr_w > 195.0:
        res["safety_ok"] = False
        res["warnings"].append(f"GPU{idx} power vuot 190W (cur={pwr_w}W, cap={cap_w}W)")
    if temp_c >= 82.0 or junc_c >= 95.0:
        res["safety_ok"] = False
        res["warnings"].append(f"GPU{idx} qua nhiet (edge={temp_c}C, junc={junc_c}C)")
    res["gpus"].append({"idx": idx, "edge_c": temp_c, "junc_c": junc_c, "power_w": pwr_w, "cap_w": cap_w})
print(json.dumps(res))
PY
"""
    rc, out, err = ssh_run(cli, cmd, timeout=25)
    if rc != 0:
        return {"ok": False, "error": err or out}
    try:
        data = json.loads(out.strip().splitlines()[-1])
        data["ok"] = bool(data.get("health_http") and data.get("safety_ok"))
        return data
    except Exception as e:
        return {"ok": False, "error": f"JSON parse err: {e}", "raw": out[:400]}


def main():
    ap = argparse.ArgumentParser(description="MI50 Golden Backup, Auto-Rollback & Health Verifier")
    ap.add_argument("action", choices=("backup", "restore", "verify"))
    ap.add_argument("--local-only", action="store_true", help="Chi thao tac tren may Windows cuc bo")
    ap.add_argument("--remote", action="store_true", help="Thao tac dong thoi tren may Ubuntu qua SSH")
    ap.add_argument("--mode", default="", help="online | local")
    ap.add_argument("--host", default="", help="Ten mien Cloudflare SSH hoac IP LAN Ubuntu")
    ap.add_argument("--user", default="", help="Tai khoan SSH Ubuntu")
    ap.add_argument("--tag", default="", help="Nhan phu cho snapshot")
    ap.add_argument("--snapshot", default="", help="Ten snapshot cu the khi restore cuc bo")
    args = ap.parse_args()

    cfg = load_ssh_defaults()
    rdir = cfg.get("remote_dir", "/home/ai/Run_LLM_ON_MI50")

    if args.action == "backup":
        meta = create_local_golden_backup(tag=args.tag)
        print(f"[OK] Golden Backup cuc bo: {meta['local_dir']} ({len(meta['files'])} file)")
        if args.remote and not args.local_only:
            proc, cli, _, _ = open_ssh_connection(args.mode, args.host, args.user)
            try:
                rb = create_remote_golden_backup(cli, rdir, tag=args.tag)
                meta["remote_dir"] = rb
                open(LATEST_PTR, "w", encoding="utf-8").write(json.dumps(meta, indent=2, ensure_ascii=False))
                print(f"[OK] Golden Backup Ubuntu: {rb}")
            finally:
                cli.close()
                if proc:
                    proc.terminate()

    elif args.action == "restore":
        res = restore_local_golden_backup(snapshot_name=args.snapshot)
        print(f"[OK] Da khoi phuc cuc bo tu {res['snapshot']} ({res['restored_count']} file).")
        if args.remote and not args.local_only:
            proc, cli, _, pwd = open_ssh_connection(args.mode, args.host, args.user)
            try:
                out = restore_remote_golden_backup(cli, rdir, pwd)
                print(f"[OK] Da khoi phuc Ubuntu:\n{out}")
            finally:
                cli.close()
                if proc:
                    proc.terminate()

    elif args.action == "verify":
        loc = verify_local_health()
        print(f"[LOCAL VERIFY] {'OK' if loc['ok'] else 'FAIL'}")
        if not loc["ok"]:
            print(loc["output"])
            sys.exit(1)
        if args.remote and not args.local_only:
            proc, cli, _, _ = open_ssh_connection(args.mode, args.host, args.user)
            try:
                rem = verify_remote_health(cli)
                print("[REMOTE VERIFY]", json.dumps(rem, ensure_ascii=False))
                if not rem.get("ok"):
                    sys.exit(2)
            finally:
                cli.close()
                if proc:
                    proc.terminate()


if __name__ == "__main__":
    main()
