#!/usr/bin/env python3
"""
ubuntu_agent.py - Chay tren may Ubuntu MI50.
Ket noi outbound toi Relay Hub, gui day du thong so GPU/VRAM/Bang thong/Logs
va thuc thi lenh Start/Stop/Download/Test/AutoStart tu Blog/Web Hub.
"""

import glob
import http.client
import importlib.util
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request

HUB_URL = os.environ.get("HUB_URL", sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
HUB_USER = os.environ.get("HUB_USER", "ubuntu")
HUB_PASS = os.environ.get("HUB_PASS", "")
LOCAL_LLAMA_PORT = int(os.environ.get("LOCAL_LLAMA_PORT", 1234))

HOME = os.path.expanduser("~")
LLAMA_SERVER = os.path.join(HOME, "mi50_rocm_engine", "llama.cpp", "build", "bin", "llama-server")
LOG_FILE = os.path.join(HOME, "mi50_server.log")
DEFAULT_MODEL_FILE = os.path.join(HOME, ".mi50_default_model.json")
GPU_POLICY_FILE = os.path.join(HOME, ".mi50_gpu_policy.json")
VALID_GPU_MODES = ("smart", "all", "gpu0", "gpu1", "gpu2", "gpu3", "gpu4", "gpu5", "gpu6", "gpu7")
VALID_SPLIT_MODES = ("layer", "row")
VALID_ENGINE_MODES = ("rocm_gfx906", "gfx906_iacop", "gfx906_furnace", "vllm_tp", "vulkan", "cpu_only", "hbm_v2")
LLAMA_SERVER_GFX906 = os.path.join(HOME, "mi50_rocm_engine", "llama.cpp-gfx906", "build", "bin", "llama-server")
LLAMA_SERVER_IACOP = os.path.join(HOME, "mi50_rocm_engine", "llama.cpp-iacop", "build", "bin", "llama-server")
LLAMA_SERVER_FURNACE = os.path.join(HOME, "mi50_rocm_engine", "llamacpp-furnace", "build", "bin", "llama-server")
LLAMA_SERVER_VULKAN = os.path.join(HOME, "mi50_rocm_engine", "llama.cpp-vulkan", "build", "bin", "llama-server")


def _get_installed_engines() -> dict:
    return {
        "rocm_gfx906": os.path.isfile(LLAMA_SERVER) or os.path.isfile(LLAMA_SERVER_GFX906),
        "gfx906_iacop": os.path.isfile(LLAMA_SERVER_IACOP),
        "gfx906_furnace": os.path.isfile(LLAMA_SERVER_FURNACE),
        "vulkan": os.path.isfile(LLAMA_SERVER_VULKAN),
        "cpu_only": os.path.isfile(LLAMA_SERVER) or bool(shutil.which("llama-server") or shutil.which("llama-server.exe")),
        "vllm_tp": bool(shutil.which("docker")),
    }
HBM_V2_BIN = os.path.join(HOME, "mi50_rocm_engine", "mi50-hbm-engine", "engine", "target", "release", "mi50-engine")
HBM_V2_GW_BIN = os.path.join(HOME, "mi50_rocm_engine", "mi50-hbm-engine", "gateway", "mi50-gateway")
VLLM_DOCKER_IMAGE = os.environ.get("MI50_VLLM_IMAGE", "nalanzeyu/vllm-gfx906:latest")
VLLM_CONTAINER_NAME = "mi50-vllm-tp"


def _find_hbm_v2_bins():
    bin_cands = (
        HBM_V2_BIN,
        os.path.join(HOME, "Run_LLM_ON_MI50", "mi50_hbm_engine", "engine", "target", "release", "mi50-engine"),
    )
    gw_cands = (
        HBM_V2_GW_BIN,
        os.path.join(HOME, "Run_LLM_ON_MI50", "mi50_hbm_engine", "gateway", "mi50-gateway"),
    )
    eng = next((p for p in bin_cands if os.path.isfile(p)), "")
    gw = next((p for p in gw_cands if os.path.isfile(p)), "")
    return eng, gw
DEFAULT_CACHE_REUSE = 512
MIN_PARALLEL_SLOTS = 1
MAX_PARALLEL_SLOTS = 3
DEFAULT_PARALLEL_SLOTS = 1
VALID_TIERED_CACHE_MODES = ("off", "auto", "max_ctx", "oversize")
VALID_SPEC_MODES = ("auto", "off", "ngram_mod", "ngram_simple", "draft", "draft_ngram", "draft_mtp", "draft_mtp_ngram")
VALID_BATCH_PRESETS = ("auto", "l2_fast", "standard", "xl")


def _norm_tiered_cache_mode(val) -> str:
    s = str(val or "off").strip().lower()
    return s if s in VALID_TIERED_CACHE_MODES else "off"


def _norm_spec_mode(val, default: str = "off") -> str:
    if val is None or str(val).strip() == "":
        return default if default in VALID_SPEC_MODES else "off"
    s = str(val).strip().lower().replace("-", "_")
    return s if s in VALID_SPEC_MODES else "off"


def _norm_batch_preset(val) -> str:
    s = str(val or "auto").strip().lower()
    return s if s in VALID_BATCH_PRESETS else "auto"


def auto_match_draft_for_model(model_path: str, available_drafts: list = None) -> str:
    """Tu dong tim file Draft Model (.gguf nho / DFlash-2) cung ho tokenizer voi model chinh.
    Chi ghep khi khop ho (tranh lech vocab). Ho tro ca Collections (Muse+DFlash) lan .gguf co dien (Qwen3/Qwen2.5/Llama3/Gemma3/DeepSeek)."""
    mp = str(model_path or "").strip()
    if not mp or not available_drafts:
        return ""
    m_base = os.path.basename(mp).lower()
    m_low = (m_base + " " + mp.lower())
    m_real = os.path.realpath(mp) if os.path.exists(mp) else mp

    cands = []
    for d in available_drafts:
        dp = d.get("path", "") if isinstance(d, dict) else str(d or "")
        if not dp or not os.path.isfile(dp):
            continue
        if (os.path.realpath(dp) if os.path.exists(dp) else dp) == m_real:
            continue
        d_base = os.path.basename(dp).lower()
        sz = float(d.get("size_gb", 0) or 0) if isinstance(d, dict) else 0.0
        # 1) DFlash-2 (Muse-Glimmer-1.5)
        if "dflash" in d_base:
            if "muse" in m_low and "muse" in d_base:
                cands.append((100, sz, dp))
            continue
        # 2) Classic .gguf small draft models matching exact tokenizer family
        fam_rules = [
            (r"qwen[-_]?3(?![._]?[58])", r"qwen[-_]?3(?![._]?[58]).*(0\.5b|0\.6b|1\.5b|1\.7b)"),
            (r"qwen[-_]?2\.5", r"qwen[-_]?2\.5.*(0\.5b|1\.5b)"),
            (r"llama[-_]?3", r"llama[-_]?3(\.2)?.*(1b|3b)"),
            (r"gemma[-_]?3", r"gemma[-_]?3.*(270m|1b)"),
            (r"deepseek[-_]?r1", r"deepseek[-_]?r1.*1\.5b"),
        ]
        for m_pat, d_pat in fam_rules:
            if re.search(m_pat, m_base) and re.search(d_pat, d_base):
                cands.append((80, sz, dp))
                break
    if not cands:
        return ""
    cands.sort(key=lambda x: (-x[0], x[1]))
    return cands[0][2]


def is_draft_compatible_with_model(model_path: str, draft_path: str) -> bool:
    """Kiem tra draft_path co cung ho tokenizer voi model_path khong (tranh crash SIGSEGV khi gan nham dflash Muse vao Qwen4)."""
    mp = str(model_path or "").strip()
    dp = str(draft_path or "").strip()
    if not dp or not os.path.isfile(dp):
        return False
    if not mp:
        return True
    m_base = os.path.basename(mp).lower()
    m_low = m_base + " " + mp.lower()
    d_base = os.path.basename(dp).lower()
    try:
        if os.path.realpath(dp) == os.path.realpath(mp):
            return False
    except Exception:
        pass
    if "dflash" in d_base:
        # DFlash chi tuong thich dung ho model ghi trong ten (vd dflash-Muse -> chi Muse)
        for fam in ("muse", "qwen4", "qwen3", "llama", "gemma", "deepseek"):
            if fam in d_base:
                return fam in m_low
        return False
    # Draft .gguf nho thuong: neu thuoc cac ho dac trung thi bat buoc khop ho
    for fam in ("muse", "qwen4", "qwen3.8", "qwen3.5", "qwen3", "qwen2.5", "llama", "gemma", "deepseek"):
        if fam in d_base:
            return fam in m_low
    return True


def resolve_maxspeed_v2_flags(
    spec_mode: str = "auto",
    draft_path: str = "",
    batch_preset: str = "auto",
    eff_pcie_bw: str = "auto",
    pcie_sync_active: bool = False,
    is_cpu_only: bool = False,
    hip_graphs: bool = True,
    model_path: str = "",
    available_drafts: list = None,
    vram_headroom_gb: float = 99.0,
) -> dict:
    """Tinh toan co MI50 Max-Speed v3 (Turbo Draft / Spec Auto-Smart, mac dinh BAT tru khi tat):
    - HIP Graphs ON (+14.3% Qwen4 MoE, +2.3% Muse Dense): tat bang GGML_CUDA_DISABLE_GRAPHS=1.
    - Batch preset: standard (2048/512) | l2_fast (1024/256, +10.2% PP Qwen4) | xl (4096/1024).
    - Speculative Decoding v3:
      * 'auto' (mac dinh BAT): tu chon 'draft_ngram' neu co DFlash/Draft cung ho & VRAM du >=2.5GB, nguoc lai 'ngram_mod' (0 VRAM, chay cho 100% .gguf co dien & Qwen4).
      * Tinh chinh sau --draft-max / --draft-min / --draft-p-min / --spec-ngram-size-n/m.
      * Loai bo ngram-cache (-38%). Chi tat khi nguoi dung chu dong chon 'off'."""
    sm = _norm_spec_mode(spec_mode, default="auto")
    dp = str(draft_path or "").strip()
    if dp and model_path and not is_draft_compatible_with_model(model_path, dp):
        dp = ""
    has_draft = bool(dp and os.path.isfile(dp))
    # Tuong thich nguoc Collections: neu chi truyen draft_path (vd dflash) ma spec_mode='off' -> auto 'draft'
    if sm == "off" and has_draft:
        sm = "draft"
    if sm == "auto":
        if not has_draft and model_path:
            auto_dp = auto_match_draft_for_model(model_path, available_drafts or [])
            if auto_dp and os.path.isfile(auto_dp):
                dp = auto_dp
                has_draft = True
        if has_draft and (not is_cpu_only) and float(vram_headroom_gb) >= 2.5:
            sm = "draft_ngram"
        else:
            sm = "ngram_mod"
    if sm in ("draft", "draft_ngram") and not has_draft:
        if model_path:
            auto_dp = auto_match_draft_for_model(model_path, available_drafts or [])
            if auto_dp and os.path.isfile(auto_dp):
                dp = auto_dp
                has_draft = True
        if not has_draft:
            sm = "ngram_mod" if sm == "draft_ngram" else "off"

    bp = _norm_batch_preset(batch_preset)
    if is_cpu_only:
        b_size, ub_size = "512", "256"
    elif eff_pcie_bw == "x4" or pcie_sync_active:
        b_size, ub_size = "1024", "256"
    elif bp == "l2_fast":
        b_size, ub_size = "1024", "256"
    elif bp == "xl":
        b_size, ub_size = "4096", "1024"
    elif bp == "standard":
        b_size, ub_size = "2048", "512"
    elif eff_pcie_bw == "x8":
        b_size, ub_size = "1536", "384"
    else:
        # Safe Stable Profile: mac dinh 'auto' giu chuan on dinh 2048/512 (chon 'l2_fast' de bat 1024/256)
        b_size, ub_size = "2048", "512"

    spec_type_arg = ""
    use_draft = False
    is_dflash = False
    draft_max = 16
    draft_min = 2
    draft_p_min = ""
    ngram_size_n = 0
    ngram_size_m = 0

    if sm == "ngram_mod":
        spec_type_arg = "ngram-mod"
        draft_max = 16
        draft_min = 2
        ngram_size_n = 12
        ngram_size_m = 48
    elif sm == "ngram_simple":
        spec_type_arg = "ngram-simple"
        draft_max = 16
        draft_min = 2
        ngram_size_n = 12
        ngram_size_m = 48
    elif sm == "draft_mtp":
        spec_type_arg = "draft-mtp"
        draft_max = 3
        draft_min = 0
    elif sm == "draft_mtp_ngram":
        spec_type_arg = "draft-mtp,ngram-mod"
        draft_max = 3
        draft_min = 0
        ngram_size_n = 12
        ngram_size_m = 48
    elif sm in ("draft", "draft_ngram") and has_draft:
        use_draft = True
        is_dflash = "dflash" in os.path.basename(dp).lower()
        base_spec = "draft-dflash" if is_dflash else "draft-simple"
        spec_type_arg = f"{base_spec},ngram-mod" if sm == "draft_ngram" else base_spec
        draft_max = 16 if is_dflash else 8
        draft_min = 1
        draft_p_min = "" if is_dflash else "0.70"
        if sm == "draft_ngram":
            ngram_size_n = 12
            ngram_size_m = 48

    return {
        "hip_graphs": bool(hip_graphs),
        "spec_mode": sm,
        "spec_type_arg": spec_type_arg,
        "use_draft": use_draft,
        "is_dflash": is_dflash,
        "draft_path": dp if use_draft else "",
        "draft_max": draft_max,
        "draft_min": draft_min,
        "draft_p_min": draft_p_min,
        "ngram_size_n": ngram_size_n,
        "ngram_size_m": ngram_size_m,
        "batch_preset": bp,
        "b_size": b_size,
        "ub_size": ub_size,
    }


def auto_resolve_tiered_cache(req_mode: str, model_gb: float, kv_gb: float, free_vram_gb: float, num_gpus: int = 1) -> dict:
    """Tu dong bat Tiered Cache khi vi pham 1 trong 2 moc GPU VRAM:
    - Logic 2: Dung luong LLM vuot qua VRAM GPU -> auto bat 'oversize' hoac 'auto'.
    - Logic 1: Context Window day tong (LLM + KV + du phong) vuot qua VRAM GPU -> auto bat 'max_ctx'.
    Tra ve {mode, auto_triggered, trigger_reason, perf_warning}.
    """
    m = _norm_tiered_cache_mode(req_mode)
    ng = max(1, int(num_gpus or 1))
    vram = max(0.0, float(free_vram_gb or 0.0))
    mgb = max(0.0, float(model_gb or 0.0))
    kvg = max(0.0, float(kv_gb or 0.0))
    overhead_gb = 0.5 * ng + 0.8
    total_gb = mgb + kvg + overhead_gb

    if vram > 0 and (mgb + overhead_gb) > vram:
        chosen = m if m != "off" else ("oversize" if mgb > vram * 1.15 else "auto")
        return {
            "mode": chosen,
            "auto_triggered": (m == "off"),
            "trigger_reason": "llm_exceeds_vram",
            "perf_warning": f"Vuot moc GPU VRAM ({mgb:.1f}G LLM > {vram:.1f}G VRAM) -> tu bat Tiered Cache ({chosen}); toc do tok/s co the giam so voi Full HBM2.",
        }
    if vram > 0 and total_gb > vram:
        chosen = m if m != "off" else "max_ctx"
        return {
            "mode": chosen,
            "auto_triggered": (m == "off"),
            "trigger_reason": "ctx_exceeds_vram",
            "perf_warning": f"Context Window vuot moc GPU VRAM (tong ~{total_gb:.1f}G > {vram:.1f}G VRAM) -> tu bat Tiered Cache ({chosen}); toc do tok/s co the giam do tran sang RAM.",
        }
    return {
        "mode": m,
        "auto_triggered": False,
        "trigger_reason": "",
        "perf_warning": "",
    }


def compute_tiered_cache_plan(mode: str, meta: dict, model_gb: float, kv_gb: float, free_vram_gb: float, num_gpus: int = 1, cpu_cores: int = 8) -> dict:
    """Tu duy phan tang Kimi-K3 ap dung cho MOI model (ca MoE lan Dense):
    - MoE: giu 100% Dense Trunk + Attention + KV tren HBM2, day routed experts lanh xuong RAM/NVMe + bat HBM2 LRU Expert Cache (--moe-cache-mib) + Xeon tinh cache-miss (--moe-cache-cpu-share).
    - Dense: dung -fit on + -fitt + -lm auto de phan tang layer nong tren HBM2 va layer lanh tren RAM/NVMe khong OOM.
    """
    m = _norm_tiered_cache_mode(mode)
    is_moe = bool((meta or {}).get("is_moe")) or int((meta or {}).get("expert_count", 0) or 0) > 1
    if m == "off":
        return {"enabled": False, "mode": "off", "is_moe": is_moe, "strategy": "", "cli_flags": [], "force_ngl": None, "force_mmap": False}

    ng = max(1, int(num_gpus or 1))
    layers = max(1, int((meta or {}).get("block_count", 40) or 40))
    phys_t = max(2, min(14, int(cpu_cores or 8) // 2))
    overhead_gb = 0.6 * ng + 1.0
    hbm_for_weights = max(1.0, float(free_vram_gb or 0.0) - float(kv_gb or 0.0) - overhead_gb)
    cli_flags = []

    if is_moe:
        # MoE: luon giu toan bo Attention + Shared Experts + KV Cache trong HBM2 (-ngl 999)
        if m == "oversize":
            cache_gb = max(1.0, min(24.0, (hbm_for_weights - max(1.5, model_gb * 0.12)) * 0.78))
            cache_mib = max(1024, int(cache_gb * 1024))
            cli_flags.extend(["--cpu-moe", "--moe-cache-mib", str(cache_mib), "--moe-cache-cpu-share", "0.40", "-lm", "auto", "-t", str(phys_t)])
            return {
                "enabled": True, "mode": m, "is_moe": True,
                "strategy": f"MoE Oversize (All routed experts -> RAM/NVMe + HBM2 LRU {cache_mib} MiB + CPU share 0.40)",
                "cli_flags": cli_flags, "force_ngl": 999, "force_mmap": True,
            }
        if m == "max_ctx":
            n_cpu = max(4, min(layers, int(round(layers * 0.45))))
            gpu_used_est = model_gb * (1.0 - (n_cpu / layers) * 0.82)
            cache_gb = max(1.0, min(12.0, (hbm_for_weights - gpu_used_est) * 0.70))
            cache_mib = max(1024, int(cache_gb * 1024))
            cli_flags.extend(["--n-cpu-moe", str(n_cpu), "--moe-cache-mib", str(cache_mib), "--moe-cache-cpu-share", "0.30", "-lm", "auto", "-t", str(phys_t)])
            return {
                "enabled": True, "mode": m, "is_moe": True,
                "strategy": f"MoE Max-Ctx ({n_cpu}/{layers} cold layers -> RAM + HBM2 LRU {cache_mib} MiB)",
                "cli_flags": cli_flags, "force_ngl": 999, "force_mmap": True,
            }
        # mode == "auto"
        if model_gb <= hbm_for_weights:
            cli_flags.extend(["-lm", "auto"])
            return {
                "enabled": True, "mode": m, "is_moe": True,
                "strategy": "MoE Auto (Full HBM2 — du VRAM, khong can offload)",
                "cli_flags": cli_flags, "force_ngl": 999, "force_mmap": False,
            }
        overflow_ratio = min(0.95, max(0.10, (model_gb - hbm_for_weights) / max(0.5, model_gb)))
        n_cpu = max(2, min(layers, int(math.ceil(layers * overflow_ratio * 1.15))))
        gpu_used_est = model_gb * (1.0 - (n_cpu / layers) * 0.85)
        cache_gb = max(1.0, min(16.0, max(1.0, hbm_for_weights - gpu_used_est) * 0.75))
        cache_mib = max(1024, int(cache_gb * 1024))
        cli_flags.extend(["--n-cpu-moe", str(n_cpu), "--moe-cache-mib", str(cache_mib), "--moe-cache-cpu-share", "0.35", "-lm", "auto", "-t", str(phys_t)])
        return {
            "enabled": True, "mode": m, "is_moe": True,
            "strategy": f"MoE Auto Tiered ({n_cpu}/{layers} cold layers -> RAM + HBM2 LRU {cache_mib} MiB)",
            "cli_flags": cli_flags, "force_ngl": 999, "force_mmap": True,
        }

    # Dense Model: dung -fit on + -fitt + -lm auto de giu layer nong tren HBM2, layer lanh tren RAM/NVMe
    margin_mib = 2048 if m == "max_ctx" else (1024 if m == "oversize" else 512)
    fitt_str = ",".join([str(margin_mib)] * ng)
    cli_flags.extend(["-fit", "on", "-fitt", fitt_str, "-lm", "auto", "-t", str(phys_t)])
    force_ngl = None
    if m == "oversize" and model_gb > hbm_for_weights:
        fit_ratio = max(0.15, min(0.95, hbm_for_weights / max(0.5, model_gb)))
        force_ngl = max(1, int(layers * fit_ratio))
    elif m == "max_ctx" and model_gb > max(1.0, hbm_for_weights - 2.0 * ng):
        fit_ratio = max(0.25, min(0.92, max(1.0, hbm_for_weights - 2.0 * ng) / max(0.5, model_gb)))
        force_ngl = max(1, int(layers * fit_ratio))
    return {
        "enabled": True, "mode": m, "is_moe": False,
        "strategy": f"Dense Tiered ({m}: HBM2 Fit margin {margin_mib}MiB/GPU + RAM/NVMe -lm auto)",
        "cli_flags": cli_flags, "force_ngl": force_ngl, "force_mmap": (model_gb > hbm_for_weights) or (m in ("oversize", "max_ctx")),
    }


def _gpu_visibility_env_pairs(hip_vis: str) -> dict:
    """Chong loi ROCm double-masking: ROCR_VISIBLE_DEVICES chon card vat ly & danh so lai tu 0,
    con HIP_VISIBLE_DEVICES phai dung chi so logic 0..N-1 (khong truyen lai '1' khi chi co 1 card!)."""
    toks = [x.strip() for x in str(hip_vis or "").split(",") if x.strip() != ""]
    if not toks:
        return {}
    logical = ",".join(str(i) for i in range(len(toks)))
    return {"ROCR_VISIBLE_DEVICES": ",".join(toks), "HIP_VISIBLE_DEVICES": logical}


def _clamp_parallel_slots(val, default: int = DEFAULT_PARALLEL_SLOTS) -> int:
    try:
        n = int(val)
    except Exception:
        return default
    return max(MIN_PARALLEL_SLOTS, min(MAX_PARALLEL_SLOTS, n))
DOWNLOAD_STATE = {"running": False, "message": "", "pct": 0.0, "filename": "", "dest": ""}
DOWNLOAD_LOCK = threading.Lock()
MODEL_DIRS_FILE = os.path.join(HOME, ".mi50_model_dirs.json")
DEFAULT_SCAN_DIRS = [os.path.join(HOME, "models"), os.path.join(HOME, ".lmstudio", "models")]


PARENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PARENT_DIR not in sys.path:
    sys.path.insert(0, PARENT_DIR)
from mi50_shared import (
    download_model_worker, safe_delete_model, get_network_status, apply_network_config,
    get_cloudflare_status, apply_cloudflare_config, apply_system_power,
    load_download_schedules, add_download_schedule, update_download_schedule_action, start_download_scheduler_loop,
    load_hf_sources, add_hf_source, remove_hf_source, fetch_hf_source_repos, inspect_hf_repo_bundle,
    validate_gguf_integrity, extract_hf_repo_from_url,
    list_rules_and_skills, save_md_doc, delete_md_doc, upsert_model_rule_mapping, delete_model_rule_mapping, compile_active_rules_for_model,
    load_harness2_lessons, save_harness2_lesson, clear_harness2_lessons, evaluate_probe_response, propose_rule_variants,
)


def load_model_dirs() -> list:
    try:
        if os.path.isfile(MODEL_DIRS_FILE):
            d = json.load(open(MODEL_DIRS_FILE, "r", encoding="utf-8"))
            if isinstance(d, dict) and isinstance(d.get("dirs"), list):
                dirs = [os.path.expanduser(str(x).strip()) for x in d["dirs"] if str(x).strip()]
                if dirs:
                    return dirs
    except Exception:
        pass
    return list(DEFAULT_SCAN_DIRS)


def save_model_dirs(dirs: list) -> list:
    clean = []
    for x in dirs:
        p = os.path.abspath(os.path.expanduser(str(x).strip()))
        if p and p not in clean:
            clean.append(p)
    if not clean:
        clean = list(DEFAULT_SCAN_DIRS)
    with open(MODEL_DIRS_FILE, "w", encoding="utf-8") as f:
        json.dump({"dirs": clean}, f, indent=2)
    return clean
GUARDIAN_SCRIPT = os.path.join(PARENT_DIR, "09_mi50_boot_guardian.py")
_GUARDIAN_MOD = None


def _load_guardian_mod():
    global _GUARDIAN_MOD
    if _GUARDIAN_MOD is not None:
        return _GUARDIAN_MOD
    if os.path.isfile(GUARDIAN_SCRIPT):
        try:
            spec = importlib.util.spec_from_file_location("mi50_boot_guardian", GUARDIAN_SCRIPT)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _GUARDIAN_MOD = mod
        except Exception:
            _GUARDIAN_MOD = False
    else:
        _GUARDIAN_MOD = False
    return _GUARDIAN_MOD


def load_gpu_policy() -> dict:
    """Doc chinh sach chon GPU (~/.mi50_gpu_policy.json): smart (mac dinh), all (chia theo ti le VRAM trong), hoac gpu0/gpu1/gpu2... (co lap 1 GPU)."""
    for fpath in (GPU_POLICY_FILE, DEFAULT_MODEL_FILE):
        try:
            if os.path.exists(fpath):
                with open(fpath, "r", encoding="utf-8") as f:
                    d = json.load(f)
                gm = str(d.get("gpu_mode", "") or "").strip().lower()
                if gm == "equal":
                    gm = "smart"
                if gm in VALID_GPU_MODES:
                    return {"gpu_mode": gm}
        except Exception:
            pass
    return {"gpu_mode": "smart"}


def save_gpu_policy(gpu_mode: str) -> dict:
    gm = str(gpu_mode or "").strip().lower()
    if gm == "equal" or gm not in VALID_GPU_MODES:
        gm = "smart"
    out = {"gpu_mode": gm}
    with open(GPU_POLICY_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    return out


DEFAULT_TEMP = 1.0
DEFAULT_TOP_P = 0.95
DEFAULT_TOP_K = 64
DEFAULT_REASONING_EFFORT = "high"
VALID_REASONING_EFFORTS = ("low", "medium", "high", "xhigh")
VALID_PCIE_BW_MODES = ("x16", "auto", "x8", "x4")
DEFAULT_PCIE_BW_MODE = "x16"
_BIN_HELP_CACHE = {}


def _bin_supports_flag(bin_path: str, flag: str, env: dict = None) -> bool:
    if not bin_path:
        return False
    if bin_path not in _BIN_HELP_CACHE:
        try:
            r = subprocess.run([bin_path, "--help"], env=env, capture_output=True, text=True, timeout=8)
            _BIN_HELP_CACHE[bin_path] = (r.stdout or "") + "\n" + (r.stderr or "")
        except Exception:
            _BIN_HELP_CACHE[bin_path] = ""
    return flag in _BIN_HELP_CACHE.get(bin_path, "")


def _parse_sampling_params(d: dict) -> dict:
    try:
        temp = float(d.get("temperature", DEFAULT_TEMP) if d.get("temperature") is not None else DEFAULT_TEMP)
        temp = max(0.0, min(2.0, temp))
    except Exception:
        temp = DEFAULT_TEMP
    try:
        top_p = float(d.get("top_p", DEFAULT_TOP_P) if d.get("top_p") is not None else DEFAULT_TOP_P)
        top_p = max(0.0, min(1.0, top_p))
    except Exception:
        top_p = DEFAULT_TOP_P
    try:
        top_k = int(d.get("top_k", DEFAULT_TOP_K) if d.get("top_k") is not None else DEFAULT_TOP_K)
        top_k = max(0, min(500, top_k))
    except Exception:
        top_k = DEFAULT_TOP_K
    re_eff = str(d.get("reasoning_effort", DEFAULT_REASONING_EFFORT) or DEFAULT_REASONING_EFFORT).strip().lower()
    if re_eff not in VALID_REASONING_EFFORTS:
        re_eff = DEFAULT_REASONING_EFFORT
    return {"temperature": temp, "top_p": top_p, "top_k": top_k, "reasoning_effort": re_eff}


def load_default_model_cfg() -> dict:
    gm = load_gpu_policy()["gpu_mode"]
    try:
        if os.path.exists(DEFAULT_MODEL_FILE):
            with open(DEFAULT_MODEL_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                sp = _parse_sampling_params(d)
                em = str(d.get("engine_mode", "rocm_gfx906") or "rocm_gfx906").strip().lower()
                if em not in VALID_ENGINE_MODES:
                    em = "rocm_gfx906"
                try:
                    bd = max(0, min(600, int(d.get("boot_delay_sec", 30) if d.get("boot_delay_sec") is not None else 30)))
                except Exception:
                    bd = 30
                return {
                    "enabled": bool(d.get("enabled", False)),
                    "model_path": str(d.get("model_path", "")),
                    "model_name": os.path.basename(str(d.get("model_path", ""))) if d.get("model_path") else "",
                    "ctx_size": int(d.get("ctx_size", 0) or 0),
                    "kv_type": str(d.get("kv_type", "") or ""),
                    "ngl": int(d.get("ngl", 0) or 0),
                    "port": int(d.get("port", LOCAL_LLAMA_PORT) or LOCAL_LLAMA_PORT),
                    "gpu_mode": gm,
                    "split_mode": str(d.get("split_mode", "layer") or "layer").strip().lower(),
                    "parallel_slots": _clamp_parallel_slots(d.get("parallel_slots", DEFAULT_PARALLEL_SLOTS)),
                    "cache_reuse": int(d["cache_reuse"]) if "cache_reuse" in d and d["cache_reuse"] is not None else DEFAULT_CACHE_REUSE,
                    "flash_attn": bool(d["flash_attn"]) if "flash_attn" in d and d["flash_attn"] is not None else True,
                    "hbm_turbo_q2": bool(d["hbm_turbo_q2"]) if "hbm_turbo_q2" in d and d["hbm_turbo_q2"] is not None else True,
                    "hip_graphs": bool(d["hip_graphs"]) if "hip_graphs" in d and d["hip_graphs"] is not None else True,
                    "disable_mmproj": bool(d.get("disable_mmproj", False)),
                    "spec_mode": _norm_spec_mode(d.get("spec_mode"), default="auto"),
                    "draft_path": str(d.get("draft_path", "") or "").strip(),
                    "batch_preset": _norm_batch_preset(d.get("batch_preset", "auto")),
                    "tiered_cache_mode": _norm_tiered_cache_mode(d.get("tiered_cache_mode") if d.get("tiered_cache_mode") is not None else "auto"),
                    "engine_mode": em,
                    "boot_delay_sec": bd,
                    "pcie_bw_mode": str(d.get("pcie_bw_mode", DEFAULT_PCIE_BW_MODE) or DEFAULT_PCIE_BW_MODE).strip().lower() if str(d.get("pcie_bw_mode", DEFAULT_PCIE_BW_MODE) or DEFAULT_PCIE_BW_MODE).strip().lower() in VALID_PCIE_BW_MODES else DEFAULT_PCIE_BW_MODE,
                    **sp,
                }
    except Exception:
        pass
    return {"enabled": False, "model_path": "", "model_name": "", "ctx_size": 0, "kv_type": "", "ngl": 0, "port": LOCAL_LLAMA_PORT, "gpu_mode": gm, "split_mode": "layer", "parallel_slots": DEFAULT_PARALLEL_SLOTS, "cache_reuse": DEFAULT_CACHE_REUSE, "flash_attn": True, "hbm_turbo_q2": True, "hip_graphs": True, "disable_mmproj": False, "spec_mode": "auto", "draft_path": "", "batch_preset": "auto", "tiered_cache_mode": "auto", "engine_mode": "rocm_gfx906", "boot_delay_sec": 30, "pcie_bw_mode": DEFAULT_PCIE_BW_MODE, "temperature": DEFAULT_TEMP, "top_p": DEFAULT_TOP_P, "top_k": DEFAULT_TOP_K, "reasoning_effort": DEFAULT_REASONING_EFFORT}


def save_default_model_cfg(cfg: dict) -> dict:
    mp = str(cfg.get("model_path", "")).strip()
    gm = str(cfg.get("gpu_mode", "") or "").strip().lower()
    if gm in VALID_GPU_MODES:
        save_gpu_policy(gm)
    else:
        gm = load_gpu_policy()["gpu_mode"]
    sm = str(cfg.get("split_mode", "layer") or "layer").strip().lower()
    if sm not in VALID_SPLIT_MODES:
        sm = "layer"
    em = str(cfg.get("engine_mode", "rocm_gfx906") or "rocm_gfx906").strip().lower()
    if em not in VALID_ENGINE_MODES:
        em = "rocm_gfx906"
    try:
        cr = max(0, int(cfg["cache_reuse"])) if cfg.get("cache_reuse") is not None else DEFAULT_CACHE_REUSE
    except Exception:
        cr = DEFAULT_CACHE_REUSE
    try:
        bd = max(0, min(600, int(cfg.get("boot_delay_sec", 30) if cfg.get("boot_delay_sec") is not None else 30)))
    except Exception:
        bd = 30
    sp = _parse_sampling_params(cfg)
    pbw = str(cfg.get("pcie_bw_mode", DEFAULT_PCIE_BW_MODE) or DEFAULT_PCIE_BW_MODE).strip().lower()
    if pbw not in VALID_PCIE_BW_MODES:
        pbw = DEFAULT_PCIE_BW_MODE
    out = {
        "enabled": bool(cfg.get("enabled", False)) and bool(mp),
        "model_path": mp,
        "model_name": os.path.basename(mp) if mp else "",
        "ctx_size": int(cfg.get("ctx_size", 0) or 0),
        "kv_type": str(cfg.get("kv_type", "") or ""),
        "ngl": int(cfg.get("ngl", 0) or 0),
        "port": int(cfg.get("port", LOCAL_LLAMA_PORT) or LOCAL_LLAMA_PORT),
        "gpu_mode": gm,
        "split_mode": sm,
        "parallel_slots": _clamp_parallel_slots(cfg.get("parallel_slots", DEFAULT_PARALLEL_SLOTS)),
        "cache_reuse": cr,
        "flash_attn": bool(cfg["flash_attn"]) if cfg.get("flash_attn") is not None else True,
        "hbm_turbo_q2": bool(cfg["hbm_turbo_q2"]) if cfg.get("hbm_turbo_q2") is not None else True,
        "hip_graphs": bool(cfg["hip_graphs"]) if cfg.get("hip_graphs") is not None else True,
        "disable_mmproj": bool(cfg.get("disable_mmproj", False)),
        "spec_mode": _norm_spec_mode(cfg.get("spec_mode"), default="auto"),
        "draft_path": str(cfg.get("draft_path", "") or "").strip(),
        "batch_preset": _norm_batch_preset(cfg.get("batch_preset", "auto")),
        "tiered_cache_mode": _norm_tiered_cache_mode(cfg.get("tiered_cache_mode") if cfg.get("tiered_cache_mode") is not None else "auto"),
        "engine_mode": em,
        "boot_delay_sec": bd,
        "pcie_bw_mode": pbw,
        **sp,
    }
    with open(DEFAULT_MODEL_FILE, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)
    return out
AGENT_STATE_LOCK = threading.Lock()
MODEL_LIFECYCLE_LOCK = threading.Lock()
_USER_MANUAL_CONTROL = False
_ACTIVE_PARALLEL_SLOTS = DEFAULT_PARALLEL_SLOTS
_INFER_SEM = threading.Semaphore(DEFAULT_PARALLEL_SLOTS)
_INFERRING_COUNT = 0
_CACHED_MODELS = []
CANCELLED_TASK_IDS = set()
ACTIVE_CHAT_CONTROLS = {}


def _set_infer_concurrency(slots: int) -> int:
    global _ACTIVE_PARALLEL_SLOTS, _INFER_SEM
    n = _clamp_parallel_slots(slots)
    with AGENT_STATE_LOCK:
        if n != _ACTIVE_PARALLEL_SLOTS:
            _ACTIVE_PARALLEL_SLOTS = n
            _INFER_SEM = threading.Semaphore(n)
    return n


def _abort_active_chat(cancel_ids: list):
    """Huy ngay cac tac vu sinh token dang xep hang hoac dang chay song song (1-3 Agent) tren MI50."""
    if not cancel_ids:
        return
    conns_to_close = []
    cancel_all = "__ALL__" in cancel_ids
    with AGENT_STATE_LOCK:
        for cid in cancel_ids:
            if cid and cid != "__ALL__":
                CANCELLED_TASK_IDS.add(cid)
        for tid, ctrl in list(ACTIVE_CHAT_CONTROLS.items()):
            if cancel_all or (tid in cancel_ids):
                ev = ctrl.get("cancel_event")
                if ev is not None:
                    ev.set()
                c = ctrl.get("conn")
                if c is not None:
                    conns_to_close.append(c)
    for conn_to_close in conns_to_close:
        try:
            sock = getattr(conn_to_close, "sock", None)
            if sock is not None:
                sock.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            conn_to_close.close()
        except Exception:
            pass


def _run_buffered_chat_completion(task_id: str, payload: dict, stream_cb=None) -> dict:
    """Goi llama-server voi stream=True (ho tro song song 1..3 Agent theo -np): neu stream_cb co mat va client yeu cau stream=True thi day delta that moi ~0.25s."""
    global _INFERRING_COUNT
    want_stream = bool(payload.get("stream", False)) and (stream_cb is not None)
    with AGENT_STATE_LOCK:
        sem = _INFER_SEM
    with sem:
        cancel_ev = threading.Event()
        with AGENT_STATE_LOCK:
            if task_id in CANCELLED_TASK_IDS:
                CANCELLED_TASK_IDS.discard(task_id)
                return {"error": {"message": "Tac vu da bi huy truoc khi bat dau.", "type": "client_cancelled"}}
            _INFERRING_COUNT += 1
            ACTIVE_CHAT_CONTROLS[task_id] = {"conn": None, "cancel_event": cancel_ev}

        conn = None
        stream_buf = []
        did_stream = False
        try:
            req_payload = dict(payload)
            req_payload["stream"] = True
            s_opts = dict(req_payload.get("stream_options") or {}) if isinstance(req_payload.get("stream_options"), dict) else {}
            s_opts["include_usage"] = True
            req_payload["stream_options"] = s_opts

            conn = http.client.HTTPConnection("127.0.0.1", LOCAL_LLAMA_PORT, timeout=1750)
            conn.connect()
            with AGENT_STATE_LOCK:
                if task_id in ACTIVE_CHAT_CONTROLS:
                    ACTIVE_CHAT_CONTROLS[task_id]["conn"] = conn
            conn.request(
                "POST",
                "/v1/chat/completions",
                body=json.dumps(req_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            if resp.status >= 400:
                err_txt = resp.read().decode("utf-8", errors="replace")[:1200]
                try:
                    err_json = json.loads(err_txt)
                    if isinstance(err_json, dict) and "error" in err_json:
                        return err_json
                except Exception:
                    pass
                return {"error": {"message": f"Loi llama-server local (HTTP {resp.status}): {err_txt}", "code": resp.status, "type": "server_error"}}

            res_id = f"chatcmpl-{task_id}"
            res_created = int(time.time())
            res_model = req_payload.get("model", "local-model")
            content_parts = []
            reasoning_parts = []
            saw_content = False
            finish_reason = None
            usage_obj = None
            timings_obj = None
            tool_calls_map = {}
            last_flush = time.time()

            def _flush_stream(force: bool = False):
                nonlocal last_flush, did_stream
                if not want_stream or not stream_buf:
                    return
                now_f = time.time()
                if not force and len(stream_buf) < 16 and (now_f - last_flush) < 0.25:
                    return
                batch = list(stream_buf)
                stream_buf.clear()
                last_flush = now_f
                try:
                    stream_cb(batch)
                    did_stream = True
                except Exception as ex:
                    print(f"[!] Loi day stream chunk: {ex}")

            while True:
                if cancel_ev.is_set():
                    out_err = {"error": {"message": "Da dung sinh token tren MI50 theo yeu cau may tinh.", "type": "client_cancelled"}}
                    if did_stream or stream_buf:
                        out_err["_streamed"] = did_stream
                        out_err["tail_chunks"] = stream_buf
                    return out_err
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line.startswith("data:"):
                    continue
                part = line[5:].strip()
                if not part or part == "[DONE]":
                    if part == "[DONE]":
                        break
                    continue
                try:
                    obj = json.loads(part)
                except Exception:
                    continue

                if isinstance(obj, dict) and obj.get("error"):
                    out_err = {"error": obj["error"]}
                    if did_stream or stream_buf:
                        out_err["_streamed"] = did_stream
                        out_err["tail_chunks"] = stream_buf
                    return out_err

                if want_stream:
                    stream_buf.append(obj)
                    _flush_stream(force=(not did_stream))
                    continue

                res_id = obj.get("id", res_id)
                res_created = obj.get("created", res_created)
                res_model = obj.get("model", res_model)
                if obj.get("usage") is not None:
                    usage_obj = obj["usage"]
                if obj.get("timings") is not None:
                    timings_obj = obj["timings"]

                choices = obj.get("choices") or []
                if choices:
                    ch = choices[0]
                    if ch.get("finish_reason") is not None:
                        finish_reason = ch["finish_reason"]
                    delta = ch.get("delta") or {}
                    if isinstance(delta.get("content"), str):
                        content_parts.append(delta["content"])
                        saw_content = True
                    if isinstance(delta.get("reasoning_content"), str):
                        reasoning_parts.append(delta["reasoning_content"])
                    for tc in (delta.get("tool_calls") or []):
                        idx = int(tc.get("index", 0))
                        entry = tool_calls_map.setdefault(idx, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                        if tc.get("id"):
                            entry["id"] = tc["id"]
                        if tc.get("type"):
                            entry["type"] = tc["type"]
                        fn = tc.get("function") or {}
                        if fn.get("name"):
                            entry["function"]["name"] += fn["name"]
                        if fn.get("arguments"):
                            entry["function"]["arguments"] += fn["arguments"]

            if cancel_ev.is_set():
                out_err = {"error": {"message": "Da dung sinh token tren MI50 theo yeu cau may tinh.", "type": "client_cancelled"}}
                if did_stream or stream_buf:
                    out_err["_streamed"] = did_stream
                    out_err["tail_chunks"] = stream_buf
                return out_err

            if want_stream and (did_stream or stream_buf):
                return {"_streamed": True, "tail_chunks": stream_buf}

            msg = {
                "role": "assistant",
                "content": "".join(content_parts) if (saw_content or not tool_calls_map) else None,
            }
            if reasoning_parts:
                msg["reasoning_content"] = "".join(reasoning_parts)
            if tool_calls_map:
                msg["tool_calls"] = [tool_calls_map[k] for k in sorted(tool_calls_map)]

            out = {
                "id": res_id,
                "object": "chat.completion",
                "created": res_created,
                "model": res_model,
                "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason or "stop"}],
            }
            if usage_obj is not None:
                out["usage"] = usage_obj
            if timings_obj is not None:
                out["timings"] = timings_obj
            return out
        except Exception as e:
            if cancel_ev.is_set():
                out_err = {"error": {"message": "Da dung sinh token tren MI50 theo yeu cau may tinh.", "type": "client_cancelled"}}
            else:
                out_err = {"error": {"message": f"Loi llama-server local: {e}", "type": "server_error"}}
            if did_stream or stream_buf:
                out_err["_streamed"] = did_stream
                out_err["tail_chunks"] = stream_buf
            return out_err
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
            with AGENT_STATE_LOCK:
                ACTIVE_CHAT_CONTROLS.pop(task_id, None)
                CANCELLED_TASK_IDS.discard(task_id)
                _INFERRING_COUNT = max(0, _INFERRING_COUNT - 1)


def is_inferring() -> bool:
    with AGENT_STATE_LOCK:
        return _INFERRING_COUNT > 0


def get_system_compute_info() -> dict:
    """Doc thong so CPU & RAM he thong da nen tang (Linux / Windows / macOS) cho che do CPU + RAM."""
    import platform as _plat
    os_name = _plat.system()
    arch = _plat.machine()
    cores = os.cpu_count() or 4
    tot_gb = free_gb = used_gb = 0.0
    try:
        if os_name == "Linux" and os.path.isfile("/proc/meminfo"):
            mi = {}
            for ln in open("/proc/meminfo", "r", encoding="utf-8"):
                ps = ln.split()
                if len(ps) >= 2:
                    mi[ps[0].rstrip(":")] = int(ps[1])
            tot_kb = mi.get("MemTotal", 0)
            avail_kb = mi.get("MemAvailable", mi.get("MemFree", 0))
            tot_gb = round(tot_kb / (1024 * 1024), 1)
            free_gb = round(avail_kb / (1024 * 1024), 1)
            used_gb = round(max(0.0, tot_gb - free_gb), 1)
        elif os_name == "Windows":
            import ctypes as _ct
            class _MEM( _ct.Structure ):
                _fields_ = [("dwLength", _ct.c_ulong), ("dwMemoryLoad", _ct.c_ulong), ("ullTotalPhys", _ct.c_ulonglong), ("ullAvailPhys", _ct.c_ulonglong), ("ullTotalPageFile", _ct.c_ulonglong), ("ullAvailPageFile", _ct.c_ulonglong), ("ullTotalVirtual", _ct.c_ulonglong), ("ullAvailVirtual", _ct.c_ulonglong), ("sullAvailExtendedVirtual", _ct.c_ulonglong)]
            st = _MEM(); st.dwLength = _ct.sizeof(_MEM)
            if _ct.windll.kernel32.GlobalMemoryStatusEx(_ct.byref(st)):
                tot_gb = round(st.ullTotalPhys / (1024 ** 3), 1)
                free_gb = round(st.ullAvailPhys / (1024 ** 3), 1)
                used_gb = round(max(0.0, tot_gb - free_gb), 1)
        elif os_name == "Darwin":
            tb = int(subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True).strip())
            tot_gb = round(tb / (1024 ** 3), 1)
            free_gb = round(tot_gb * 0.65, 1)
            used_gb = round(tot_gb - free_gb, 1)
    except Exception:
        pass
    return {"os": os_name, "arch": arch, "cpu_cores": cores, "ram_total_gb": tot_gb, "ram_free_gb": free_gb, "ram_used_gb": used_gb}


_P2P_TOPO_CACHE = {"ts": 0.0, "data": {}}


def get_p2p_topology_info(force: bool = False) -> dict:
    """Kiem tra trang thai P2P & Topology ROCm (cached 60s de khong gay tai)."""
    now = time.time()
    if not force and _P2P_TOPO_CACHE["data"] and (now - _P2P_TOPO_CACHE["ts"]) < 60.0:
        return _P2P_TOPO_CACHE["data"]
    cmdline = ""
    try:
        cmdline = open("/proc/cmdline", encoding="utf-8", errors="ignore").read().strip()
    except Exception:
        pass
    iommu_pt = "iommu=pt" in cmdline
    link_type, hops, weight = "", "", ""
    try:
        out = subprocess.check_output(
            ["rocm-smi", "--showtopo", "--showtopoweight"],
            stderr=subprocess.DEVNULL, text=True, timeout=6,
        )
        m_w = re.search(r"GPU0\s+0\s+(\d+)", out)
        if m_w:
            weight = m_w.group(1)
        m_h = re.search(r"Hops between two GPUs.*?GPU0\s+0\s+(\d+)", out, re.S)
        if m_h:
            hops = m_h.group(1)
        m_l = re.search(r"Link Type between two GPUs.*?GPU0\s+0\s+([A-Za-z0-9_]+)", out, re.S)
        if m_l:
            link_type = m_l.group(1)
    except Exception:
        pass
    p2p_ready = bool(iommu_pt and link_type)
    if p2p_ready:
        summary = f"P2P SAN SANG ({link_type}, Hops={hops or '?'}, Weight={weight or '?'}, iommu=pt)"
    elif iommu_pt:
        summary = "iommu=pt OK (1 GPU hoac chua co 2 card P2P)"
    else:
        summary = "CANH BAO: Thieu iommu=pt trong GRUB (co the chan P2P)"
    res = {
        "p2p_ready": p2p_ready,
        "iommu_pt": iommu_pt,
        "link_type": link_type,
        "hops": hops,
        "weight": weight,
        "summary": summary,
    }
    _P2P_TOPO_CACHE["ts"] = now
    _P2P_TOPO_CACHE["data"] = res
    return res


def get_collection_companions() -> dict:
    """Quet toan bo file dinh kem cho mode [Collections]: bang n-gram, draft/dflash va mmproj (kiem tra toan ven GGUF)."""
    ngrams, mmprojs, drafts, corrupt_ngrams = [], [], [], []
    seen = set()
    for base in load_model_dirs():
        if not os.path.isdir(base):
            continue
        for r, _, fs in os.walk(base):
            for fn in sorted(fs):
                fl = fn.lower()
                if not fl.endswith(".gguf"):
                    continue
                full = os.path.join(r, fn)
                if full in seen or os.path.islink(full):
                    continue
                try:
                    sz = round(os.path.getsize(full) / (1024 ** 3), 2)
                except Exception:
                    sz = 0.0
                if "ngram" in fl and sz >= 0.5:
                    seen.add(full)
                    chk = validate_gguf_integrity(full)
                    if chk.get("ok"):
                        ngrams.append({"path": full, "name": fn, "size_gb": sz, "dir": r, "valid": True})
                    else:
                        corrupt_ngrams.append({
                            "path": full, "name": fn, "size_gb": sz, "dir": r,
                            "valid": False, "error": chk.get("reason", "File bi cut/loi"),
                        })
                elif (fl.startswith(("dflash", "draft")) or "-draft-" in fl) and sz >= 0.05:
                    seen.add(full)
                    drafts.append({"path": full, "name": fn, "size_gb": sz, "dir": r, "kind": "dflash" if "dflash" in fl else "draft"})
                elif fl.startswith("mmproj") and sz >= 0.05:
                    seen.add(full)
                    mmprojs.append({"path": full, "name": fn, "size_gb": sz, "dir": r})
                elif (0.15 <= sz <= 4.5) and ("ngram" not in fl) and ("mmproj" not in fl) and ("-00002-of-" not in fl):
                    seen.add(full)
                    drafts.append({"path": full, "name": fn, "size_gb": sz, "dir": r, "kind": "small_llm"})
    return {"ngrams": ngrams, "corrupt_ngrams": corrupt_ngrams, "drafts": drafts, "mmprojs": mmprojs}


BENCHMARKS_JSON = os.path.join(HOME, ".mi50_model_benchmarks.json")
BENCHMARKS_MD = os.path.join(HOME, ".mi50_model_benchmarks.md")


def load_model_benchmarks() -> list:
    try:
        if os.path.isfile(BENCHMARKS_JSON):
            data = json.load(open(BENCHMARKS_JSON, encoding="utf-8"))
            if isinstance(data, list):
                return data
    except Exception:
        pass
    return []


def _write_benchmarks_md(items: list):
    lines = [
        "# Bao cao Toc do Sinh Token (tok/s) cac Mo hinh MI50",
        "",
        f"- Cap nhat lan cuoi: `{time.strftime('%Y-%m-%d %H:%M:%S')}`",
        f"- Tong so luot test da luu: **{len(items)}**",
        "",
        "| Mo hinh | Gen (tok/s) | Prefill (tok/s) | Output (tok) | Context | KV | GPU | Split | Thoi gian |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for it in items:
        m = str(it.get("model_name", "?")).replace("|", "/")
        gt = f"**{float(it.get('gen_tps', 0)):.1f}**"
        pt = f"{float(it.get('prompt_tps', 0)):.0f}" if it.get("prompt_tps") else "-"
        ot = str(int(it.get("output_tokens", 0) or 0))
        cx = f"{int(it.get('ctx_size', 0))//1024}K" if int(it.get("ctx_size", 0) or 0) >= 1024 else str(it.get("ctx_size") or "-")
        kv = str(it.get("kv_type") or "-")
        gp = str(it.get("hip_gpus") or "all")
        sm = str(it.get("split_mode") or "layer")
        ts = str(it.get("tested_at") or "-")
        lines.append(f"| `{m}` | {gt} | {pt} | {ot} | {cx} | `{kv}` | `{gp}` | `{sm}` | {ts} |")
    lines.append("")
    try:
        with open(BENCHMARKS_MD, "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
    except Exception:
        pass


def record_model_benchmark(entry: dict) -> list:
    """Luu ket qua test toc do sinh token/s cho moi mo hinh (JSON + bao cao .md)."""
    items = load_model_benchmarks()
    row = {
        "model_name": str(entry.get("model_name") or "unknown").strip(),
        "gen_tps": round(float(entry.get("gen_tps") or 0.0), 2),
        "prompt_tps": round(float(entry.get("prompt_tps") or 0.0), 1),
        "output_tokens": int(entry.get("output_tokens") or 0),
        "prompt_tokens": int(entry.get("prompt_tokens") or 0),
        "ctx_size": int(entry.get("ctx_size") or 0),
        "kv_type": str(entry.get("kv_type") or "").strip(),
        "hip_gpus": str(entry.get("hip_gpus") or "").strip(),
        "split_mode": str(entry.get("split_mode") or "layer").strip(),
        "engine_mode": str(entry.get("engine_mode") or "rocm_gfx906").strip(),
        "source": str(entry.get("source") or "chat_test").strip(),
        "tested_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    if row["gen_tps"] > 0:
        items.insert(0, row)
        items = items[:60]
        try:
            with open(BENCHMARKS_JSON, "w", encoding="utf-8") as f:
                json.dump(items, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
        _write_benchmarks_md(items)
    return items


def _read_external_download_state() -> dict:
    """Phat hien tien trinh tai model nen (vd fast_resume_bf16.py / curl / wget) de luon hien thi tren Web."""
    now = time.time()
    ext_json = os.path.join(HOME, ".mi50_ext_download.json")
    try:
        if os.path.isfile(ext_json) and (now - os.path.getmtime(ext_json) <= 120):
            d = json.load(open(ext_json, "r", encoding="utf-8"))
            if isinstance(d, dict) and d.get("running"):
                return {
                    "running": True,
                    "pct": float(d.get("pct", 0.0) or 0.0),
                    "filename": str(d.get("filename") or "Model .gguf"),
                    "message": str(d.get("message") or "Dang tai nen..."),
                }
    except Exception:
        pass

    bf_log = os.path.join(HOME, "mi50_bf16_resume.log")
    try:
        if os.path.isfile(bf_log) and (now - os.path.getmtime(bf_log) <= 180):
            txt = open(bf_log, "r", encoding="utf-8", errors="ignore").read()[-2000:]
            if "DONE_BF16" not in txt:
                m_lines = re.findall(r"\[FAST-8T\]\s+([\d.]+)%\s*\|\s*\+([\d.]+)/([\d.]+)\s*MiB\s*\|\s*([\d.]+)\s*MB/s\s*\|\s*ETA\s*([\d.]+m)", txt)
                if m_lines:
                    pct_s, done_s, rem_s, spd_s, eta_s = m_lines[-1]
                    pct = float(pct_s)
                    msg = f"Dang tai song song 8 luong Qwen4-35B-A3B-ngram-BF16.gguf: {pct:.2f}% (+{done_s}/{rem_s} MiB | {spd_s} MB/s | ETA {eta_s})"
                    return {
                        "running": True,
                        "pct": pct,
                        "filename": "Qwen4-35B-A3B-ngram-BF16.gguf",
                        "message": msg,
                    }
    except Exception:
        pass

    # Fallback: bat ky file *.gguf.part nao vua duoc ghi trong 25s qua
    try:
        for base in load_model_dirs():
            if not os.path.isdir(base):
                continue
            for r, _, fs in os.walk(base):
                for fn in fs:
                    if fn.lower().endswith(".gguf.part"):
                        fp = os.path.join(r, fn)
                        if now - os.path.getmtime(fp) <= 25:
                            gb = os.path.getsize(fp) / (1024 ** 3)
                            clean_n = fn[:-5]
                            return {
                                "running": True,
                                "pct": 0.0,
                                "filename": clean_n,
                                "message": f"Dang tai nen {clean_n}: da luu {gb:.2f} GiB (.part)",
                            }
    except Exception:
        pass
    return {"running": False, "pct": 0.0, "filename": "", "message": ""}


def load_codemode_status() -> dict:
    """Doc trang thai Code Mode (config ~/.mi50_codemode_config.json + services + health :8091)."""
    cfg_p = os.path.join(HOME, ".mi50_codemode_config.json")
    svc_p = os.path.join(HOME, ".mi50_codemode_services.json")
    enabled, mode, strategy, effort = True, "auto", "auto", "low"
    try:
        if os.path.isfile(cfg_p):
            d = json.load(open(cfg_p, "r", encoding="utf-8"))
            if isinstance(d, dict):
                mode = str(d.get("mode") or "auto").strip().lower()
                if mode not in ("auto", "opt_in", "off"):
                    mode = "auto"
                strategy = str(d.get("strategy") or "auto").strip().lower()
                if strategy not in ("auto", "two_step", "direct_sdk", "direct_return"):
                    strategy = "auto"
                effort = str(d.get("reasoning_effort") or "low").strip().lower()
                if effort not in ("low", "high", "xhigh"):
                    effort = "low"
                enabled = bool(d.get("enabled", True)) and mode != "off"
    except Exception:
        pass
    svc_count = 0
    try:
        if os.path.isfile(svc_p):
            sd = json.load(open(svc_p, "r", encoding="utf-8"))
            svcs = sd.get("services") if isinstance(sd, dict) else {}
            if isinstance(svcs, dict):
                svc_count = sum(1 for v in svcs.values() if isinstance(v, dict) and v.get("enabled", True))
    except Exception:
        pass
    alive = False
    deno_ok = False
    eff_strat = strategy
    try:
        with urllib.request.urlopen("http://127.0.0.1:8091/health", timeout=0.6) as r:
            if r.status == 200:
                hd = json.loads(r.read().decode("utf-8"))
                alive = bool(hd.get("ok"))
                deno_ok = bool(hd.get("deno_installed"))
                eff_strat = str(hd.get("effective_strategy") or strategy)
    except Exception:
        pass
    return {"enabled": enabled, "mode": mode, "strategy": strategy, "effective_strategy": eff_strat, "reasoning_effort": effort, "alive": alive, "deno_installed": deno_ok, "services_count": svc_count}


def load_autocont_status() -> dict:
    """Doc cau hinh Auto-Continue (max_tokens) & Auto-Compact (n_ctx)."""
    cfg_p = os.path.join(HOME, ".mi50_autocont_config.json")
    out = {
        "enabled": True,
        "auto_continue": True,
        "max_continues": 3,
        "auto_compact": True,
        "compact_threshold_pct": 85,
        "keep_last_msgs": 6,
    }
    try:
        if os.path.isfile(cfg_p):
            d = json.load(open(cfg_p, "r", encoding="utf-8"))
            if isinstance(d, dict):
                out["enabled"] = bool(d.get("enabled", True))
                out["auto_continue"] = bool(d.get("auto_continue", True))
                out["max_continues"] = max(0, min(6, int(d.get("max_continues", 3))))
                out["auto_compact"] = bool(d.get("auto_compact", True))
                out["compact_threshold_pct"] = max(50, min(95, int(d.get("compact_threshold_pct", 85))))
                out["keep_last_msgs"] = max(2, min(24, int(d.get("keep_last_msgs", 6))))
    except Exception:
        pass
    return out


def collect_telemetry(include_models: bool = True) -> dict:
    """Thu thap thong so card MI50 + trang thai model/log (chi goi khi ranh hoac ngay sau khi sinh xong token)."""
    global _CACHED_MODELS
    gpus_now = get_gpus()
    gm = load_gpu_policy()["gpu_mode"]
    if include_models or not _CACHED_MODELS:
        _CACHED_MODELS = get_models(gpus_now, gpu_mode=gm)
    details = get_llama_details(gpus_now)
    dl_run = bool(DOWNLOAD_STATE.get("running", False))
    dl_pct = float(DOWNLOAD_STATE.get("pct", 0.0) or 0.0)
    dl_msg = str(DOWNLOAD_STATE.get("message", "") or "")
    dl_fn = str(DOWNLOAD_STATE.get("filename", "") or "")
    scheds = [
        {k: v for k, v in it.items() if k != "hf_token"}
        for it in load_download_schedules()[-20:]
    ]
    if not dl_run:
        ext_dl = _read_external_download_state()
        if ext_dl.get("running"):
            dl_run = True
            dl_pct = ext_dl["pct"]
            dl_fn = ext_dl["filename"]
            dl_msg = ext_dl["message"]
            scheds.append({
                "id": "ext_live_dl",
                "filename": dl_fn,
                "status": "downloading",
                "message": dl_msg,
                "target_dir": "Tai nen (tu noi tiep khi xong)",
                "updated_at": time.strftime("%Y/%m/%d %H/%M"),
            })
    return {
        "ip": get_ip(),
        "gpus": gpus_now,
        "gpu_mode": gm,
        "model_dirs": load_model_dirs(),
        "models": _CACHED_MODELS,
        "llama_status": details["status"],
        "active_model": details["active_model"],
        "active_info": details["active_info"],
        "default_model": load_default_model_cfg(),
        "network": get_network_status(),
        "cloudflare": get_cloudflare_status(),
        "logs": get_logs(25),
        "has_engine": os.path.exists(LLAMA_SERVER),
        "installed_engines": _get_installed_engines(),
        "download_msg": dl_msg,
        "download_pct": dl_pct,
        "download_running": dl_run,
        "download_filename": dl_fn,
        "download_schedules": scheds,
        "hf_sources": load_hf_sources(),
        "rules_skills": list_rules_and_skills(active_model=details["active_model"]),
        "system_compute": get_system_compute_info(),
        "p2p_topo": get_p2p_topology_info(),
        "companions": get_collection_companions(),
        "model_benchmarks": load_model_benchmarks(),
        "codemode": load_codemode_status(),
        "autocont": load_autocont_status(),
    }


def api_post(url: str, data: dict, token: str = "", timeout: int = 15):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=json.dumps(data).encode("utf-8"), headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def api_get(url: str, token: str = "", timeout: int = 10):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def get_ip() -> str:
    try:
        for ip in subprocess.check_output(["hostname", "-I"], text=True).split():
            if not ip.startswith("127.") and ":" not in ip:
                return ip
    except Exception:
        pass
    return "127.0.0.1"


def get_gpus():
    gpus = []
    for dev in sorted(glob.glob("/sys/bus/pci/devices/0000:*/")):
        did = os.path.join(dev, "device")
        if not os.path.exists(did) or "66a1" not in open(did).read().lower():
            continue
        bdf = os.path.basename(dev.rstrip("/"))
        use = tot = temp = pwr = 0
        link = "N/A"
        drv_link = os.path.join(dev, "driver")
        driver = os.path.basename(os.path.realpath(drv_link)) if os.path.islink(drv_link) else ""
        try:
            tot = int(open(os.path.join(dev, "mem_info_vram_total")).read().strip()) // (1024 * 1024)
            use = int(open(os.path.join(dev, "mem_info_vram_used")).read().strip()) // (1024 * 1024)
        except Exception:
            pass
        slot_spd = 0.0
        slot_wid = 0
        bw_gbps = 0.0
        try:
            gmod = _load_guardian_mod()
            if gmod and hasattr(gmod, "_get_effective_pcie_link"):
                slot_spd, slot_wid, bw_gbps, link = gmod._get_effective_pcie_link(dev)
            else:
                spd = open(os.path.join(dev, "current_link_speed")).read().strip()
                wid = int(open(os.path.join(dev, "current_link_width")).read().strip())
                real_spd, real_wid = spd, wid
                try:
                    p2 = os.path.dirname(os.path.dirname(os.path.realpath(dev)))
                    if os.path.exists(os.path.join(p2, "current_link_speed")):
                        real_spd = open(os.path.join(p2, "current_link_speed")).read().strip()
                        real_wid = int(open(os.path.join(p2, "current_link_width")).read().strip())
                except Exception:
                    pass
                m_s = re.search(r"([0-9]+(?:\.[0-9]+)?)", real_spd)
                slot_spd = float(m_s.group(1)) if m_s else 0.0
                slot_wid = int(real_wid)
                per_lane = 1.969 if slot_spd >= 16.0 else (0.985 if slot_spd >= 8.0 else (0.5 if slot_spd >= 5.0 else 0.25))
                bw_gbps = round(per_lane * slot_wid, 2)
                link = f"{real_spd} x{slot_wid} (~{bw_gbps} GB/s)"
        except Exception:
            pass
        ts = glob.glob(os.path.join(dev, "hwmon", "hwmon*", "temp1_input"))
        if ts:
            try:
                temp = int(open(ts[0]).read().strip()) // 1000
            except Exception:
                pass
        ps = (
            glob.glob(os.path.join(dev, "hwmon", "hwmon*", "power1_input"))
            + glob.glob(os.path.join(dev, "hwmon", "hwmon*", "power1_average"))
        )
        for pp in ps:
            try:
                val = int(open(pp).read().strip()) // 1000000
                if val > pwr:
                    pwr = val
            except Exception:
                pass
        mclk_mhz = 0
        sclk_mhz = 0
        dpm_level = ""
        try:
            dpm_p = os.path.join(dev, "power_dpm_force_performance_level")
            if os.path.exists(dpm_p):
                dpm_level = open(dpm_p).read().strip().lower()
            for fn_clk, key_nm in (("pp_dpm_mclk", "mclk"), ("pp_dpm_sclk", "sclk")):
                fp_clk = os.path.join(dev, fn_clk)
                if os.path.exists(fp_clk):
                    for ln_c in open(fp_clk).read().splitlines():
                        if "*" in ln_c:
                            m_hz = re.search(r"(\d+)\s*mhz", ln_c, re.I)
                            if m_hz:
                                if key_nm == "mclk":
                                    mclk_mhz = int(m_hz.group(1))
                                else:
                                    sclk_mhz = int(m_hz.group(1))
                            break
        except Exception:
            pass
        clock_stuck = bool(dpm_level == "high" and 0 < mclk_mhz < 700)
        healthy = tot > 0 and (not driver or driver == "amdgpu")
        gpus.append({
            "index": len(gpus),
            "bdf": bdf,
            "driver": driver or "NONE",
            "healthy": healthy,
            "vram_used_mib": use,
            "vram_total_mib": tot,
            "free_mib": max(0, tot - use) if healthy else 0,
            "temp_c": temp,
            "power_w": pwr,
            "mclk_mhz": mclk_mhz,
            "sclk_mhz": sclk_mhz,
            "dpm_level": dpm_level,
            "clock_stuck": clock_stuck,
            "slot_speed": slot_spd,
            "slot_width": slot_wid,
            "bw_gbps": bw_gbps,
            "link": link,
        })
    healthy_gpus = [g for g in gpus if g["healthy"]]
    total_free = sum(g["free_mib"] for g in healthy_gpus)
    for g in gpus:
        if not g["healthy"]:
            g["split_pct"] = 0.0
        elif total_free > 0:
            g["split_pct"] = round((g["free_mib"] / total_free) * 100.0, 1)
        else:
            g["split_pct"] = round(100.0 / max(1, len(healthy_gpus)), 1)
    return gpus


def usable_gpus(gpus: list) -> list:
    return [g for g in gpus if g.get("healthy", g.get("vram_total_mib", 0) > 0)]


def _resolve_gpu_selection(gpus: list, mode: str = "", model_path: str = "", req_ctx: int = 0, req_kv: str = "", use_total: bool = True) -> tuple:
    """Chon tap GPU theo gpu_mode (smart/all/gpu<N>) va tra ve (sel_gpus, hip_visible_str, effective_mode)."""
    gm = str(mode or load_gpu_policy()["gpu_mode"] or "smart").strip().lower()
    if gm == "equal" or gm not in VALID_GPU_MODES:
        gm = "smart"
    healthy = usable_gpus(gpus)
    if not healthy:
        return [], "", gm
    by_idx = {int(g.get("index", i)): g for i, g in enumerate(healthy)}
    all_str = ",".join(str(g.get("index", i)) for i, g in enumerate(healthy))

    m_iso = re.match(r"^gpu(\d+)$", gm)
    if m_iso:
        idx_req = int(m_iso.group(1))
        sel = by_idx.get(idx_req) or (healthy[-1] if idx_req > 0 else healthy[0])
        return [sel], str(sel.get("index", idx_req)), f"gpu{sel.get('index', idx_req)}"
    if gm == "smart" and len(healthy) >= 2 and model_path and os.path.isfile(model_path):
        cand = by_idx.get(1) or healthy[-1]
        p1 = calc_auto_vram_plan(model_path, [cand], req_ctx=req_ctx, req_kv=req_kv, use_total=use_total)
        if p1["ngl"] >= p1["layers"] and p1["vram_gb"] > 0 and p1["est_vram_gb"] <= p1["vram_gb"] - 0.4:
            return [cand], str(cand.get("index", 1)), "smart"
        # Tranh tach 2 card (mat ~40% tok/s vi sync PCIe Hops=2) khi model nho <= 12.5 GB chi can ha KV ve q8_0 la vua khit 1 card
        if not req_kv:
            p1_q8 = calc_auto_vram_plan(model_path, [cand], req_ctx=req_ctx, req_kv="q8_0", use_total=use_total)
            if p1_q8["ngl"] >= p1_q8["layers"] and p1_q8["vram_gb"] > 0 and p1_q8["est_vram_gb"] <= p1_q8["vram_gb"] - 0.4:
                return [cand], str(cand.get("index", 1)), "smart"
    return healthy, all_str, gm


def detect_pcie_x4_sync(gpus: list) -> dict:
    """Phat hien he thong co card cam khe PCIe x4 hoac lech >= 2x bang thong de ha dong bo cac card con lai."""
    live = [g for g in usable_gpus(gpus) if g.get("slot_width", 0) > 0 and g.get("bw_gbps", 0) > 0]
    if len(live) < 2:
        return {"active": False, "min_width": 0, "min_bw_gbps": 0.0, "max_bw_gbps": 0.0}
    min_wid = min(g["slot_width"] for g in live)
    min_bw = min(g["bw_gbps"] for g in live)
    max_bw = max(g["bw_gbps"] for g in live)
    active = (min_wid <= 4) or (min_bw > 0 and max_bw / min_bw >= 2.0)
    return {"active": active, "min_width": min_wid, "min_bw_gbps": min_bw, "max_bw_gbps": max_bw}


def ensure_pcie_x4_equalized(gpus: list) -> dict:
    """Tu dong ha PCIe DPM cac card nhanh ve muc thap nhat neu phat hien card PCIe x4."""
    info = detect_pcie_x4_sync(gpus)
    if not info["active"]:
        return info
    gmod = _load_guardian_mod()
    if gmod and hasattr(gmod, "equalize_pcie_for_x4"):
        cards = [
            {
                "bdf": g["bdf"],
                "has_vram": g["healthy"],
                "slot_width": g.get("slot_width", 0),
                "bw_gbps": g.get("bw_gbps", 0.0),
            }
            for g in gpus
        ]
        eq = gmod.equalize_pcie_for_x4(cards)
        if any(ch.get("role") == "fast_card_clamp_failed" for ch in eq.get("changes", [])) and os.path.isfile(GUARDIAN_SCRIPT):
            subprocess.run(["sudo", "-n", "python3", GUARDIAN_SCRIPT, "--equalize-pcie"], capture_output=True, text=True, check=False)
    elif os.path.isfile(GUARDIAN_SCRIPT):
        subprocess.run(["sudo", "-n", "python3", GUARDIAN_SCRIPT, "--equalize-pcie"], capture_output=True, text=True, check=False)
    return info


_GGUF_META_CACHE = {}


def _skip_gguf_val(f, vtype: int):
    sizes = {0: 1, 1: 1, 2: 2, 3: 2, 4: 4, 5: 4, 6: 4, 7: 1, 10: 8, 11: 8, 12: 8}
    if vtype in sizes:
        f.seek(sizes[vtype], 1)
        return
    if vtype == 8:
        n = struct.unpack("<Q", f.read(8))[0]
        f.seek(n, 1)
        return
    if vtype == 9:
        et, n = struct.unpack("<IQ", f.read(12))
        if et in sizes:
            f.seek(sizes[et] * n, 1)
        else:
            for _ in range(n):
                _skip_gguf_val(f, et)
        return
    raise ValueError(f"Unknown GGUF type {vtype}")


def read_gguf_meta(path: str) -> dict:
    """Doc block_count, context_length, head_count_kv tu header .gguf (cache theo mtime)."""
    try:
        st = os.stat(path)
        key = (path, st.st_mtime_ns)
        if key in _GGUF_META_CACHE:
            return _GGUF_META_CACHE[key]
        meta = {}
        with open(path, "rb") as f:
            if f.read(4) != b"GGUF":
                return {}
            ver = struct.unpack("<I", f.read(4))[0]
            if ver not in (2, 3):
                return {}
            _tc, kv_count = struct.unpack("<QQ", f.read(16))
            for _ in range(min(kv_count, 512)):
                klen = struct.unpack("<Q", f.read(8))[0]
                if klen > 256:
                    break
                k = f.read(klen).decode("utf-8", errors="replace")
                vt = struct.unpack("<I", f.read(4))[0]
                suffix = k.split(".")[-1] if "." in k else k
                if k == "general.architecture" and vt == 8:
                    n = struct.unpack("<Q", f.read(8))[0]
                    meta["arch"] = f.read(min(n, 128)).decode("utf-8", errors="replace")
                    if n > 128:
                        f.seek(n - 128, 1)
                elif k.endswith(".loop.count") and vt in (4, 5, 10, 11):
                    fmt = {4: "<I", 5: "<i", 10: "<Q", 11: "<q"}[vt]
                    meta["loop_count"] = struct.unpack(fmt, f.read(struct.calcsize(fmt)))[0]
                elif suffix in ("block_count", "context_length", "head_count", "head_count_kv", "embedding_length", "key_length", "expert_count", "expert_used_count") and vt in (4, 5, 10, 11):
                    fmt = {4: "<I", 5: "<i", 10: "<Q", 11: "<q"}[vt]
                    meta[suffix] = struct.unpack(fmt, f.read(struct.calcsize(fmt)))[0]
                else:
                    _skip_gguf_val(f, vt)
        meta["is_loop"] = str(meta.get("arch", "")).endswith("_loop") or int(meta.get("loop_count", 1) or 1) > 1
        meta["is_moe"] = int(meta.get("expert_count", 0) or 0) > 1
        _GGUF_META_CACHE[key] = meta
        return meta
    except Exception:
        return {}


def get_model_size_gb(path: str) -> float:
    m = re.search(r"-00001-of-(\d{5})\.gguf$", path, re.IGNORECASE)
    if m:
        shards = glob.glob(re.sub(r"-00001-of-\d{5}\.gguf$", "-*-of-*.gguf", path))
        total_b = 0
        for s in shards:
            # Bo qua manh n-gram/PLE nam tren SSD (khong chiem VRAM GPU)
            if "ngram" in os.path.realpath(s).lower() and not s.lower().endswith("-00001-of-00002.gguf"):
                continue
            total_b += os.path.getsize(s)
        if total_b > 0:
            return total_b / (1024 ** 3)
    return os.path.getsize(path) / (1024 ** 3)


def _split_str_for_gpus(gpus: list, is_loop: bool = False, equal_split: bool = False) -> str:
    gpus = usable_gpus(gpus)
    if len(gpus) < 2:
        return "100"
    if equal_split:
        pct = round(100.0 / len(gpus), 1)
        return ",".join([str(pct)] * len(gpus))
    if is_loop:
        # Looped architectures (e.g. inkling2_loop) keep shared loop block weights on GPU 0
        # under 50/50 layer split; shifting split off GPU 0 avoids ROCm0 OOM.
        rest = round(80.0 / (len(gpus) - 1), 1)
        return ",".join(["20.0"] + [str(rest)] * (len(gpus) - 1))
    return ",".join(str(g.get("split_pct", round(100.0 / len(gpus), 1))) for g in gpus)


def calc_auto_vram_plan(mp: str, gpus: list, req_ctx=0, req_ngl=0, req_kv="", use_total=False, equal_split: bool = False, extra_vram_gb: float = 0.0) -> dict:
    """Tu tinh trong so GPU (-ngl), Context Window (-c), KV cache (-ctk/-ctv) va --tensor-split theo VRAM trong cua N card MI50."""
    gpus = usable_gpus(gpus)
    num_gpus = max(1, len(gpus))
    total_mib = sum(g["vram_total_mib"] for g in gpus)
    free_mib = sum(g["free_mib"] for g in gpus)
    vram_gb = (total_mib if (use_total or free_mib <= 0) else free_mib) / 1024.0
    model_gb = get_model_size_gb(mp)
    meta = read_gguf_meta(mp)
    layers = int(meta.get("block_count") or 48)
    max_model_ctx = int(meta.get("context_length") or 131072)
    is_loop = bool(meta.get("is_loop"))

    if meta.get("block_count") and meta.get("head_count_kv"):
        h_kv = int(meta["head_count_kv"])
        h_dim = int(meta.get("key_length") or ((meta.get("embedding_length") or 4096) // max(1, int(meta.get("head_count") or h_kv))))
    else:
        h_kv = 8
        h_dim = 128
    # Cong thuc chinh xac tu contextwindown and vram.md:
    # KV_Bytes_Per_Token = 2 * N_layers * N_kv_heads * D_head * kv_bytes_per_param (FP16=2.0, Q8_0=1.0, Q4_0=0.5)
    kv_bytes_map = {
        "f16": 2.0 * layers * h_kv * h_dim * 2.0,
        "q8_0": 2.0 * layers * h_kv * h_dim * 1.0,
        "q4_0": 2.0 * layers * h_kv * h_dim * 0.5,
    }
    kv_rate = {k: (b * 1024.0) / (1024.0 ** 3) for k, b in kv_bytes_map.items()}

    reserve_gb = 1.0 * num_gpus + max(0.0, float(extra_vram_gb or 0.0))
    avail_gb = max(0.0, vram_gb - reserve_gb)
    split_str = _split_str_for_gpus(gpus, is_loop=is_loop, equal_split=equal_split)

    auto_cap_ctx = 65536 if (is_loop and vram_gb < 40.0) else max_model_ctx
    explicit_ctx = int(req_ctx) if req_ctx and str(req_ctx) not in ("0", "auto", "auto_ram") else 0

    def _step_tiers_24_32(cap_tok: int) -> list:
        max_k = int(cap_tok) // 1024
        if max_k >= 24:
            top_k = 24 + ((max_k - 24) // 32) * 32
            out = []
            for i in range(5):
                kv_k = top_k - (i * 32)
                if kv_k < 24:
                    break
                out.append(kv_k * 1024)
            return out
        if cap_tok >= 4096:
            return [(int(cap_tok) // 1024) * 1024]
        return []

    def _max_ctx_for_gb(budget_gb: float, k_type: str, cap_ctx: int) -> int:
        if budget_gb <= 0:
            return 0
        bpt = kv_bytes_map.get(k_type, kv_bytes_map["q8_0"])
        raw_tok = int((budget_gb * (1024.0 ** 3)) // max(1.0, bpt))
        cap_tok = min(cap_ctx, raw_tok)
        tiers = _step_tiers_24_32(cap_tok)
        return tiers[0] if tiers else max(0, min(cap_ctx, (raw_tok // 1024) * 1024))
    explicit_ngl = int(req_ngl) if req_ngl and str(req_ngl) not in ("0", "auto") else 0
    explicit_kv = req_kv if req_kv in kv_rate else ""

    if vram_gb <= 0:
        ctx_fb = min(explicit_ctx, max_model_ctx) if (explicit_ctx and max_model_ctx >= 4096) else (explicit_ctx or 24576)
        kv_fb = explicit_kv or "q8_0"
        kv_gb_fb = (ctx_fb / 1024.0) * kv_rate[kv_fb]
        overhead_fb = 0.8 * num_gpus + 0.5
        return {
            "ngl": explicit_ngl or 999,
            "ctx": ctx_fb,
            "vram_tiers": [ctx_fb],
            "kv": kv_fb,
            "vram_gb": 0.0,
            "model_gb": round(model_gb, 2),
            "kv_gb": round(kv_gb_fb, 2),
            "est_vram_gb": round(model_gb + kv_gb_fb + overhead_fb, 2),
            "kv_rate": {k: round(v, 4) for k, v in kv_rate.items()},
            "max_model_ctx": max_model_ctx,
            "layers": layers,
            "num_gpus": len(gpus),
            "split_str": split_str,
        }

    if explicit_ctx:
        # Chot chan an toan: khong cho vuot n_ctx_train cua model (tranh -c 507904 gay crash)
        ctx = min(explicit_ctx, max_model_ctx) if max_model_ctx >= 4096 else explicit_ctx
        kv_free = avail_gb - model_gb
        if explicit_kv:
            kv = explicit_kv
        elif kv_free >= (ctx / 1024.0) * kv_rate["f16"]:
            kv = "f16"
        elif kv_free >= (ctx / 1024.0) * kv_rate["q8_0"]:
            kv = "q8_0"
        else:
            kv = "q4_0"
        kv_need = (ctx / 1024.0) * kv_rate[kv]
        if explicit_ngl:
            ngl = explicit_ngl
        elif avail_gb >= model_gb + kv_need:
            ngl = 999
        else:
            # Tran VRAM -> tu tinh -ngl an toan de day phan thua sang RAM CPU, tranh OOM ROCm
            w_budget = max(0.5, avail_gb - kv_need - 0.6)
            ngl = max(0, min(layers, int((w_budget / max(0.5, model_gb)) * layers)))
    else:
        kv_budget = avail_gb - model_gb
        eff_cap = min(max_model_ctx, auto_cap_ctx)
        f16_ctx = _max_ctx_for_gb(kv_budget, "f16", eff_cap)
        q8_ctx = _max_ctx_for_gb(kv_budget, explicit_kv or "q8_0", eff_cap)
        q4_ctx = _max_ctx_for_gb(kv_budget, explicit_kv or "q4_0", eff_cap)
        if explicit_ngl and explicit_ngl < layers:
            ngl = explicit_ngl
            kv = explicit_kv or "q4_0"
            rem = max(0.5, avail_gb - model_gb * (ngl / max(1, layers)))
            ctx = max(4096, _max_ctx_for_gb(rem, kv, eff_cap))
        elif (not explicit_kv) and f16_ctx >= min(57344, eff_cap):
            # Tren MI50 gfx906 uu tien KV f16 khi VRAM du >= 56K (tranh giai nen mem q8_0 cham)
            ngl = explicit_ngl or 999
            kv = "f16"
            ctx = f16_ctx
        elif q8_ctx >= 24576:
            ngl = explicit_ngl or 999
            kv = explicit_kv or "q8_0"
            ctx = q8_ctx
        elif q4_ctx >= 8192:
            ngl = explicit_ngl or 999
            kv = explicit_kv or "q4_0"
            ctx = q4_ctx
        else:
            kv = explicit_kv or "q4_0"
            ctx = max(4096, _max_ctx_for_gb(avail_gb * 0.25, kv, 32768))
            w_budget = max(0.5, avail_gb - (ctx / 1024.0) * kv_rate[kv] - 0.6)
            ngl = explicit_ngl or max(1, min(layers, int((w_budget / max(0.5, model_gb)) * layers)))

    weights_gpu_gb = model_gb if ngl >= layers else model_gb * (max(0, ngl) / max(1, layers))
    kv_gb = (ctx / 1024.0) * kv_rate[kv]
    overhead_gb = 1.0 * num_gpus + max(0.0, float(extra_vram_gb or 0.0))
    est_vram_gb = weights_gpu_gb + kv_gb + overhead_gb
    kv_budget_final = max(0.0, avail_gb - weights_gpu_gb)
    raw_vram_tok = int((kv_budget_final * (1024.0 ** 3)) // max(1.0, kv_bytes_map.get(kv, kv_bytes_map["q8_0"])))
    vram_tiers = _step_tiers_24_32(min(max_model_ctx, raw_vram_tok))

    sys_c = get_system_compute_info()
    ram_free_gb = max(0.0, float(sys_c.get("ram_free_gb", 0.0) or 0.0) * 0.5)
    combined_budget = max(0.0, avail_gb + ram_free_gb - model_gb)
    auto_ctx_ram = max(ctx, _max_ctx_for_gb(combined_budget, kv, max_model_ctx))

    return {
        "ngl": ngl,
        "cpu_offload_layers": max(0, layers - ngl) if ngl < layers else 0,
        "ctx": ctx,
        "vram_tiers": vram_tiers,
        "auto_ctx_ram": auto_ctx_ram,
        "kv": kv,
        "vram_gb": round(vram_gb, 2),
        "model_gb": round(model_gb, 2),
        "kv_gb": round(kv_gb, 2),
        "est_vram_gb": round(est_vram_gb, 2),
        "kv_rate": {k: round(v, 5) for k, v in kv_rate.items()},
        "max_model_ctx": max_model_ctx,
        "layers": layers,
        "kv_heads": h_kv,
        "head_dim": h_dim,
        "num_gpus": len(gpus),
        "split_str": split_str,
        "is_loop": is_loop,
    }


def get_models(gpus=None, gpu_mode: str = ""):
    out = []
    seen = set()
    gm = gpu_mode or load_gpu_policy()["gpu_mode"]
    for base in load_model_dirs():
        if not os.path.isdir(base):
            continue
        for r, _, fs in os.walk(base):
            for fn in sorted(fs):
                if fn.lower().endswith(".gguf") and not fn.lower().startswith(("mmproj", "dflash", "draft")) and "ngram" not in fn.lower() and "-draft-" not in fn.lower():
                    if re.search(r"-000(?:0[2-9]|[1-9]\d)-of-\d{5}\.gguf$", fn, re.IGNORECASE):
                        continue
                    full = os.path.join(r, fn)
                    if full not in seen:
                        seen.add(full)
                        m_sp = re.search(r"-00001-of-(\d{5})\.gguf$", fn, re.IGNORECASE)
                        is_col = bool(m_sp) or ("gsq-rco" in fn.lower()) or ("ista-daslab" in r.lower())
                        part2_ok = True
                        part2_target = ""
                        part2_error = ""
                        if m_sp:
                            p2 = re.sub(r"-00001-of-(\d{5})\.gguf$", r"-00002-of-\1.gguf", full, flags=re.IGNORECASE)
                            p2_chk = validate_gguf_integrity(p2)
                            part2_ok = bool(p2_chk.get("ok"))
                            if not part2_ok:
                                part2_error = p2_chk.get("reason", "Thieu file 00002")
                            if os.path.islink(p2):
                                part2_target = os.readlink(p2)
                            elif os.path.isfile(p2):
                                part2_target = p2
                        m_meta = read_gguf_meta(full)
                        entry = {
                            "path": full, "name": fn, "size_gb": round(get_model_size_gb(full), 2),
                            "is_collection": is_col, "split_total": int(m_sp.group(1)) if m_sp else 1,
                            "part2_ok": part2_ok, "part2_target": part2_target, "part2_error": part2_error,
                            "is_moe": bool(m_meta.get("is_moe", False)),
                            "expert_count": int(m_meta.get("expert_count", 0) or 0),
                        }
                        if gpus is not None:
                            m_gpus, m_hip, m_eff = _resolve_gpu_selection(gpus, gm, model_path=full, use_total=True)
                            p = calc_auto_vram_plan(full, m_gpus or gpus, use_total=True, equal_split=(m_eff == "equal"))
                            entry.update({
                                "auto_ctx": p["ctx"],
                                "auto_ctx_ram": p.get("auto_ctx_ram", p["ctx"]),
                                "auto_kv": p["kv"],
                                "auto_ngl": p["ngl"],
                                "auto_est_vram_gb": p["est_vram_gb"],
                                "auto_kv_gb": p["kv_gb"],
                                "kv_rate": p["kv_rate"],
                                "max_model_ctx": p["max_model_ctx"],
                                "layers": p["layers"],
                                "kv_heads": p.get("kv_heads", 8),
                                "head_dim": p.get("head_dim", 128),
                                "auto_gpus": m_hip,
                            })
                        out.append(entry)
    return out


def get_llama_details(gpus=None) -> dict:
    status = "stopped"
    active_model = ""
    active_path = ""
    active_ctx = 0
    active_kv = ""
    active_ngl = 0
    active_port = LOCAL_LLAMA_PORT
    active_hip_gpus = ""
    active_split_mode = "layer"
    active_parallel_slots = DEFAULT_PARALLEL_SLOTS
    active_cache_reuse = 0
    active_flash_attn = True
    active_hbm_turbo_q2 = False
    active_hip_graphs = True
    active_spec_mode = "off"
    active_draft_path = ""
    active_mmproj = ""
    active_batch_preset = "auto"
    active_tiered_cache = "off"
    active_temp = None
    active_top_p = None
    active_top_k = None
    active_reasoning = ""
    active_engine_mode = "rocm_gfx906"
    try:
        proc = subprocess.check_output(["bash", "-c", "ps -eo pid,stat,args | grep -E '[l]lama-server|[m]i50-engine|[m]i50-gateway'"], text=True).strip()
        chosen_line = ""
        for ln in proc.splitlines():
            parts = ln.strip().split(None, 2)
            if len(parts) >= 3 and not parts[1].startswith("Z") and "<defunct>" not in parts[2]:
                chosen_line = f"{parts[0]} {parts[2]}"
                break
        proc = chosen_line
        if proc:
            status = "loading"
            pid_s, _, proc_args = proc.partition(" ")
            is_hbm_v2 = ("mi50-engine" in (proc_args or "")) or ("mi50-gateway" in (proc_args or ""))
            if pid_s.isdigit():
                try:
                    raw_env = open(f"/proc/{pid_s}/environ", "rb").read().split(b"\x00")
                    for item in raw_env:
                        if item.startswith(b"ROCR_VISIBLE_DEVICES="):
                            active_hip_gpus = item.split(b"=", 1)[1].decode("utf-8", "replace").strip()
                        elif item.startswith(b"HIP_VISIBLE_DEVICES=") and not active_hip_gpus:
                            active_hip_gpus = item.split(b"=", 1)[1].decode("utf-8", "replace").strip()
                        elif item.startswith(b"GPU_MAX_HW_QUEUES="):
                            if item.split(b"=", 1)[1].decode("utf-8", "replace").strip() in ("1", "2"):
                                active_hbm_turbo_q2 = True
                        elif item.startswith(b"GGML_CUDA_DISABLE_GRAPHS="):
                            if item.split(b"=", 1)[1].decode("utf-8", "replace").strip() not in ("", "0", "false", "False"):
                                active_hip_graphs = False
                except Exception:
                    pass
            toks = (proc_args or proc).split()
            def _arg(flag, default=""):
                if flag in toks:
                    i = toks.index(flag)
                    if i + 1 < len(toks):
                        return toks[i + 1]
                return default
            if is_hbm_v2:
                active_engine_mode = "hbm_v2"
                active_path = _arg("--model", "") or _arg("-model", "")
                if active_path:
                    active_model = os.path.basename(active_path)
                try: active_ctx = int(_arg("--max-seq", "") or _arg("-max-seq", "0") or 0)
                except Exception: pass
                listen_v = _arg("--listen", "") or _arg("-listen", "")
                if ":" in listen_v:
                    try: active_port = int(listen_v.rsplit(":", 1)[1])
                    except Exception: pass
                gpu_flag = _arg("-gpus", "")
                if gpu_flag and not active_hip_gpus:
                    active_hip_gpus = gpu_flag
                active_ngl = 999
                active_kv = "f16"
            else:
                active_path = _arg("-m", "")
                if active_path:
                    active_model = os.path.basename(active_path)
                try: active_ctx = int(_arg("-c", "0") or 0)
                except Exception: pass
                try: active_ngl = int(_arg("-ngl", "0") or 0)
                except Exception: pass
                try: active_port = int(_arg("--port", str(LOCAL_LLAMA_PORT)) or LOCAL_LLAMA_PORT)
                except Exception: pass
                active_kv = _arg("-ctk", "") or _arg("-ctv", "")
                active_split_mode = _arg("--split-mode", "") or _arg("-sm", "layer") or "layer"
                active_parallel_slots = _clamp_parallel_slots(_arg("-np", "") or _arg("--parallel", str(DEFAULT_PARALLEL_SLOTS)))
                _set_infer_concurrency(active_parallel_slots)
                try: active_cache_reuse = max(0, int(_arg("--cache-reuse", "0") or 0))
                except Exception: pass
                fa_v = (_arg("-fa", "") or "").lower()
                if fa_v in ("off", "0", "false"):
                    active_flash_attn = False
                elif "-fa" in toks:
                    active_flash_attn = True
                try:
                    tv = _arg("--temp", "")
                    if tv: active_temp = float(tv)
                except Exception: pass
                try:
                    pv = _arg("--top-p", "")
                    if pv: active_top_p = float(pv)
                except Exception: pass
                try:
                    kv_k = _arg("--top-k", "")
                    if kv_k: active_top_k = int(kv_k)
                except Exception: pass
                active_reasoning = _arg("--reasoning-effort", "")
                if not active_reasoning:
                    ctk_j = _arg("--chat-template-kwargs", "")
                    if ctk_j:
                        try:
                            active_reasoning = str(json.loads(ctk_j).get("reasoning_effort", "") or "")
                        except Exception:
                            pass
                if "--cpu-moe" in toks or "-cmoe" in toks:
                    active_tiered_cache = "oversize"
                elif "--n-cpu-moe" in toks or "-ncmoe" in toks or "--moe-cache-mib" in toks or "-fit" in toks or "--fit" in toks or "-lm" in toks:
                    active_tiered_cache = "auto"
                active_draft_path = _arg("--model-draft", "") or _arg("--spec-draft-model", "") or _arg("-md", "")
                active_mmproj = _arg("--mmproj", "")
                st_arg = (_arg("--spec-type", "") or "").strip().lower()
                if st_arg:
                    if "draft-mtp" in st_arg and "ngram-mod" in st_arg:
                        active_spec_mode = "draft_mtp_ngram"
                    elif "draft-mtp" in st_arg:
                        active_spec_mode = "draft_mtp"
                    elif "ngram-mod" in st_arg and ("draft" in st_arg or active_draft_path):
                        active_spec_mode = "draft_ngram"
                    elif "draft" in st_arg or active_draft_path:
                        active_spec_mode = "draft"
                    elif "ngram-mod" in st_arg:
                        active_spec_mode = "ngram_mod"
                    elif "ngram-simple" in st_arg:
                        active_spec_mode = "ngram_simple"
                elif active_draft_path:
                    active_spec_mode = "draft"
                b_arg = _arg("-b", "") or _arg("--batch-size", "")
                ub_arg = _arg("-ub", "") or _arg("--ubatch-size", "")
                if b_arg == "1024" and ub_arg == "256":
                    active_batch_preset = "l2_fast"
                elif b_arg == "4096" and ub_arg == "1024":
                    active_batch_preset = "xl"
                elif b_arg == "2048" and ub_arg == "512":
                    active_batch_preset = "standard"
                if active_ngl == 0 and "-ngl" in toks:
                    active_engine_mode = "cpu_only"
                elif "llama.cpp-iacop" in (proc_args or ""):
                    active_engine_mode = "gfx906_iacop"
                elif "llamacpp-furnace" in (proc_args or ""):
                    active_engine_mode = "gfx906_furnace"
                elif "llama.cpp-vulkan" in (proc_args or ""):
                    active_engine_mode = "vulkan"
                else:
                    active_engine_mode = "rocm_gfx906"
    except Exception:
        pass
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{active_port}/health", timeout=1) as r:
            if r.status == 200:
                status = "ready"
    except urllib.error.HTTPError as e:
        if e.code == 503:
            status = "loading"
    except Exception:
        pass
    if status == "ready" and not active_model:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{active_port}/v1/models", timeout=1) as r:
                d = json.loads(r.read().decode("utf-8"))
                if d.get("data"):
                    active_model = os.path.basename(d["data"][0].get("id", ""))
        except Exception:
            pass

    gpus_list = gpus if gpus is not None else get_gpus()
    live_gpus = usable_gpus(gpus_list)
    vram_used_gb = round(sum(g["vram_used_mib"] for g in gpus_list) / 1024.0, 2) if gpus_list else 0.0
    vram_total_gb = round(sum(g["vram_total_mib"] for g in live_gpus) / 1024.0, 2) if live_gpus else 0.0
    vram_free_gb = round(sum(g["free_mib"] for g in live_gpus) / 1024.0, 2) if live_gpus else 0.0
    vram_pct = round((vram_used_gb / vram_total_gb) * 100.0, 1) if vram_total_gb > 0 else 0.0

    model_gb = 0.0
    kv_gb = 0.0
    est_vram_gb = 0.0
    max_model_ctx = 0
    if active_path and os.path.isfile(active_path):
        detail_gpus = gpus_list
        if active_hip_gpus:
            hip_set = {x.strip() for x in active_hip_gpus.split(",") if x.strip().isdigit()}
            matched = [g for g in gpus_list if str(g.get("index", "")) in hip_set]
            if matched:
                detail_gpus = matched
        plan = calc_auto_vram_plan(active_path, detail_gpus, req_ctx=active_ctx or 0, req_ngl=active_ngl or 0, req_kv=active_kv, use_total=True)
        model_gb = plan["model_gb"]
        kv_gb = plan["kv_gb"]
        est_vram_gb = plan["est_vram_gb"]
        max_model_ctx = plan["max_model_ctx"]
        if not active_ctx:
            active_ctx = plan["ctx"]
        if not active_kv:
            active_kv = plan["kv"]

    return {
        "status": status,
        "active_model": active_model,
        "active_info": {
            "model_path": active_path,
            "model_name": active_model,
            "port": active_port,
            "ctx_size": active_ctx,
            "kv_type": active_kv,
            "ngl": active_ngl,
            "hip_gpus": active_hip_gpus,
            "split_mode": active_split_mode,
            "parallel_slots": active_parallel_slots,
            "ctx_per_agent": (active_ctx // active_parallel_slots) if (active_ctx and active_parallel_slots) else active_ctx,
            "cache_reuse": active_cache_reuse,
            "flash_attn": active_flash_attn,
            "hbm_turbo_q2": active_hbm_turbo_q2,
            "hip_graphs": active_hip_graphs,
            "mmproj_path": active_mmproj,
            "disable_mmproj": not bool(active_mmproj),
            "spec_mode": active_spec_mode,
            "draft_path": active_draft_path,
            "batch_preset": active_batch_preset,
            "tiered_cache_mode": active_tiered_cache,
            "temperature": active_temp,
            "top_p": active_top_p,
            "top_k": active_top_k,
            "reasoning_effort": active_reasoning,
            "engine_mode": active_engine_mode,
            "model_gb": model_gb,
            "kv_gb": kv_gb,
            "est_vram_gb": est_vram_gb,
            "max_model_ctx": max_model_ctx,
            "vram_used_gb": vram_used_gb,
            "vram_total_gb": vram_total_gb,
            "vram_free_gb": vram_free_gb,
            "vram_pct": vram_pct,
        },
    }


def get_llama_info():
    d = get_llama_details()
    return d["status"], d["active_model"]


def get_logs(lines: int = 25) -> str:
    if not os.path.exists(LOG_FILE):
        return "Chua co log."
    try:
        return subprocess.check_output(["tail", "-n", str(lines), LOG_FILE], text=True)
    except Exception:
        return ""


def should_use_no_mmap(mp: str, is_cpu_only: bool, ngl: int, layers: int, est_vram_gb: float, free_vram_gb: float) -> bool:
    """Chi bat --no-mmap khi model nam gon 100% trong VRAM GPU va KHONG phai model split/ngram (can mmap RAM)."""
    if is_cpu_only or not mp:
        return False
    low = os.path.basename(mp).lower()
    if "ngram" in low or re.search(r"-00001-of-\d{5}\.gguf$", low):
        return False
    if ngl < max(1, int(layers or 1)):
        return False
    return (free_vram_gb > 0) and (est_vram_gb <= free_vram_gb)


def _set_hbm2_dpm_level(level: str = "high") -> bool:
    """Dat muc xung HBM2 DPM ('high' luc chay model, 'auto' luc nghi) qua sysfs NOPASSWD tee hoac guardian, giu tran <=190W."""
    target = "high" if str(level or "").strip().lower() == "high" else "auto"
    dpm_files = sorted(glob.glob("/sys/class/drm/card*/device/power_dpm_force_performance_level"))
    if dpm_files:
        ok_cnt = 0
        for fp in dpm_files:
            try:
                cur = open(fp, encoding="utf-8").read().strip().lower()
                if cur == target:
                    ok_cnt += 1
                    continue
            except Exception:
                pass
            try:
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(target + "\n")
                ok_cnt += 1
                continue
            except Exception:
                pass
            try:
                r = subprocess.run(
                    ["sudo", "-n", "/usr/bin/tee", fp],
                    input=target + "\n", capture_output=True, text=True, timeout=5, check=False,
                )
                if r.returncode == 0:
                    ok_cnt += 1
            except Exception:
                pass
        if ok_cnt == len(dpm_files):
            return True
    gmod = _load_guardian_mod()
    if gmod and hasattr(gmod, "set_mi50_dpm_profile"):
        try:
            res = gmod.set_mi50_dpm_profile(target)
            if res.get("cards") and all(c.get("ok") for c in res["cards"]):
                return True
        except Exception:
            pass
    return False


def get_split_args(gpus=None, split_str: str = "", split_mode: str = "layer"):
    gpus = usable_gpus(gpus if gpus is not None else get_gpus())
    if len(gpus) >= 2:
        ts = split_str or ",".join(str(g["split_pct"]) for g in gpus)
        sm = "row" if str(split_mode or "").strip().lower() == "row" else "layer"
        return ["--split-mode", sm, "--tensor-split", ts]
    return []


_LLAMA_CHILD_PROC = None


def _reap_llama_child():
    global _LLAMA_CHILD_PROC
    if _LLAMA_CHILD_PROC is not None and _LLAMA_CHILD_PROC.poll() is not None:
        _LLAMA_CHILD_PROC = None
    try:
        while True:
            pid, _ = os.waitpid(-1, os.WNOHANG)
            if pid <= 0:
                break
    except ChildProcessError:
        pass
    except Exception:
        pass


def _probe_llama_start(run_cmd: list, env: dict, port: int, wait_s: float = 11.0):
    """Khoi chay llama-server va theo doi den khi ready, loading hoac crash som."""
    global _LLAMA_CHILD_PROC
    _reap_llama_child()
    with open(LOG_FILE, "w", encoding="utf-8") as lf:
        proc = subprocess.Popen(run_cmd, env=env, stdout=lf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True)
    _LLAMA_CHILD_PROC = proc
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if proc.poll() is not None:
            return "crashed", proc.returncode, get_logs(25)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=0.8) as r:
                if r.status == 200:
                    return "ready", 0, ""
        except urllib.error.HTTPError as e:
            if e.code != 503:
                pass
        except Exception:
            pass
        time.sleep(0.5)
    if proc.poll() is not None:
        return "crashed", proc.returncode, get_logs(25)
    return "loading", None, ""


def _wait_port_free(port: int, timeout_s: float = 15.0) -> bool:
    """Cho den khi cong TCP (vd 1234) thuc su ranh de bind, tranh loi couldn't bind HTTP server socket."""
    deadline = time.time() + timeout_s
    attempt = 0
    while time.time() < deadline:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("0.0.0.0", int(port)))
            return True
        except OSError:
            attempt += 1
            if attempt in (1, 5, 12):
                subprocess.run(
                    ["bash", "-c", f"fuser -k -9 {int(port)}/tcp 2>/dev/null || true; sudo -n fuser -k -9 {int(port)}/tcp 2>/dev/null || true; pkill -9 -f 'llama-server.*--port {int(port)}' 2>/dev/null || true; sudo -n pkill -9 -x llama-server 2>/dev/null || true"],
                    check=False,
                )
            time.sleep(0.4)
        finally:
            try:
                s.close()
            except Exception:
                pass
    return False


def cleanup_conflicting_controllers(stop_llama: bool = False, port: int = 1234):
    """Dam bao chi co duy nhat ubuntu_agent dieu khien MI50: chi goi sudo khi service xung dot dang bat (tranh spam journalctl moi 30s)."""
    cmd = (
        "for s in mi50-ai.service llm-model.service mi50fan.service; do "
        "  if systemctl is-active --quiet \"$s\" 2>/dev/null || [ \"$(systemctl is-enabled \"$s\" 2>/dev/null)\" = \"enabled\" ]; then "
        "    sudo -n systemctl disable --now \"$s\" 2>/dev/null || true; "
        "    sudo -n systemctl mask \"$s\" 2>/dev/null || true; "
        "  fi; "
        "done; "
        "if pgrep -x llmster >/dev/null 2>&1 || pgrep -x lm-studio >/dev/null 2>&1; then "
        "  lms unload --all 2>/dev/null || true; "
        "  lms daemon down 2>/dev/null || true; "
        "  pkill -9 -x llmster 2>/dev/null || true; "
        "  pkill -9 -x lm-studio 2>/dev/null || true; "
        "  pkill -9 -f '/\\.lmstudio/bin/' 2>/dev/null || true; "
        "fi"
    )
    if stop_llama:
        cmd += (
            f"; pkill -9 -x llama-server 2>/dev/null || true; "
            f"pkill -9 -x mi50-gateway 2>/dev/null || true; "
            f"pkill -9 -x mi50-engine 2>/dev/null || true; "
            f"fuser -k -9 {int(port)}/tcp 2>/dev/null || true; "
            "for i in $(seq 1 16); do (pgrep -x llama-server >/dev/null || pgrep -x mi50-engine >/dev/null || pgrep -x mi50-gateway >/dev/null) || break; sleep 0.4; done"
        )
    subprocess.run(["bash", "-c", cmd], check=False)
    if stop_llama:
        _wait_port_free(port, timeout_s=15.0)
        # Cho driver amdgpu giai phong het VRAM sau khi kill llama-server truoc khi do free_mib
        prev_used = None
        for idx_wait in range(12):
            cur_gpus = usable_gpus(get_gpus())
            if not cur_gpus:
                break
            max_used = max(g["vram_used_mib"] for g in cur_gpus)
            if max_used < 512:
                break
            if prev_used is not None and max_used >= prev_used and idx_wait >= 3:
                break
            prev_used = max_used
            time.sleep(0.4)


def handle_task(task: dict, stream_cb=None):
    global _USER_MANUAL_CONTROL
    ttype = task.get("type")
    payload = task.get("payload", {})
    if ttype == "command" and payload.get("type") in ("start_model", "stop_model"):
        if task.get("id") != "boot_default":
            _USER_MANUAL_CONTROL = True
        if not MODEL_LIFECYCLE_LOCK.acquire(timeout=45):
            return {"ok": False, "message": "He thong dang nap/dung 1 mo hinh khac, vui long doi vai giay roi thu lai."}
        try:
            return _handle_task_inner(task, stream_cb=stream_cb)
        finally:
            MODEL_LIFECYCLE_LOCK.release()
    return _handle_task_inner(task, stream_cb=stream_cb)


def _handle_task_inner(task: dict, stream_cb=None):
    global LOCAL_LLAMA_PORT, _CACHED_MODELS
    ttype = task.get("type")
    payload = task.get("payload", {})

    if ttype == "chat_completions":
        return _run_buffered_chat_completion(task.get("id", ""), payload, stream_cb=stream_cb)

    if ttype == "command":
        cmd = payload.get("type")
        if cmd == "stop_model":
            port = int(payload.get("port", LOCAL_LLAMA_PORT))
            cleanup_conflicting_controllers(stop_llama=True, port=port)
            svc_active = subprocess.run(["systemctl", "is-active", "--quiet", "mi50-ai.service"]).returncode == 0
            _, cur_m = get_llama_info()
            if svc_active:
                return {"ok": False, "message": "mi50-ai.service van dang chay va tu bat lai model cu (thieu NOPASSWD sudo). Hay chay DEPLOY_TO_UBUNTU.bat -> [1] hoac 'sudo systemctl mask --now mi50-ai.service' tren Ubuntu."}
            if cur_m:
                return {"ok": False, "message": f"Van con tiến trinh {cur_m} dang chay (khong tat duoc)."}
            _set_hbm2_dpm_level("auto")
            return {"ok": True, "message": "Da dung server, giai phong VRAM & ha xung HBM2 ve auto tiet kiem dien."}

        if cmd == "start_model":
            mp = payload.get("model_path", "").strip()
            port = int(payload.get("port", LOCAL_LLAMA_PORT))
            LOCAL_LLAMA_PORT = port
            if not os.path.isfile(mp):
                return {"ok": False, "message": f"Khong thay file {mp}"}

            # Tu dong gan symlink file 00002-of-00002 (bang n-gram) cho model [Collections] / Qwen4-GSQ-RCO
            req_ngram = str(payload.get("ngram_path") or "").strip()
            req_draft = str(payload.get("draft_path") or "").strip()
            req_mmproj = str(payload.get("mmproj_path") or "").strip()
            if not req_mmproj and not payload.get("disable_mmproj"):
                _mp_dir = os.path.dirname(mp)
                if _mp_dir and os.path.isdir(_mp_dir):
                    _mm_cands = sorted(
                        os.path.join(_mp_dir, _fn)
                        for _fn in os.listdir(_mp_dir)
                        if _fn.lower().startswith("mmproj")
                        and _fn.lower().endswith(".gguf")
                        and os.path.isfile(os.path.join(_mp_dir, _fn))
                        and os.path.getsize(os.path.join(_mp_dir, _fn)) >= 50 * 1024 * 1024
                    )
                    if _mm_cands:
                        req_mmproj = _mm_cands[0]
                if not req_mmproj:
                    _m_low = (os.path.basename(mp) + " " + mp).lower()
                    for _mm in get_collection_companions().get("mmprojs", []):
                        _mm_base = str(_mm.get("name") or "").lower()
                        if any(_fam in _mm_base and _fam in _m_low for _fam in ("qwen4", "qwen3.8", "qwen3.5", "qwen3", "muse", "gemma", "llama")):
                            req_mmproj = _mm["path"]
                            break
            if re.search(r"-00001-of-00002\.gguf$", mp, re.IGNORECASE):
                p2_path = re.sub(r"-00001-of-00002\.gguf$", "-00002-of-00002.gguf", mp, flags=re.IGNORECASE)
                chosen_ngram = ""
                if req_ngram:
                    ng_chk = validate_gguf_integrity(req_ngram)
                    if not ng_chk.get("ok"):
                        return {"ok": False, "message": f"File n-gram da chon bi loi/chua tai xong: {os.path.basename(req_ngram)} ({ng_chk.get('reason')}). Hay tai du file truoc khi chay!"}
                    chosen_ngram = req_ngram
                p2_chk = validate_gguf_integrity(p2_path)
                if not chosen_ngram and not p2_chk.get("ok"):
                    comps = get_collection_companions().get("ngrams", [])
                    if comps:
                        chosen_ngram = comps[0]["path"]
                if chosen_ngram:
                    try:
                        if os.path.islink(p2_path) or os.path.exists(p2_path):
                            os.unlink(p2_path)
                        os.symlink(chosen_ngram, p2_path)
                    except Exception as e:
                        return {"ok": False, "message": f"Khong the tao symlink 00002 -> {os.path.basename(chosen_ngram)}: {e}"}
                p2_chk = validate_gguf_integrity(p2_path)
                if not p2_chk.get("ok"):
                    return {"ok": False, "message": f"File dinh kem 00002 cua {os.path.basename(mp)} khong hop le/bi thieu ({p2_chk.get('reason')})! Hay tai du bang n-gram trong Kho Collection truoc khi chay."}

            try:
                compile_active_rules_for_model(os.path.basename(mp))
            except Exception:
                pass

            cleanup_conflicting_controllers(stop_llama=True, port=port)
            if subprocess.run(["systemctl", "is-active", "--quiet", "mi50-ai.service"]).returncode == 0:
                return {"ok": False, "message": "Khong the tat mi50-ai.service (thieu quyen NOPASSWD sudo), nen model cu se tu bat lai! Hay chay DEPLOY_TO_UBUNTU.bat -> [1] de khoa mi50-ai.service."}

            raw_ctx = payload.get("ctx_size")
            raw_ngl = payload.get("ngl")
            req_kv = payload.get("kv_type") or ""
            engine_mode = str(payload.get("engine_mode") or "rocm_gfx906").strip().lower()
            if engine_mode not in VALID_ENGINE_MODES:
                engine_mode = "rocm_gfx906"
            subprocess.run(["bash", "-c", f"docker rm -f {VLLM_CONTAINER_NAME} 2>/dev/null || true"], check=False)
            split_mode = str(payload.get("split_mode") or "layer").strip().lower()
            if split_mode not in VALID_SPLIT_MODES:
                split_mode = "layer"
            parallel_slots = _clamp_parallel_slots(payload.get("parallel_slots", DEFAULT_PARALLEL_SLOTS))
            try:
                cache_reuse = max(0, int(payload["cache_reuse"])) if payload.get("cache_reuse") is not None else DEFAULT_CACHE_REUSE
            except Exception:
                cache_reuse = DEFAULT_CACHE_REUSE
            if parallel_slots > 1 and payload.get("cache_reuse") is None:
                cache_reuse = max(512, cache_reuse)
            req_mode = str(payload.get("gpu_mode") or "").strip().lower()
            if req_mode in VALID_GPU_MODES and payload.get("save_gpu_mode"):
                save_gpu_policy(req_mode)
                _CACHED_MODELS = []
            eff_req_mode = req_mode if req_mode in VALID_GPU_MODES else load_gpu_policy()["gpu_mode"]
            req_ctx_int = int(raw_ctx) if raw_ctx and str(raw_ctx) not in ("0", "auto") else 0

            pcie_bw_mode = str(payload.get("pcie_bw_mode") or DEFAULT_PCIE_BW_MODE).strip().lower()
            if pcie_bw_mode not in VALID_PCIE_BW_MODES:
                pcie_bw_mode = DEFAULT_PCIE_BW_MODE
            gpus = get_gpus()
            sel_gpus, hip_vis, eff_mode = _resolve_gpu_selection(gpus, eff_req_mode, mp, req_ctx=req_ctx_int, req_kv=req_kv, use_total=False)
            def _parse_w(lk):
                m = re.search(r"x(\d+)", str(lk or "").lower())
                return int(m.group(1)) if m else 16
            widths = [_parse_w(g.get("link")) for g in (sel_gpus or gpus)] or [16]
            min_pcie_w = min(widths)
            eff_pcie_bw = pcie_bw_mode if pcie_bw_mode != "auto" else ("x4" if min_pcie_w <= 4 else ("x8" if min_pcie_w <= 8 else "x16"))
            pcie_sync = {"active": False}
            if eff_pcie_bw == "x4" and len(sel_gpus or gpus) >= 2:
                pcie_sync = ensure_pcie_x4_equalized(sel_gpus)
                pcie_sync["active"] = True
                gpus = get_gpus()
                sel_gpus, hip_vis, eff_mode = _resolve_gpu_selection(gpus, eff_req_mode, mp, req_ctx=req_ctx_int, req_kv=req_kv, use_total=False)
            want_fa = bool(payload["flash_attn"]) if payload.get("flash_attn") is not None else True
            eff_req_kv = req_kv if want_fa else "f16"
            if eff_mode == "smart" and len(sel_gpus) == 1 and want_fa and not req_kv:
                _p_try_f16 = calc_auto_vram_plan(mp, sel_gpus, req_ctx=raw_ctx or 0, req_ngl=raw_ngl or 0, req_kv="f16", use_total=False)
                if _p_try_f16["est_vram_gb"] > _p_try_f16["vram_gb"] - 0.4:
                    eff_req_kv = "q8_0"
            plan = calc_auto_vram_plan(mp, sel_gpus or gpus, req_ctx=raw_ctx or 0, req_ngl=raw_ngl or 0, req_kv=eff_req_kv, use_total=False, equal_split=(eff_mode == "equal"))
            ngl, ctx, kv, split_str = plan["ngl"], plan["ctx"], plan["kv"], plan["split_str"]
            furnace_kv_note = ""
            furnace_row_note = ""
            if engine_mode == "gfx906_furnace":
                if kv == "q4_0":
                    kv = "q8_0"
                    furnace_kv_note = "Tu nang KV q4_0 -> q8_0 (tranh loi HTTP 500 tren Furnace)"
                if split_mode == "row" and len(sel_gpus or gpus) >= 2:
                    split_mode = "layer"
                    furnace_row_note = "Tu chuyen split-mode row -> layer (Furnace khong ho tro split buffers)"
            if not want_fa:
                kv = "f16"
            num_gpus, free_vram_gb = plan["num_gpus"], plan["vram_gb"]

            if engine_mode == "hbm_v2":
                if not mp.lower().endswith(".gguf"):
                    return {"ok": False, "message": "Mode 5 (HBM2-First v2) chi ho tro file .gguf chuan Q4_0. Hay chon file Q4_0 hoac chuyen ve Mode 1 (ROCm gfx906 - Mode cu)."}
                hbm_bin, hbm_gw = _find_hbm_v2_bins()
                if not hbm_bin:
                    return {"ok": False, "message": "Chua build Mode 5 (HBM2-First v2). Hay chay tren Ubuntu: bash ~/Run_LLM_ON_MI50/13_setup_hbm_v2_engine.sh"}
                live_sel = usable_gpus(sel_gpus or gpus)
                if not live_sel:
                    return {"ok": False, "message": "Khong tim thay card MI50 khoe cho Mode 5 (HBM2-First v2). Hay chuyen sang Mode 4 (CPU + RAM)."}
                max_seq_v2 = int(req_ctx_int) if req_ctx_int > 0 else min(max(int(ctx or 4096), 2048), 8192)
                max_seq_v2 = max(512, min(max_seq_v2, 16384))
                env_v2 = os.environ.copy()
                env_v2["PATH"] = f"/opt/rocm/bin:{env_v2.get('PATH', '')}"
                env_v2["LD_LIBRARY_PATH"] = f"/opt/rocm/lib:{os.path.dirname(hbm_bin)}:{env_v2.get('LD_LIBRARY_PATH', '')}"
                env_v2["HSA_OVERRIDE_GFX_VERSION"] = "9.0.6"
                env_v2["HSA_ENABLE_SDMA"] = "0"
                sel_indices = [str(g.get("index", i)) for i, g in enumerate(live_sel[:3])]
                if len(sel_indices) >= 2 and hbm_gw:
                    gpu_list_str = ",".join(sel_indices)
                    run_cmd_v2 = [
                        hbm_gw, "-engine-bin", hbm_bin, "-model", mp,
                        "-gpus", gpu_list_str, "-max-seq", str(max_seq_v2),
                        "-listen", f"0.0.0.0:{port}",
                    ]
                    gpu_tag_v2 = f"{len(sel_indices)}x MI50 (Go Gateway GPU {gpu_list_str})"
                else:
                    one_gpu = sel_indices[0]
                    env_v2.update(_gpu_visibility_env_pairs(one_gpu))
                    run_cmd_v2 = [
                        hbm_bin, "serve", "--model", mp,
                        "--listen", f"0.0.0.0:{port}", "--max-seq", str(max_seq_v2),
                    ]
                    gpu_tag_v2 = f"GPU {one_gpu} (Single-Card Worker)"
                state_v2, rc_v2, crash_v2 = _probe_llama_start(run_cmd_v2, env_v2, port, wait_s=12.0)
                if state_v2 == "crashed":
                    hint = ""
                    low_v2 = (crash_v2 or "").lower()
                    if "expected q4_0" in low_v2:
                        hint = "\n[Goi y] File model nay KHONG phai Q4_0! Hay chon model Q4_0 hoac chuyen ve Mode 1 (ROCm gfx906 - Mode cu)."
                    return {"ok": False, "message": f"[Mode 5: HBM2-First v2] Crash (exit={rc_v2}, {gpu_tag_v2}, max_seq={max_seq_v2})!{hint}\n{get_logs(15)}"}
                verb_v2 = "Da nap xong" if state_v2 == "ready" else "Dang nap"
                return {"ok": True, "message": f"[Mode 5: HBM2-First v2] {verb_v2} {os.path.basename(mp)} len {gpu_tag_v2} | static KV f16 max_seq={max_seq_v2} | tai :{port} (Batch=1, <=190W)."}

            if engine_mode == "vllm_tp":
                if mp.lower().endswith(".gguf"):
                    return {"ok": False, "message": "Che do 2 (vLLM Tensor Parallel) KHONG ho tro tot file .gguf (vLLM chi chay on dinh voi thu muc model HuggingFace dinh dang AWQ / GPTQ / FP16 Safetensors). Voi kho file .gguf hien tai, hay chon Che do 1 (ROCm gfx906) hoac Che do 3 (Vulkan)."}
                if subprocess.run(["which", "docker"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
                    return {"ok": False, "message": "Chua cai Docker cho Che do 2 (vLLM gfx906 TP). Hay chay: bash ~/Run_LLM_ON_MI50/12_setup_3_engine_modes.sh --vllm"}
                tp_n = max(1, len(sel_gpus or gpus))
                m_dir = os.path.dirname(mp)
                m_file = os.path.basename(mp)
                grp_args = ["--group-add", "video"]
                try:
                    import grp as _grp
                    grp_args.extend(["--group-add", str(_grp.getgrnam("render").gr_gid)])
                except Exception:
                    pass
                d_cmd = [
                    "docker", "run", "-d", "--rm", "--name", VLLM_CONTAINER_NAME,
                    "--shm-size=8g",
                    "--device=/dev/kfd", "--device=/dev/dri", *grp_args,
                    "--ipc=host", "--network=host",
                    "-v", f"{m_dir}:/models:ro",
                    "-e", "HSA_OVERRIDE_GFX_VERSION=9.0.6",
                    "-e", "HSA_ENABLE_SDMA=0",
                ]
                if hip_vis:
                    _g_env = _gpu_visibility_env_pairs(hip_vis)
                    d_cmd.extend(["-e", f"ROCR_VISIBLE_DEVICES={_g_env['ROCR_VISIBLE_DEVICES']}", "-e", f"HIP_VISIBLE_DEVICES={_g_env['HIP_VISIBLE_DEVICES']}"])
                d_cmd.extend([
                    VLLM_DOCKER_IMAGE,
                    "vllm", "serve", f"/models/{m_file}",
                    "--served-model-name", m_file,
                    "--dtype", "float16",
                    "--tensor-parallel-size", str(tp_n),
                    "--max-model-len", str(min(ctx, 65536)),
                    "--gpu-memory-utilization", "0.88",
                    "--host", "0.0.0.0", "--port", str(port),
                ])
                r_dk = subprocess.run(d_cmd, capture_output=True, text=True)
                if r_dk.returncode != 0:
                    return {"ok": False, "message": f"Khong bat duoc vLLM Docker ({VLLM_DOCKER_IMAGE}): {(r_dk.stderr or r_dk.stdout)[:300]}"}
                return {"ok": True, "message": f"[Mode 2: vLLM gfx906 TP={tp_n}] Dang nap {m_file} qua Docker ({VLLM_DOCKER_IMAGE}) tai :{port} | Ctx={min(ctx, 65536)}."}

            def _find_cpu_llama_bin():
                for cand in (LLAMA_SERVER, LLAMA_SERVER_GFX906, os.path.join(HOME, "llama.cpp", "llama-server.exe"), os.path.join(HOME, "llama.cpp", "build", "bin", "llama-server")):
                    if cand and os.path.isfile(cand):
                        return cand
                return shutil.which("llama-server") or shutil.which("llama-server.exe") or ""

            is_cpu_only = (engine_mode == "cpu_only") or (not usable_gpus(gpus))
            if is_cpu_only:
                engine_bin = _find_cpu_llama_bin()
                if not engine_bin:
                    return {"ok": False, "message": "Khong tim thay llama-server (CPU/Metal) tren may! Hay cai llama.cpp (Linux/Mac: brew install llama.cpp | Windows: giai nen llama-server.exe vao %USERPROFILE%\\llama.cpp\\)."}
                engine_label = "Mode 4: CPU + RAM (Khong VGA roi)"
                ngl = 0
                sys_c = get_system_compute_info()
                cpu_threads = max(2, min(16, (sys_c.get("cpu_cores") or 4) // 2))
                if not req_ctx_int:
                    ram_free = sys_c.get("ram_free_gb") or 16.0
                    ctx = 32768 if ram_free >= 48 else (16384 if ram_free >= 24 else 8192)
            else:
                cpu_threads = 0
                engine_bin = LLAMA_SERVER if os.path.isfile(LLAMA_SERVER) else LLAMA_SERVER_GFX906
                engine_label = "Mode 1: ROCm gfx906 (Upstream llama.cpp)"
                if engine_mode == "gfx906_iacop":
                    if not os.path.isfile(LLAMA_SERVER_IACOP):
                        return {"ok": False, "message": f"Chua build Mode 2 (Fork iacopPBK gfx906) tai {LLAMA_SERVER_IACOP}. Hay mo SSH online.bat -> tich 'Build engine gfx906' (chon iacop) hoac chay: bash ~/Run_LLM_ON_MI50/scripts/upgrade_llama_cpp_gfx906.sh iacop"}
                    engine_bin = LLAMA_SERVER_IACOP
                    engine_label = "Mode 2: Fork iacopPBK gfx906 (DPP + Wave64 MMVQ)"
                elif engine_mode == "gfx906_furnace":
                    if not os.path.isfile(LLAMA_SERVER_FURNACE):
                        return {"ok": False, "message": f"Chua build Mode 3 (Fork sixvolts Furnace) tai {LLAMA_SERVER_FURNACE}. Hay mo SSH online.bat -> tich 'Build engine gfx906' (chon furnace) hoac chay: bash ~/Run_LLM_ON_MI50/scripts/upgrade_llama_cpp_gfx906.sh furnace"}
                    engine_bin = LLAMA_SERVER_FURNACE
                    engine_label = "Mode 3: Fork sixvolts Furnace (rocBLAS-free Qwen)"
                elif engine_mode == "vulkan":
                    if not os.path.isfile(LLAMA_SERVER_VULKAN):
                        return {"ok": False, "message": f"Chua build Che do Vulkan RADV tai {LLAMA_SERVER_VULKAN}. Hay chay: bash ~/Run_LLM_ON_MI50/12_setup_3_engine_modes.sh --vulkan"}
                    engine_bin = LLAMA_SERVER_VULKAN
                    engine_label = "Mode 4: Vulkan RADV"
                elif not os.path.isfile(LLAMA_SERVER) and os.path.isfile(LLAMA_SERVER_GFX906):
                    engine_bin = LLAMA_SERVER_GFX906
                    engine_label = "Mode 1: ROCm gfx906 (Fork)"

            env = os.environ.copy()
            env["PATH"] = f"/opt/rocm/bin:{env.get('PATH', '')}"
            env["LD_LIBRARY_PATH"] = f"/opt/rocm/lib:{env.get('LD_LIBRARY_PATH', '')}"
            env["HSA_OVERRIDE_GFX_VERSION"] = "9.0.6"
            env["HSA_ENABLE_SDMA"] = "0"
            env["HIP_FORCE_DEV_KERNARG"] = "1"
            env["GGML_CUDA_ENABLE_UNIFIED_MEMORY"] = "0"
            want_turbo_q2 = bool(payload["hbm_turbo_q2"]) if payload.get("hbm_turbo_q2") is not None else True
            if want_turbo_q2 and not is_cpu_only:
                env["GPU_MAX_HW_QUEUES"] = "2"
            else:
                env.pop("GPU_MAX_HW_QUEUES", None)
            want_hip_graphs = bool(payload["hip_graphs"]) if payload.get("hip_graphs") is not None else True
            if want_hip_graphs or is_cpu_only:
                env.pop("GGML_CUDA_DISABLE_GRAPHS", None)
            else:
                env["GGML_CUDA_DISABLE_GRAPHS"] = "1"
            if hip_vis:
                env.update(_gpu_visibility_env_pairs(hip_vis))
            if eff_pcie_bw == "x4" or pcie_sync.get("active"):
                env["NCCL_P2P_DISABLE"] = "1"
            else:
                env["NCCL_P2P_DISABLE"] = "0"
            sp = _parse_sampling_params(payload)
            _avail_drafts = get_collection_companions().get("drafts", [])
            _vram_headroom_gb = max(0.0, float(free_vram_gb) - float(plan.get("est_vram_gb", 0.0)))
            msv2 = resolve_maxspeed_v2_flags(
                spec_mode=payload.get("spec_mode") if payload.get("spec_mode") is not None else "auto",
                draft_path=req_draft,
                batch_preset=payload.get("batch_preset", "auto"),
                eff_pcie_bw=eff_pcie_bw,
                pcie_sync_active=bool(pcie_sync.get("active")),
                is_cpu_only=is_cpu_only,
                hip_graphs=want_hip_graphs,
                model_path=mp,
                available_drafts=_avail_drafts,
                vram_headroom_gb=_vram_headroom_gb,
            )
            b_size, ub_size = msv2["b_size"], msv2["ub_size"]
            # Safe Stable Profile: giu DPM=auto nguyen ban cua driver amdgpu (tranh xung dot SMU Vega 20)
            if not is_cpu_only:
                _set_hbm2_dpm_level("auto")
            dpm_high_ok = False
            tiered_req = _norm_tiered_cache_mode(payload.get("tiered_cache_mode") if payload.get("tiered_cache_mode") is not None else "auto")
            tiered_auto = {"mode": "off", "auto_triggered": False, "trigger_reason": "", "perf_warning": ""}
            if not is_cpu_only:
                tiered_auto = auto_resolve_tiered_cache(tiered_req, plan["model_gb"], plan["kv_gb"], free_vram_gb, num_gpus=num_gpus)
            sys_c_now = get_system_compute_info()
            tiered_plan = compute_tiered_cache_plan(
                "off" if is_cpu_only else tiered_auto["mode"],
                read_gguf_meta(mp),
                plan["model_gb"],
                plan["kv_gb"],
                free_vram_gb,
                num_gpus=num_gpus,
                cpu_cores=sys_c_now.get("cpu_cores") or 8,
            )
            if tiered_plan["enabled"] and tiered_plan["force_ngl"] is not None:
                ngl = tiered_plan["force_ngl"]
            use_no_mmap = False if tiered_plan["force_mmap"] else should_use_no_mmap(mp, is_cpu_only, ngl, plan["layers"], plan["est_vram_gb"], free_vram_gb)

            def _build_cmd(c_split, c_kv, c_ctx, c_ngl, use_fa=True, use_mmproj=True, use_spec=True, spec_override=None):
                eff_kv = c_kv if use_fa else "f16"
                b_use, ub_use = ("512", "256") if is_cpu_only else (b_size, ub_size)
                cmd_list = [
                    engine_bin, "-m", mp, "-ngl", "0" if is_cpu_only else str(c_ngl), "-c", str(c_ctx),
                    "-np", str(parallel_slots), "-b", b_use, "-ub", ub_use,
                    "-ctk", eff_kv, "-ctv", eff_kv,
                    "--temp", f"{sp['temperature']:.2f}",
                    "--top-p", f"{sp['top_p']:.2f}",
                    "--top-k", str(sp["top_k"]),
                ]
                if use_no_mmap and c_ngl >= plan["layers"] and _bin_supports_flag(engine_bin, "--no-mmap", env):
                    cmd_list.append("--no-mmap")
                if is_cpu_only and cpu_threads > 0:
                    cmd_list.extend(["-t", str(cpu_threads)])
                elif tiered_plan["enabled"]:
                    t_flags = tiered_plan["cli_flags"]
                    i_tf = 0
                    while i_tf < len(t_flags):
                        flg = t_flags[i_tf]
                        has_val = (i_tf + 1 < len(t_flags)) and (not str(t_flags[i_tf + 1]).startswith("-"))
                        if flg in ("-t",) or _bin_supports_flag(engine_bin, flg, env):
                            cmd_list.append(flg)
                            if has_val:
                                cmd_list.append(str(t_flags[i_tf + 1]))
                        i_tf += 2 if has_val else 1
                cmd_list.extend(["-fa", "on" if use_fa else "off"])
                if cache_reuse > 0:
                    cmd_list.extend(["--cache-reuse", str(cache_reuse)])
                if _bin_supports_flag(engine_bin, "--reasoning-effort", env):
                    cmd_list.extend(["--reasoning-effort", sp["reasoning_effort"]])
                if _bin_supports_flag(engine_bin, "--chat-template-kwargs", env):
                    cmd_list.extend(["--chat-template-kwargs", json.dumps({"reasoning_effort": sp["reasoning_effort"]})])
                if not is_cpu_only:
                    cmd_list.extend(get_split_args(sel_gpus or gpus, c_split, split_mode=split_mode))
                if use_spec and msv2["spec_mode"] != "off":
                    eff_use_draft = (spec_override is None) and msv2["use_draft"] and bool(msv2["draft_path"])
                    eff_spec_arg = "ngram-mod" if spec_override == "ngram_mod" else msv2["spec_type_arg"]
                    if "draft-mtp" in (eff_spec_arg or "") and not _bin_supports_flag(engine_bin, "draft-mtp", env):
                        eff_spec_arg = "ngram-mod"
                    if eff_use_draft and _bin_supports_flag(engine_bin, "--model-draft", env):
                        cmd_list.extend(["--model-draft", msv2["draft_path"]])
                        if not is_cpu_only and _bin_supports_flag(engine_bin, "-ngld", env):
                            cmd_list.extend(["-ngld", "99"])
                        if _bin_supports_flag(engine_bin, "--spec-draft-n-max", env):
                            cmd_list.extend(["--spec-draft-n-max", str(msv2.get("draft_max", 16))])
                        if _bin_supports_flag(engine_bin, "--spec-draft-n-min", env):
                            cmd_list.extend(["--spec-draft-n-min", str(msv2.get("draft_min", 1))])
                        if msv2.get("draft_p_min") and _bin_supports_flag(engine_bin, "--spec-draft-p-min", env):
                            cmd_list.extend(["--spec-draft-p-min", str(msv2["draft_p_min"])])
                    elif "draft-mtp" in (eff_spec_arg or "") and _bin_supports_flag(engine_bin, "--spec-draft-n-max", env):
                        cmd_list.extend(["--spec-draft-n-max", str(msv2.get("draft_max", 3))])
                    if eff_spec_arg and _bin_supports_flag(engine_bin, "--spec-type", env):
                        cmd_list.extend(["--spec-type", eff_spec_arg])
                    if "ngram-mod" in (eff_spec_arg or ""):
                        if _bin_supports_flag(engine_bin, "--spec-ngram-mod-n-max", env):
                            cmd_list.extend(["--spec-ngram-mod-n-max", str(msv2.get("ngram_size_m") or 48)])
                        if _bin_supports_flag(engine_bin, "--spec-ngram-mod-n-min", env):
                            cmd_list.extend(["--spec-ngram-mod-n-min", "2"])
                        if _bin_supports_flag(engine_bin, "--spec-ngram-mod-n-match", env):
                            cmd_list.extend(["--spec-ngram-mod-n-match", "24"])
                    elif "ngram-simple" in (eff_spec_arg or ""):
                        if _bin_supports_flag(engine_bin, "--spec-ngram-simple-size-n", env):
                            cmd_list.extend(["--spec-ngram-simple-size-n", str(msv2.get("ngram_size_n") or 12)])
                        if _bin_supports_flag(engine_bin, "--spec-ngram-simple-size-m", env):
                            cmd_list.extend(["--spec-ngram-simple-size-m", str(msv2.get("ngram_size_m") or 48)])
                if use_mmproj and req_mmproj and os.path.isfile(req_mmproj):
                    cmd_list.extend(["--mmproj", req_mmproj])
                    if _bin_supports_flag(engine_bin, "--image-max-tokens", env):
                        cmd_list.extend(["--image-max-tokens", "4096"])
                cmd_list.extend(["--host", "0.0.0.0", "--port", str(port)])
                return cmd_list

            _wait_port_free(port, timeout_s=10.0)
            state, rc, crash_log = _probe_llama_start(_build_cmd(split_str, kv, ctx, ngl, want_fa), env, port, wait_s=11.0)
            retry_note = ""
            if furnace_kv_note:
                retry_note += f" | {furnace_kv_note}"
            if furnace_row_note:
                retry_note += f" | {furnace_row_note}"
            if state == "crashed" and split_mode == "row" and "does not support split buffers" in (crash_log or "").lower():
                split_mode = "layer"
                cleanup_conflicting_controllers(stop_llama=True, port=port)
                _wait_port_free(port, timeout_s=10.0)
                state, rc, crash_log = _probe_llama_start(_build_cmd(split_str, kv, ctx, ngl, want_fa), env, port, wait_s=11.0)
                retry_note += " | Tu ha split-mode row -> layer (device khong ho tro split buffers)"
            if state == "crashed" and msv2["use_draft"] and any(k in (crash_log or "").lower() for k in ("spec", "draft", "ngram", "incompatible", "vocab", "invalid argument")):
                cleanup_conflicting_controllers(stop_llama=True, port=port)
                state, rc, crash_log = _probe_llama_start(_build_cmd(split_str, kv, ctx, ngl, want_fa, spec_override="ngram_mod"), env, port, wait_s=11.0)
                retry_note = " | Tu ha Speculative ve ngram-mod (0 VRAM) do Draft khong tuong thich"
            if state == "crashed" and msv2["spec_mode"] != "off" and any(k in (crash_log or "").lower() for k in ("spec", "draft", "ngram", "incompatible", "invalid argument")):
                cleanup_conflicting_controllers(stop_llama=True, port=port)
                state, rc, crash_log = _probe_llama_start(_build_cmd(split_str, kv, ctx, ngl, want_fa, use_spec=False), env, port, wait_s=11.0)
                retry_note = f" | Tu bo qua Speculative ({msv2['spec_mode']}) do model/engine chua tuong thich"
            if state == "crashed" and req_mmproj and ("unknown projector type" in (crash_log or "").lower() or "failed to load multimodal model" in (crash_log or "").lower()):
                cleanup_conflicting_controllers(stop_llama=True, port=port)
                state, rc, crash_log = _probe_llama_start(_build_cmd(split_str, kv, ctx, ngl, want_fa, use_mmproj=False), env, port, wait_s=11.0)
                retry_note = " | Tu bo qua mmproj (ban llama.cpp hien tai chua ho tro projector vision nay - hay nang cap Upstream)"
            if state == "crashed" and "couldn't bind http server socket" in (crash_log or "").lower():
                cleanup_conflicting_controllers(stop_llama=True, port=port)
                _wait_port_free(port, timeout_s=15.0)
                state, rc, crash_log = _probe_llama_start(_build_cmd(split_str, kv, ctx, ngl, want_fa), env, port, wait_s=11.0)
                retry_note = " | Tu giai phong cong & thu lai"
            if state == "crashed" and engine_bin in (LLAMA_SERVER_GFX906, LLAMA_SERVER_IACOP, LLAMA_SERVER_FURNACE) and os.path.isfile(LLAMA_SERVER):
                low_fk = (crash_log or "").lower()
                if ("unknown model architecture" in low_fk) or ("failed to load model" in low_fk) or ("unsupported" in low_fk):
                    engine_bin = LLAMA_SERVER
                    engine_label = "Mode 1: ROCm gfx906 (Upstream llama.cpp)"
                    cleanup_conflicting_controllers(stop_llama=True, port=port)
                    state, rc, crash_log = _probe_llama_start(_build_cmd(split_str, kv, ctx, ngl, want_fa), env, port, wait_s=11.0)
                    retry_note = " | Tu dong Fallback ve Mode 1 Upstream (ho tro kien truc model moi)"
            if state == "crashed":
                low_log = (crash_log or "").lower()
                is_oom = ("out of memory" in low_log) or ("cudamalloc failed" in low_log) or ("failed to allocate" in low_log)
                is_ctx_err = ("failed to create_context" in low_log) or ("failed to create context" in low_log)
                is_mem_fault = ("memory access fault" in low_log) or ("page not present" in low_log)
                loop_split = _split_str_for_gpus(sel_gpus or gpus, is_loop=True)
                retries = []
                if is_mem_fault:
                    retries.append((split_str, "f16", min(ctx, 65536), ngl, False, "chong PageFault (tat FA + KV f16)"))
                if is_oom and num_gpus >= 2 and split_str != loop_split:
                    retries.append((loop_split, kv, ctx, ngl, True, f"doi split {loop_split}"))
                if (is_oom or is_ctx_err) and kv != "q4_0":
                    retries.append((loop_split if num_gpus >= 2 else split_str, "q4_0", ctx, ngl, True, "ha KV q4_0"))
                if is_oom and num_gpus == 1 and plan["model_gb"] > max(1.0, free_vram_gb * 0.72):
                    dec_ngl = max(1, min(plan["layers"], ngl) - 6)
                    retries.append((split_str, "q4_0", ctx, dec_ngl, True, f"giam -ngl {dec_ngl}"))
                if is_ctx_err and not is_oom:
                    retries.append((split_str, "f16", ctx, ngl, False, "KV f16 + tat FA"))
                if is_oom and ctx > 16384:
                    smaller_ctx = next((c for c in [131072, 98304, 65536, 49152, 32768, 16384] if c < ctx), 16384)
                    retries.append((loop_split if num_gpus >= 2 else split_str, "q4_0", smaller_ctx, ngl, True, f"giam ctx {smaller_ctx} + q4_0"))
                for r_split, r_kv, r_ctx, r_ngl, r_fa, r_tag in retries[:2]:
                    cleanup_conflicting_controllers(stop_llama=True, port=port)
                    state, rc, crash_log = _probe_llama_start(_build_cmd(r_split, r_kv, r_ctx, r_ngl, r_fa), env, port, wait_s=11.0)
                    if state != "crashed":
                        split_str, kv, ctx, ngl = r_split, r_kv, r_ctx, r_ngl
                        retry_note = f" | Auto-Retry: {r_tag}"
                        break

            if state == "crashed":
                return {"ok": False, "message": f"Model {os.path.basename(mp)} bi crash (exit={rc}, GPU={hip_vis or 'all'}, {num_gpus}x MI50, -ngl {ngl} -c {ctx} -ctk {kv} --tensor-split {split_str})!\n{get_logs(15)}"}
            if not is_cpu_only:
                _boot_log_low = (get_logs(20) or "").lower()
                if "no rocm-capable device" in _boot_log_low or "no usable gpu found" in _boot_log_low:
                    return {"ok": False, "message": f"[LOI] llama-server khong nhan duoc GPU MI50 (dang roi ve CPU ~10 tok/s, GPU={hip_vis or 'all'})!\n{get_logs(12)}"}
            _, running_m = get_llama_info()
            if running_m and running_m != os.path.basename(mp):
                return {"ok": False, "message": f"Model dang chay la {running_m}, khong phai {os.path.basename(mp)}!\n{get_logs(10)}"}
            verb = "Da nap xong" if state == "ready" else "Dang nap"
            gpu_tag = f"GPU {hip_vis}" if hip_vis else f"{num_gpus}x MI50"
            sync_note = f" | PCIe x4 Sync (x{pcie_sync['min_width']} -> da ha card khac ve thap nhat)" if pcie_sync.get("active") else ""
            _set_infer_concurrency(parallel_slots)
            opt_notes = []
            if parallel_slots > 1:
                opt_notes.append(f"{parallel_slots} Agent song song (~{max(1, (ctx // parallel_slots) // 1024)}K/Agent)")
            if cache_reuse > 0:
                opt_notes.append(f"cache-reuse {cache_reuse}")
            if num_gpus >= 2 and split_mode == "row":
                opt_notes.append("split-mode row")
            elif num_gpus >= 2 and env.get("NCCL_P2P_DISABLE") == "0":
                opt_notes.append("mode-mi50 (layer+P2P)")
            if dpm_high_ok:
                opt_notes.append("HBM2 DPM=high (<=190W)")
            if want_turbo_q2 and not is_cpu_only:
                opt_notes.append("HBM2 Turbo Queue=2")
            if want_hip_graphs and not is_cpu_only:
                opt_notes.append("HIP Graphs ON")
            elif not is_cpu_only:
                opt_notes.append("HIP Graphs OFF")
            opt_notes.append(f"Batch {b_size}/{ub_size}")
            if tiered_plan["enabled"]:
                opt_notes.append(tiered_plan["strategy"])
                if tiered_auto.get("perf_warning"):
                    opt_notes.append(f"[CANH BAO HIEU NANG] {tiered_auto['perf_warning']}")
            if use_no_mmap and ngl >= plan["layers"] and _bin_supports_flag(engine_bin, "--no-mmap", env):
                opt_notes.append("no-mmap")
            if msv2["spec_mode"] != "off":
                dr_lb = f" ({os.path.basename(msv2['draft_path'])})" if msv2["draft_path"] else ""
                opt_notes.append(f"Spec: {msv2['spec_type_arg'] or msv2['spec_mode']}{dr_lb}")
            if req_mmproj and os.path.isfile(req_mmproj):
                opt_notes.append(f"Vision ({os.path.basename(req_mmproj)})")
            opt_tag = f" | {' + '.join(opt_notes)}" if opt_notes else ""
            return {"ok": True, "message": f"[{engine_label}] {verb} {os.path.basename(mp)} len {gpu_tag} ({num_gpus}x MI50, du kien dung {plan['est_vram_gb']:.1f}/{free_vram_gb:.1f} GB VRAM | KV {plan['kv_gb']:.1f} GB | split {split_str}) | -ngl {ngl} -c {ctx} -ctk {kv}{opt_tag}{sync_note}{retry_note}"}

        if cmd == "record_benchmark":
            items = record_model_benchmark(payload)
            return {"ok": True, "benchmarks": items, "md_path": BENCHMARKS_MD, "message": f"Da luu ket qua test ({payload.get('model_name')}: {payload.get('gen_tps')} tok/s) vao {BENCHMARKS_MD}."}

        if cmd == "clear_benchmarks":
            try:
                if os.path.isfile(BENCHMARKS_JSON):
                    os.remove(BENCHMARKS_JSON)
                _write_benchmarks_md([])
            except Exception:
                pass
            return {"ok": True, "benchmarks": [], "message": "Da xoa lich su bao cao toc do model."}

        if cmd == "check_p2p":
            info = get_p2p_topology_info(force=True)
            script_p = os.path.join(HOME, "Run_LLM_ON_MI50", "scripts", "check_mi50_p2p.sh")
            report = info.get("summary", "")
            if os.path.isfile(script_p):
                try:
                    report = subprocess.check_output(["bash", script_p], stderr=subprocess.STDOUT, text=True, timeout=20)
                except Exception as e:
                    report = f"{report}\n[LOI chay check_mi50_p2p.sh]: {e}"
            return {"ok": True, "p2p_topo": info, "report": report, "message": info.get("summary", "Da kiem tra P2P.")}

        if cmd == "set_gpu_mode":
            saved_p = save_gpu_policy(payload.get("gpu_mode", "gpu1"))
            _CACHED_MODELS = []
            cur_def = load_default_model_cfg()
            if os.path.exists(DEFAULT_MODEL_FILE):
                save_default_model_cfg({**cur_def, "gpu_mode": saved_p["gpu_mode"]})
            return {"ok": True, "gpu_mode": saved_p["gpu_mode"], "message": f"Da cap nhat che do GPU: {saved_p['gpu_mode']} (neu muon ap dung cho model dang chay, hay bam Chay Model nay)."}

        if cmd == "set_default_model":
            mp = payload.get("model_path", "").strip()
            want_en = bool(payload.get("enabled", True))
            try:
                delay_s = max(0, min(600, int(payload.get("boot_delay_sec", 30) if payload.get("boot_delay_sec") is not None else 30)))
            except Exception:
                delay_s = 30
            if want_en and (not mp or not os.path.isfile(mp)):
                return {"ok": False, "message": f"Khong thay file model {mp}"}
            cur_def = load_default_model_cfg()
            eng_m = str(payload.get("engine_mode") or cur_def.get("engine_mode") or "rocm_gfx906").strip().lower()
            if eng_m not in VALID_ENGINE_MODES:
                eng_m = "rocm_gfx906"
            saved = save_default_model_cfg({
                "enabled": want_en,
                "model_path": mp or cur_def.get("model_path", ""),
                "ctx_size": payload.get("ctx_size", cur_def.get("ctx_size", 0)),
                "kv_type": payload.get("kv_type", cur_def.get("kv_type", "")),
                "ngl": payload.get("ngl", cur_def.get("ngl", 0)),
                "port": payload.get("port", LOCAL_LLAMA_PORT),
                "gpu_mode": payload.get("gpu_mode") or load_gpu_policy()["gpu_mode"],
                "split_mode": payload.get("split_mode", "layer"),
                "parallel_slots": _clamp_parallel_slots(payload.get("parallel_slots", DEFAULT_PARALLEL_SLOTS)),
                "cache_reuse": payload.get("cache_reuse", DEFAULT_CACHE_REUSE),
                "flash_attn": payload.get("flash_attn", True),
                "hbm_turbo_q2": payload.get("hbm_turbo_q2", True),
                "hip_graphs": payload.get("hip_graphs", True),
                "disable_mmproj": bool(payload.get("disable_mmproj", False)),
                "spec_mode": _norm_spec_mode(payload.get("spec_mode") if payload.get("spec_mode") is not None else "auto", default="auto"),
                "draft_path": str(payload.get("draft_path", "") or "").strip(),
                "batch_preset": _norm_batch_preset(payload.get("batch_preset", "auto")),
                "tiered_cache_mode": _norm_tiered_cache_mode(payload.get("tiered_cache_mode") if payload.get("tiered_cache_mode") is not None else "auto"),
                "engine_mode": eng_m,
                "boot_delay_sec": delay_s,
                "pcie_bw_mode": str(payload.get("pcie_bw_mode") or cur_def.get("pcie_bw_mode") or DEFAULT_PCIE_BW_MODE).strip().lower(),
            })
            if not want_en:
                return {"ok": True, "default_model": saved, "message": f"Da TAT tu dong nap mo hinh mac dinh khi mo may (giu thoi gian cho: {delay_s}s)."}
            return {"ok": True, "default_model": saved, "message": f"Da BAT mac dinh '{saved['model_name']}' (Cho {delay_s}s sau khi nhan card | Mode: {eng_m} | Ctx: {saved['ctx_size'] or 'Auto'} | Vision: {'TAT' if saved.get('disable_mmproj') else 'BAT'})!"}

        if cmd == "clear_default_model":
            cur_def = load_default_model_cfg()
            saved = save_default_model_cfg({**cur_def, "enabled": False})
            return {"ok": True, "default_model": saved, "message": "Da tat tu dong chay mo hinh mac dinh khi mo may."}

        if cmd == "test_speed":
            port = int(payload.get("port", LOCAL_LLAMA_PORT))
            body = json.dumps({
                "model": "local-model",
                "messages": [{"role": "user", "content": "Xin chao, tra loi ngan gon 1 cau."}],
                "max_tokens": 128,
            }).encode("utf-8")
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions", data=body, headers={"Content-Type": "application/json"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    res = json.loads(r.read().decode("utf-8"))
                    t = res.get("timings", {})
                    return {"ok": True, "message": f"Thanh cong! Prompt: {t.get('prompt_per_second', 0):.1f} tok/s | Sinh chu: {t.get('predicted_per_second', 0):.1f} tok/s"}
            except Exception as e:
                return {"ok": False, "message": f"Loi test API: {e}"}

        if cmd == "add_model_dir":
            p = os.path.abspath(os.path.expanduser(str(payload.get("path", "") or "").strip()))
            if not p or not os.path.isdir(p):
                return {"ok": False, "message": f"Thu muc khong ton tai: {p}"}
            dirs = save_model_dirs(load_model_dirs() + [p])
            _CACHED_MODELS = []
            return {"ok": True, "dirs": dirs, "message": f"Da them thu muc quet: {p}"}

        if cmd == "remove_model_dir":
            p = os.path.abspath(os.path.expanduser(str(payload.get("path", "") or "").strip()))
            dirs = save_model_dirs([d for d in load_model_dirs() if os.path.abspath(d) != p])
            _CACHED_MODELS = []
            return {"ok": True, "dirs": dirs, "message": f"Da bo thu muc quet: {p}"}

        if cmd == "delete_model":
            mp_del = str(payload.get("model_path", "") or "").strip()
            res_del = safe_delete_model(mp_del, load_model_dirs(), int(payload.get("click_count", 0) or 0), str(payload.get("confirm_text", "") or ""))
            if res_del.get("ok"):
                _CACHED_MODELS = []
            return res_del

        if cmd == "set_network":
            return apply_network_config(
                mode=str(payload.get("mode", "dhcp")),
                ip_cidr=str(payload.get("cidr", "")),
                gateway=str(payload.get("gateway", "")),
                dns=str(payload.get("dns", "8.8.8.8,1.1.1.1")),
                iface=str(payload.get("iface", "")),
            )

        if cmd == "set_cloudflare":
            return apply_cloudflare_config(
                action=str(payload.get("action", "setup")),
                cmd_or_token=str(payload.get("cmd_or_token", "")),
                public_domain=str(payload.get("domain", "")),
                click_count=int(payload.get("click_count", 0) or 0),
                confirm_text=str(payload.get("confirm_text", "") or ""),
                run_mode=str(payload.get("run_mode", "service") or "service"),
            )

        if cmd == "system_power":
            return apply_system_power(
                action=str(payload.get("action", "")),
                click_count=int(payload.get("click_count", 0) or 0),
                confirm_text=str(payload.get("confirm_text", "") or ""),
            )

        if cmd == "download_model":
            url = str(payload.get("url", "") or "").strip()
            custom_fn = str(payload.get("filename", "") or "").strip()
            hf_tok = str(payload.get("hf_token", "") or "").strip()
            confirm_txt = str(payload.get("confirm", "") or "").strip()
            sched_date = str(payload.get("sched_date", "") or "").strip()
            sched_time = str(payload.get("sched_time", "") or "").strip()
            bundle_comp = bool(payload.get("bundle_companions", True))
            if confirm_txt.lower() != "yes":
                return {"ok": False, "message": "Bat buoc nhap xac nhan 'yes' truoc khi tai model!"}
            if not url:
                return {"ok": False, "message": "Link tai model dang trong."}
            dirs = load_model_dirs()
            base_dir = dirs[0] if dirs else os.path.join(HOME, "models")
            target_dir = str(payload.get("target_dir") or "").strip() or base_dir
            repo_id, hf_rfn = extract_hf_repo_from_url(url)
            auto_req_files = []
            opt_hints = []
            if bundle_comp and repo_id and hf_rfn:
                try:
                    bundle = inspect_hf_repo_bundle(repo_id)
                    v_match = next(
                        (v for v in (bundle.get("variants") or [])
                         if v.get("rfilename", "").lower() == hf_rfn.lower()
                         or v.get("basename", "").lower() == os.path.basename(hf_rfn).lower()),
                        None,
                    )
                    if v_match:
                        if v_match.get("split_shards") or v_match.get("needs_ngram"):
                            repo_folder = re.sub(r"[^a-zA-Z0-9._-]+", "_", repo_id.split("/")[-1]).strip("_") or "HF_Model"
                            if not payload.get("target_dir"):
                                target_dir = os.path.join(base_dir, repo_folder)
                        for sh in (v_match.get("split_shards") or []):
                            auto_req_files.append({"url": sh["url"], "filename": sh["basename"], "size_gb": sh.get("size_gb", 0), "post_symlinks": []})
                        if v_match.get("needs_ngram") and (bundle.get("ngram_files") or []):
                            ng_list = bundle["ngram_files"]
                            ng_pick = next((x for x in ng_list if "bf16" in x["basename"].lower()), ng_list[0])
                            auto_req_files.append({
                                "url": ng_pick["url"],
                                "filename": ng_pick["basename"],
                                "size_gb": ng_pick.get("size_gb", 0),
                                "post_symlinks": [v_match["ngram_symlink_name"]] if v_match.get("ngram_symlink_name") else [],
                            })
                        for dr in (bundle.get("draft_files") or []):
                            opt_hints.append(f"Draft/DFlash: {dr['basename']} ({dr.get('size_gb', 0)} GB)")
                        for mm in (bundle.get("optional_files") or []):
                            opt_hints.append(f"Vision: {mm['basename']} ({mm.get('size_gb', 0)} GB)")
                except Exception:
                    pass
            try:
                it = add_download_schedule(url, target_dir, custom_fn, hf_tok, sched_date, sched_time, confirm_txt)
                added_comp = []
                for cf in auto_req_files:
                    cf_path = os.path.join(target_dir, cf["filename"])
                    if os.path.isfile(cf_path) and validate_gguf_integrity(cf_path).get("ok"):
                        for sym_name in (cf.get("post_symlinks") or []):
                            sym_path = os.path.join(target_dir, sym_name)
                            if not os.path.exists(sym_path):
                                try:
                                    os.symlink(cf_path, sym_path)
                                except Exception:
                                    pass
                        continue
                    cit = add_download_schedule(cf["url"], target_dir, cf["filename"], hf_tok, sched_date, sched_time, confirm_txt, post_symlinks=cf.get("post_symlinks") or [])
                    added_comp.append(f"{cit['filename']} ({cf.get('size_gb', 0)} GB)")
            except Exception as e:
                return {"ok": False, "message": str(e)}
            notes = []
            if added_comp:
                notes.append(f"DA TU DONG KEM THEO {len(added_comp)} file bat buoc: {', '.join(added_comp)}")
            elif re.search(r"-00001-of-\d{5}\.gguf$", it["filename"], re.IGNORECASE) and not bundle_comp:
                notes.append("CANH BAO: Ban da tat tu tai file kem theo — nho tai du shard 00002 / bang n-gram!")
            if opt_hints:
                notes.append(f"File tuy chon co san trong repo (dung tab Kho Collections neu muon tai kem): {'; '.join(opt_hints[:3])}")
            note_txt = (" | " + " | ".join(notes)) if notes else ""
            if it.get("scheduled_at"):
                return {"ok": True, "message": f"Da luu lich tai '{it['filename']}' luc {it['scheduled_at']} vao ~/.mi50_download_schedule.json (tu noi tiep neu mat dien)!{note_txt}"}
            return {"ok": True, "message": f"Da them '{it['filename']}' vao hang doi tai ngay (luu ~/.mi50_download_schedule.json, tu noi tiep neu mat dien)...{note_txt}"}

        if cmd == "download_schedule_action":
            return update_download_schedule_action(
                item_id=str(payload.get("id", "") or ""),
                action=str(payload.get("action", "") or ""),
                sched_date=str(payload.get("sched_date", "") or ""),
                sched_time=str(payload.get("sched_time", "") or ""),
            )

        if cmd == "hf_source_add":
            try:
                return add_hf_source(str(payload.get("url", "") or ""), str(payload.get("name", "") or ""))
            except Exception as e:
                return {"ok": False, "message": str(e)}

        if cmd == "hf_source_remove":
            return remove_hf_source(str(payload.get("id", "") or ""))

        if cmd == "hf_source_repos":
            try:
                return fetch_hf_source_repos(str(payload.get("url", "") or ""))
            except Exception as e:
                return {"ok": False, "message": f"Loi quet HuggingFace: {e}"}

        if cmd == "hf_repo_inspect":
            try:
                return inspect_hf_repo_bundle(str(payload.get("repo_id", "") or ""))
            except Exception as e:
                return {"ok": False, "message": f"Loi doc danh sach file repo: {e}"}

        if cmd == "rules_save_doc":
            try:
                res_r = save_md_doc(str(payload.get("kind", "rule")), str(payload.get("name", "")), str(payload.get("content", "")))
                _, cur_m = get_llama_info()
                compile_active_rules_for_model(cur_m)
                return res_r
            except Exception as e:
                return {"ok": False, "message": str(e)}

        if cmd == "rules_delete_doc":
            try:
                res_r = delete_md_doc(str(payload.get("kind", "rule")), str(payload.get("name", "")))
                _, cur_m = get_llama_info()
                compile_active_rules_for_model(cur_m)
                return res_r
            except Exception as e:
                return {"ok": False, "message": str(e)}

        if cmd == "rules_map_save":
            try:
                res_r = upsert_model_rule_mapping(
                    str(payload.get("model", "*")),
                    bool(payload.get("enabled", True)),
                    str(payload.get("rule", "")),
                    payload.get("skills") or [],
                )
                _, cur_m = get_llama_info()
                cinfo = compile_active_rules_for_model(cur_m)
                res_r["compiled"] = cinfo
                return res_r
            except Exception as e:
                return {"ok": False, "message": str(e)}

        if cmd == "rules_map_delete":
            try:
                res_r = delete_model_rule_mapping(str(payload.get("model", "")))
                _, cur_m = get_llama_info()
                compile_active_rules_for_model(cur_m)
                return res_r
            except Exception as e:
                return {"ok": False, "message": str(e)}

        if cmd == "rules_harness2_ab_run":
            from concurrent.futures import ThreadPoolExecutor
            task_prompt = str(payload.get("task_prompt", "") or "").strip()
            if not task_prompt:
                return {"ok": False, "message": "Hay nhap Bai toan thu nghiem (Task Prompt) truoc khi chay A/B Test!"}
            model_key = str(payload.get("model", "*") or "*").strip() or "*"
            base_rule_name = str(payload.get("base_rule", "") or "").strip()
            exp_kws = [x.strip() for x in str(payload.get("expected_keywords", "") or "").split(",") if x.strip()]
            forb_kws = [x.strip() for x in str(payload.get("forbidden_keywords", "") or "").split(",") if x.strip()]
            req_code = bool(payload.get("require_code_block", False))
            max_tok = max(128, min(1024, int(payload.get("max_tokens", 512) or 512)))

            st_ll, cur_m = get_llama_info()
            if st_ll != "ready":
                return {"ok": False, "message": f"Server MI50 chua san sang (trang thai: {st_ll}). Hay Start 1 model truoc khi chay A/B Test!"}

            rs_now = list_rules_and_skills(active_model=cur_m)
            base_txt = ""
            if base_rule_name:
                doc = next((x for x in rs_now.get("rules", []) if x.get("name") == base_rule_name), None)
                if doc:
                    base_txt = doc.get("content", "")
            variants = propose_rule_variants(base_txt, task_prompt, lessons=rs_now.get("lessons", []), require_code_block=req_code)

            def _probe_one(v):
                t0 = time.time()
                body = json.dumps({
                    "model": cur_m or "local-model",
                    "messages": [
                        {"role": "system", "content": v["rule_text"]},
                        {"role": "user", "content": task_prompt},
                    ],
                    "max_tokens": max_tok,
                    "temperature": 0.4,
                    "stream": False,
                }).encode("utf-8")
                try:
                    req = urllib.request.Request(f"http://127.0.0.1:{LOCAL_LLAMA_PORT}/v1/chat/completions", data=body, headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=180) as r:
                        d = json.loads(r.read().decode("utf-8"))
                    ans = ""
                    ch = (d.get("choices") or [{}])[0].get("message") or {}
                    ans = str(ch.get("content") or "")
                    tm = d.get("timings") or {}
                    tps = round(float(tm.get("predicted_per_second", 0.0) or 0.0), 1)
                    ev = evaluate_probe_response(ans, exp_kws, forb_kws, require_code_block=req_code)
                    return {
                        "id": v["id"], "label": v["label"], "score": ev["score"], "passed": ev["passed"],
                        "breakdown": ev["breakdown"], "gen_tps": tps, "sec": round(time.time() - t0, 1),
                        "answer_preview": ans[:420], "rule_text": v["rule_text"], "lesson_hint": v["lesson_hint"],
                    }
                except Exception as e:
                    return {
                        "id": v["id"], "label": v["label"], "score": 0, "passed": False,
                        "breakdown": f"Loi probe: {e}", "gen_tps": 0.0, "sec": round(time.time() - t0, 1),
                        "answer_preview": "", "rule_text": v["rule_text"], "lesson_hint": v["lesson_hint"],
                    }

            workers = max(1, min(3, _ACTIVE_PARALLEL_SLOTS))
            with ThreadPoolExecutor(max_workers=workers) as ex:
                probe_res = list(ex.map(_probe_one, variants))
            base_score = probe_res[0]["score"] if probe_res else 0
            winner = max(probe_res, key=lambda x: (x["score"], x["gen_tps"]))
            delta = int(winner["score"] - base_score)
            return {
                "ok": True,
                "active_model": cur_m,
                "target_model": model_key,
                "parallel_workers": workers,
                "results": probe_res,
                "winner": winner,
                "score_delta": delta,
                "message": f"Hoan tat Probe 3 bien the ({workers} luong song song): Thang = {winner['label']} ({winner['score']}/100, {delta:+d}d so voi A).",
            }

        if cmd == "rules_harness2_apply_winner":
            try:
                model_key = str(payload.get("model", "*") or "*").strip() or "*"
                rule_name = str(payload.get("rule_name", "harness2_evolved.md") or "harness2_evolved.md").strip()
                rule_text = str(payload.get("rule_text", "") or "").strip()
                win_label = str(payload.get("winning_variant", "Composed") or "Composed").strip()
                delta = int(payload.get("score_delta", 0) or 0)
                lesson_txt = str(payload.get("lesson", "") or "").strip()
                if not rule_text:
                    return {"ok": False, "message": "Khong co noi dung Rule thang cuoc de luu!"}
                sv = save_md_doc("rule", rule_name, rule_text)
                cur_map = next((r for r in list_rules_and_skills().get("model_map", []) if r.get("model") == model_key), None)
                keep_skills = (cur_map.get("skills") or []) if cur_map else []
                upsert_model_rule_mapping(model_key, True, sv["name"], keep_skills)
                if lesson_txt:
                    save_harness2_lesson(model_key, win_label, delta, lesson_txt)
                _, cur_m = get_llama_info()
                compile_active_rules_for_model(cur_m)
                return {"ok": True, "rule_name": sv["name"], "message": f"Da luu & ap dung '{sv['name']}' cho '{model_key}' + ghi bai hoc vao HARNESS2_LESSONS.md!"}
            except Exception as e:
                return {"ok": False, "message": str(e)}

        if cmd == "rules_harness2_clear_lessons":
            try:
                r_cl = clear_harness2_lessons()
                _, cur_m = get_llama_info()
                compile_active_rules_for_model(cur_m)
                return r_cl
            except Exception as e:
                return {"ok": False, "message": str(e)}

        if cmd == "codemode_set_config":
            mode = str(payload.get("mode") or "auto").strip().lower()
            if mode not in ("auto", "opt_in", "off"):
                mode = "auto"
            strategy = str(payload.get("strategy") or "auto").strip().lower()
            if strategy not in ("auto", "two_step", "direct_sdk", "direct_return"):
                strategy = "auto"
            effort = str(payload.get("reasoning_effort") or "low").strip().lower()
            if effort not in ("low", "high", "xhigh"):
                effort = "low"
            enabled = bool(payload.get("enabled", mode != "off")) and mode != "off"
            cfg_p = os.path.join(HOME, ".mi50_codemode_config.json")
            try:
                open(cfg_p, "w", encoding="utf-8").write(json.dumps({"enabled": enabled, "mode": mode, "strategy": strategy, "reasoning_effort": effort}, indent=2))
            except Exception as e:
                return {"ok": False, "message": f"Khong luu duoc cau hinh Code Mode: {e}"}
            st = load_codemode_status()
            return {"ok": True, "codemode": st, "message": f"Da cap nhat Code Mode: {'BAT' if enabled else 'TAT'} (mode={mode}, strategy={strategy})."}

        if cmd == "autocont_set_config":
            try:
                auto_cont = bool(payload.get("auto_continue", True))
                auto_comp = bool(payload.get("auto_compact", True))
                enabled = bool(payload.get("enabled", auto_cont or auto_comp)) and (auto_cont or auto_comp)
                max_c = max(0, min(6, int(payload.get("max_continues", 3))))
                thr = max(50, min(95, int(payload.get("compact_threshold_pct", 85))))
                keep = max(2, min(24, int(payload.get("keep_last_msgs", 6))))
                cfg_p = os.path.join(HOME, ".mi50_autocont_config.json")
                open(cfg_p, "w", encoding="utf-8").write(json.dumps({
                    "enabled": enabled,
                    "auto_continue": auto_cont,
                    "max_continues": max_c,
                    "auto_compact": auto_comp,
                    "compact_threshold_pct": thr,
                    "keep_last_msgs": keep,
                }, indent=2))
            except Exception as e:
                return {"ok": False, "message": f"Khong luu duoc cau hinh Auto-Continue/Compact: {e}"}
            st = load_autocont_status()
            return {"ok": True, "autocont": st, "message": f"Da cap nhat Auto-Continue ({'BAT' if auto_cont else 'TAT'}, max={max_c}) & Auto-Compact ({'BAT' if auto_comp else 'TAT'}, {thr}%)."}

        if cmd == "hf_bundle_download":
            confirm_txt = str(payload.get("confirm", "") or "").strip()
            if confirm_txt.lower() != "yes":
                return {"ok": False, "message": "Bat buoc nhap xac nhan 'yes' truoc khi tai / dat lich tai tron bo!"}
            repo_id = str(payload.get("repo_id", "") or "").strip()
            files_req = payload.get("files") or []
            if not repo_id or not isinstance(files_req, list) or not files_req:
                return {"ok": False, "message": "Chua chon file model nao de tai!"}
            sched_date = str(payload.get("sched_date", "") or "").strip()
            sched_time = str(payload.get("sched_time", "") or "").strip()
            hf_tok = str(payload.get("hf_token", "") or "").strip()
            dirs = load_model_dirs()
            base_dir = dirs[0] if dirs else os.path.join(HOME, "models")
            repo_folder = re.sub(r"[^a-zA-Z0-9._-]+", "_", repo_id.split("/")[-1]).strip("_") or "HF_Model"
            target_dir = os.path.join(base_dir, repo_folder)
            os.makedirs(target_dir, exist_ok=True)
            added = []
            try:
                for fobj in files_req:
                    furl = str(fobj.get("url", "") or "").strip()
                    fname = str(fobj.get("filename", "") or "").strip()
                    syms = fobj.get("post_symlinks") or []
                    if not furl:
                        continue
                    it = add_download_schedule(furl, target_dir, fname, hf_tok, sched_date, sched_time, confirm_txt, post_symlinks=syms)
                    added.append(it["filename"])
            except Exception as e:
                return {"ok": False, "message": str(e)}
            if not added:
                return {"ok": False, "message": "Khong co file hop le de tai."}
            when_txt = f" luc {sched_date} {sched_time}" if (sched_date or sched_time) else " ngay"
            return {"ok": True, "message": f"Da them tron bo {len(added)} file ({', '.join(added)}) vao hang doi tai{when_txt} -> {target_dir} (tu dong noi tiep neu mat dien & tao symlink kem)!"}

    return {"error": "Lenh khong ho tro"}


def _run_chat_task(task: dict, token: str):
    """Stream tung token ve Hub neu client bat stream=True; xong tra ket qua + telemetry."""
    tid = task.get("id", "")

    def _push_chunks(batch: list):
        if batch:
            api_post(f"{HUB_URL}/api/agent/stream", {"task_id": tid, "chunks": batch}, token=token, timeout=5)

    result = handle_task(task, stream_cb=_push_chunks if token else None)
    telem = None
    if not is_inferring():
        try:
            telem = collect_telemetry(include_models=False)
        except Exception:
            telem = None
    payload = {"task_id": task["id"], "result": result}
    if telem is not None:
        payload["telemetry"] = telem
    try:
        api_post(f"{HUB_URL}/api/agent/result", payload, token=token, timeout=30)
    except Exception as e:
        print(f"[!] Loi gui ket qua suy luan: {e}")


def _wait_boot_uptime(min_uptime_s: float = 30.0):
    """Chi tri hoan khi may moi khoi dong (uptime < 30s); restart thu cong sau do chay ngay."""
    try:
        up = float(open("/proc/uptime", "r", encoding="utf-8").read().split()[0])
        rem = min_uptime_s - up
        if rem > 0.5:
            print(f"-> Cho du {int(min_uptime_s)}s sau khi mo may (uptime={up:.1f}s, doi them {rem:.1f}s)...", flush=True)
            time.sleep(rem)
    except Exception:
        pass


def maybe_autostart_default_model():
    """Neu nguoi dung BAT mo hinh mac dinh -> cho nhan card MI50 roi doi du boot_delay_sec (mac dinh 30s) moi nap model."""
    cfg = load_default_model_cfg()
    if not cfg.get("enabled") or not os.path.isfile(cfg.get("model_path", "")):
        return
    try:
        delay_s = max(0, min(600, int(cfg.get("boot_delay_sec", 30) if cfg.get("boot_delay_sec") is not None else 30)))
    except Exception:
        delay_s = 30
    cleanup_conflicting_controllers(stop_llama=False)
    for _ in range(30):
        if usable_gpus(get_gpus()):
            break
        time.sleep(2.0)
    if delay_s > 0:
        print(f"-> Da nhan card MI50. Cho {delay_s}s truoc khi tu dong nap mo hinh mac dinh '{cfg['model_name']}'...", flush=True)
        time.sleep(delay_s)
    # Kiem tra lai cau hinh (tranh truong hop nguoi dung vua gat TAT hoac tu bam chon model khac trong luc dang dem nguoc)
    if _USER_MANUAL_CONTROL:
        return
    cfg = load_default_model_cfg()
    if not cfg.get("enabled") or not os.path.isfile(cfg.get("model_path", "")):
        return
    status, cur = get_llama_info()
    if status != "stopped" or cur:
        return
    print(f"-> Tu dong nap mo hinh mac dinh sau khi mo may: {cfg['model_name']} (mode={cfg.get('engine_mode','rocm_gfx906')}, ctx={cfg['ctx_size'] or 'Auto'})...", flush=True)
    res = handle_task({"id": "boot_default", "type": "command", "payload": {"type": "start_model", **cfg}})
    print(f"-> Ket qua tu khoi dong: {res.get('message', res)}", flush=True)


def main():
    print(f"-> Dang ket noi Ubuntu Agent toi Web Hub: {HUB_URL}", flush=True)
    cleanup_conflicting_controllers(stop_llama=False)
    ensure_pcie_x4_equalized(get_gpus())

    def _on_dl_done():
        global _CACHED_MODELS
        _CACHED_MODELS = []

    start_download_scheduler_loop(DOWNLOAD_STATE, DOWNLOAD_LOCK, on_complete=_on_dl_done)
    try:
        _, _boot_m = get_llama_info()
        compile_active_rules_for_model(_boot_m)
    except Exception:
        pass
    threading.Thread(target=maybe_autostart_default_model, daemon=True).start()
    token = ""
    last_hb = 0.0
    last_guard = time.time()
    sent_boot_telem = False
    while True:
        try:
            _reap_llama_child()
            inferring_now = is_inferring()
            now_g = time.time()
            if (not inferring_now) and (now_g - last_guard >= 30):
                cleanup_conflicting_controllers(stop_llama=False)
                last_guard = now_g
            if not token:
                res = api_post(f"{HUB_URL}/api/agent/login", {"username": HUB_USER, "password": HUB_PASS})
                token = res.get("token", "")
                sent_boot_telem = False
                print("[OK] Ubuntu da dang nhap vao Web Hub!")

            if not sent_boot_telem and not inferring_now:
                api_post(f"{HUB_URL}/api/agent/heartbeat", collect_telemetry(include_models=True), token=token)
                sent_boot_telem = True
                last_hb = time.time()

            q_inf = "1" if is_inferring() else "0"
            polled = api_get(f"{HUB_URL}/api/agent/poll?inferring={q_inf}", token=token)
            if polled.get("cancel_ids"):
                _abort_active_chat(polled["cancel_ids"])
            for t in polled.get("tasks", []):
                if t.get("type") == "chat_completions":
                    threading.Thread(target=_run_chat_task, args=(t, token), daemon=True).start()
                else:
                    result = handle_task(t)
                    out_payload = {"task_id": t["id"], "result": result}
                    if not is_inferring() and t.get("payload", {}).get("type") in ("start_model", "stop_model", "download_model", "download_schedule_action", "hf_source_add", "hf_source_remove", "hf_bundle_download", "rules_save_doc", "rules_delete_doc", "rules_map_save", "rules_map_delete", "rules_harness2_apply_winner", "rules_harness2_clear_lessons", "set_gpu_mode", "set_default_model", "clear_default_model", "record_benchmark", "clear_benchmarks"):
                        out_payload["telemetry"] = collect_telemetry(include_models=True)
                        last_hb = time.time()
                    api_post(f"{HUB_URL}/api/agent/result", out_payload, token=token)

            now = time.time()
            inferring_now = is_inferring()
            web_active = bool(polled.get("web_active", False))
            want_telem = bool(polled.get("want_telemetry", False))
            interval = max(5.0, min(10.0, float(polled.get("telemetry_interval", 8.0))))
            if (not inferring_now) and (web_active or want_telem or (now - last_hb >= 15.0)):
                if (now - last_hb >= interval) or (want_telem and (now - last_hb >= 3.0)) or (now - last_hb >= 15.0):
                    api_post(f"{HUB_URL}/api/agent/heartbeat", collect_telemetry(include_models=True), token=token)
                    last_hb = time.time()

            time.sleep(1.0 if (inferring_now or web_active) else 2.5)
        except Exception as e:
            print(f"[!] Mat ket noi ({e}), thu lai sau 3s...")
            token = ""
            time.sleep(3)


def print_vram_plan():
    gpus = get_gpus()
    total_gb = sum(g["vram_total_mib"] for g in gpus) / 1024.0
    free_gb = sum(g["free_mib"] for g in gpus) / 1024.0
    print(f"=== PHAT HIEN {len(gpus)} CARD AMD MI50 (Tong: {total_gb:.2f} GB | Trong: {free_gb:.2f} GB) ===")
    for i, g in enumerate(gpus):
        print(f"  GPU {i} ({g['bdf']}): Free {g['free_mib']} / {g['vram_total_mib']} MiB | Split {g['split_pct']}% | {g['link']}")
    sync_info = detect_pcie_x4_sync(gpus)
    if sync_info.get("active"):
        print(f"  [PCIe x4 Sync] Phat hien khe thap x{sync_info['min_width']} (~{sync_info['min_bw_gbps']} GB/s) -> cac card con lai tu ha bang thong thap nhat + NCCL_P2P_DISABLE=1")
    models = get_models(gpus)
    if not models:
        print("Khong tim thay file .gguf trong ~/models hoac ~/.lmstudio/models")
        return
    print("\n=== BANG TINH TU DONG TRONG SO (-ngl) & CONTEXT WINDOW (-c) ===")
    for m in models:
        p = calc_auto_vram_plan(m["path"], gpus, use_total=False)
        print(f"  - {m['name']} ({m['size_gb']} GB, {p['layers']} layers) -> -ngl {p['ngl']} | Context: {p['ctx']} | KV: {p['kv']} | Est VRAM: {p['est_vram_gb']}/{p['vram_gb']} GB | --tensor-split {p['split_str']}")


if __name__ == "__main__":
    if "--print-plan" in sys.argv:
        print_vram_plan()
    else:
        main()
