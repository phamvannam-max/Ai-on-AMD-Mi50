#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mi50_auto_lab.py - Chuong trinh Auto-Doctor + 24h Safe Benchmark Lab cho he thong MI50 AI Local.

Che do hoat dong:
  1) Kham benh toan dien (tim loi cuc bo + Ubuntu tu xa):
       python scripts/mi50_auto_lab.py --doctor --local-only
       python scripts/mi50_auto_lab.py --doctor --remote
  2) Chay Lab thu nghiem phuong an tang toc moi (bat buoc Golden Backup + Auto-Rollback):
       python scripts/mi50_auto_lab.py --run-lab --dry-run
       python scripts/mi50_auto_lab.py --run-lab --remote --model /home/ai/models/...gguf

Ket qua xuat ra:
  - MI50_HEALTH_REPORT.md / .json
  - MI50_LAB_REPORT_24H.md / .json
"""
import argparse
import datetime
import json
import os
import re
import sys

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SCRIPT_DIR)
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

import mi50_golden_backup as gb

HEALTH_MD = os.path.join(ROOT, "MI50_HEALTH_REPORT.md")
HEALTH_JSON = os.path.join(ROOT, "MI50_HEALTH_REPORT.json")
LAB_MD = os.path.join(ROOT, "MI50_LAB_REPORT_24H.md")
LAB_JSON = os.path.join(ROOT, "MI50_LAB_REPORT_24H.json")

# Danh sach phuong an thu nghiem an toan cho MI50 gfx906 (<= 190W, khong pha Mode 1 goc)
LAB_EXPERIMENTS = [
    {
        "id": "exp01_upstream_baseline",
        "title": "Mode 1: Upstream llama.cpp (Baseline chuan)",
        "engine_bin": "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-bench",
        "env": "HSA_OVERRIDE_GFX_VERSION=9.0.6 HSA_ENABLE_SDMA=0 HIP_FORCE_DEV_KERNARG=1 GGML_CUDA_ENABLE_UNIFIED_MEMORY=0 NCCL_P2P_DISABLE=0",
        "args": "-fa 1 -b 2048 -ub 512 -p 512 -n 128 -r 2",
        "mode_key": "rocm_gfx906",
    },
    {
        "id": "exp02_upstream_nommap",
        "title": "Mode 1: Upstream + --no-mmap (HBM2 Lock)",
        "engine_bin": "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-bench",
        "env": "HSA_OVERRIDE_GFX_VERSION=9.0.6 HSA_ENABLE_SDMA=0 HIP_FORCE_DEV_KERNARG=1 GGML_CUDA_ENABLE_UNIFIED_MEMORY=0 NCCL_P2P_DISABLE=0",
        "args": "-fa 1 -mmp 0 -b 2048 -ub 512 -p 512 -n 128 -r 2",
        "mode_key": "rocm_gfx906",
    },
    {
        "id": "exp03_upstream_kv_q8",
        "title": "Mode 1: Upstream + KV q8_0 + FlashAttn",
        "engine_bin": "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-bench",
        "env": "HSA_OVERRIDE_GFX_VERSION=9.0.6 HSA_ENABLE_SDMA=0 HIP_FORCE_DEV_KERNARG=1 GGML_CUDA_ENABLE_UNIFIED_MEMORY=0 NCCL_P2P_DISABLE=0",
        "args": "-fa 1 -ctk q8_0 -ctv q8_0 -b 2048 -ub 512 -p 512 -n 128 -r 2",
        "mode_key": "rocm_gfx906",
    },
    {
        "id": "exp04_upstream_split_row",
        "title": "Mode 1: Upstream + Tensor Split Row (2x MI50 P2P)",
        "engine_bin": "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-bench",
        "env": "HSA_OVERRIDE_GFX_VERSION=9.0.6 HSA_ENABLE_SDMA=0 HIP_FORCE_DEV_KERNARG=1 GGML_CUDA_ENABLE_UNIFIED_MEMORY=0 NCCL_P2P_DISABLE=0",
        "args": "-fa 1 -sm row -b 2048 -ub 512 -p 512 -n 128 -r 2",
        "mode_key": "rocm_gfx906",
    },
    {
        "id": "exp05_fork_iacop_dpp_mmvq",
        "title": "Mode 2: Fork iacopPBK gfx906 (DPP + Wave64 MMVQ)",
        "engine_bin": "$HOME/mi50_rocm_engine/llama.cpp-iacop/build/bin/llama-bench",
        "env": "HSA_OVERRIDE_GFX_VERSION=9.0.6 HSA_ENABLE_SDMA=0 HIP_FORCE_DEV_KERNARG=1 GGML_CUDA_ENABLE_UNIFIED_MEMORY=0 NCCL_P2P_DISABLE=0",
        "args": "-fa 1 -b 2048 -ub 512 -p 512 -n 128 -r 2",
        "mode_key": "gfx906_iacop",
    },
    {
        "id": "exp06_fork_furnace_qwen",
        "title": "Mode 3: Fork sixvolts Furnace (rocBLAS-free Qwen/MoE)",
        "engine_bin": "$HOME/mi50_rocm_engine/llamacpp-furnace/build/bin/llama-bench",
        "env": "HSA_OVERRIDE_GFX_VERSION=9.0.6 HSA_ENABLE_SDMA=0 HIP_FORCE_DEV_KERNARG=1 GGML_CUDA_ENABLE_UNIFIED_MEMORY=0 NCCL_P2P_DISABLE=0",
        "args": "-fa 1 -b 2048 -ub 512 -p 512 -n 128 -r 2",
        "mode_key": "gfx906_furnace",
    },
    {
        "id": "exp07_rocm_queues_2",
        "title": "Mode 1: Upstream + GPU_MAX_HW_QUEUES=2 (Giam jitter HBM2)",
        "engine_bin": "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-bench",
        "env": "HSA_OVERRIDE_GFX_VERSION=9.0.6 HSA_ENABLE_SDMA=0 HIP_FORCE_DEV_KERNARG=1 GGML_CUDA_ENABLE_UNIFIED_MEMORY=0 NCCL_P2P_DISABLE=0 GPU_MAX_HW_QUEUES=2",
        "args": "-fa 1 -b 2048 -ub 512 -p 512 -n 128 -r 2",
        "mode_key": "rocm_gfx906",
    },
    {
        "id": "exp08_furnace_q2_l2_fast_graphs_on",
        "title": "Mode 3: Furnace + Q=2 + HIP Graphs ON + L2 Fast (-b 1024 -ub 256)",
        "engine_bin": "$HOME/mi50_rocm_engine/llamacpp-furnace/build/bin/llama-bench",
        "env": "HSA_OVERRIDE_GFX_VERSION=9.0.6 HSA_ENABLE_SDMA=0 HIP_FORCE_DEV_KERNARG=1 GGML_CUDA_ENABLE_UNIFIED_MEMORY=0 NCCL_P2P_DISABLE=0 GPU_MAX_HW_QUEUES=2",
        "args": "-fa 1 -b 1024 -ub 256 -p 512 -n 128 -r 2",
        "mode_key": "gfx906_furnace",
    },
    {
        "id": "exp09_furnace_q2_graphs_off_control",
        "title": "Mode 3: Furnace + Q=2 + HIP Graphs OFF (Doi chieu GGML_CUDA_DISABLE_GRAPHS=1)",
        "engine_bin": "$HOME/mi50_rocm_engine/llamacpp-furnace/build/bin/llama-bench",
        "env": "HSA_OVERRIDE_GFX_VERSION=9.0.6 HSA_ENABLE_SDMA=0 HIP_FORCE_DEV_KERNARG=1 GGML_CUDA_ENABLE_UNIFIED_MEMORY=0 NCCL_P2P_DISABLE=0 GPU_MAX_HW_QUEUES=2 GGML_CUDA_DISABLE_GRAPHS=1",
        "args": "-fa 1 -b 2048 -ub 512 -p 512 -n 128 -r 2",
        "mode_key": "gfx906_furnace",
    },
]


def _check_html_balance() -> dict:
    rs = open(os.path.join(ROOT, "MI50_Relay_Hub", "relay_server.py"), encoding="utf-8").read()
    bodies = re.findall(r"<body[\s\S]*?</body>", rs)
    ok = True
    details = []
    for idx, html in enumerate(bodies):
        o = len(re.findall(r"<div\b", html))
        c = len(re.findall(r"</div>", html))
        ids = re.findall(r'\bid="([^"]+)"', html)
        dup = sorted({x for x in ids if ids.count(x) > 1})
        if o != c or dup:
            ok = False
        details.append({"body": idx, "divs": f"{o}/{c}", "ids": len(ids), "dup": dup})
    return {"ok": ok, "bodies": details}


def _collect_remote_doctor(cli) -> dict:
    cmd = r"""
