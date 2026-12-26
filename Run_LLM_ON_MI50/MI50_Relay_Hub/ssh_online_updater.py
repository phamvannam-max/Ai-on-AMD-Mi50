#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MI50 SSH Online Updater - Day code tu xa qua Cloudflare Tunnel SSH (khong can cung mang LAN)
Ho tro giao dien nhap ten mien Cloudflare SSH, tai khoan, mat khau, thanh tien do % va am thanh thong bao.
"""
import json
import os
import py_compile
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import tkinter as tk
from tkinter import ttk, messagebox

try:
    import winsound
except Exception:
    winsound = None

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG_LOCAL = os.path.join(BASE_DIR, "mi50_ssh_online_local.json")
TOOLS_DIR = os.path.join(BASE_DIR, "tools")
CF_URL = "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"


def _ensure_paramiko(log_cb):
    try:
        import paramiko
        return paramiko
    except ImportError:
        log_cb("[*] Dang cai thu vien paramiko (chi cai 1 lan)...")
        subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "paramiko"])
        import paramiko
        return paramiko


def _find_or_download_cloudflared(log_cb) -> str:
    cands = [
        os.path.join(TOOLS_DIR, "cloudflared.exe"),
        os.path.join(BASE_DIR, "cloudflared.exe"),
        shutil.which("cloudflared") or "",
    ]
    for p in cands:
        if p and os.path.isfile(p):
            return p
    os.makedirs(TOOLS_DIR, exist_ok=True)
    dst = os.path.join(TOOLS_DIR, "cloudflared.exe")
    log_cb("[*] Chua co cloudflared.exe -> dang tai ban chinh thuc tu Cloudflare...")
    urllib.request.urlretrieve(CF_URL, dst)
    log_cb(f"[OK] Da tai cloudflared.exe -> {dst}")
    return dst


def _beep_done(ok: bool):
    if not winsound:
        return
    try:
        if ok:
            winsound.Beep(880, 140)
            winsound.Beep(1175, 220)
        else:
            winsound.Beep(330, 320)
    except Exception:
        pass


class SshOnlineApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("MI50 AI Local - Cap nhat Code Online qua Cloudflare SSH")
        self.geometry("760x600")
        self.configure(bg="#0f172a")
        self.resizable(True, True)
        self.running = False

        saved = self._load_saved()

        # Header
        hd = tk.Frame(self, bg="#15803d", padx=14, pady=10)
        hd.pack(fill="x")
        tk.Label(
            hd, text="CAP NHAT CODE MI50 — ONLINE (CLOUDFLARE) & LAN (IP LOCAL)",
            bg="#15803d", fg="#ffffff", font=("Segoe UI", 13, "bold")
        ).pack(anchor="w")
        tk.Label(
            hd, text="Chon che do Online (Ten mien Cloudflare SSH) hoac LAN (IP noi mang), nhap tai khoan & mat khau de cap nhat nhanh.",
            bg="#15803d", fg="#dcfce7", font=("Segoe UI", 9)
        ).pack(anchor="w")

        # Mode switcher
        mbar = tk.Frame(self, bg="#0b1220", padx=16, pady=8)
        mbar.pack(fill="x")
        self.var_mode = tk.StringVar(value=saved.get("conn_mode", "online"))
        tk.Label(mbar, text="Che do ket noi:", bg="#0b1220", fg="#fde68a", font=("Segoe UI", 10, "bold")).pack(side="left", padx=(0, 12))
        tk.Radiobutton(
            mbar, text="1. Online (Cloudflare SSH Tunnel)", variable=self.var_mode, value="online",
            command=self._on_mode_change, bg="#0b1220", fg="#4ade80", selectcolor="#1e293b",
            activebackground="#0b1220", font=("Segoe UI", 10, "bold")
        ).pack(side="left", padx=(0, 16))
        tk.Radiobutton(
            mbar, text="2. Mang LAN (IP Local truc tiep)", variable=self.var_mode, value="local",
            command=self._on_mode_change, bg="#0b1220", fg="#7dd3fc", selectcolor="#1e293b",
            activebackground="#0b1220", font=("Segoe UI", 10, "bold")
        ).pack(side="left")

        # Form
        frm = tk.Frame(self, bg="#0f172a", padx=16, pady=10)
        frm.pack(fill="x")

        self.var_host = tk.StringVar(value=saved.get("ssh_host", ""))
        self.var_local_ip = tk.StringVar(value=saved.get("local_ip", ""))
        self.var_port = tk.StringVar(value=str(saved.get("local_port", "22")))
        self.var_user = tk.StringVar(value=saved.get("ssh_user", "ai"))
        self.var_pass = tk.StringVar(value="")
        self.var_rdir = tk.StringVar(value=saved.get("remote_dir", "/home/ai/Run_LLM_ON_MI50"))

        frm.columnconfigure(1, weight=1)
        self.lbl_target = tk.Label(frm, text="Ten mien Cloudflare SSH:", bg="#0f172a", fg="#93c5fd", font=("Segoe UI", 10, "bold"))
        self.lbl_target.grid(row=0, column=0, sticky="w", pady=4, padx=(0, 10))
        self.var_target = tk.StringVar(value=self.var_host.get() if self.var_mode.get() == "online" else self.var_local_ip.get())
        self.ent_target = tk.Entry(frm, textvariable=self.var_target, bg="#1e293b", fg="#f8fafc", insertbackground="#38bdf8",
                                   relief="flat", font=("Consolas", 10))
        self.ent_target.grid(row=0, column=1, sticky="ew", pady=4, ipady=5)
        self.lbl_target_hint = tk.Label(frm, text="vd: ssh.tenmiencuaban.com", bg="#0f172a", fg="#64748b", font=("Segoe UI", 8))
        self.lbl_target_hint.grid(row=0, column=2, sticky="w", padx=(8, 0))

        def add_row(r, lbl, var, ph="", show=""):
            tk.Label(frm, text=lbl, bg="#0f172a", fg="#93c5fd", font=("Segoe UI", 10, "bold")).grid(row=r, column=0, sticky="w", pady=4, padx=(0, 10))
            ent = tk.Entry(frm, textvariable=var, bg="#1e293b", fg="#f8fafc", insertbackground="#38bdf8",
                           relief="flat", font=("Consolas", 10), show=show)
            ent.grid(row=r, column=1, sticky="ew", pady=4, ipady=5)
            if ph:
                tk.Label(frm, text=ph, bg="#0f172a", fg="#64748b", font=("Segoe UI", 8)).grid(row=r, column=2, sticky="w", padx=(8, 0))
            return ent

        add_row(1, "Tai khoan Ubuntu:", self.var_user, "mac dinh: ai")
        self.ent_pass = add_row(2, "Mat khau Ubuntu:", self.var_pass, "", show="*")
        add_row(3, "Thu muc du an tren Ubuntu:", self.var_rdir, "mac dinh: /home/ai/Run_LLM_ON_MI50")

        self.var_show_pw = tk.BooleanVar(value=False)
        tk.Checkbutton(
            frm, text="Hien mat khau", variable=self.var_show_pw,
            command=lambda: self.ent_pass.config(show="" if self.var_show_pw.get() else "*"),
            bg="#0f172a", fg="#cbd5e1", selectcolor="#1e293b", activebackground="#0f172a"
        ).grid(row=2, column=2, sticky="w", padx=(8, 0))
        self._on_mode_change()

        # Options
        opt = tk.LabelFrame(self, text=" Chon goi cap nhat ", bg="#0f172a", fg="#fde68a", font=("Segoe UI", 10, "bold"), padx=12, pady=8)
        opt.pack(fill="x", padx=16, pady=(2, 8))

        self.chk_hub = tk.BooleanVar(value=True)
        self.chk_scripts = tk.BooleanVar(value=True)
        self.chk_go = tk.BooleanVar(value=False)
        self.chk_llama = tk.BooleanVar(value=False)
        self.var_llama_target = tk.StringVar(value="all")
        self.chk_restart = tk.BooleanVar(value=True)

        for var, txt in [
            (self.chk_hub, "Cap nhat Web Hub & Agent (relay_server.py, ubuntu_agent.py)"),
            (self.chk_scripts, "Cap nhat Scripts mode-mi50 (check_mi50_p2p, run_mi50, bench_mi50_p2p, upgrade_llama_cpp_gfx906)"),
            (self.chk_go, "Cap nhat & build lai Go Edge (go_edge/main.go -> mi50-go-edge)"),
        ]:
            tk.Checkbutton(
                opt, text=txt, variable=var, bg="#0f172a", fg="#e2e8f0",
                selectcolor="#1e293b", activebackground="#0f172a", font=("Segoe UI", 9)
            ).pack(anchor="w")

        fr_eng = tk.Frame(opt, bg="#0f172a")
        fr_eng.pack(fill="x", anchor="w")
        tk.Checkbutton(
            fr_eng, text="Build Engine MI50 gfx906 (mat ~3-12 phut) — Chon goi:", variable=self.chk_llama,
            bg="#0f172a", fg="#4ade80", selectcolor="#1e293b", activebackground="#0f172a", font=("Segoe UI", 9, "bold")
        ).pack(side="left")
        ttk.Combobox(
            fr_eng, textvariable=self.var_llama_target, state="readonly", width=16,
            values=("all", "upstream", "iacop", "furnace")
        ).pack(side="left", padx=(6, 0))
        tk.Label(fr_eng, text="(all=ca 3 mode | upstream | iacop | furnace)", bg="#0f172a", fg="#94a3b8", font=("Segoe UI", 8)).pack(side="left", padx=(6, 0))

        tk.Checkbutton(
            opt, text="Tu dong khoi dong lai mi50-relay-hub & mi50-ubuntu-agent + kiem tra /health",
            variable=self.chk_restart, bg="#0f172a", fg="#e2e8f0",
            selectcolor="#1e293b", activebackground="#0f172a", font=("Segoe UI", 9)
        ).pack(anchor="w")

        # Buttons
        btns = tk.Frame(self, bg="#0f172a", padx=16, pady=4)
        btns.pack(fill="x")
        self.btn_deploy = tk.Button(
            btns, text="DAY CODE & CAP NHAT ONLINE NGAY", command=self.start_deploy,
            bg="#16a34a", fg="#ffffff", activebackground="#15803d",
            font=("Segoe UI", 10, "bold"), relief="flat", padx=16, pady=8, cursor="hand2"
        )
        self.btn_deploy.pack(side="left", padx=(0, 10))

        self.btn_test = tk.Button(
            btns, text="Kiem tra ket noi Tunnel (Test SSH)", command=self.start_test,
            bg="#0284c7", fg="#ffffff", activebackground="#0369a1",
            font=("Segoe UI", 10, "bold"), relief="flat", padx=14, pady=8, cursor="hand2"
        )
        self.btn_test.pack(side="left")

        # Progress bar
        pbox = tk.Frame(self, bg="#0f172a", padx=16, pady=6)
        pbox.pack(fill="x")
        self.lbl_prog = tk.Label(pbox, text="San sang (0%) — Nhap ten mien Cloudflare SSH & mat khau roi bam cap nhat.",
                                 bg="#0f172a", fg="#7dd3fc", font=("Segoe UI", 9, "bold"))
        self.lbl_prog.pack(anchor="w")
        self.prog = ttk.Progressbar(pbox, mode="determinate", maximum=100)
        self.prog.pack(fill="x", pady=(4, 0))

        # Log
        self.txt_log = tk.Text(self, bg="#020617", fg="#cbd5e1", font=("Consolas", 9), relief="flat", height=12)
        self.txt_log.pack(fill="both", expand=True, padx=16, pady=(6, 14))
        self.log(f"[*] Thu muc nguon cuc bo: {BASE_DIR}")

    def _load_saved(self):
        try:
            if os.path.isfile(CFG_LOCAL):
                return json.load(open(CFG_LOCAL, encoding="utf-8"))
        except Exception:
            pass
        return {}

    def _on_mode_change(self):
        mode = self.var_mode.get()
        if mode == "local":
            if self.var_target.get().strip() and "." in self.var_target.get() and any(c.isalpha() for c in self.var_target.get()):
                self.var_host.set(self.var_target.get().strip())
            self.lbl_target.config(text="IP Local may Ubuntu (LAN):", fg="#7dd3fc")
            self.lbl_target_hint.config(text="vd: 192.168.1.50 (hoac IP:22)")
            if self.var_local_ip.get():
                self.var_target.set(self.var_local_ip.get())
            elif any(c.isalpha() for c in self.var_target.get()):
                self.var_target.set("")
        else:
            if self.var_target.get().strip() and not any(c.isalpha() for c in self.var_target.get()):
                self.var_local_ip.set(self.var_target.get().strip())
            self.lbl_target.config(text="Ten mien Cloudflare SSH:", fg="#4ade80")
            self.lbl_target_hint.config(text="vd: ssh.tenmiencuaban.com")
            if self.var_host.get():
                self.var_target.set(self.var_host.get())
            elif not any(c.isalpha() for c in self.var_target.get()):
                self.var_target.set("")

    def _save_host(self):
        try:
            mode = self.var_mode.get()
            tgt = self.var_target.get().strip()
            if mode == "local":
                self.var_local_ip.set(tgt)
            else:
                self.var_host.set(tgt)
            json.dump({
                "conn_mode": mode,
                "ssh_host": self.var_host.get().strip(),
                "local_ip": self.var_local_ip.get().strip(),
                "ssh_user": self.var_user.get().strip() or "ai",
                "remote_dir": self.var_rdir.get().strip() or "/home/ai/Run_LLM_ON_MI50",
            }, open(CFG_LOCAL, "w", encoding="utf-8"), indent=2)
        except Exception:
            pass

    def log(self, msg: str):
        def _append():
            self.txt_log.insert("end", msg + "\n")
            self.txt_log.see("end")
        self.after(0, _append)

    def set_progress(self, pct: int, text: str):
        def _upd():
            self.prog["value"] = pct
            self.lbl_prog.config(text=f"{pct}% — {text}")
        self.after(0, _upd)

    def _set_busy(self, busy: bool):
        self.running = busy
        st = "disabled" if busy else "normal"
        self.after(0, lambda: (self.btn_deploy.config(state=st), self.btn_test.config(state=st)))

    def _validate(self):
        mode = self.var_mode.get()
        raw_t = self.var_target.get().strip().replace("https://", "").replace("http://", "").split("/")[0]
        user = self.var_user.get().strip()
        pwd = self.var_pass.get()
        rdir = self.var_rdir.get().strip().rstrip("/") or f"/home/{user}/Run_LLM_ON_MI50"
        if not raw_t:
            msg = "Vui long nhap IP Local may Ubuntu (vd: 192.168.1.50)." if mode == "local" else "Vui long nhap Ten mien Cloudflare SSH (vd: ssh.tenmiencuaban.com)."
            messagebox.showwarning("Thieu thong tin", msg)
            return None
        if not user or not pwd:
            messagebox.showwarning("Thieu thong tin", "Vui long nhap Tai khoan va Mat khau may Ubuntu.")
            return None
        self.var_target.set(raw_t)
        self._save_host()
        return mode, raw_t, user, pwd, rdir

    def _open_ssh(self, mode, host, user, pwd):
        paramiko = _ensure_paramiko(self.log)
        cli = paramiko.SSHClient()
        cli.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        if mode == "local":
            ip_part, ssh_port = host, 22
            if ":" in host:
                ip_part, p_str = host.rsplit(":", 1)
                try:
                    ssh_port = int(p_str)
                except Exception:
                    ssh_port = 22
            self.log(f"[*] Ket noi SSH truc tiep qua mang LAN: {ip_part}:{ssh_port} ...")
            cli.connect(ip_part, port=ssh_port, username=user, password=pwd, timeout=15, banner_timeout=20)
            return None, cli

        cf_bin = _find_or_download_cloudflared(self.log)
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        self.log(f"[*] Mo Cloudflare Access TCP: {host} -> 127.0.0.1:{port} ...")
        proc = subprocess.Popen(
            [cf_bin, "access", "tcp", "--hostname", host, "--url", f"127.0.0.1:{port}"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        last_err = None
        for attempt in range(1, 4):
            time.sleep(2.5)
            try:
                cli.connect("127.0.0.1", port=port, username=user, password=pwd, timeout=20, banner_timeout=25)
                return proc, cli
            except Exception as e:
                last_err = e
                self.log(f"[!] Thu ket noi lan {attempt}/3 chua duoc ({type(e).__name__})...")
        proc.terminate()
        raise RuntimeError(f"Khong ket noi duoc {host}: {last_err}")

    def start_test(self):
        if self.running:
            return
        vals = self._validate()
        if not vals:
            return
        threading.Thread(target=self._run_test, args=vals, daemon=True).start()

    def _run_test(self, mode, host, user, pwd, rdir):
        self._set_busy(True)
        tag = "LAN IP Local" if mode == "local" else "Cloudflare SSH"
        self.set_progress(15, f"Dang kiem tra ket noi {tag} toi {host}...")
        proc = None
        try:
            proc, cli = self._open_ssh(mode, host, user, pwd)
            self.set_progress(75, "Dang doc trang thai Ubuntu...")
            _, o, _ = cli.exec_command("hostname && uptime -p && systemctl is-active mi50-relay-hub.service mi50-ubuntu-agent.service", timeout=15)
            out = o.read().decode("utf-8", "replace").strip()
            self.log("[OK] KET NOI THANH CONG!\n" + out)
            cli.close()
            self.set_progress(100, f"Ket noi {tag} hoat dong tot!")
            _beep_done(True)
        except Exception as e:
            self.log(f"[LOI] {e}")
            self.set_progress(0, "Ket noi that bai (kiem tra IP/ten mien, mat khau hoac mang).")
            _beep_done(False)
        finally:
            if proc:
                proc.terminate()
            self._set_busy(False)

    def start_deploy(self):
        if self.running:
            return
        vals = self._validate()
        if not vals:
            return
        threading.Thread(target=self._run_deploy, args=vals, daemon=True).start()

    def _run_deploy(self, mode, host, user, pwd, rdir):
        self._set_busy(True)
        proc = None
        try:
            files = []
            if self.chk_hub.get():
                files += [
                    r"MI50_Relay_Hub\relay_server.py",
                    r"MI50_Relay_Hub\ubuntu_agent.py",
                    "09_mi50_boot_guardian.py",
                    "08_auto_vram_setup.sh",
                ]
            if self.chk_scripts.get() or self.chk_llama.get():
                files += [
                    r"scripts\check_mi50_p2p.sh",
                    r"scripts\run_mi50.sh",
                    r"scripts\bench_mi50_p2p.sh",
                    r"scripts\upgrade_llama_cpp_gfx906.sh",
                ]
            if self.chk_go.get():
                files += [r"MI50_Relay_Hub\go_edge\main.go"]

            files = [f for f in files if os.path.isfile(os.path.join(BASE_DIR, f))]
            if not files:
                raise RuntimeError("Khong co file nao duoc chon hoac khong tim thay file trong thu muc du an!")

            # Buoc 1: Kiem tra cu phap Python truoc khi gui
            self.set_progress(10, "Kiem tra cu phap Python cuc bo...")
            for rel in files:
                if rel.endswith(".py"):
                    py_compile.compile(os.path.join(BASE_DIR, rel), doraise=True)
                    self.log(f"[OK] Cu phap Python hop le: {rel}")

            # Buoc 2: Ket noi SSH (Online Cloudflare hoac LAN IP Local)
            tag = "LAN IP Local" if mode == "local" else "Cloudflare SSH"
            self.set_progress(25, f"Dang ket noi {tag} ({host})...")
            proc, cli = self._open_ssh(mode, host, user, pwd)
            self.log(f"[OK] Da dang nhap SSH ({tag}) thanh cong!")

            # Buoc 3: Upload SFTP
            cli.exec_command(f"mkdir -p '{rdir}/MI50_Relay_Hub/go_edge' '{rdir}/scripts'")[1].read()
            sftp = cli.open_sftp()
            for idx, rel in enumerate(files, 1):
                src = os.path.join(BASE_DIR, rel)
                rem = rdir + "/" + rel.replace("\\", "/")
                pct = 30 + int((idx / len(files)) * 45)
                self.set_progress(pct, f"Dang tai len ({idx}/{len(files)}): {rel}")
                sftp.put(src, rem)
                self.log(f"[UPLOAD] {rel} -> {rem}")
            sftp.close()

            # Buoc 4: chmod + build Go (neu chon) + restart service
            cmds = [f"chmod +x '{rdir}/scripts/'*.sh 2>/dev/null || true"]
            if self.chk_go.get():
                self.set_progress(80, "Dang bien dich lai mi50-go-edge...")
                cmds.append(f"cd '{rdir}/MI50_Relay_Hub/go_edge' && go build -o mi50-go-edge .")
            if self.chk_llama.get():
                eng_tgt = (self.var_llama_target.get() or "all").strip()
                if eng_tgt not in ("upstream", "iacop", "furnace", "all"):
                    eng_tgt = "all"
                self.set_progress(84, f"Dang build Engine MI50 gfx906 ({eng_tgt}, cho 3-12 phut)...")
                cmds.append(f"bash '{rdir}/scripts/upgrade_llama_cpp_gfx906.sh' '{eng_tgt}'")
            if self.chk_restart.get():
                self.set_progress(90, "Dang khoi dong lai dich vu tren Ubuntu...")
                safe_pw = pwd.replace("'", "'\\''")
                cmds.append(f"(systemctl list-unit-files mi50-py-hub.service | grep -q enabled && echo '{safe_pw}' | sudo -S systemctl restart mi50-py-hub.service || true)")
                cmds.append(f"echo '{safe_pw}' | sudo -S systemctl restart mi50-relay-hub.service mi50-ubuntu-agent.service")
                cmds.append("sleep 2")
                cmds.append("systemctl is-active mi50-relay-hub.service mi50-ubuntu-agent.service")
                cmds.append("curl -sS -m 5 http://127.0.0.1:8000/health && echo ''")

            exec_timeout = 1800 if self.chk_llama.get() else 90
            _, o, e = cli.exec_command(" && ".join(cmds), timeout=exec_timeout)
            out = o.read().decode("utf-8", "replace").strip()
            err = e.read().decode("utf-8", "replace").strip()
            if out:
                self.log("[UBUNTU]\n" + out)
            if err and "password" not in err.lower():
                self.log("[STDERR]\n" + err)
            cli.close()

            self.set_progress(100, "CAP NHAT ONLINE THANH CONG! Hay nhan Ctrl+F5 tren trinh duyet.")
            _beep_done(True)
            self.after(0, lambda: messagebox.showinfo("Hoan tat", "Da day code & khoi dong lai he thong MI50 online thanh cong!\nHay bam Ctrl+F5 tren trang Web Console."))
        except Exception as e:
            self.log(f"[LOI] {e}")
            self.set_progress(0, f"That bai: {e}")
            _beep_done(False)
            self.after(0, lambda err=str(e): messagebox.showerror("Loi cap nhat online", err))
        finally:
            if proc:
                proc.terminate()
            self._set_busy(False)


if __name__ == "__main__":
    app = SshOnlineApp()
    app.mainloop()
