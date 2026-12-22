#!/usr/bin/env python3
"""
mat_khau.py - App Windows cai dat / doi mat khau quan tri (ac.db - MI50ACDB1).
- Tuong thich 100% voi Go Edge / Go Gateway (`ac_db.go`) va Python (`mi50_shared.py`).
- Bat buoc nhap dung: Ten may tinh (hostname), IP may tinh, User SSH & Mat khau may tinh (SSH/sudo)
  truoc khi cho phep cai lai mat khau moi hoac xoa ac.db reset ve /setup.
- Khong tu dien san mat khau may tinh de dam bao an toan.
"""

import argparse
import base64
import getpass
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

_ACDB_MAGIC = b"MI50ACDB1"
_ACDB_WRAP_SEED = b"mi50-rocm-local-account-vault-v1"
SCRIPT_DIR = Path(__file__).resolve().parent


def validate_host_auth_inputs(machine_name: str, ip: str, ssh_user: str, ssh_password: str) -> tuple:
    """Bat buoc nhap du Ten may tinh, IP may tinh, User SSH va Mat khau may tinh."""
    m = str(machine_name or "").strip()
    if not m or not re.match(r"^[a-zA-Z0-9._-]{2,64}$", m):
        raise ValueError("Bat buoc nhap Ten may tinh hop le (2-64 ky tu: chu, so, '.', '-', '_').")
    ip_s = str(ip or "").strip()
    try:
        ipaddress.ip_address(ip_s)
    except ValueError:
        raise ValueError("Bat buoc nhap dung dia chi IP may tinh Ubuntu/Debian (vd: 192.168.1.50).")
    u = str(ssh_user or "").strip()
    if not u or not re.match(r"^[a-zA-Z0-9_.-]{1,32}$", u):
        raise ValueError("Ten User SSH khong hop le (vd: ai, ubuntu, debian, root).")
    pw = str(ssh_password or "")
    if not pw:
        raise ValueError("Bat buoc nhap Mat khau may tinh (SSH / sudo) moi duoc cai lai mat khau!")
    return m, ip_s, u, pw


def validate_credentials(username: str, password: str, confirm_password: str) -> tuple:
    u = str(username or "").strip()
    p1 = str(password or "")
    p2 = str(confirm_password or "")
    if len(u) < 3 or not re.match(r"^[a-zA-Z0-9._-]+$", u):
        raise ValueError("Ten tai khoan quan tri phai >= 3 ky tu (chi gom chu, so, '.', '_', '-').")
    if len(p1) < 6:
        raise ValueError("Mat khau moi phai co it nhat 6 ky tu.")
    if p1 != p2:
        raise ValueError("2 lan nhap mat khau moi khong khop nhau!")
    return u, p1


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    iters = 120000
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iters)
    return f"pbkdf2_sha256${iters}${salt.hex()}${dk.hex()}"


def _derive_acdb_keys(salt: bytes) -> tuple:
    master = hashlib.pbkdf2_hmac("sha256", _ACDB_WRAP_SEED, salt, 60000, dklen=64)
    return master[:32], master[32:]