python3 - <<'PY'
import glob, json, os, shutil, subprocess, urllib.request
out = {
    "hostname": subprocess.check_output(["hostname"], text=True).strip(),
    "uptime": subprocess.check_output(["uptime", "-p"], text=True).strip(),
    "disk_free_gb": round(shutil.disk_usage(os.path.expanduser("~")).free / (1024**3), 1),
    "services": {},
    "health_http": False,
    "engines": {},
    "gpus": [],
    "broken_shards": [],
    "recent_errors": [],
}
for svc in ("mi50-py-hub.service", "mi50-relay-hub.service", "mi50-ubuntu-agent.service", "cloudflared.service"):
    r = subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True)
    out["services"][svc] = r.stdout.strip() or "inactive"
try:
    with urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=4) as r:
        out["health_http"] = (r.status == 200)
except Exception:
    pass
home = os.path.expanduser("~")
eng_map = {
    "rocm_gfx906": os.path.join(home, "mi50_rocm_engine", "llama.cpp", "build", "bin", "llama-server"),
    "gfx906_iacop": os.path.join(home, "mi50_rocm_engine", "llama.cpp-iacop", "build", "bin", "llama-server"),
    "gfx906_furnace": os.path.join(home, "mi50_rocm_engine", "llamacpp-furnace", "build", "bin", "llama-server"),
    "vulkan": os.path.join(home, "mi50_rocm_engine", "llama.cpp-vulkan", "build", "bin", "llama-server"),
}
for k, p in eng_map.items():
    out["engines"][k] = os.path.isfile(p)
