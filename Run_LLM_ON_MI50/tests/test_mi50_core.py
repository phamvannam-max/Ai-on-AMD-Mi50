#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Bo kiem thu hoi quy tu dong cho du an Run_LLM_ON_MI50.
Chay bang: python tests/test_mi50_core.py
"""
import os
import py_compile
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "MI50_Relay_Hub"))
sys.path.insert(0, ROOT)

SKIP_DIRS = {"__pycache__", ".git", "tools", "archive", "mi50_hbm_engine", "tests", "backups"}


def _iter_files(exts):
    for r, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for f in files:
            if f.endswith(exts):
                yield os.path.join(r, f)


class TestMi50Core(unittest.TestCase):
    def test_01_all_python_compile(self):
        for fp in _iter_files((".py",)):
            py_compile.compile(fp, doraise=True)

    def test_02_relay_server_js_syntax(self):
        rs = os.path.join(ROOT, "MI50_Relay_Hub", "relay_server.py")
        src = open(rs, encoding="utf-8").read()
        blocks = re.findall(r"<script[^>]*>(.*?)</script>", src, re.S)
        self.assertGreaterEqual(len(blocks), 1, "Khong tim thay block <script> trong relay_server.py")
        for idx, code in enumerate(blocks):
            if not code.strip():
                continue
            tf = os.path.join(tempfile.gettempdir(), f"mi50_test_js_{idx}.js")
            try:
                open(tf, "w", encoding="utf-8").write(code)
                res = subprocess.run(["node", "--check", tf], capture_output=True, text=True)
                self.assertEqual(res.returncode, 0, f"JS syntax error block {idx}:\n{res.stderr}")
            finally:
                if os.path.exists(tf):
                    os.remove(tf)

    def test_03_all_shell_scripts_lf_only(self):
        bad = []
        for fp in _iter_files((".sh",)):
            if b"\r\n" in open(fp, "rb").read():
                bad.append(os.path.relpath(fp, ROOT))
        self.assertEqual(bad, [], f"Cac file .sh con dinh CRLF: {bad}")

    def test_04_section0_forbidden_patterns(self):
        rules = [
            ("display-manager stop", r"set-default\s+multi-user\.target|systemctl\s+stop\s+display-manager"),
            ("pkill -f lmstudio", r"pkill\s+-f\s+['\"]?lmstudio"),
            ("pkill -f llama-server", r"pkill\s+-f\s+['\"]?llama-server"),
            ("power1_cap > 190W", r"power1_cap.*?(2[0-9]{2}|300)000000"),
            ("hardcoded adminpro/xinchao2366", r"\b(adminpro|xinchao2366)\b"),
        ]
        hits = []
        for fp in _iter_files((".py", ".sh", ".bat", ".go", ".html")):
            txt = open(fp, encoding="utf-8", errors="ignore").read()
            rel = os.path.relpath(fp, ROOT)
            for name, pat in rules:
                for i, ln in enumerate(txt.splitlines(), 1):
                    if re.search(pat, ln, re.I):
                        hits.append(f"[{name}] {rel}:{i}: {ln.strip()[:90]}")
        self.assertEqual(hits, [], "Phat hien vi pham quy tac Section 0:\n" + "\n".join(hits))

    def test_05_auto_vram_24_32_and_f16_priority(self):
        import ubuntu_agent as ua

        fake_gpus = [
            {"index": 0, "bdf": "0000:05:00.0", "healthy": True, "vram_total_mib": 16384, "vram_used_mib": 100, "free_mib": 16284, "split_pct": 50.0},
            {"index": 1, "bdf": "0000:08:00.0", "healthy": True, "vram_total_mib": 16384, "vram_used_mib": 100, "free_mib": 16284, "split_pct": 50.0},
        ]
        fake_meta = {"block_count": 48, "head_count_kv": 4, "key_length": 128, "context_length": 131072}

        with patch.object(ua, "get_model_size_gb", return_value=17.0), \
             patch.object(ua, "read_gguf_meta", return_value=fake_meta), \
             patch.object(ua, "get_system_compute_info", return_value={"ram_free_gb": 24.0}):
            # 1) Auto mode: 2x MI50 (32GB) + 17GB model -> must prefer f16 and snap to 24K + 32K step
            plan = ua.calc_auto_vram_plan("Muse-Glimmer-30B-Q4_K_M.gguf", fake_gpus, use_total=True)
            self.assertEqual(plan["kv"], "f16", f"Ky vong KV=f16 khi VRAM du rong, nhan duoc {plan['kv']}")
            ctx_k = plan["ctx"] // 1024
            self.assertGreaterEqual(ctx_k, 56)
            self.assertEqual((ctx_k - 24) % 32, 0, f"Context {ctx_k}K khong theo moc 24K+32K!")
            self.assertLessEqual(len(plan["vram_tiers"]), 5)
            for t in plan["vram_tiers"]:
                self.assertEqual(((t // 1024) - 24) % 32, 0)

            # 2) Explicit oversized context (507904 > 131072) must be clamped to max_model_ctx (131072)
            plan_clamped = ua.calc_auto_vram_plan("Muse-Glimmer-30B-Q4_K_M.gguf", fake_gpus, req_ctx=507904, use_total=True)
            self.assertEqual(plan_clamped["ctx"], 131072, f"Ky vong chan tran o 131072, nhan duoc {plan_clamped['ctx']}")

    def test_06_hbm2_booster_nommap_and_power_cap_safety(self):
        import ubuntu_agent as ua
        import importlib.util

        # Full-GPU single GGUF model -> enable --no-mmap
        self.assertTrue(ua.should_use_no_mmap("/home/ai/models/FB/Muse-Glimmer-30B-Q4_K_M.gguf", False, 999, 48, 24.0, 31.0))
        # Collection / ngram split model -> MUST keep mmap for 21GB RAM table
        self.assertFalse(ua.should_use_no_mmap("/home/ai/models/QWEN4/Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf", False, 999, 48, 22.0, 31.0))
        # CPU-only or VRAM spillover -> disable --no-mmap
        self.assertFalse(ua.should_use_no_mmap("/home/ai/models/FB/Muse-Glimmer-30B-Q4_K_M.gguf", True, 0, 48, 24.0, 0.0))
        self.assertFalse(ua.should_use_no_mmap("/home/ai/models/FB/Muse-Glimmer-30B-Q4_K_M.gguf", False, 999, 48, 35.0, 31.0))

        # Boot Guardian must enforce <= 190W cap and expose set_mi50_dpm_profile
        spec = importlib.util.spec_from_file_location("guardian_mod", os.path.join(ROOT, "09_mi50_boot_guardian.py"))
        gmod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gmod)
        self.assertLessEqual(gmod.MAX_CARD_POWER_W, 190)
        self.assertTrue(callable(getattr(gmod, "set_mi50_dpm_profile", None)))

    def test_07_model_benchmark_recorder(self):
        import ubuntu_agent as ua

        td = tempfile.mkdtemp(prefix="mi50_bench_test_")
        jpath = os.path.join(td, "bench.json")
        mpath = os.path.join(td, "bench.md")
        try:
            with patch.object(ua, "BENCHMARKS_JSON", jpath), patch.object(ua, "BENCHMARKS_MD", mpath):
                res = ua.record_model_benchmark({
                    "model_name": "Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf",
                    "gen_tps": 52.4,
                    "prompt_tps": 610.0,
                    "output_tokens": 256,
                    "ctx_size": 122880,
                    "kv_type": "f16",
                    "hip_gpus": "0,1",
                    "split_mode": "layer",
                })
                self.assertEqual(len(res), 1)
                self.assertAlmostEqual(res[0]["gen_tps"], 52.4)
                self.assertTrue(os.path.isfile(jpath))
                self.assertTrue(os.path.isfile(mpath))
                md_txt = open(mpath, encoding="utf-8").read()
                self.assertIn("Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS", md_txt)
                self.assertIn("52.4", md_txt)
        finally:
            for p in (jpath, mpath):
                if os.path.exists(p):
                    os.remove(p)
            os.rmdir(td)

    def test_08_gfx906_fork_modes_and_builder(self):
        import ubuntu_agent as ua

        for m in ("rocm_gfx906", "gfx906_iacop", "gfx906_furnace", "vulkan", "cpu_only", "vllm_tp"):
            self.assertIn(m, ua.VALID_ENGINE_MODES)
        inst = ua._get_installed_engines()
        for m in ("rocm_gfx906", "gfx906_iacop", "gfx906_furnace"):
            self.assertIn(m, inst)
        sh_path = os.path.join(ROOT, "scripts", "upgrade_llama_cpp_gfx906.sh")
        sh_txt = open(sh_path, encoding="utf-8").read()
        for needle in ("upstream", "iacop", "furnace", "all", "iacopPBK/llama.cpp-gfx906", "sixvolts/llamacpp-gfx906-furnace"):
            self.assertIn(needle, sh_txt)

    def test_09_golden_backup_and_auto_lab_offline(self):
        sys.path.insert(0, os.path.join(ROOT, "scripts"))
        import mi50_golden_backup as gb
        import mi50_auto_lab as lab

        td = tempfile.mkdtemp(prefix="mi50_lab_test_")
        try:
            # 1) Golden Backup cuc bo -> manifest phai du file loi
            snap = gb.create_local_golden_backup(tag="utest", backups_dir=td)
            self.assertTrue(os.path.isdir(snap["local_dir"]))
            self.assertGreaterEqual(len(snap["files"]), 8)
            self.assertTrue(os.path.isfile(os.path.join(td, "LATEST_GOLDEN.json")))

            # 2) Auto-Lab --run-lab --dry-run -> tao du bao cao & khong crash
            l_md = os.path.join(td, "lab.md")
            l_js = os.path.join(td, "lab.json")
            with patch.object(gb, "BACKUPS_DIR", td), patch.object(gb, "LATEST_PTR", os.path.join(td, "LATEST_GOLDEN.json")):
                res = lab.run_24h_lab(remote=False, dry_run=True, out_md=l_md, out_json=l_js)
            self.assertGreaterEqual(len(res["results"]), 6)
            self.assertTrue(os.path.isfile(l_md))
            self.assertTrue(os.path.isfile(l_js))
            self.assertLessEqual(gb.MAX_SAFE_POWER_W, 190.0)
        finally:
            import shutil
            shutil.rmtree(td, ignore_errors=True)

    def test_10_parallel_agents_1_to_3_clamp_and_concurrency(self):
        import threading
        import ubuntu_agent as ua

        self.assertEqual(ua._clamp_parallel_slots(0), 1)
        self.assertEqual(ua._clamp_parallel_slots(1), 1)
        self.assertEqual(ua._clamp_parallel_slots(2), 2)
        self.assertEqual(ua._clamp_parallel_slots(3), 3)
        self.assertEqual(ua._clamp_parallel_slots(8), 3)
        self.assertEqual(ua._clamp_parallel_slots("bad"), 1)

        self.assertEqual(ua._set_infer_concurrency(3), 3)
        self.assertEqual(ua._ACTIVE_PARALLEL_SLOTS, 3)

        ev1, ev2 = threading.Event(), threading.Event()
        with ua.AGENT_STATE_LOCK:
            ua.ACTIVE_CHAT_CONTROLS["t_a"] = {"conn": None, "cancel_event": ev1}
            ua.ACTIVE_CHAT_CONTROLS["t_b"] = {"conn": None, "cancel_event": ev2}
        ua._abort_active_chat(["t_a"])
        self.assertTrue(ev1.is_set())
        self.assertFalse(ev2.is_set())
        ua._abort_active_chat(["__ALL__"])
        self.assertTrue(ev2.is_set())
        with ua.AGENT_STATE_LOCK:
            ua.ACTIVE_CHAT_CONTROLS.clear()
            ua.CANCELLED_TASK_IDS.clear()
        ua._set_infer_concurrency(1)

    def test_11_hbm_turbo_queue_toggle(self):
        import ubuntu_agent as ua

        cfg = ua.load_default_model_cfg()
        self.assertIn("hbm_turbo_q2", cfg)
        rs = open(os.path.join(ROOT, "MI50_Relay_Hub", "relay_server.py"), encoding="utf-8").read()
        self.assertIn('id="turboQ2Sw"', rs)
        self.assertIn('id="defTurboQ2Sw"', rs)
        ua_src = open(os.path.join(ROOT, "MI50_Relay_Hub", "ubuntu_agent.py"), encoding="utf-8").read()
        self.assertIn('GPU_MAX_HW_QUEUES', ua_src)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestMi50Core)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