def _xor_sha256_ctr(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    offset = 0
    counter = 0
    while offset < len(data):
        blk = hmac.new(enc_key, nonce + struct.pack(">I", counter), hashlib.sha256).digest()
        take = min(len(blk), len(data) - offset)
        for i in range(take):
            out[offset + i] = data[offset + i] ^ blk[i]
        offset += take
        counter += 1
    return bytes(out)


def encrypt_acdb_payload(obj: dict) -> bytes:
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    salt = secrets.token_bytes(16)
    nonce = secrets.token_bytes(16)
    enc_key, mac_key = _derive_acdb_keys(salt)
    ct = _xor_sha256_ctr(enc_key, nonce, raw)
    tag = hmac.new(mac_key, _ACDB_MAGIC + salt + nonce + ct, hashlib.sha256).digest()
    return base64.b64encode(_ACDB_MAGIC + salt + nonce + tag + ct) + b"\n"


def decrypt_acdb_payload(raw_bytes: bytes) -> dict:
    blob = base64.b64decode(raw_bytes.strip(), validate=True)
    hdr = len(_ACDB_MAGIC) + 16 + 16 + 32
    if len(blob) <= hdr or blob[: len(_ACDB_MAGIC)] != _ACDB_MAGIC:
        raise ValueError("Dinh dang ac.db khong hop le.")
    p = len(_ACDB_MAGIC)
    salt, nonce, tag, ct = blob[p : p + 16], blob[p + 16 : p + 32], blob[p + 32 : p + 64], blob[p + 64 :]
    enc_key, mac_key = _derive_acdb_keys(salt)
    exp_tag = hmac.new(mac_key, _ACDB_MAGIC + salt + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, exp_tag):
        raise ValueError("Chu ky HMAC ac.db khong hop le.")
    plain = _xor_sha256_ctr(enc_key, nonce, ct)
    return json.loads(plain.decode("utf-8"))


def build_acdb_bytes(username: str, password: str, confirm_password: str, existing_path: Path = None) -> bytes:
    u, p = validate_credentials(username, password, confirm_password)
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    ub_user, ub_pass, created = "ubuntu", "ub_" + secrets.token_hex(12), now
    if existing_path and existing_path.is_file():
        try:
            old = decrypt_acdb_payload(existing_path.read_bytes())
            ub_user = str(old.get("ubuntu_user") or ub_user)
            ub_pass = str(old.get("ubuntu_pass") or ub_pass)
            created = str(old.get("created_at") or created)
        except Exception:
            pass
    obj = {
        "version": 1,
        "admin_user": u,
        "admin_pass_hash": hash_password(p),
        "ubuntu_user": ub_user,
        "ubuntu_pass": ub_pass,
        "created_at": created,
        "updated_at": now,
    }
    return encrypt_acdb_payload(obj)


def write_local_acdb(enc_bytes: bytes, target_path: Path = None) -> Path:
    dst = target_path or (SCRIPT_DIR / "ac.db")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f"{dst.name}.tmp.{os.getpid()}")
    tmp.write_bytes(enc_bytes)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, dst)
    return dst


def _ensure_paramiko():
    try:
        import paramiko
        return paramiko
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "paramiko"])
        import paramiko
        return paramiko


def _connect_and_verify_host(machine_name: str, ip: str, user: str, ssh_pw: str):
    """Ket noi SSH, xac minh sudo hop le va doi chieu Ten may tinh that tren Linux."""
    m, ip_s, usr, pw = validate_host_auth_inputs(machine_name, ip, user, ssh_pw)
    pm = _ensure_paramiko()
    cli = pm.SSHClient()
    cli.set_missing_host_key_policy(pm.AutoAddPolicy())
    cli.connect(hostname=ip_s, username=usr, password=pw, timeout=12)
    try:
        _, h_out, _ = cli.exec_command("hostname -s 2>/dev/null || hostname", timeout=8)
        remote_hn = h_out.read().decode("utf-8", "replace").strip()
        if not remote_hn or remote_hn.lower() != m.lower():
            raise ValueError(f"Ten may tinh khong khop! Ban nhap '{m}', nhung may tai {ip_s} co hostname la '{remote_hn}'.")
        # Xac minh quyen sudo dung voi mat khau may tinh da nhap
        stdin, s_out, s_err = cli.exec_command("sudo -S -p '' true", timeout=10)
        stdin.write(pw + "\n")
        stdin.flush()
        stdin.channel.shutdown_write()
        if s_out.channel.recv_exit_status() != 0:
            raise PermissionError("Mat khau sudo/may tinh khong dung hoac user khong co quyen sudo.")
        return cli
    except Exception:
        cli.close()
        raise