for idx, hw in enumerate(sorted(glob.glob("/sys/class/drm/card*/device/hwmon/hwmon*"))):
    def _rd(fn):
        try: return int(open(os.path.join(hw, fn)).read().strip())
        except Exception: return 0
    out["gpus"].append({
        "idx": idx,
        "edge_c": round(_rd("temp1_input") / 1000.0, 1),
        "junc_c": round(_rd("temp2_input") / 1000.0, 1),
        "power_w": round((_rd("power1_average") or _rd("power1_input")) / 1e6, 1),
        "cap_w": round(_rd("power1_cap") / 1e6, 1),
    })
# Phat hien model split thieu shard 00002
mdir = os.path.join(home, "models")
if os.path.isdir(mdir):
    for r, _, files in os.walk(mdir):
        for f in files:
            if f.endswith("-00001-of-00002.gguf"):
                s2 = f.replace("-00001-of-00002.gguf", "-00002-of-00002.gguf")
                if not os.path.exists(os.path.join(r, s2)):
                    out["broken_shards"].append(os.path.join(r, f))
log_p = os.path.join(home, "mi50_server.log")
if os.path.isfile(log_p):
    lines = open(log_p, encoding="utf-8", errors="ignore").read().splitlines()[-80:]
    out["recent_errors"] = [ln[:140] for ln in lines if any(w in ln.lower() for w in ("error", "failed", "fault", "crash", "out of memory"))][-10:]
