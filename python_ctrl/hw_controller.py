#!/usr/bin/env python3
"""
hw_controller.py - Dieu khien phan cung AMD MI50, Main X99 PWM, Auto-VRAM & llama-server.
Chay tai 127.0.0.1:8001, phoi hop cung mi50-gateway (Go :8000).
"""

import argparse
import glob
import json
import os
import re
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CTRL_HOST = os.environ.get("MI50_CTRL_HOST", "127.0.0.1")
CTRL_PORT = int(os.environ.get("MI50_CTRL_PORT", "8001"))
LOCAL_LLAMA_PORT = int(os.environ.get("LOCAL_LLAMA_PORT", "1234"))

HOME = os.path.expanduser("~")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
LLAMA_SERVER = os.path.join(HOME, "mi50_rocm_engine", "llama.cpp", "build", "bin", "llama-server")
LLAMA_SERVER_GFX906 = os.path.join(HOME, "mi50_rocm_engine", "llama.cpp-gfx906", "build", "bin", "llama-server")
LLAMA_SERVER_VULKAN = os.path.join(HOME, "mi50_rocm_engine", "llama.cpp-vulkan", "build", "bin", "llama-server")
VLLM_DOCKER_IMAGE = os.environ.get("MI50_VLLM_IMAGE", "nalanzeyu/vllm-gfx906:latest")
VLLM_CONTAINER_NAME = "mi50-vllm-tp"
VALID_ENGINE_MODES = ("rocm_gfx906", "vllm_tp", "vulkan")
LOG_FILE = os.path.join(HOME, "mi50_server.log")

DEFAULT_MODEL_FILE = os.path.join(HOME, ".mi50_default_model.json")
MODEL_DIRS_FILE = os.path.join(HOME, ".mi50_model_dirs.json")
FAN_CFG_FILE = os.path.join(HOME, ".mi50_fan_cfg.json")
POWER_CFG_FILE = os.path.join(HOME, ".mi50_power_cfg.json")

DEFAULT_SCAN_DIRS = [
    os.path.join(HOME, "models"),
    os.path.join(HOME, ".lmstudio", "models"),
]
VALID_GPU_MODES = ("auto", "equal", "manual")
VALID_SPLIT_MODES = ("layer", "row")
LOCK = threading.Lock()
_LLAMA_PROC = None
DOWNLOAD_STATE = {"running": False, "message": "", "pct": 0.0, "filename": "", "dest": ""}
DOWNLOAD_LOCK = threading.Lock()


def _read_str(path: str, default: str = "") -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return default


def _read_int(path: str, default: int = 0) -> int:
    try:
        return int(_read_str(path, str(default)))
    except Exception:
        return default


def _load_json(path: str, fallback):
    try:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
    except Exception:
        pass
    return fallback


def _save_json(path: str, obj):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
    return obj


def load_model_dirs() -> list:
    d = _load_json(MODEL_DIRS_FILE, None)
    if isinstance(d, dict) and isinstance(d.get("dirs"), list):
        dirs = [os.path.expanduser(str(x).strip()) for x in d["dirs"] if str(x).strip()]
        if dirs:
            return dirs
    return list(DEFAULT_SCAN_DIRS)


def save_model_dirs(dirs: list) -> list:
    clean = []
    for x in dirs:
        p = os.path.abspath(os.path.expanduser(str(x).strip()))
        if p and p not in clean:
            clean.append(p)
    if not clean:
        clean = list(DEFAULT_SCAN_DIRS)
    _save_json(MODEL_DIRS_FILE, {"dirs": clean})
    return clean


def load_fan_cfg() -> dict:
    d = _load_json(FAN_CFG_FILE, {})
    mode = str((d or {}).get("mode", "auto")).strip().lower()
    if mode not in ("auto", "cool", "quiet", "manual"):
        mode = "auto"
    pct = max(25, min(100, int((d or {}).get("manual_pct", 65) or 65)))
    return {"mode": mode, "manual_pct": pct}


def load_power_cfg() -> dict:
    d = _load_json(POWER_CFG_FILE, {})
    cap_w = max(120, min(190, int((d or {}).get("cap_w", 190) or 190)))
    return {"cap_w": cap_w}