def push_acdb_to_ubuntu(machine_name: str, ip: str, user: str, ssh_pw: str, enc_bytes: bytes) -> list:
    cli = _connect_and_verify_host(machine_name, ip, user, ssh_pw)
    written = []
    try:
        b64_data = base64.b64encode(enc_bytes).decode("ascii")
        py_remote = f"""python3 - <<'PY'
import base64, os
raw = base64.b64decode("{b64_data}")
home = os.path.expanduser("~")
cands = [os.path.join(home, d) for d in ("Run_LLM_ON_MI50", "mi50_ai_local", "buid_mi50_ai_local") if os.path.isdir(os.path.join(home, d))]
if not cands:
    cands = [os.path.join(home, "Run_LLM_ON_MI50")]
for d in cands:
    os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "ac.db")
    with open(p, "wb") as f:
        f.write(raw)
    os.chmod(p, 0o600)
    print("WROTE:" + p)
PY"""
        _, out, err = cli.exec_command(py_remote, timeout=15)
        rc = out.channel.recv_exit_status()
        out_txt = out.read().decode("utf-8", "replace")
        err_txt = err.read().decode("utf-8", "replace").strip()
        if rc != 0:
            raise RuntimeError(err_txt or "Loi ghi ac.db tren Ubuntu.")
        for ln in out_txt.splitlines():
            if ln.startswith("WROTE:"):
                written.append(ln.split(":", 1)[1].strip())
        stdin, s_out, _ = cli.exec_command(
            "sudo -S -p '' bash -c 'for s in mi50-relay-hub.service mi50-gateway.service mi50-web-dashboard.service; do systemctl is-active --quiet $s && systemctl restart $s || true; done'",
            timeout=20,
        )
        stdin.write(ssh_pw + "\n")
        stdin.flush()
        stdin.channel.shutdown_write()
        s_out.channel.recv_exit_status()
    finally:
        cli.close()
    return written


def reset_acdb_everywhere(machine_name: str, ip: str, user: str, ssh_pw: str, do_local: bool = True) -> str:
    cli = _connect_and_verify_host(machine_name, ip, user, ssh_pw)
    msgs = []
    try:
        _, out, _ = cli.exec_command(
            "rm -f ~/Run_LLM_ON_MI50/ac.db ~/mi50_ai_local/ac.db ~/buid_mi50_ai_local/ac.db ~/ac.db && echo WIPED_OK",
            timeout=10,
        )
        out.read()
        msgs.append(f"Da xoa ac.db tren {machine_name.strip()} ({ip.strip()})")
    finally:
        cli.close()
    if do_local:
        for cand in (SCRIPT_DIR / "ac.db", SCRIPT_DIR / "Run_LLM_ON_MI50" / "ac.db"):
            if cand.is_file():
                cand.unlink()
                msgs.append(f"Da xoa Windows: {cand}")
    return " | ".join(msgs)


