#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build_release_packages.py - Dong bo & dong goi 1 lenh cho Run_LLM_ON_MI50 -> Hoan thanh/ + GitHub sach
Cach dung: python scripts/build_release_packages.py
"""
import os
import re
import shutil
import sys
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WS = os.path.dirname(ROOT)
HT = os.path.join(WS, "Hoan thanh")
HT_RUN = os.path.join(HT, "Run_LLM_ON_MI50")
HT_GH = os.path.join(HT, "mi50_ai_local_share_github")
HT_GH_RUN = os.path.join(HT_GH, "Run_LLM_ON_MI50")

EXCLUDE_DIRS = {"__pycache__", ".git", "tools", "archive", "mi50_hbm_engine", "node_modules", "backups"}
EXCLUDE_FILES = {
    "ac.db",
    "Dang",
    "mi50_ui_config.json",
    "mi50_ssh_online_local.json",
    "RA_SOAT_HE_THONG_MI50.md",
    "MI50_HEALTH_REPORT.md",
    "MI50_HEALTH_REPORT.json",
    "MI50_LAB_REPORT_24H.md",
    "MI50_LAB_REPORT_24H.json",
}

SECRET_PATTERNS = [
    ("Personal domain", r"namlocalai" + r"\.men"),
    ("Personal LAN IP", r"192\.168\.123" + r"\.183"),
    ("Cloudflare token literal", r"eyJh" + r"Ijoi[A-Za-z0-9+/=]{20,}"),
    ("Hardcoded default credential", r"\b(" + "admin" + "pro|" + "xinchao" + "2366)\b"),
]


def normalize_sh_lf(base_dir: str) -> int:
    cnt = 0
    for r, dirs, files in os.walk(base_dir):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        for f in files:
            if f.endswith(".sh"):
                fp = os.path.join(r, f)
                raw = open(fp, "rb").read()
                if b"\r\n" in raw:
                    open(fp, "wb").write(raw.replace(b"\r\n", b"\n"))
                    cnt += 1
    return cnt


def clean_sync_dir(src_root: str, dst_root: str) -> int:
    if os.path.isdir(dst_root):
        shutil.rmtree(dst_root)
    os.makedirs(dst_root, exist_ok=True)
    copied = 0
    for r, dirs, files in os.walk(src_root):
        dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
        rel_dir = os.path.relpath(r, src_root)
        target_dir = dst_root if rel_dir == "." else os.path.join(dst_root, rel_dir)
        os.makedirs(target_dir, exist_ok=True)
        for f in files:
            if f in EXCLUDE_FILES or f.endswith(".pyc"):
                continue
            shutil.copy2(os.path.join(r, f), os.path.join(target_dir, f))
            copied += 1
    return copied


def scan_privacy_leaks(folder: str) -> list:
    leaks = []
    for r, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git", "tools")]
        for f in files:
            fp = os.path.join(r, f)
            rel = os.path.relpath(fp, folder)
            if f in ("ac.db", "mi50_ui_config.json", "mi50_ssh_online_local.json"):
                leaks.append(f"[SENSITIVE_FILE] {rel}")
                continue
            if os.path.getsize(fp) > 5 * 1024 * 1024:
                continue
            if not f.endswith((".py", ".sh", ".bat", ".go", ".html", ".js", ".md", ".txt", ".json", ".yml", ".yaml", ".xml")):
                continue
            txt = open(fp, encoding="utf-8", errors="ignore").read()
            for label, pat in SECRET_PATTERNS:
                for i, ln in enumerate(txt.splitlines(), 1):
                    if re.search(pat, ln, re.I):
                        leaks.append(f"[{label}] {rel}:{i}: {ln.strip()[:90]}")
    return leaks


def build_zip(folder: str, zip_path: str) -> int:
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for r, dirs, files in os.walk(folder):
            dirs[:] = [d for d in dirs if d not in EXCLUDE_DIRS]
            for f in files:
                if f in EXCLUDE_FILES or f.endswith(".pyc"):
                    continue
                fp = os.path.join(r, f)
                zf.write(fp, os.path.relpath(fp, os.path.dirname(folder)))
    return os.path.getsize(zip_path)


def sanitize_github_copy(folder: str) -> int:
    """Tu dong thay ten mien ca nhan thanh ten mien mau trung tinh trong ban chia se GitHub."""
    dom = "namlocalai" + ".men"
    repls = [
        ("ai." + dom, "ai.tenmiencuaban.com"),
        ("app." + dom, "app.tenmiencuaban.com"),
        ("ssh." + dom, "ssh.tenmiencuaban.com"),
        (dom, "tenmiencuaban.com"),
    ]
    touched = 0
    for r, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git", "tools")]
        for f in files:
            if not f.endswith((".py", ".sh", ".bat", ".go", ".html", ".js", ".md", ".txt", ".json", ".yml", ".yaml", ".xml")):
                continue
            fp = os.path.join(r, f)
            txt = open(fp, encoding="utf-8", errors="ignore").read()
            new_txt = txt
            for old, new in repls:
                new_txt = re.sub(re.escape(old), new, new_txt, flags=re.I)
            if new_txt != txt:
                open(fp, "w", encoding="utf-8", newline="\n").write(new_txt)
                touched += 1
    return touched


def main():
    lf_cnt = normalize_sh_lf(ROOT)
    print(f"[1/4] Chuan hoa LF cho .sh: {lf_cnt} file da sua.")

    c1 = clean_sync_dir(ROOT, HT_RUN)
    print(f"[2/4] Dong bo sach -> {HT_RUN} ({c1} file, da loai ac.db/Dang/archive/tools).")

    c2 = clean_sync_dir(ROOT, HT_GH_RUN)
    san_cnt = sanitize_github_copy(HT_GH_RUN)
    # Dong bo cac script tien ich Windows o goc goi GitHub
    for top_f in ("CAI_DAT_HE_THONG_MOI.bat", "cai_dat_he_thong_moi.py", "mat_khau.bat", "mat_khau.py", "SSH online.bat"):
        sp = os.path.join(ROOT, top_f)
        if os.path.isfile(sp):
            shutil.copy2(sp, os.path.join(HT_GH, top_f))
    print(f"[3/4] Dong bo sach -> {HT_GH_RUN} ({c2} file + script goc; da an danh {san_cnt} file).")

    leaks = scan_privacy_leaks(HT_GH)
    if leaks:
        print("[LOI BAO MAT] Phat hien ro ri du lieu nhay cam trong goi GitHub:")
        for lk in leaks:
            print("  ", lk)
        sys.exit(1)
    print("[OK] Quet bao mat goi GitHub: 0 ro ri bi mat / ten mien ca nhan / ac.db.")

    z1 = os.path.join(HT, "Run_LLM_ON_MI50.zip")
    z2 = os.path.join(HT, "mi50_ai_local_share_github.zip")
    s1 = build_zip(HT_RUN, z1)
    s2 = build_zip(HT_GH, z2)
    print(f"[4/4] Da dong goi sach:\n  - {z1} ({s1//1024} KB)\n  - {z2} ({s2//1024} KB)")


if __name__ == "__main__":
    main()