def apply_power_cap(cap_w: int) -> dict:
    cap_w = max(120, min(190, int(cap_w)))
    _save_json(POWER_CFG_FILE, {"cap_w": cap_w})
    applied = []
    errors = []
    for dev in sorted(glob.glob("/sys/bus/pci/devices/0000:*/")):
        if "66a1" not in _read_str(os.path.join(dev, "device")).lower():
            continue
        bdf = os.path.basename(dev.rstrip("/"))
        for hw in sorted(glob.glob(os.path.join(dev, "hwmon", "hwmon*"))):
            cp = os.path.join(hw, "power1_cap")
            if not os.path.exists(cp):
                continue
            min_w = max(120, _read_int(os.path.join(hw, "power1_cap_min"), 120000000) // 1000000)
            max_w = min(190, _read_int(os.path.join(hw, "power1_cap_max"), 190000000) // 1000000 or 190)
            target = max(min_w, min(max_w, cap_w))
            uw = str(target * 1000000)
            ok = False
            try:
                with open(cp, "w", encoding="utf-8") as f:
                    f.write(uw)
                ok = True
            except Exception:
                p = subprocess.run(["sudo", "-n", "tee", cp], input=uw, text=True, capture_output=True, check=False)
                ok = p.returncode == 0
            if ok:
                applied.append(f"{bdf}={target}W")
            else:
                errors.append(bdf)
    if errors and not applied:
        return {"ok": False, "message": f"Khong ghi duoc power1_cap (can sudo NOPASSWD): {', '.join(errors)}"}
    return {"ok": True, "message": f"Da dat tran cong suat: {', '.join(applied) if applied else str(cap_w) + 'W'} (luu ~/.mi50_power_cfg.json)"}


def get_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def get_ram_free_gb() -> float:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for ln in f:
                if ln.startswith("MemAvailable:"):
                    return round(int(ln.split()[1]) / (1024 * 1024), 1)
    except Exception:
        pass
    return 0.0


def _effective_pcie_link(dev: str) -> tuple:
    try:
        spd = _read_str(os.path.join(dev, "current_link_speed"))
        wid = _read_int(os.path.join(dev, "current_link_width"), 0)
        p2 = os.path.dirname(os.path.dirname(os.path.realpath(dev)))
        if os.path.exists(os.path.join(p2, "current_link_speed")):
            spd = _read_str(os.path.join(p2, "current_link_speed"), spd)
            wid = _read_int(os.path.join(p2, "current_link_width"), wid)
        m = re.search(r"([0-9]+(?:\.[0-9]+)?)", spd)
        gt = float(m.group(1)) if m else 0.0
        per_lane = 1.969 if gt >= 16.0 else (0.985 if gt >= 8.0 else (0.5 if gt >= 5.0 else 0.25))
        bw = round(per_lane * wid, 2)
        return gt, wid, bw, f"{spd} x{wid} (~{bw} GB/s)"
    except Exception:
        return 0.0, 0, 0.0, "N/A"


def get_gpus() -> list:
    gpus = []
    for dev in sorted(glob.glob("/sys/bus/pci/devices/0000:*/")):
        if "66a1" not in _read_str(os.path.join(dev, "device")).lower():
            continue
        bdf = os.path.basename(dev.rstrip("/"))
        tot = _read_int(os.path.join(dev, "mem_info_vram_total"), 0) // (1024 * 1024)
        use = _read_int(os.path.join(dev, "mem_info_vram_used"), 0) // (1024 * 1024)
        drv_link = os.path.join(dev, "driver")
        driver = os.path.basename(os.path.realpath(drv_link)) if os.path.islink(drv_link) else ""
        _, _, _, link = _effective_pcie_link(dev)
        edge = junc = hbm = 0
        pwr = pcap = 0
        pcap_max = 190
        for hw in sorted(glob.glob(os.path.join(dev, "hwmon", "hwmon*"))):
            edge = max(edge, _read_int(os.path.join(hw, "temp1_input"), 0) // 1000)
            junc = max(junc, _read_int(os.path.join(hw, "temp2_input"), 0) // 1000)
            hbm = max(hbm, _read_int(os.path.join(hw, "temp3_input"), 0) // 1000)
            for pf in ("power1_input", "power1_average"):
                pwr = max(pwr, _read_int(os.path.join(hw, pf), 0) // 1000000)
            if os.path.exists(os.path.join(hw, "power1_cap")):
                pcap = _read_int(os.path.join(hw, "power1_cap"), 0) // 1000000
                pcap_max = _read_int(os.path.join(hw, "power1_cap_max"), 190000000) // 1000000
        healthy = tot > 0 and (not driver or driver == "amdgpu")
        gpus.append({
            "index": len(gpus),
            "bdf": bdf,
            "driver": driver or "NONE",
            "healthy": healthy,
            "vram_used_mib": use,
            "vram_total_mib": tot,
            "free_mib": max(0, tot - use) if healthy else 0,
            "edge_c": edge,
            "junc_c": junc or edge,
            "hbm_c": hbm or edge,
            "temp_c": edge,
            "gpu_busy": _read_int(os.path.join(dev, "gpu_busy_percent"), 0),
            "power_w": pwr,
            "pcap_w": pcap or 190,
            "pcap_max_w": min(190, pcap_max or 190),
            "link": link,
        })
    return gpus


def get_fan_status() -> dict:
    cfg = load_fan_cfg()
    chans = []
    for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = _read_str(os.path.join(hw, "name"))
        if name in ("amdgpu", "k10temp", "coretemp", "acpitz", "nvme"):
            continue
        for pwm in sorted(glob.glob(os.path.join(hw, "pwm[0-9]"))):
            idx = os.path.basename(pwm).replace("pwm", "")
            if idx == "1":
                continue
            val = _read_int(pwm, 0)
            rpm = _read_int(os.path.join(hw, f"fan{idx}_input"), -1)
            chans.append({
                "name": f"{name}/pwm{idx}",
                "pct": round(val * 100 / 255),
                "rpm": rpm,
            })
    return {**cfg, "channels": chans}


def _skip_gguf_val(f, vtype: int):
    sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
    if vtype in sizes:
        f.seek(sizes[vtype], 1)
    elif vtype == 8:
        ln = struct.unpack("<Q", f.read(8))[0]
        f.seek(ln, 1)
    elif vtype == 9:
        et, ec = struct.unpack("<IQ", f.read(12))
        for _ in range(ec):
            _skip_gguf_val(f, et)


def read_gguf_meta(path: str) -> dict:
    meta = {}
    try:
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return meta
            ver = struct.unpack("<I", f.read(4))[0]
            if ver >= 2:
                _, n_kv = struct.unpack("<QQ", f.read(16))
            else:
                _, n_kv = struct.unpack("<II", f.read(8))
            want = ("block_count", "context_length", "head_count_kv", "head_count", "embedding_length", "key_length")
            for _ in range(min(n_kv, 256)):
                klen = struct.unpack("<Q", f.read(8))[0]
                key = f.read(klen).decode("utf-8", errors="replace")
                vt = struct.unpack("<I", f.read(4))[0]
                if vt in (4, 5, 10, 11) and any(key.endswith("." + w) or key == w for w in want):
                    val = struct.unpack("<I" if vt in (4, 5) else "<Q", f.read(4 if vt in (4, 5) else 8))[0]
                    for w in want:
                        if key.endswith("." + w) or key == w:
                            meta[w] = val
                elif key == "general.architecture" and vt == 8:
                    ln = struct.unpack("<Q", f.read(8))[0]
                    meta["arch"] = f.read(ln).decode("utf-8", errors="replace").strip().lower()
                else:
                    _skip_gguf_val(f, vt)
                if len(meta) >= 7:
                    break
    except Exception:
        pass
    return meta


def get_model_size_gb(path: str) -> float:
    m = re.match(r"^(.*)-00001-of-(\d{5})\.gguf$", path, re.IGNORECASE)
    if m:
        total = 0
        for idx in range(1, int(m.group(2)) + 1):
            part = f"{m.group(1)}-{idx:05d}-of-{m.group(2)}.gguf"
            if os.path.isfile(part):
                total += os.path.getsize(part)
        if total > 0:
            return total / (1024 ** 3)
    return os.path.getsize(path) / (1024 ** 3) if os.path.isfile(path) else 0.0


def resolve_gpus_and_split(gpus: list, mode: str, manual_gpus: str = "", tensor_split: str = "", model_path: str = "", req_ctx: int = 0) -> tuple:
    """Tra ve (selected_gpus, hip_visible_str, split_csv)."""
    healthy = [g for g in gpus if g.get("healthy")]
    if not healthy:
        return [], "", ""
    gm = mode if mode in VALID_GPU_MODES else "auto"

    if gm == "manual":
        picked = []
        raw_nums = [int(t) for t in re.findall(r"\d+", manual_gpus or "")]
        for n in raw_nums:
            idx = n - 1 if n >= 1 else 0
            if 0 <= idx < len(healthy) and healthy[idx] not in picked:
                picked.append(healthy[idx])
        if not picked:
            picked = list(healthy)
    elif gm == "auto" and len(healthy) >= 2 and model_path and os.path.isfile(model_path):
        mgb = get_model_size_gb(model_path)
        one = healthy[0]
        if mgb <= (one["vram_total_mib"] / 1024.0) - 2.2:
            picked = [one]
        else:
            picked = list(healthy)
    else:
        picked = list(healthy)

    hip_str = ",".join(str(g["index"]) for g in picked)
    if len(picked) < 2:
        return picked, hip_str, ""

    # Use manual tensor_split ratios if valid and matches selected GPU count
    if tensor_split:
        nums = [float(x) for x in re.findall(r"[0-9]+(?:\.[0-9]+)?", tensor_split)]
        if len(nums) == len(picked) and sum(nums) > 0:
            return picked, hip_str, ",".join(str(round(x, 1)) for x in nums)

    pct = round(100.0 / len(picked), 1)
    return picked, hip_str, ",".join([str(pct)] * len(picked))


def calc_vram_plan(mp: str, gpus: list, req_ctx: int = 0, req_kv: str = "") -> dict:
    gpus = [g for g in gpus if g.get("healthy")]
    n_gpu = max(1, len(gpus))
    vram_gb = sum(g["vram_total_mib"] for g in gpus) / 1024.0
    model_gb = get_model_size_gb(mp)
    meta = read_gguf_meta(mp)
    layers = int(meta.get("block_count") or 48)
    max_ctx = int(meta.get("context_length") or 131072)
    h_kv = int(meta.get("head_count_kv") or 8)
    h_dim = int(meta.get("key_length") or ((meta.get("embedding_length") or 4096) // max(1, int(meta.get("head_count") or h_kv))))
    gb_1k_f16 = (4.0 * layers * h_kv * h_dim * 1024.0) / (1024 ** 3) * 1.15 if meta.get("block_count") else 0.16
    rates = {"f16": gb_1k_f16, "q8_0": gb_1k_f16 * 0.54, "q4_0": gb_1k_f16 * 0.30}

    reserve = 1.5 * n_gpu + 0.8
    avail = max(0.0, vram_gb - reserve)
    cands = [c for c in [262144, 196608, 131072, 98304, 65536, 49152, 32768, 16384, 8192, 4096] if c <= max(max_ctx, 49152)]
    explicit_ctx = int(req_ctx) if req_ctx else 0
    kv = req_kv if req_kv in rates else ""

    if explicit_ctx:
        ctx = explicit_ctx
        kv = kv or ("q8_0" if (avail - model_gb) >= (ctx / 1024.0) * rates["q8_0"] else "q4_0")
        kv_need = (ctx / 1024.0) * rates[kv]
        ngl = 999 if avail >= model_gb + kv_need else max(1, min(layers, int(((avail - kv_need) / max(0.5, model_gb)) * layers)))
    else:
        kv_budget = avail - model_gb
        if kv_budget >= (49152 / 1024.0) * rates["q8_0"]:
            kv = kv or "q8_0"
            ctx = next((c for c in cands if (c / 1024.0) * rates[kv] <= kv_budget), 49152)
            ngl = 999
        elif kv_budget >= (8192 / 1024.0) * rates["q4_0"]:
            kv = kv or "q4_0"
            ctx = next((c for c in cands if (c / 1024.0) * rates[kv] <= kv_budget), 8192)
            ngl = 999
        else:
            kv = kv or "q4_0"
            ctx = 8192
            ngl = max(1, min(layers, int((max(0.5, avail - (ctx / 1024.0) * rates[kv]) / max(0.5, model_gb)) * layers)))

    kv_gb = (ctx / 1024.0) * rates[kv]
    est_gb = (model_gb if ngl >= layers else model_gb * (ngl / layers)) + kv_gb + (0.8 * n_gpu + 0.5)
    return {"ngl": ngl, "ctx": ctx, "kv": kv, "est_vram_gb": round(est_gb, 2), "kv_gb": round(kv_gb, 2), "model_gb": round(model_gb, 2)}


def scan_models(gpus: list) -> list:
    out = []
    seen = set()
    for base in load_model_dirs():
        if not os.path.isdir(base):
            continue
        for root, _, files in os.walk(base):
            for fn in sorted(files):
                if not fn.lower().endswith(".gguf") or fn.lower().startswith("mmproj"):
                    continue
                if re.search(r"-000(?:0[2-9]|[1-9]\d)-of-\d{5}\.gguf$", fn, re.IGNORECASE):
                    continue
                full = os.path.join(root, fn)
                if full in seen:
                    continue
                seen.add(full)
                sel_g, _, _ = resolve_gpus_and_split(gpus, "auto", model_path=full)
                plan = calc_vram_plan(full, sel_g or gpus)
                out.append({
                    "path": full,
                    "name": fn,
                    "size_gb": plan["model_gb"],
                    "auto_ctx": plan["ctx"],
                    "auto_kv": plan["kv"],
                    "auto_est_vram_gb": plan["est_vram_gb"],
                })
    return out


def get_llama_details() -> dict:
    status = "stopped"
    active_model = ""
    info = {"port": LOCAL_LLAMA_PORT, "ctx_size": 0, "kv_type": "", "hip_gpus": "", "tensor_split": ""}
    try:
        ps_out = subprocess.check_output(["bash", "-c", "ps -eo pid,stat,args | grep '[l]lama-server'"], text=True).strip()
        for ln in ps_out.splitlines():
            parts = ln.strip().split(None, 2)
            if len(parts) < 3 or parts[1].startswith("Z") or "--port 1236" in parts[2]:
                continue
            status = "loading"
            pid_s, toks = parts[0], parts[2].split()
            def _arg(fl, df=""):
                return toks[toks.index(fl) + 1] if fl in toks and toks.index(fl) + 1 < len(toks) else df
            active_model = os.path.basename(_arg("-m", ""))
            info["ctx_size"] = int(_arg("-c", "0") or 0)
            info["kv_type"] = _arg("-ctk", "") or "f16"
            info["tensor_split"] = _arg("--tensor-split", "")
            try:
                for ev in open(f"/proc/{pid_s}/environ", "rb").read().split(b"\x00"):
                    if ev.startswith(b"HIP_VISIBLE_DEVICES="):
                        info["hip_gpus"] = ev.split(b"=", 1)[1].decode("utf-8", "replace")
                        break
            except Exception:
                pass
            break
    except Exception:
        pass
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{LOCAL_LLAMA_PORT}/health", timeout=1) as r:
            if r.status == 200:
                status = "ready"
    except urllib.error.HTTPError as e:
        if e.code == 503:
            status = "loading"
    except Exception:
        pass
    return {"status": status, "active_model": active_model, "active_info": info}


def stop_llama():
    global _LLAMA_PROC
    if _LLAMA_PROC and _LLAMA_PROC.poll() is None:
        _LLAMA_PROC.terminate()
    subprocess.run(["bash", "-c", f"docker rm -f {VLLM_CONTAINER_NAME} 2>/dev/null || true; pkill -9 -f 'llama-server.*--port {LOCAL_LLAMA_PORT}' 2>/dev/null || true; fuser -k {LOCAL_LLAMA_PORT}/tcp 2>/dev/null || true"], check=False)
    time.sleep(0.8)


def start_model(payload: dict) -> dict:
    global _LLAMA_PROC
    mp = str(payload.get("model_path", "")).strip()
    if not os.path.isfile(mp):
        return {"ok": False, "message": f"Khong thay file model: {mp}"}
    engine_mode = str(payload.get("engine_mode", "rocm_gfx906")).strip().lower()
    if engine_mode not in VALID_ENGINE_MODES:
        engine_mode = "rocm_gfx906"

    stop_llama()
    gpus = get_gpus()
    gm = str(payload.get("gpu_mode", "auto")).strip().lower()
    mg = str(payload.get("manual_gpus", "")).strip()
    ts_in = str(payload.get("tensor_split", "")).strip()
    sel_gpus, hip_str, split_str = resolve_gpus_and_split(gpus, gm, mg, ts_in, model_path=mp, req_ctx=int(payload.get("ctx_size") or 0))
    if not sel_gpus:
        return {"ok": False, "message": "Khong co card MI50 khoe manh de chay!"}

    want_fa = bool(payload["flash_attn"]) if payload.get("flash_attn") is not None else True
    req_kv = str(payload.get("kv_type") or "")
    plan = calc_vram_plan(mp, sel_gpus, req_ctx=int(payload.get("ctx_size") or 0), req_kv=req_kv if want_fa else "f16")
    eff_kv = plan["kv"] if want_fa else "f16"
    sm = str(payload.get("split_mode", "layer")).strip().lower()
    sm = sm if sm in VALID_SPLIT_MODES else "layer"
    cr = max(0, int(payload.get("cache_reuse", 512) if payload.get("cache_reuse") is not None else 512))

    if engine_mode == "vllm_tp":
        if subprocess.run(["which", "docker"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
            return {"ok": False, "message": "Chua cai Docker cho Che do 2 (vLLM gfx906 TP). Chay: bash ./scripts/12_setup_3_engine_modes.sh --vllm"}
        tp_n = max(1, len(sel_gpus))
        m_dir, m_file = os.path.dirname(mp), os.path.basename(mp)
        d_cmd = [
            "docker", "run", "-d", "--rm", "--name", VLLM_CONTAINER_NAME,
            "--shm-size=8g",
            "--device=/dev/kfd", "--device=/dev/dri", "--group-add", "video", "--group-add", "render",
            "--ipc=host", "--network=host", "-v", f"{m_dir}:/models:ro",
            "-e", "HSA_OVERRIDE_GFX_VERSION=9.0.6", "-e", "HSA_ENABLE_SDMA=0",
            "-e", f"HIP_VISIBLE_DEVICES={hip_str}", "-e", f"ROCR_VISIBLE_DEVICES={hip_str}",
            VLLM_DOCKER_IMAGE, "vllm", "serve", f"/models/{m_file}", "--served-model-name", m_file,
            "--dtype", "float16",
            "--tensor-parallel-size", str(tp_n), "--max-model-len", str(min(plan["ctx"], 65536)),
            "--gpu-memory-utilization", "0.88", "--host", "0.0.0.0", "--port", str(LOCAL_LLAMA_PORT),
        ]
        r_dk = subprocess.run(d_cmd, capture_output=True, text=True)
        if r_dk.returncode != 0:
            return {"ok": False, "message": f"Khong bat duoc vLLM Docker: {(r_dk.stderr or r_dk.stdout)[:260]}"}
        return {"ok": True, "message": f"[Mode 2: vLLM TP={tp_n}] Dang nap {m_file} ({VLLM_DOCKER_IMAGE}) | GPU={hip_str} | Ctx={min(plan['ctx'], 65536)}"}

    engine_bin = LLAMA_SERVER
    engine_tag = "Mode 1: ROCm gfx906"
    if engine_mode == "vulkan":
        if not os.path.isfile(LLAMA_SERVER_VULKAN):
            return {"ok": False, "message": f"Chua build Che do 3 (Vulkan RADV) tai {LLAMA_SERVER_VULKAN}. Chay: bash ./scripts/12_setup_3_engine_modes.sh --vulkan"}
        engine_bin = LLAMA_SERVER_VULKAN
        engine_tag = "Mode 3: Vulkan RADV"
    elif os.path.isfile(LLAMA_SERVER_GFX906):
        engine_bin = LLAMA_SERVER_GFX906
        engine_tag = "Mode 1: ROCm gfx906 (Fork)"
    elif not os.path.isfile(LLAMA_SERVER):
        return {"ok": False, "message": f"Chua thay {LLAMA_SERVER}"}

    cmd = [
        engine_bin, "-m", mp, "-ngl", str(plan["ngl"]), "-c", str(plan["ctx"]),
        "-ctk", eff_kv, "-ctv", eff_kv, "-b", "2048", "-ub", "512", "--no-mmap",
        "--host", "0.0.0.0", "--port", str(LOCAL_LLAMA_PORT),
        "-t", "12", "-fa", "on" if want_fa else "off", "-np", "1",
    ]
    if cr > 0:
        cmd.extend(["--cache-reuse", str(cr)])
    if len(sel_gpus) >= 2 and split_str:
        cmd.extend(["--split-mode", sm, "--tensor-split", split_str])

    env = os.environ.copy()
    env.update({
        "PATH": "/opt/rocm/bin:" + env.get("PATH", ""),
        "LD_LIBRARY_PATH": "/opt/rocm/lib:" + env.get("LD_LIBRARY_PATH", ""),
        "HSA_OVERRIDE_GFX_VERSION": "9.0.6",
        "HSA_ENABLE_SDMA": "0",
        "HIP_FORCE_DEV_KERNARG": "1",
        "HIP_VISIBLE_DEVICES": hip_str,
        "ROCR_VISIBLE_DEVICES": hip_str,
    })

    lf = open(LOG_FILE, "w", encoding="utf-8")
    _LLAMA_PROC = subprocess.Popen(cmd, env=env, stdout=lf, stderr=lf, start_new_session=True)
    for _ in range(25):
        if _LLAMA_PROC.poll() is not None:
            return {"ok": False, "message": f"[{engine_tag}] llama-server bi thoat som (code {_LLAMA_PROC.returncode}). Xem Log!"}
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{LOCAL_LLAMA_PORT}/health", timeout=1) as r:
                if r.status == 200:
                    return {"ok": True, "message": f"[{engine_tag}] Da nap {os.path.basename(mp)} | GPU={hip_str} | split={split_str or 'single'} | Ctx={plan['ctx']} KV={plan['kv']} (~{plan['est_vram_gb']} GB)"}
        except Exception:
            pass
        time.sleep(0.8)
    return {"ok": True, "message": f"[{engine_tag}] Dang nap {os.path.basename(mp)} (GPU={hip_str}, Ctx={plan['ctx']})... Kiem tra log."}


def load_default_model_cfg() -> dict:
    d = _load_json(DEFAULT_MODEL_FILE, {})
    if isinstance(d, dict) and d.get("enabled") and d.get("model_path"):
        return {**d, "model_name": os.path.basename(d["model_path"])}
    return {"enabled": False, "model_path": "", "model_name": ""}


def _normalize_dl_url(raw_url: str, custom_name: str = "") -> tuple:
    u = str(raw_url or "").strip()
    if not u:
        raise ValueError("Link tai model dang trong.")
    if u.startswith("hf://"):
        parts = [p for p in u[5:].split("/") if p]
        if len(parts) < 3:
            raise ValueError("Link hf:// can co dang hf://org/repo/file.gguf")
        u = f"https://huggingface.co/{parts[0]}/{parts[1]}/resolve/main/{'/'.join(parts[2:])}"
    parsed = urllib.parse.urlsplit(u)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Link phai bat dau bang http:// hoac https:// (hoac hf://).")
    host = parsed.netloc.lower()
    path = parsed.path
    if "huggingface.co" in host or host == "hf.co" or host.endswith(".hf.co"):
        if host == "hf.co":
            host = "huggingface.co"
        path = re.sub(r"^/([^/]+/[^/]+)/blob/([^/]+)/(.*)$", r"/\1/resolve/\2/\3", path)
        path = re.sub(r"^/([^/]+/[^/]+)/raw/([^/]+)/(.*)$", r"/\1/resolve/\2/\3", path)
    if "modelscope.cn" in host:
        path = re.sub(r"^/models/([^/]+/[^/]+)/file/view/([^/]+)/(.*)$", r"/models/\1/resolve/\2/\3", path)
    if not path.rstrip("/").lower().endswith(".gguf"):
        raise ValueError("Link tai bat buoc phai tro truc tiep toi file duoi .gguf hoac .GGUF!")
    clean_url = urllib.parse.urlunsplit((parsed.scheme, host, path, parsed.query, ""))
    raw_fn = os.path.basename(urllib.parse.unquote(custom_name or "").strip())
    if raw_fn and not raw_fn.lower().endswith(".gguf"):
        raise ValueError("Ten file tuy chon bat buoc phai ket thuc bang .gguf hoac .GGUF!")
    fn = raw_fn or os.path.basename(urllib.parse.unquote(path).rstrip("/"))
    fn = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", fn).strip(" .")
    if not fn or fn in ("resolve", "main", "download", "blob") or not fn.lower().endswith(".gguf"):
        raise ValueError("Ten file tai ve khong hop le hoac khong phai .gguf/.GGUF!")
    return clean_url, fn


def _probe_dl_url(dl_url: str, hdrs: dict):
    pr_h = dict(hdrs)
    pr_h["Range"] = "bytes=0-3"
    req = urllib.request.Request(dl_url, headers=pr_h)
    with urllib.request.urlopen(req, timeout=20) as r:
        magic = r.read(4)
        if magic and len(magic) >= 4 and magic[:4] != b"GGUF":
            raise ValueError("Link khong tra ve du lieu dinh dang GGUF (co the sai link hoac can HF Token)!")


def _download_worker(raw_url: str, target_dir: str, custom_fn: str = "", hf_token: str = "", confirm_text: str = ""):
    def _upd(**kw):
        with DOWNLOAD_LOCK:
            DOWNLOAD_STATE.update(kw)

    part_path = ""
    try:
        if str(confirm_text or "").strip().lower() != "yes":
            raise ValueError("Bat buoc nhap xac nhan 'yes' truoc khi tai model!")
        dl_url, fname = _normalize_dl_url(raw_url, custom_fn)
        os.makedirs(target_dir, exist_ok=True)
        dest_path = os.path.join(target_dir, fname)
        part_path = dest_path + ".part"
        existing = os.path.getsize(part_path) if os.path.isfile(part_path) else 0
        hdrs = {"User-Agent": "MI50-ModelDownloader/1.0"}
        tok = (hf_token or os.environ.get("HF_TOKEN", "")).strip()
        if tok:
            hdrs["Authorization"] = f"Bearer {tok}"
        _upd(running=True, pct=0.0, filename=fname, dest=dest_path, message=f"Dang kiem tra link tai {fname}...")
        _probe_dl_url(dl_url, hdrs)
        if existing > 0:
            hdrs["Range"] = f"bytes={existing}-"
        req = urllib.request.Request(dl_url, headers=hdrs)
        with urllib.request.urlopen(req, timeout=45) as resp:
            status = getattr(resp, "status", 200)
            mode = "ab" if (status == 206 and existing > 0) else "wb"
            done_bytes = existing if mode == "ab" else 0
            clen = resp.headers.get("Content-Length")
            total_bytes = (done_bytes + int(clen)) if (clen and clen.isdigit()) else 0
            total_mb = round(total_bytes / (1024 * 1024), 1) if total_bytes > 0 else 0.0
            checked = (mode == "ab" and existing >= 4)
            if checked:
                with open(part_path, "rb") as chk:
                    if chk.read(4) != b"GGUF":
                        mode, done_bytes, checked = "wb", 0, False
            t0, last_t = time.time(), 0.0
            with open(part_path, mode) as out_f:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    if not checked and len(chunk) >= 4:
                        if chunk[:4] != b"GGUF":
                            raise ValueError("Link khong tra ve file GGUF (co the sai link /blob/ hoac can HF Token).")
                        checked = True
                    out_f.write(chunk)
                    done_bytes += len(chunk)
                    now = time.time()
                    if now - last_t >= 0.8:
                        dl_mb = round(done_bytes / (1024 * 1024), 1)
                        pct = round((done_bytes * 100.0 / total_bytes), 1) if total_bytes > 0 else 0.0
                        pct_txt = f"{pct:.1f}% ({dl_mb}/{total_mb} MB)" if total_bytes > 0 else f"{dl_mb} MB"
                        spd = round(((done_bytes - (existing if mode == "ab" else 0)) / (1024 * 1024)) / max(0.1, now - t0), 1)
                        _upd(pct=pct, message=f"Dang tai {fname}: {pct_txt} (~{max(0.0, spd):.1f} MB/s)...")
                        last_t = now
        if os.path.getsize(part_path) < 4:
            raise ValueError("File tai ve rong (0 byte).")
        with open(part_path, "rb") as chk:
            if chk.read(4) != b"GGUF":
                raise ValueError("File tai ve khong dung dinh dang GGUF.")
        os.replace(part_path, dest_path)
        size_gb = round(os.path.getsize(dest_path) / (1024 ** 3), 2)
        _upd(running=False, pct=100.0, message=f"[OK] Tai xong {fname} ({size_gb} GB) vao {target_dir}!")
    except urllib.error.HTTPError as he:
        try:
            if part_path and os.path.isfile(part_path) and os.path.getsize(part_path) < 65536:
                os.remove(part_path)
        except OSError:
            pass
        _upd(running=False, pct=0.0, message=f"[LOI] HTTP {he.code}: {he.reason}")
    except Exception as ex:
        try:
            if part_path and os.path.isfile(part_path) and os.path.getsize(part_path) < 65536:
                os.remove(part_path)
        except OSError:
            pass
        _upd(running=False, pct=0.0, message=f"[LOI] Tai model that bai: {ex}")


def handle_command(payload: dict) -> dict:
    cmd = str(payload.get("type", "")).strip()
    if cmd == "start_model":
        return start_model(payload)
    if cmd == "stop_model":
        stop_llama()
        return {"ok": True, "message": "Da dung server va giai phong VRAM."}
    if cmd == "add_model_dir":
        p = os.path.abspath(os.path.expanduser(str(payload.get("path", "")).strip()))
        if not os.path.isdir(p):
            return {"ok": False, "message": f"Thu muc khong ton tai: {p}"}
        dirs = save_model_dirs(load_model_dirs() + [p])
        return {"ok": True, "message": f"Da them thu muc: {p}", "dirs": dirs}
    if cmd == "remove_model_dir":
        p = os.path.abspath(os.path.expanduser(str(payload.get("path", "")).strip()))
        dirs = save_model_dirs([d for d in load_model_dirs() if os.path.abspath(d) != p])
        return {"ok": True, "message": f"Da xoa thu muc khoi danh sach quet: {p}", "dirs": dirs}
    if cmd == "set_default_model":
        mp = str(payload.get("model_path", "")).strip()
        want_en = bool(payload.get("enabled", True))
        try:
            delay_s = max(0, min(600, int(payload.get("boot_delay_sec", 30) if payload.get("boot_delay_sec") is not None else 30)))
        except Exception:
            delay_s = 30
        if want_en and not os.path.isfile(mp):
            return {"ok": False, "message": f"Khong thay file model: {mp}"}
        cur_def = load_default_model_cfg()
        saved = _save_json(DEFAULT_MODEL_FILE, {**cur_def, **payload, "enabled": want_en, "boot_delay_sec": delay_s, "model_path": mp or cur_def.get("model_path", "")})
        if not want_en:
            return {"ok": True, "message": f"Da TAT tu dong nap khi mo may (thoi gian cho: {delay_s}s).", "default_model": saved}
        return {"ok": True, "message": f"Da BAT mac dinh {os.path.basename(mp)} (cho {delay_s}s sau khi nhan card)!", "default_model": saved}
    if cmd == "clear_default_model":
        cur_def = load_default_model_cfg()
        _save_json(DEFAULT_MODEL_FILE, {**cur_def, "enabled": False})
        return {"ok": True, "message": "Da tat tu dong chay khi mo may."}
    if cmd == "set_fan_cfg":
        mode = str(payload.get("mode", "auto")).strip().lower()
        pct = max(25, min(100, int(payload.get("manual_pct", 65) or 65)))
        _save_json(FAN_CFG_FILE, {"mode": mode, "manual_pct": pct})
        return {"ok": True, "message": f"Da dat che do quat X99: {mode} ({pct}% neu manual)"}
    if cmd == "set_power_cap":
        return apply_power_cap(int(payload.get("cap_w", 190) or 190))
    if cmd == "delete_model":
        mp = str(payload.get("model_path", "") or "").strip()
        clicks = int(payload.get("click_count", 0) or 0)
        ctext = str(payload.get("confirm_text", "") or "").strip()
        if clicks < 5 or ctext != "Xac nhan xoa":
            return {"ok": False, "message": "Phai an nut Xoa du 5 lan va nhap chinh xac 'Xac nhan xoa'!"}
        real_mp = os.path.abspath(os.path.expanduser(mp))
        allowed = any(real_mp.startswith(os.path.abspath(os.path.expanduser(d)) + os.sep) for d in load_model_dirs())
        if not allowed or not os.path.isfile(real_mp) or not real_mp.lower().endswith(".gguf"):
            return {"ok": False, "message": f"Khong tim thay hoac khong duoc phep xoa file: {mp}"}
        removed = []
        m_sh = re.search(r"-(\d{5})-of-(\d{5})\.gguf$", os.path.basename(real_mp), re.IGNORECASE)
        if m_sh:
            parent = os.path.dirname(real_mp)
            pref = os.path.basename(real_mp)[:m_sh.start()]
            for fn in os.listdir(parent):
                if fn.startswith(pref) and fn.lower().endswith(".gguf"):
                    fp = os.path.join(parent, fn)
                    os.remove(fp)
                    removed.append(fn)
        else:
            os.remove(real_mp)
            removed.append(os.path.basename(real_mp))
        return {"ok": True, "message": f"Da xoa vinh vien {len(removed)} file: {', '.join(removed)}"}
    if cmd == "set_network":
        mode = str(payload.get("mode", "dhcp")).strip().lower()
        iface = str(payload.get("iface", "") or "").strip()
        cidr = str(payload.get("cidr", "") or "").strip()
        gw = str(payload.get("gateway", "") or "").strip()
        dns = str(payload.get("dns", "8.8.8.8,1.1.1.1") or "8.8.8.8,1.1.1.1").strip()
        np_path = "/etc/netplan/99-mi50-static.yaml"
        if mode == "dhcp":
            subprocess.run(["sudo", "-n", "rm", "-f", np_path], capture_output=True, text=True, check=False)
            r = subprocess.run(["sudo", "-n", "netplan", "apply"], capture_output=True, text=True, check=False)
            return {"ok": r.returncode == 0, "message": "Da khoi phuc IP Dong (DHCP)!" if r.returncode == 0 else (r.stderr or "Loi netplan apply")}
        if not re.match(r"^[a-zA-Z0-9_.-]+$", iface):
            return {"ok": False, "message": "Ten interface mang khong hop le."}
        if not re.match(r"^\d{1,3}(\.\d{1,3}){3}/\d{1,2}$", cidr) or not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", gw):
            return {"ok": False, "message": "IP/CIDR hoac Gateway khong hop le (vd: 192.168.1.50/24)."}
        dns_list = [x.strip() for x in dns.split(",") if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", x.strip())] or ["8.8.8.8", "1.1.1.1"]
        yaml_txt = f"network:\n  version: 2\n  ethernets:\n    {iface}:\n      dhcp4: false\n      addresses: [{cidr}]\n      routes:\n        - to: default\n          via: {gw}\n      nameservers:\n        addresses: [{', '.join(dns_list)}]\n"
        r_w = subprocess.run(["sudo", "-n", "tee", np_path], input=yaml_txt, text=True, capture_output=True, check=False)
        if r_w.returncode != 0:
            return {"ok": False, "message": f"Khong ghi duoc {np_path}: {r_w.stderr}"}
        r_a = subprocess.run(["sudo", "-n", "netplan", "apply"], capture_output=True, text=True, check=False)
        return {"ok": r_a.returncode == 0, "message": f"Da dat IP Tinh {cidr}!" if r_a.returncode == 0 else (r_a.stderr or "Loi netplan apply")}
    if cmd == "download_model":
        url = str(payload.get("url", "") or "").strip()
        confirm_txt = str(payload.get("confirm", "") or "").strip()
        if confirm_txt.lower() != "yes":
            return {"ok": False, "message": "Bat buoc nhap xac nhan 'yes' truoc khi tai model!"}
        if not url:
            return {"ok": False, "message": "Link tai model dang trong."}
        try:
            _normalize_dl_url(url, str(payload.get("filename", "") or "").strip())
        except ValueError as ex:
            return {"ok": False, "message": str(ex)}
        with DOWNLOAD_LOCK:
            if DOWNLOAD_STATE.get("running"):
                return {"ok": False, "message": "Dang tai 1 file khac, vui long cho."}
            DOWNLOAD_STATE["running"] = True
            DOWNLOAD_STATE["pct"] = 0.0
            DOWNLOAD_STATE["message"] = "Dang kiem tra link & khoi tao tai model..."
        dirs = load_model_dirs()
        target_dir = os.path.expanduser(str(payload.get("target_dir", "") or "").strip()) or (dirs[0] if dirs else DEFAULT_SCAN_DIRS[0])
        threading.Thread(
            target=_download_worker,
            args=(url, target_dir, str(payload.get("filename", "") or "").strip(), str(payload.get("hf_token", "") or "").strip(), confirm_txt),
            daemon=True,
        ).start()
        return {"ok": True, "message": f"Dang kiem tra link & tai ngam vao {target_dir}..."}
    if cmd == "set_cloudflare":
        return apply_cf_config(
            str(payload.get("action", "setup")),
            str(payload.get("cmd_or_token", "")),
            str(payload.get("domain", "")),
            int(payload.get("click_count", 0) or 0),
            str(payload.get("confirm_text", "") or ""),
            str(payload.get("run_mode", "service") or "service"),
        )
    if cmd == "system_power":
        return apply_system_power(
            str(payload.get("action", "")),
            int(payload.get("click_count", 0) or 0),
            str(payload.get("confirm_text", "") or ""),
        )
    return {"ok": False, "message": f"Lenh khong ho tro: {cmd}"}


PUBLIC_URL_FILE = os.path.join(HOME, ".mi50_public_url.txt")


def _parse_cf_input(cmd_or_token: str, public_domain: str = "") -> tuple:
    raw = str(cmd_or_token or "").strip()
    dom = str(public_domain or "").strip()
    if dom:
        dom = re.sub(r"^https?://", "", dom, flags=re.IGNORECASE).split("/")[0].strip().lower()
        if any(c.isspace() for c in dom) or not re.match(r"^[a-z0-9.-]+\.[a-z]{2,}$", dom):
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
            ps = [x.strip("\"'") for x in raw.split() if x.strip()]
            if len(ps) == 1 and re.match(r"^[a-zA-Z0-9_=-]{20,}$", ps[0]):
                tok = ps[0]
            else:
                for i, p in enumerate(ps):
                    if p == "install" and i + 1 < len(ps) and re.match(r"^[a-zA-Z0-9_=-]{20,}$", ps[i + 1]):
                        tok = ps[i + 1]
                        break
    if not tok:
        if "pkg.cloudflare.com" in raw or "apt-get install cloudflared" in raw:
            raise ValueError("Ban moi dan Buoc 1 (Install cloudflared). Hay dan them lenh Buoc 2 ('sudo cloudflared service install ...') hoac Buoc 3 ('cloudflared tunnel run --token ...')!")
        raise ValueError("Khong tim thay Cloudflare Tunnel Token hop le (Buoc 2 'sudo cloudflared service install ...', Buoc 3 'cloudflared tunnel run --token ...' hoac token).")
    return tok, dom


def get_cf_status() -> dict:
    pub = _read_str(PUBLIC_URL_FILE, "")
    installed, active = False, False
    try:
        installed = subprocess.run(["which", "cloudflared"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
        active = subprocess.run(["systemctl", "is-active", "cloudflared.service"], capture_output=True, text=True, check=False).stdout.strip() == "active"
        if not active:
            active = subprocess.run(["pgrep", "-x", "cloudflared"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False).returncode == 0
    except Exception:
        pass
    return {"installed": installed, "active": active, "public_url": pub}


def apply_cf_config(action: str, cmd_or_token: str = "", public_domain: str = "", click_count: int = 0, confirm_text: str = "", run_mode: str = "service") -> dict:
    act = str(action or "setup").strip().lower()
    rmode = str(run_mode or "service").strip().lower()
    if rmode not in ("service", "manual"):
        rmode = "service"
    if act == "wipe":
        if int(click_count or 0) < 5 or str(confirm_text or "").strip().lower() != "yes":
            return {"ok": False, "message": "Bat buoc bam Xoa trang du 5 lan (5/5) va nhap chinh xac 'yes' de xoa cai dat Cloudflare!"}
        wipe_sc = """
systemctl stop cloudflared.service mi50-cloudflared.service 2>/dev/null || true
systemctl disable cloudflared.service mi50-cloudflared.service 2>/dev/null || true
cloudflared service uninstall >/dev/null 2>&1 || true
pkill -9 -x cloudflared 2>/dev/null || true
rm -rf /etc/systemd/system/cloudflared.service.d /etc/systemd/system/cloudflared.service /etc/systemd/system/mi50-cloudflared.service /etc/cloudflared /etc/apt/sources.list.d/cloudflared.list /usr/share/keyrings/cloudflare-main.gpg 2>/dev/null || true
systemctl daemon-reload 2>/dev/null || true
"""
        subprocess.run(["sudo", "-n", "bash", "-c", wipe_sc], capture_output=True, text=True, check=False)
        for p in (PUBLIC_URL_FILE, os.path.join(HOME, "mi50_cloudflared_run.sh"), os.path.join(HOME, "mi50_cloudflared.log")):
            try:
                if os.path.isfile(p):
                    os.remove(p)
            except OSError:
                pass
        import shutil
        cf_home_dir = os.path.join(HOME, ".cloudflared")
        if os.path.isdir(cf_home_dir):
            shutil.rmtree(cf_home_dir, ignore_errors=True)
        return {"ok": True, "message": "Da XOA TRANG toan bo cai dat Cloudflare Tunnel cu! San sang cai Tunnel moi.", "cloudflare": get_cf_status()}
    if act == "skip":
        try:
            if os.path.isfile(PUBLIC_URL_FILE):
                os.remove(PUBLIC_URL_FILE)
        except OSError:
            pass
        subprocess.run(["sudo", "-n", "bash", "-c", "systemctl stop cloudflared.service 2>/dev/null || true; systemctl disable cloudflared.service 2>/dev/null || true; pkill -9 -x cloudflared 2>/dev/null || true"], capture_output=True, text=True, check=False)
        return {"ok": True, "message": "Da bo qua Cloudflare Tunnel (Chi dung IP LAN).", "cloudflare": get_cf_status()}
    try:
        tok, dom = _parse_cf_input(cmd_or_token, public_domain)
    except ValueError as ex:
        return {"ok": False, "message": str(ex)}
    if not tok:
        return {"ok": False, "message": "Chua nhap Token hoac cau lenh Buoc 2 / Buoc 3 Cloudflare."}
    q_tok = "'" + tok.replace("'", "'\"'\"'") + "'"
    install_step1 = """
if ! command -v cloudflared >/dev/null 2>&1; then
  mkdir -p --mode=0755 /usr/share/keyrings
  if curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | tee /usr/share/keyrings/cloudflare-main.gpg >/dev/null && \\
     echo 'deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main' | tee /etc/apt/sources.list.d/cloudflared.list >/dev/null && \\
     apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y cloudflared; then
    true
  else
    wget -q -O /tmp/cloudflared.deb https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64.deb
    dpkg -i /tmp/cloudflared.deb && rm -f /tmp/cloudflared.deb
  fi
fi
"""
    if rmode == "manual":
        sc = f"""set -e
{install_step1}
systemctl stop cloudflared.service 2>/dev/null || true
systemctl disable cloudflared.service 2>/dev/null || true
cloudflared service uninstall >/dev/null 2>&1 || true
pkill -9 -x cloudflared 2>/dev/null || true
"""
        r = subprocess.run(["sudo", "-n", "bash", "-c", sc], capture_output=True, text=True, check=False)
        if r.returncode != 0:
            return {"ok": False, "message": f"Loi cai cloudflared: {(r.stderr or r.stdout or 'Can quyen sudo').strip()[:260]}"}
        run_sh = os.path.join(HOME, "mi50_cloudflared_run.sh")
        log_sh = os.path.join(HOME, "mi50_cloudflared.log")
        with open(run_sh, "w", encoding="utf-8") as rf:
            rf.write(f"#!/bin/bash\nexec cloudflared tunnel --protocol http2 run --token {q_tok}\n")
        os.chmod(run_sh, 0o700)
        subprocess.Popen(["nohup", "bash", run_sh], stdout=open(log_sh, "ab"), stderr=subprocess.STDOUT, start_new_session=True)
    else:
        sc = f"""set -e
{install_step1}
pkill -9 -x cloudflared 2>/dev/null || true
cloudflared service uninstall >/dev/null 2>&1 || true
cloudflared service install {q_tok}
mkdir -p /etc/systemd/system/cloudflared.service.d
cat <<'CFCONF' > /etc/systemd/system/cloudflared.service.d/http2.conf
[Service]
Environment="TUNNEL_TRANSPORT_PROTOCOL=http2"
Restart=always
RestartSec=3
CFCONF
systemctl daemon-reload && systemctl enable --now cloudflared.service && systemctl restart cloudflared.service
"""
        r = subprocess.run(["sudo", "-n", "bash", "-c", sc], capture_output=True, text=True, check=False)
        if r.returncode != 0:
            return {"ok": False, "message": f"Loi cai cloudflared: {(r.stderr or r.stdout or 'Can quyen sudo').strip()[:260]}"}
    if dom:
        try:
            with open(PUBLIC_URL_FILE, "w", encoding="utf-8") as f:
                f.write(f"https://{dom}\n")
        except Exception:
            pass
    return {"ok": True, "message": f"Da ket noi Cloudflare Tunnel ({'Manual --token' if rmode == 'manual' else 'Service'}, {'https://' + dom if dom else 'HTTP2'})!", "cloudflare": get_cf_status()}


def apply_system_power(action: str, click_count: int = 0, confirm_text: str = "") -> dict:
    act = str(action or "").strip().lower()
    if act not in ("reboot", "shutdown"):
        return {"ok": False, "message": "Lenh nguon khong hop le (chi ho tro 'reboot' hoac 'shutdown')."}
    if int(click_count or 0) < 3 or str(confirm_text or "").strip().lower() != "yes":
        return {"ok": False, "message": "Bat buoc bam nut du 3 lan (3/3) va nhap chinh xac 'yes' de Xac nhan!"}
    target = "reboot" if act == "reboot" else "poweroff"
    is_root = os.geteuid() == 0 if hasattr(os, "geteuid") else False
    if not is_root:
        c1 = subprocess.run(["sudo", "-n", "-l", "/usr/bin/systemctl", target], capture_output=True, text=True, check=False)
        c2 = subprocess.run(["sudo", "-n", "-l", "/bin/systemctl", target], capture_output=True, text=True, check=False)
        c3 = subprocess.run(["sudo", "-n", "-l", "/bin/systemctl"], capture_output=True, text=True, check=False)
        if c1.returncode != 0 and c2.returncode != 0 and c3.returncode != 0:
            return {"ok": False, "message": "Chua co quyen sudo NOPASSWD cho systemctl reboot/poweroff (/etc/sudoers.d/mi50-ai)."}
    if is_root:
        delay_sh = f"sleep 1.2; pkill -TERM -x llama-server 2>/dev/null || true; sleep 0.4; /usr/bin/systemctl {target} || /bin/systemctl {target}"
    else:
        delay_sh = f"sleep 1.2; pkill -TERM -x llama-server 2>/dev/null || true; sleep 0.4; sudo -n /usr/bin/systemctl {target} || sudo -n /bin/systemctl {target}"
    subprocess.Popen(["nohup", "bash", "-c", delay_sh], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    label = "KHOI DONG LAI MAY CHU (Reboot)" if act == "reboot" else "TAT MAY CHU (Shutdown)"
    return {"ok": True, "message": f"Dang thuc hien {label} sau 2 giay... Vui long doi may xu ly!"}


def get_net_status() -> dict:
    info = {"mode": "dhcp", "ip": get_ip(), "iface": "", "gateway": "", "cidr": "", "dns": "8.8.8.8,1.1.1.1"}
    try:
        rt = subprocess.check_output(["ip", "-4", "route", "show", "default"], text=True, stderr=subprocess.DEVNULL)
        for ln in rt.splitlines():
            ps = ln.split()
            if "via" in ps:
                info["gateway"] = ps[ps.index("via") + 1]
            if "dev" in ps:
                info["iface"] = ps[ps.index("dev") + 1]
                break
        if info["iface"]:
            ao = subprocess.check_output(["ip", "-4", "addr", "show", "dev", info["iface"]], text=True, stderr=subprocess.DEVNULL)
            mc = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+/\d+)", ao)
            if mc:
                info["cidr"] = mc.group(1)
        if os.path.isfile("/etc/netplan/99-mi50-static.yaml"):
            info["mode"] = "static"
    except Exception:
        pass
    return info


class CtrlHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        return

    def _send_json(self, obj: dict, code: int = 200):
        b = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.rstrip("/") == "/api/state":
            gpus = get_gpus()
            details = get_llama_details()
            logs = ""
            if os.path.isfile(LOG_FILE):
                logs = subprocess.check_output(["tail", "-n", "25", LOG_FILE], text=True, errors="replace")
            self._send_json({
                "ip": get_ip(),
                "network": get_net_status(),
                "cloudflare": get_cf_status(),
                "ram_free_gb": get_ram_free_gb(),
                "gpus": gpus,
                "model_dirs": load_model_dirs(),
                "models": scan_models(gpus),
                "llama_status": details["status"],
                "active_model": details["active_model"],
                "active_info": details["active_info"],
                "default_model": load_default_model_cfg(),
                "fan": get_fan_status(),
                "power_cfg": load_power_cfg(),
                "download": dict(DOWNLOAD_STATE),
                "logs": logs,
            })
            return
        self._send_json({"error": "Not found"}, 404)

    def do_POST(self):
        if self.path.rstrip("/") == "/api/command":
            ln = int(self.headers.get("Content-Length") or 0)
            data = json.loads((self.rfile.read(ln) if ln > 0 else b"{}").decode("utf-8"))
            with LOCK:
                res = handle_command(data)
            self._send_json(res, 200)
            return
        self._send_json({"error": "Not found"}, 404)


class RobustCtrlServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def maybe_autostart():
    cfg = load_default_model_cfg()
    if not cfg.get("enabled") or not cfg.get("model_path"):
        return
    try:
        delay_s = max(0, min(600, int(cfg.get("boot_delay_sec", 30) if cfg.get("boot_delay_sec") is not None else 30)))
    except Exception:
        delay_s = 30
    for _ in range(30):
        if get_gpus():
            break
        time.sleep(2.0)
    if delay_s > 0:
        print(f"-> Da nhan card MI50. Cho {delay_s}s truoc khi nap model mac dinh {cfg['model_name']}...", flush=True)
        time.sleep(delay_s)
    cfg = load_default_model_cfg()
    if cfg.get("enabled") and get_llama_details()["status"] == "stopped":
        print(f"-> Tu dong nap model mac dinh: {cfg['model_name']}...", flush=True)
        res = start_model(cfg)
        print(f"-> Autostart: {res.get('message')}", flush=True)


def main():
    parser = argparse.ArgumentParser(description="MI50 Python Hardware Controller")
    parser.add_argument("--print-plan", action="store_true", help="In thong so GPU & plan tu dong")
    args = parser.parse_args()
    if args.print_plan:
        gpus = get_gpus()
        print(json.dumps({"gpus": gpus, "models": scan_models(gpus)}, indent=2, ensure_ascii=False))
        return
    apply_power_cap(load_power_cfg()["cap_w"])
    threading.Thread(target=maybe_autostart, daemon=True).start()
    print(f"[OK] Python HW Controller san sang tai http://{CTRL_HOST}:{CTRL_PORT}", flush=True)
    RobustCtrlServer((CTRL_HOST, CTRL_PORT), CtrlHandler).serve_forever()


if __name__ == "__main__":
    main()