def launch_gui():
    import tkinter as tk
    from tkinter import messagebox

    def beep_ok(ok: bool):
        try:
            import winsound
            winsound.Beep(880 if ok else 320, 140)
        except Exception:
            pass

    existing_local = SCRIPT_DIR / "ac.db"
    root = tk.Tk()
    root.title("Cai Dat / Doi Mat Khau Quan Tri (mat_khau.bat -> ac.db)")
    root.geometry("580x555")
    root.resizable(False, False)
    bg, card, fg, mu, bd = "#0b1120", "#111c33", "#f8fafc", "#94a3b8", "#1e293b"
    root.configure(bg=bg)

    fr = tk.Frame(root, bg=card, highlightbackground=bd, highlightthickness=1, padx=16, pady=14)
    fr.pack(fill="both", expand=True, padx=14, pady=14)
    fr.columnconfigure(1, weight=1)

    tk.Label(fr, text="CAI DAT MAT KHAU QUAN TRI (ac.db)", font=("Segoe UI", 12, "bold"), fg="#38bdf8", bg=card).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
    tk.Label(fr, text="Bat buoc nhap dung Ten may tinh, IP & Mat khau may tinh (SSH/sudo) de xac minh truoc khi dat lai.", font=("Segoe UI", 8), fg="#fbbf24", bg=card).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 10))

    # Khong tu dien san thong tin nhay cam; bat buoc nhap thu cong moi lan doi mat khau
    v_machine = tk.StringVar(value="")
    v_ip = tk.StringVar(value="")
    v_ssh_u = tk.StringVar(value="ai")
    v_ssh_p = tk.StringVar(value="")
    v_user = tk.StringVar(value="")
    v_p1 = tk.StringVar(value="")
    v_p2 = tk.StringVar(value="")
    v_local = tk.BooleanVar(value=True)

    def add_row(r: int, label: str, var: tk.StringVar, show: str = ""):
        tk.Label(fr, text=label, fg=mu, bg=card, font=("Segoe UI", 9, "bold")).grid(row=r, column=0, sticky="w", padx=(0, 8), pady=4)
        tk.Entry(fr, textvariable=var, show=show, bg="#0f172a", fg=fg, insertbackground=fg, relief="flat", font=("Consolas", 10)).grid(row=r, column=1, sticky="ew", pady=4, ipady=4)

    add_row(2, "1. Ten may tinh (hostname):", v_machine)
    add_row(3, "2. IP may tinh Ubuntu/Debian:", v_ip)
    add_row(4, "3. User SSH:", v_ssh_u)
    add_row(5, "4. Mat khau may tinh (SSH/sudo):", v_ssh_p, "*")

    tk.Frame(fr, bg=bd, height=1).grid(row=6, column=0, columnspan=2, sticky="ew", pady=8)

    add_row(7, "Tai khoan web moi (>=3 kt):", v_user)
    add_row(8, "Mat khau web moi (>=6 kt):", v_p1, "*")
    add_row(9, "Nhap lai mat khau lan 2:", v_p2, "*")

    tk.Checkbutton(fr, text=f"Dong bo luu them ac.db tren Windows ({SCRIPT_DIR / 'ac.db'})", variable=v_local, bg=card, fg="#e2e8f0", selectcolor="#0f172a", activebackground=card).grid(row=10, column=0, columnspan=2, sticky="w", pady=(6, 4))

    lbl_st = tk.Label(fr, text="Trang thai: Hay nhap du Ten may tinh, IP & Mat khau may tinh de xac minh...", fg="#fbbf24", bg=card, font=("Segoe UI", 9), wraplength=520, justify="left")
    lbl_st.grid(row=11, column=0, columnspan=2, sticky="w", pady=(6, 8))

    btn_fr = tk.Frame(fr, bg=card)
    btn_fr.grid(row=12, column=0, columnspan=2, sticky="ew")

    def on_save():
        try:
            m, ip_s, su, sp = validate_host_auth_inputs(v_machine.get(), v_ip.get(), v_ssh_u.get(), v_ssh_p.get())
            enc = build_acdb_bytes(v_user.get(), v_p1.get(), v_p2.get(), existing_local if existing_local.is_file() else None)
        except ValueError as ex:
            messagebox.showwarning("Thieu xac minh / Thong tin chua hop le", str(ex))
            return
        btn_save.config(state="disabled")
        btn_rst.config(state="disabled")
        lbl_st.config(text=f"Dang xac minh may '{m}' ({ip_s}) va cai dat ac.db...", fg="#38bdf8")

        def worker():
            res_msgs = []
            try:
                r_paths = push_acdb_to_ubuntu(m, ip_s, su, sp, enc)
                res_msgs.append("[Ubuntu] " + ", ".join(r_paths))
                if v_local.get():
                    p_loc = write_local_acdb(enc)
                    res_msgs.append(f"[Windows] {p_loc}")
                beep_ok(True)
                msg = "Xac minh may tinh thanh cong & da luu mat khau moi!\n" + "\n".join(res_msgs)
                root.after(0, lambda: (lbl_st.config(text="[OK] Da cai mat khau moi vao ac.db!", fg="#4ade80"), messagebox.showinfo("Thanh cong", msg)))
            except Exception as ex:
                beep_ok(False)
                root.after(0, lambda m_err=str(ex): (lbl_st.config(text=f"[LOI] {m_err}", fg="#f87171"), messagebox.showerror("Loi xac minh / luu mat khau", m_err)))
            finally:
                root.after(0, lambda: (btn_save.config(state="normal"), btn_rst.config(state="normal")))

        threading.Thread(target=worker, daemon=True).start()

    def on_reset():
        try:
            m, ip_s, su, sp = validate_host_auth_inputs(v_machine.get(), v_ip.get(), v_ssh_u.get(), v_ssh_p.get())
        except ValueError as ex:
            messagebox.showwarning("Bat buoc xac minh may tinh", str(ex))
            return
        if not messagebox.askyesno("Xac nhan xoa ac.db", f"Xac minh may '{m}' ({ip_s}) va xoa ac.db de dua ve /setup?\n(Khong anh huong model hay danh sach API Key)"):
            return
        btn_save.config(state="disabled")
        btn_rst.config(state="disabled")
        lbl_st.config(text=f"Dang xac minh may '{m}' ({ip_s}) & xoa ac.db...", fg="#38bdf8")

        def worker_rst():
            try:
                msg = reset_acdb_everywhere(m, ip_s, su, sp, bool(v_local.get()))
                beep_ok(True)
                root.after(0, lambda: (lbl_st.config(text="[OK] " + msg, fg="#4ade80"), messagebox.showinfo("Da reset", msg)))
            except Exception as ex:
                beep_ok(False)
                root.after(0, lambda m_err=str(ex): (lbl_st.config(text=f"[LOI] {m_err}", fg="#f87171"), messagebox.showerror("Loi xac minh / reset", m_err)))
            finally:
                root.after(0, lambda: (btn_save.config(state="normal"), btn_rst.config(state="normal")))

        threading.Thread(target=worker_rst, daemon=True).start()

    btn_save = tk.Button(btn_fr, text="Xac minh & Luu Mat Khau Moi", command=on_save, bg="#16a34a", fg="#ffffff", relief="flat", font=("Segoe UI", 9, "bold"), padx=14, pady=6, cursor="hand2")
    btn_save.pack(side="left", padx=(0, 8))
    btn_rst = tk.Button(btn_fr, text="Xoa ac.db (Reset ve /setup)", command=on_reset, bg="#dc2626", fg="#ffffff", relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=6, cursor="hand2")
    btn_rst.pack(side="left")

    root.mainloop()