print(json.dumps(out))
PY
"""
    rc, out, err = gb.ssh_run(cli, cmd, timeout=30)
    if rc != 0:
        return {"ok": False, "error": err or out}
    return {"ok": True, **json.loads(out.strip().splitlines()[-1])}


def run_doctor(remote: bool = False, mode: str = "", host: str = "", user: str = "", out_md: str = HEALTH_MD, out_json: str = HEALTH_JSON) -> dict:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    loc_tests = gb.verify_local_health()
    html_chk = _check_html_balance()
    report = {
        "generated_at": ts,
        "local": {"tests_ok": loc_tests["ok"], "html_ok": html_chk["ok"], "html": html_chk["bodies"]},
        "remote": None,
        "issues": [],
    }
    if not loc_tests["ok"]:
        report["issues"].append({"severity": "FAIL", "scope": "local", "detail": "test_mi50_core.py FAILED"})
    if not html_chk["ok"]:
        report["issues"].append({"severity": "FAIL", "scope": "local", "detail": "relay_server.py HTML div/id mismatch"})

    if remote:
        proc = None
        cli = None
        try:
            proc, cli, _, _ = gb.open_ssh_connection(mode, host, user)
            rem = _collect_remote_doctor(cli)
            report["remote"] = rem
            if not rem.get("ok"):
                report["issues"].append({"severity": "FAIL", "scope": "remote", "detail": rem.get("error", "SSH error")})
            else:
                if not rem.get("health_http"):
                    report["issues"].append({"severity": "FAIL", "scope": "remote", "detail": "HTTP /health :8000 khong phan hoi"})
                for g in rem.get("gpus", []):
                    if g.get("cap_w", 0) > gb.MAX_SAFE_POWER_W + 1:
                        report["issues"].append({"severity": "FAIL", "scope": "gpu", "detail": f"GPU{g['idx']} power_cap={g['cap_w']}W > 190W"})
                    if g.get("edge_c", 0) >= gb.MAX_SAFE_TEMP_C:
                        report["issues"].append({"severity": "WARN", "scope": "gpu", "detail": f"GPU{g['idx']} nhiet do cao {g['edge_c']}C"})
                if rem.get("disk_free_gb", 99) < 15:
                    report["issues"].append({"severity": "WARN", "scope": "disk", "detail": f"O cung con it: {rem.get('disk_free_gb')} GB"})
                for bs in rem.get("broken_shards", []):
                    report["issues"].append({"severity": "WARN", "scope": "model", "detail": f"Thieu shard 00002: {bs}"})
        except Exception as e:
            report["remote"] = {"ok": False, "error": str(e)}
            report["issues"].append({"severity": "WARN", "scope": "remote", "detail": f"Chua ket noi duoc Ubuntu: {e}"})
        finally:
            if cli:
                cli.close()
            if proc:
                proc.terminate()

    lines = [
        f"# MI50 Auto-Doctor Health Report ({ts})",
        "",
        f"- **Local Unit Tests (`test_mi50_core.py`)**: {'PASS' if loc_tests['ok'] else 'FAIL'}",
        f"- **Local Dashboard HTML Balance**: {'PASS' if html_chk['ok'] else 'FAIL'}",
    ]
    if report["remote"] and report["remote"].get("ok"):
        rem = report["remote"]
        lines += [
            f"- **Ubuntu Host**: `{rem.get('hostname')}` ({rem.get('uptime')}) | Disk free: **{rem.get('disk_free_gb')} GB**",
            f"- **HTTP `/health` (:8000)**: {'OK' if rem.get('health_http') else 'FAIL'}",
            f"- **Services**: `{json.dumps(rem.get('services', {}))}`",
            f"- **Installed Engines**: `{json.dumps(rem.get('engines', {}))}`",
            f"- **GPUs**: `{json.dumps(rem.get('gpus', []))}`",
        ]
    elif report["remote"]:
        lines.append(f"- **Ubuntu Remote**: KHONG KET NOI DUOC (`{report['remote'].get('error')}`)")
    else:
        lines.append("- **Ubuntu Remote**: Bo qua (`--local-only`)")

    lines += ["", "## Danh sach van de phat hien"]
    if not report["issues"]:
        lines.append("- [OK] Khong phat hien loi nao!")
    else:
        for it in report["issues"]:
            lines.append(f"- **[{it['severity']}]** `{it['scope']}`: {it['detail']}")

    open(out_json, "w", encoding="utf-8").write(json.dumps(report, indent=2, ensure_ascii=False))
    open(out_md, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    return report


def _parse_llama_bench_json(raw: str) -> tuple:
    pp_tps, tg_tps = 0.0, 0.0
    try:
        arr = json.loads(raw)
        for row in arr:
            if row.get("n_prompt", 0) > 0 and row.get("n_gen", 0) == 0:
                pp_tps = float(row.get("avg_ts", 0.0))
            elif row.get("n_gen", 0) > 0:
                tg_tps = float(row.get("avg_ts", 0.0))
    except Exception:
        pass
    return round(pp_tps, 1), round(tg_tps, 2)


def run_24h_lab(remote: bool = False, dry_run: bool = False, model_path: str = "", mode: str = "", host: str = "", user: str = "", out_md: str = LAB_MD, out_json: str = LAB_JSON) -> dict:
    ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    # Buoc 1: Bat buoc tao Golden Backup cuc bo truoc khi thu bat ky phuong an nao
    snap = gb.create_local_golden_backup(tag="pre_lab")
    results = []
    remote_backup_dir = ""

    if dry_run or not remote:
        for exp in LAB_EXPERIMENTS:
            results.append({
                "id": exp["id"],
                "title": exp["title"],
                "mode_key": exp["mode_key"],
                "status": "DRY_RUN_READY",
                "pp_tps": 0.0,
                "tg_tps": 0.0,
                "delta_pct": 0.0,
                "note": "San sang chay that khi Ubuntu online (--run-lab --remote)",
            })
    else:
        proc, cli, _, pwd = gb.open_ssh_connection(mode, host, user)
        try:
            cfg = gb.load_ssh_defaults()
            rdir = cfg.get("remote_dir", "/home/ai/Run_LLM_ON_MI50")
            remote_backup_dir = gb.create_remote_golden_backup(cli, rdir, tag="pre_lab")

            # Tu dong chon 1 model GGUF co san tren Ubuntu neu chua chi dinh --model
            if not model_path:
                rc, m_out, _ = gb.ssh_run(cli, "find \"$HOME/models\" -maxdepth 3 -name '*.gguf' ! -name '*ngram*' ! -name '*mmproj*' ! -name '*-00002-of-*' -size +500M 2>/dev/null | head -n 1")
                model_path = m_out.strip()
            if not model_path:
                raise RuntimeError("Khong tim thay model .gguf nao trong ~/models tren Ubuntu de benchmark!")

            baseline_tg = 0.0
            for exp in LAB_EXPERIMENTS:
                # Kiem tra an toan nhiet/dien truoc moi thi nghiem
                rem_chk = gb.verify_remote_health(cli)
                if not rem_chk.get("safety_ok", True):
                    gb.restore_remote_golden_backup(cli, rdir, pwd)
                    results.append({
                        "id": exp["id"], "title": exp["title"], "mode_key": exp["mode_key"],
                        "status": "ABORTED_SAFETY_ROLLBACK", "pp_tps": 0.0, "tg_tps": 0.0, "delta_pct": 0.0,
                        "note": "; ".join(rem_chk.get("warnings", ["Vuot nguong an toan"])),
                    })
                    break

                bcmd = f"""if [ ! -x "{exp['engine_bin']}" ]; then echo "__MISSING_BIN__"; exit 0; fi
{exp['env']} "{exp['engine_bin']}" -m "{model_path}" {exp['args']} -o json
"""
                rc, out, err = gb.ssh_run(cli, bcmd, timeout=240)
                if "__MISSING_BIN__" in out:
                    results.append({
                        "id": exp["id"], "title": exp["title"], "mode_key": exp["mode_key"],
                        "status": "SKIPPED_NOT_BUILT", "pp_tps": 0.0, "tg_tps": 0.0, "delta_pct": 0.0,
                        "note": f"Chua build {exp['engine_bin']}",
                    })
                    continue
                if rc != 0:
                    results.append({
                        "id": exp["id"], "title": exp["title"], "mode_key": exp["mode_key"],
                        "status": "FAILED_KEPT_SAFE", "pp_tps": 0.0, "tg_tps": 0.0, "delta_pct": 0.0,
                        "note": (err or out).strip()[:160],
                    })
                    continue
                pp, tg = _parse_llama_bench_json(out)
                if exp["id"] == "exp01_upstream_baseline" and tg > 0:
                    baseline_tg = tg
                delta = round(((tg - baseline_tg) / baseline_tg) * 100.0, 1) if baseline_tg > 0 and tg > 0 else 0.0
                results.append({
                    "id": exp["id"], "title": exp["title"], "mode_key": exp["mode_key"],
                    "status": "PASS" if tg > 0 else "NO_DATA",
                    "pp_tps": pp, "tg_tps": tg, "delta_pct": delta,
                    "note": "Thang baseline" if delta > 2.0 else ("Tuong duong" if delta >= -2.0 else "Cham hon baseline"),
                })
        finally:
            cli.close()
            if proc:
                proc.terminate()

    payload = {
        "generated_at": ts,
        "dry_run": bool(dry_run or not remote),
        "golden_backup_local": snap["local_dir"],
        "golden_backup_remote": remote_backup_dir,
        "model_tested": model_path or "(auto-detect on Ubuntu)",
        "results": results,
    }

    md_lines = [
        f"# MI50 24h Auto-Lab Benchmark & Upgrade Report ({ts})",
        "",
        f"- **Golden Backup (Windows)**: `{snap['local_dir']}`",
        f"- **Golden Backup (Ubuntu)**: `{remote_backup_dir or '(chua ket noi remote / dry-run)'}`",
        f"- **Model Benchmark**: `{payload['model_tested']}`",
        f"- **Che do chay**: `{'DRY-RUN (San sang)' if payload['dry_run'] else 'LIVE MI50 HARDWARE'}`",
        "",
        "| ID | Phuong an thu nghiem | Mode ON/OFF | Trang thai | Prefill (tok/s) | Gen (tok/s) | Chenh lech | Ghi chu |",
        "| :--- | :--- | :--- | :---: | :---: | :---: | :---: | :--- |",
    ]
    for r in results:
        d_s = f"{r['delta_pct']:+.1f}%" if r["tg_tps"] > 0 else "-"
        md_lines.append(f"| `{r['id']}` | {r['title']} | `{r['mode_key']}` | **{r['status']}** | {r['pp_tps']} | **{r['tg_tps']}** | {d_s} | {r['note']} |")

    open(out_json, "w", encoding="utf-8").write(json.dumps(payload, indent=2, ensure_ascii=False))
    open(out_md, "w", encoding="utf-8").write("\n".join(md_lines) + "\n")
    return payload


def main():
    ap = argparse.ArgumentParser(description="MI50 Auto-Doctor & 24h Safe Lab Harness")
    ap.add_argument("--doctor", action="store_true", help="Chay kham loi cuc bo & Ubuntu")
    ap.add_argument("--run-lab", action="store_true", help="Chay Lab thu nghiem phuong an tang toc moi")
    ap.add_argument("--local-only", action="store_true", help="Chi kiem tra cuc bo tren Windows")
    ap.add_argument("--remote", action="store_true", help="Ket noi Ubuntu qua SSH")
    ap.add_argument("--dry-run", action="store_true", help="Chay thu quy trinh Lab khong can Ubuntu")
    ap.add_argument("--model", default="", help="Duong dan model .gguf tren Ubuntu de do tok/s")
    ap.add_argument("--mode", default="", help="online | local")
    ap.add_argument("--host", default="", help="Host Cloudflare SSH hoac IP LAN")
    ap.add_argument("--user", default="", help="Tai khoan SSH")
    args = ap.parse_args()

    if not args.doctor and not args.run_lab:
        args.doctor = True

    if args.doctor:
        rep = run_doctor(remote=(args.remote and not args.local_only), mode=args.mode, host=args.host, user=args.user)
        print(f"[OK] Da xuat bao cao kham benh -> {HEALTH_MD} (issues={len(rep['issues'])})")
    if args.run_lab:
        rep = run_24h_lab(remote=(args.remote and not args.local_only), dry_run=args.dry_run, model_path=args.model, mode=args.mode, host=args.host, user=args.user)
        print(f"[OK] Da xuat bao cao Auto-Lab -> {LAB_MD} ({len(rep['results'])} thi nghiem)")


if __name__ == "__main__":
    main()