def main():
    ap = argparse.ArgumentParser(description="App cai dat / doi mat khau quan tri MI50 AI Local (bat buoc xac minh Ten may + IP + Mat khau may tinh)")
    ap.add_argument("--cli", action="store_true", help="Chay che do dong lenh khong mo cua so GUI")
    ap.add_argument("--machine", default="", help="Ten may tinh (hostname Ubuntu/Debian)")
    ap.add_argument("--host", default="", help="IP may tinh Ubuntu/Debian")
    ap.add_argument("--ssh-user", default="", help="User SSH Ubuntu/Debian")
    ap.add_argument("--ssh-pass", default="", help="Mat khau may tinh (SSH/sudo)")
    ap.add_argument("--user", default="", help="Ten tai khoan web quan tri (>= 3 ky tu)")
    ap.add_argument("--password", default="", help="Mat khau web moi (>= 6 ky tu)")
    ap.add_argument("--reset", action="store_true", help="Xoa ac.db de khoi phuc /setup")
    args = ap.parse_args()

    if args.cli or args.user or args.reset:
        m = args.machine or input("1. Ten may tinh (hostname): ").strip()
        ip = args.host or input("2. IP may tinh Ubuntu/Debian: ").strip()
        su = args.ssh_user or (input("3. User SSH [ai]: ").strip() or "ai")
        sp = args.ssh_pass or getpass.getpass("4. Mat khau may tinh (SSH/sudo): ")
        m, ip, su, sp = validate_host_auth_inputs(m, ip, su, sp)
        if args.reset:
            print(reset_acdb_everywhere(m, ip, su, sp, True))
            return 0
        u = args.user or input("Tai khoan web quan tri (>=3 ky tu): ").strip()
        p1 = args.password or getpass.getpass("Mat khau web moi (>=6 ky tu): ")
        p2 = args.password or getpass.getpass("Nhap lai mat khau lan 2: ")
        enc = build_acdb_bytes(u, p1, p2, SCRIPT_DIR / "ac.db")
        r_paths = push_acdb_to_ubuntu(m, ip, su, sp, enc)
        p_loc = write_local_acdb(enc)
        print("[OK] Da dong bo Ubuntu:", ", ".join(r_paths))
        print(f"[OK] Da luu Windows: {p_loc}")
        return 0

    launch_gui()
    return 0


if __name__ == "__main__":
    sys.exit(main())
