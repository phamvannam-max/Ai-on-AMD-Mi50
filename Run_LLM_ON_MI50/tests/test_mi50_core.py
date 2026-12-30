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
        self.assertIn("function escHtml(", src, "Thieu ham escHtml trong relay_server.py!")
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

    def test_12_universal_tiered_cache_moe_and_dense(self):
        import ubuntu_agent as ua

        moe_meta = {"block_count": 40, "expert_count": 128, "is_moe": True}
        dense_meta = {"block_count": 64, "expert_count": 0, "is_moe": False}

        # 1) OFF -> disabled
        p_off = ua.compute_tiered_cache_plan("off", moe_meta, 36.0, 4.0, 31.5, num_gpus=2, cpu_cores=28)
        self.assertFalse(p_off["enabled"])
        self.assertEqual(p_off["cli_flags"], [])

        # 2) Oversized MoE (36 GB on 31.5 GB VRAM) in Auto -> --n-cpu-moe + --moe-cache-mib + --moe-cache-cpu-share
        p_moe_auto = ua.compute_tiered_cache_plan("auto", moe_meta, 36.0, 4.0, 31.5, num_gpus=2, cpu_cores=28)
        self.assertTrue(p_moe_auto["enabled"])
        self.assertEqual(p_moe_auto["force_ngl"], 999)
        self.assertIn("--n-cpu-moe", p_moe_auto["cli_flags"])
        self.assertIn("--moe-cache-mib", p_moe_auto["cli_flags"])
        self.assertIn("--moe-cache-cpu-share", p_moe_auto["cli_flags"])

        # 3) MoE Oversize (>32GB Kimi-K3 style) -> --cpu-moe + HBM2 LRU cache
        p_moe_ov = ua.compute_tiered_cache_plan("oversize", moe_meta, 60.0, 4.0, 31.5, num_gpus=2, cpu_cores=28)
        self.assertIn("--cpu-moe", p_moe_ov["cli_flags"])
        self.assertIn("--moe-cache-mib", p_moe_ov["cli_flags"])

        # 4) Dense model (e.g. 28GB Q8 Dense on 31.5 GB VRAM) -> -fit on + -fitt + -lm auto
        p_dense = ua.compute_tiered_cache_plan("auto", dense_meta, 28.0, 4.0, 31.5, num_gpus=2, cpu_cores=28)
        self.assertTrue(p_dense["enabled"])
        self.assertFalse(p_dense["is_moe"])
        self.assertIn("-fit", p_dense["cli_flags"])
        self.assertIn("-fitt", p_dense["cli_flags"])
        self.assertIn("-lm", p_dense["cli_flags"])

        # 5) Auto-trigger Logic 2: LLM > VRAM -> auto enable + perf warning
        a_llm = ua.auto_resolve_tiered_cache("off", 36.0, 2.0, 31.5, num_gpus=2)
        self.assertTrue(a_llm["auto_triggered"])
        self.assertEqual(a_llm["trigger_reason"], "llm_exceeds_vram")
        self.assertIn(a_llm["mode"], ("auto", "oversize"))
        self.assertIn("giam", a_llm["perf_warning"].lower())

        # 6) Auto-trigger Logic 1: Context Window pushes total > VRAM -> auto enable max_ctx + perf warning
        a_ctx = ua.auto_resolve_tiered_cache("off", 26.0, 9.0, 31.5, num_gpus=2)
        self.assertTrue(a_ctx["auto_triggered"])
        self.assertEqual(a_ctx["trigger_reason"], "ctx_exceeds_vram")
        self.assertEqual(a_ctx["mode"], "max_ctx")
        self.assertIn("giam", a_ctx["perf_warning"].lower())

        # 7) Fits cleanly inside GPU VRAM -> stays OFF
        a_ok = ua.auto_resolve_tiered_cache("off", 16.6, 5.1, 31.5, num_gpus=2)
        self.assertFalse(a_ok["auto_triggered"])
        self.assertEqual(a_ok["mode"], "off")

    def test_13_harness2_rules_optimizer_and_lessons(self):
        import shutil
        import mi50_shared as ms

        # 1) Propose 3 distinct variants (A Baseline, B Guardrail+Lessons, C Compact)
        vars3 = ms.propose_rule_variants("# Rule goc\nViet code sach.", "Viet ham doc JSON", lessons=[{"lesson": "Luon dung encoding utf-8"}], require_code_block=True)
        self.assertEqual(len(vars3), 3)
        self.assertIn("utf-8", vars3[1]["rule_text"])
        self.assertIn("```", vars3[1]["rule_text"])

        # 2) Objective evaluator distinguishes passing vs failing answers
        ev_good = ms.evaluate_probe_response("```python\nimport json\ntry:\n    pass\nexcept Exception:\n    pass\n```", ["json", "try"], ["eval"], require_code_block=True)
        ev_bad = ms.evaluate_probe_response("Dung eval() la xong", ["json", "try"], ["eval"], require_code_block=True)
        self.assertTrue(ev_good["passed"])
        self.assertGreater(ev_good["score"], ev_bad["score"] + 40)

        # 3) Lessons persist & auto-compile into active rules file
        td = tempfile.mkdtemp(prefix="mi50_h2_test_")
        try:
            rdir = os.path.join(td, "rules")
            sdir = os.path.join(td, "skills")
            mfile = os.path.join(td, "MODEL_RULES_MAP.md")
            lfile = os.path.join(td, "HARNESS2_LESSONS.md")
            afile = os.path.join(td, ".mi50_active_rules.md")
            with patch.object(ms, "RULES_ROOT_DIR", td), \
                 patch.object(ms, "RULES_DIR", rdir), \
                 patch.object(ms, "SKILLS_DIR", sdir), \
                 patch.object(ms, "MODEL_RULES_MAP_FILE", mfile), \
                 patch.object(ms, "HARNESS2_LESSONS_FILE", lfile), \
                 patch.object(ms, "ACTIVE_RULES_FILE", afile):
                ms.save_md_doc("rule", "coder.md", "# Rule\nTra loi ngan gon.")
                ms.upsert_model_rule_mapping("*", True, "coder.md", [])
                ms.save_harness2_lesson("*", "B. Guardrail", 25, "Luon kiem tra ngoai le truoc khi ghi file.")
                c = ms.compile_active_rules_for_model("Qwen4.gguf")
                self.assertTrue(c["enabled"])
                compiled = open(afile, encoding="utf-8").read()
                self.assertIn("HARNESS2 VERIFIED LESSONS", compiled)
                self.assertIn("Luon kiem tra ngoai le", compiled)
        finally:
            shutil.rmtree(td, ignore_errors=True)

    def test_14_muse_glimmer_dflash_bundle_detection(self):
        import io
        import json
        import mi50_shared as ms

        fake_hf = {
            "siblings": [
                {"rfilename": "Muse-Glimmer-1.5-30B-GSQ-RCO-IQ3_S.gguf", "lfs": {"size": 13440000000}},
                {"rfilename": "Muse-Glimmer-1.5-30B-GSQ-RCO-IQ3_XXS.gguf", "lfs": {"size": 12630000000}},
                {"rfilename": "dflash-Muse-Glimmer-1.5-30B-Q4_K.gguf", "lfs": {"size": 1880000000}},
                {"rfilename": "mmproj-Muse-Glimmer-1.5-30B-Q8_0.gguf", "lfs": {"size": 2060000000}},
                {"rfilename": "mmproj-Muse-Glimmer-1.5-30B-BF16.gguf", "lfs": {"size": 3850000000}},
            ]
        }
        class _FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self): return json.dumps(fake_hf).encode("utf-8")

        with patch("urllib.request.urlopen", return_value=_FakeResp()):
            res = ms.inspect_hf_repo_bundle("ISTA-DASLab/Muse-Glimmer-1.5-30B-GSQ-RCO-GGUF")
        self.assertEqual(len(res["variants"]), 2)
        self.assertEqual(len(res["draft_files"]), 1)
        self.assertEqual(res["draft_files"][0]["basename"], "dflash-Muse-Glimmer-1.5-30B-Q4_K.gguf")
        self.assertEqual(len(res["optional_files"]), 2)
        self.assertEqual(res["ngram_files"], [])

    def test_15_maxspeed_v2_hip_graphs_and_spec_decoding(self):
        import ubuntu_agent as ua

        # 1) Rejected ngram_cache (-38% regression) & invalid spec_mode must sanitize to 'off'
        self.assertEqual(ua._norm_spec_mode("ngram_cache"), "off")
        self.assertEqual(ua._norm_spec_mode("ngram-cache"), "off")
        self.assertEqual(ua._norm_spec_mode("invalid_xyz"), "off")
        self.assertEqual(ua._norm_spec_mode("ngram-mod"), "ngram_mod")
        self.assertEqual(ua._norm_spec_mode("draft_ngram"), "draft_ngram")

        # 2) Safe Stable default ('auto' -> 2048/512) vs explicit 'l2_fast' (1024/256) vs 'xl' (4096/1024)
        r_auto = ua.resolve_maxspeed_v2_flags(spec_mode="ngram_mod", batch_preset="auto", hip_graphs=True)
        self.assertEqual((r_auto["b_size"], r_auto["ub_size"]), ("2048", "512"))
        self.assertEqual(r_auto["spec_type_arg"], "ngram-mod")
        self.assertTrue(r_auto["hip_graphs"])
        r_l2 = ua.resolve_maxspeed_v2_flags(spec_mode="off", batch_preset="l2_fast", hip_graphs=False)
        self.assertEqual((r_l2["b_size"], r_l2["ub_size"]), ("1024", "256"))
        self.assertFalse(r_l2["hip_graphs"])
        r_xl = ua.resolve_maxspeed_v2_flags(spec_mode="off", batch_preset="xl")
        self.assertEqual((r_xl["b_size"], r_xl["ub_size"]), ("4096", "1024"))

        # 3) Missing draft_path degrades gracefully without crashing
        r_nodr = ua.resolve_maxspeed_v2_flags(spec_mode="draft_ngram", draft_path="/nonexistent/dflash.gguf")
        self.assertEqual(r_nodr["spec_mode"], "ngram_mod")
        self.assertFalse(r_nodr["use_draft"])
        r_nodr2 = ua.resolve_maxspeed_v2_flags(spec_mode="draft", draft_path="/nonexistent/dflash.gguf")
        self.assertEqual(r_nodr2["spec_mode"], "off")

        # 4) Existing dflash file + draft_ngram -> chained 'draft-dflash,ngram-mod'
        with tempfile.NamedTemporaryFile(prefix="dflash-Muse-", suffix=".gguf", delete=False) as tf:
            dp = tf.name
        try:
            r_combo = ua.resolve_maxspeed_v2_flags(spec_mode="draft_ngram", draft_path=dp)
            self.assertTrue(r_combo["use_draft"])
            self.assertEqual(r_combo["spec_type_arg"], "draft-dflash,ngram-mod")
            self.assertEqual(r_combo["draft_max"], 16)
            self.assertEqual((r_combo["ngram_size_n"], r_combo["ngram_size_m"]), (12, 48))
            # Backward compat: Collection passes draft_path with spec_mode='off' -> auto 'draft-dflash'
            r_compat = ua.resolve_maxspeed_v2_flags(spec_mode="off", draft_path=dp)
            self.assertTrue(r_compat["use_draft"])
            self.assertEqual(r_compat["spec_type_arg"], "draft-dflash")
            # Auto-Smart v3 default: Muse + available DFlash + headroom >= 2.5GB -> draft_ngram
            r_smart_muse = ua.resolve_maxspeed_v2_flags(
                spec_mode="auto",
                model_path="/home/ai/models/Muse-Glimmer-1.5-30B-IQ3_S.gguf",
                available_drafts=[{"path": dp, "size_gb": 1.4}],
                vram_headroom_gb=8.0,
            )
            self.assertEqual(r_smart_muse["spec_mode"], "draft_ngram")
            self.assertTrue(r_smart_muse["use_draft"])
            # Auto-Smart v3 low VRAM headroom (< 2.5GB) -> safely downgrades to ngram_mod (0 VRAM)
            r_smart_low = ua.resolve_maxspeed_v2_flags(
                spec_mode="auto",
                model_path="/home/ai/models/Muse-Glimmer-1.5-30B-IQ3_S.gguf",
                available_drafts=[{"path": dp, "size_gb": 1.4}],
                vram_headroom_gb=1.2,
            )
            self.assertEqual(r_smart_low["spec_mode"], "ngram_mod")
            self.assertFalse(r_smart_low["use_draft"])
            # Auto-Smart v3 on classic .gguf (no draft) -> ngram_mod (0 VRAM) with tuned params
            r_smart_classic = ua.resolve_maxspeed_v2_flags(
                spec_mode="auto",
                model_path="/home/ai/models/Llama-3.3-70B-Q4_K_M.gguf",
                available_drafts=[{"path": dp, "size_gb": 1.4}],
                vram_headroom_gb=10.0,
            )
            self.assertEqual(r_smart_classic["spec_mode"], "ngram_mod")
            self.assertEqual(r_smart_classic["draft_min"], 2)
            self.assertEqual(r_smart_classic["draft_max"], 16)
        finally:
            if os.path.exists(dp):
                os.remove(dp)

        # 5) Web Console HTML balance, unique IDs, and Max-Speed v2 controls present
        rs = open(os.path.join(ROOT, "MI50_Relay_Hub", "relay_server.py"), encoding="utf-8").read()
        for cid in ("hipGraphsSw", "defHipGraphsSw", "specDecodeSw", "defSpecDecodeSw", "specModeSel", "specDraftSel", "batchPresetSel", "engineModelSuggestBox", "btnAutoBestMode", "autoModePerModelSw", "chReasonSel", "btnDefPickTrad", "btnDefPickCol", "btnDefAutoBestMode", "defAutoModePerModelSw", "defCollectionFilesPanel", "defEngineModelSuggestBox", "defEngActivePill"):
            self.assertIn(f'id="{cid}"', rs, f"Thieu control Max-Speed v2: {cid}")
        self.assertIn("function renderEngineModeSuggestions()", rs)
        self.assertIn("function onModelSelChanged()", rs)
        self.assertIn("function _pickSupportedReasonLevel(", rs)
        self.assertIn("async function applySuggestedModesForModel(", rs)
        self.assertIn("function _renderHubLogs(", rs)
        self.assertIn("X-MI50-Job-Id", rs)
        # Verify hubLogBox is placed inside #view_gpu (under GPU overview) and all 4 switches default checked
        m_gpu = re.search(r'<section id="view_gpu"[\s\S]*?</section>', rs)
        self.assertIsNotNone(m_gpu)
        self.assertIn('id="hubLogBox"', m_gpu.group(0), "hubLogBox phai nam trong #view_gpu duoi Tong quan GPU!")
        for sw_id in ("turboQ2Sw", "hipGraphsSw", "specDecodeSw", "tieredCacheSw", "defTurboQ2Sw", "defHipGraphsSw", "defSpecDecodeSw", "defTieredCacheSw"):
            self.assertRegex(rs, rf'id="{sw_id}"[^>]*\bchecked\b', f"Cong tac {sw_id} phai mac dinh BAT (checked)!")
        bodies = re.findall(r"<body[\s\S]*?</body>", rs)
        self.assertGreaterEqual(len(bodies), 1)
        for html in bodies:
            self.assertEqual(len(re.findall(r"<div\b", html)), len(re.findall(r"</div>", html)), "The <div> khong can bang trong relay_server.py!")
            ids = re.findall(r'\bid="([^"]+)"', html)
            self.assertEqual(len(ids), len(set(ids)), f"Trung id trong HTML: {[x for x in set(ids) if ids.count(x) > 1]}")

    def test_16_gguf_integrity_and_companion_bundling(self):
        import struct
        import mi50_shared as ms

        # Build a tiny valid GGUF v3 file with 1 F32 tensor of 4 elements (16 bytes)
        def _pack_gguf(payload_bytes: bytes) -> bytes:
            name = b"per_layer_token_embd.weight"
            hdr = b"GGUF" + struct.pack("<IQQ", 3, 1, 0)
            tinfo = struct.pack("<Q", len(name)) + name + struct.pack("<I", 1) + struct.pack("<Q", 4) + struct.pack("<IQ", 0, 0)
            pad = (- (len(hdr) + len(tinfo))) % 32
            return hdr + tinfo + (b"\x00" * pad) + payload_bytes

        fd_ok, p_ok = tempfile.mkstemp(suffix=".gguf")
        fd_bad, p_bad = tempfile.mkstemp(suffix=".gguf")
        try:
            with os.fdopen(fd_ok, "wb") as f:
                f.write(_pack_gguf(b"\x00" * 16))
            with os.fdopen(fd_bad, "wb") as f:
                f.write(_pack_gguf(b"\x00" * 8))  # truncated!
            r_ok = ms.validate_gguf_integrity(p_ok)
            r_bad = ms.validate_gguf_integrity(p_bad)
            self.assertTrue(r_ok["ok"], f"GGUF hop le lai bao loi: {r_ok}")
            self.assertFalse(r_bad["ok"], "GGUF bi cut 8/16 bytes phai bi tu choi!")
            self.assertIn("per_layer_token_embd.weight", r_bad["reason"])
        finally:
            for p in (p_ok, p_bad):
                if os.path.exists(p):
                    os.remove(p)

        # Verify HF URL parser & UI companion checkbox
        rid, rfn = ms.extract_hf_repo_from_url(
            "https://huggingface.co/ISTA-DASLab/Qwen4-35B-A3B-GSQ-RCO-GGUF/resolve/main/Qwen4-35B-A3B-GSQ-RCO-IQ3_S-00001-of-00002.gguf?download=true"
        )
        self.assertEqual(rid, "ISTA-DASLab/Qwen4-35B-A3B-GSQ-RCO-GGUF")
        self.assertEqual(rfn, "Qwen4-35B-A3B-GSQ-RCO-IQ3_S-00001-of-00002.gguf")
        rs = open(os.path.join(ROOT, "MI50_Relay_Hub", "relay_server.py"), encoding="utf-8").read()
        self.assertRegex(rs, r'id="dlBundleCompanionsChk"[^>]*\bchecked\b')
        ua_src = open(os.path.join(ROOT, "MI50_Relay_Hub", "ubuntu_agent.py"), encoding="utf-8").read()
        self.assertIn("def _read_external_download_state(", ua_src)

    def test_17_gpu_isolation_no_rocr_hip_double_mask(self):
        import ubuntu_agent as ua

        self.assertEqual(ua._gpu_visibility_env_pairs("1"), {"ROCR_VISIBLE_DEVICES": "1", "HIP_VISIBLE_DEVICES": "0"})
        self.assertEqual(ua._gpu_visibility_env_pairs("0"), {"ROCR_VISIBLE_DEVICES": "0", "HIP_VISIBLE_DEVICES": "0"})
        self.assertEqual(ua._gpu_visibility_env_pairs("0,1"), {"ROCR_VISIBLE_DEVICES": "0,1", "HIP_VISIBLE_DEVICES": "0,1"})
        self.assertEqual(ua._gpu_visibility_env_pairs("1,2"), {"ROCR_VISIBLE_DEVICES": "1,2", "HIP_VISIBLE_DEVICES": "0,1"})
        self.assertEqual(ua._gpu_visibility_env_pairs(""), {})

    def test_18_smart_prefers_1gpu_q8_over_2gpu_pcie_sync(self):
        import ubuntu_agent as ua

        gpus = [
            {"index": 0, "healthy": True, "vram_total_mib": 16384, "vram_used_mib": 100, "free_mib": 16284, "split_pct": 50.0},
            {"index": 1, "healthy": True, "vram_total_mib": 16384, "vram_used_mib": 100, "free_mib": 16284, "split_pct": 50.0},
        ]
        # 11.5 GB model at 128K ctx: f16 needs ~17.5 GB (>16G), q8_0 needs ~14.5 GB (<=15.6G) -> smart must stay on 1 GPU!
        fake_meta = {"block_count": 24, "head_count_kv": 8, "key_length": 64, "context_length": 131072}
        with patch.object(ua, "get_model_size_gb", return_value=11.5), \
             patch.object(ua, "read_gguf_meta", return_value=fake_meta), \
             patch.object(ua, "os") as m_os:
            m_os.path.isfile.return_value = True
            sel, hip_vis, eff = ua._resolve_gpu_selection(gpus, mode="smart", model_path="gpt-oss-20b.gguf", req_ctx=131072, req_kv="", use_total=True)
            self.assertEqual(len(sel), 1, f"Smart mode phai giu 1 GPU (q8_0) tranh sync PCIe, nhung lai chon {len(sel)} GPU!")
            self.assertEqual(hip_vis, "1")
            self.assertEqual(eff, "smart")

    def test_19_reject_mismatched_dflash_draft_model(self):
        import ubuntu_agent as ua

        fd, muse_df = tempfile.mkstemp(prefix="dflash-Muse-Glimmer-1.5-30B-Q4_K-", suffix=".gguf")
        os.close(fd)
        try:
            qwen4 = "/home/ai/models/Qwen4-35B-A3B-GSQ-RCO-GGUF/Qwen4-35B-A3B-GSQ-RCO-Q4_K_S-00001-of-00002.gguf"
            muse = "/home/ai/models/Muse-Glimmer-1.5-30B-GSQ-RCO-GGUF/Muse-Glimmer-1.5-30B-GSQ-RCO-IQ3_S.gguf"
            self.assertFalse(ua.is_draft_compatible_with_model(qwen4, muse_df))
            self.assertTrue(ua.is_draft_compatible_with_model(muse, muse_df))
            r_bad = ua.resolve_maxspeed_v2_flags(spec_mode="draft_ngram", draft_path=muse_df, model_path=qwen4)
            self.assertEqual(r_bad["draft_path"], "", "Khong duoc phep gan dflash Muse vao Qwen4!")
            self.assertEqual(r_bad["spec_type_arg"], "ngram-mod")
            r_ok = ua.resolve_maxspeed_v2_flags(spec_mode="draft_ngram", draft_path=muse_df, model_path=muse)
            self.assertEqual(r_ok["draft_path"], muse_df)
            self.assertEqual(r_ok["spec_type_arg"], "draft-dflash,ngram-mod")
        finally:
            if os.path.exists(muse_df):
                os.remove(muse_df)

    def test_20_audit_auto_fixes_furnace_q4_and_row(self):
        ua_src = open(os.path.join(ROOT, "MI50_Relay_Hub", "ubuntu_agent.py"), encoding="utf-8").read()
        self.assertIn('Tu nang KV q4_0 -> q8_0', ua_src)
        self.assertIn('Tu chuyen split-mode row -> layer', ua_src)
        self.assertIn('_wait_port_free(port, timeout_s=10.0)', ua_src)

    def test_21_native_mtp_spec_modes(self):
        import ubuntu_agent as ua

        r1 = ua.resolve_maxspeed_v2_flags(spec_mode="draft_mtp")
        self.assertEqual(r1["spec_type_arg"], "draft-mtp")
        self.assertEqual(r1["draft_max"], 3)
        self.assertFalse(r1["use_draft"])
        r2 = ua.resolve_maxspeed_v2_flags(spec_mode="draft_mtp_ngram")
        self.assertEqual(r2["spec_type_arg"], "draft-mtp,ngram-mod")
        self.assertEqual(r2["draft_max"], 3)
        self.assertEqual(r2["ngram_size_m"], 48)
        rs = open(os.path.join(ROOT, "MI50_Relay_Hub", "relay_server.py"), encoding="utf-8").read()
        self.assertIn('value="draft_mtp"', rs)
        self.assertIn('value="draft_mtp_ngram"', rs)

    def test_22_codemode_proxy_isolation_and_routing(self):
        import urllib.request
        from http.server import ThreadingHTTPServer
        import threading
        cm_dir = os.path.join(ROOT, "MI50_CodeMode")
        if cm_dir not in sys.path:
            sys.path.insert(0, cm_dir)
        import codemode_server as cm

        # 1) Deno sandbox command MUST strictly lock to 127.0.0.1:8090 (NO :8000, NO read/write/env)
        cmd = cm.build_deno_cmd("/tmp/t.ts", deno_bin="deno", proxy_port=8090)
        self.assertIn("--allow-net=127.0.0.1:8090", cmd)
        self.assertNotIn("--allow-read", cmd)
        self.assertNotIn("--allow-write", cmd)
        self.assertNotIn("--allow-env", cmd)
        self.assertNotIn("8000", " ".join(cmd))

        # 2) Whitelist, traversal, and secret redaction checks
        svcs = {"orders": {"base_url": "https://api.example.com", "description": "Orders API", "auth_header": "Authorization", "auth_prefix": "Bearer ", "secret_env": "ORD_KEY", "endpoints": ["GET /v1/orders"]}}
        self.assertEqual(cm.search_tools("order", services=svcs)["count"], 1)
        t_ok, _, e_ok = cm.build_proxy_target("orders", "/v1/orders", "limit=5", services=svcs)
        self.assertIsNone(e_ok)
        self.assertEqual(t_ok, "https://api.example.com/v1/orders?limit=5")
        _, _, e_trav = cm.build_proxy_target("orders", "/../etc/passwd", services=svcs)
        self.assertEqual(e_trav[0], 400)
        _, _, e_unk = cm.build_proxy_target("unknown_svc", "/x", services=svcs)
        self.assertEqual(e_unk[0], 403)
        self.assertNotIn("supersecret123", cm.redact_secrets("fail supersecret123!", {"K": "supersecret123"}))
        self.assertLessEqual(len(cm.truncate_text("A" * 10000, 3000)), 3060)

        # 3) Live loopback proxy auth gate (403 without token)
        srv = ThreadingHTTPServer(("127.0.0.1", 0), cm.make_proxy_handler(services_fn=lambda: svcs, secrets_fn=lambda: {"ORD_KEY": "secret-xyz"}))
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            import urllib.error
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/internal-proxy/orders/v1/orders", timeout=5)
            self.assertEqual(ctx.exception.code, 403)
        finally:
            srv.shutdown()
            srv.server_close()

        # 4) Gateway opt-in route present in both go_edge and relay_server
        ge = open(os.path.join(ROOT, "MI50_Relay_Hub", "go_edge", "main.go"), encoding="utf-8").read()
        rs = open(os.path.join(ROOT, "MI50_Relay_Hub", "relay_server.py"), encoding="utf-8").read()
        self.assertIn("local-gguf-codemode", ge)
        self.assertIn("local-gguf-codemode", rs)

    def test_23_codemode_auto_routing_and_ui(self):
        cm_dir = os.path.join(ROOT, "MI50_CodeMode")
        if cm_dir not in sys.path:
            sys.path.insert(0, cm_dir)
        import codemode_server as cm

        # Strategy resolution (Cloudflare 8-service crossover rule) + --no-check + direct_return parser
        small_svcs = {f"s{i}": {"enabled": True} for i in range(3)}
        big_svcs = {f"s{i}": {"enabled": True} for i in range(10)}
        self.assertEqual(cm.resolve_strategy("auto", small_svcs), "direct_sdk")
        self.assertEqual(cm.resolve_strategy("auto", big_svcs), "two_step")
        self.assertEqual(cm.resolve_strategy("direct_return", big_svcs), "direct_return")
        self.assertIn("--no-check", cm.build_deno_cmd("/tmp/t.ts", deno_bin="deno", proxy_port=8090))
        self.assertEqual(cm._extract_direct_final('{"__cm_final": true, "answer": "8662"}'), "8662")
        self.assertIsNone(cm._extract_direct_final('{"ok": true, "data": 123}'))
        cm_src = open(os.path.join(cm_dir, "codemode_server.py"), encoding="utf-8").read()
        self.assertIn("raw_max_tok if raw_max_tok > 0 else MIN_CODE_MAX_TOKENS", cm_src)

        ge = open(os.path.join(ROOT, "MI50_Relay_Hub", "go_edge", "main.go"), encoding="utf-8").read()
        rs = open(os.path.join(ROOT, "MI50_Relay_Hub", "relay_server.py"), encoding="utf-8").read()
        ua = open(os.path.join(ROOT, "MI50_Relay_Hub", "ubuntu_agent.py"), encoding="utf-8").read()
        self.assertIn("func shouldRouteCodeMode(", ge)
        self.assertIn("X-MI50-CodeMode", ge)
        self.assertIn("X-MI50-CodeMode-Strategy", ge)
        self.assertIn('id="cmEnableSw"', rs)
        self.assertIn('id="cmModeSel"', rs)
        self.assertIn('id="cmStrategySel"', rs)
        self.assertIn("def load_codemode_status(", ua)
        self.assertIn('if cmd == "codemode_set_config":', ua)

    def test_24_autocont_and_compaction(self):
        ac_src = open(os.path.join(ROOT, "MI50_Relay_Hub", "go_edge", "auto_cont.go"), encoding="utf-8").read()
        rs = open(os.path.join(ROOT, "MI50_Relay_Hub", "relay_server.py"), encoding="utf-8").read()
        ua = open(os.path.join(ROOT, "MI50_Relay_Hub", "ubuntu_agent.py"), encoding="utf-8").read()
        self.assertIn("func runLlamaAutoContStream(", ac_src)
        self.assertIn("func maybeCompactPayload(", ac_src)
        self.assertIn("func safeCompactSplitIndex(", ac_src)
        self.assertNotIn("atomic.Int64", ac_src)
        self.assertIn('id="acContSw"', rs)
        self.assertIn('id="acCompSw"', rs)
        self.assertIn("def load_autocont_status(", ua)
        self.assertIn('if cmd == "autocont_set_config":', ua)


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(TestMi50Core)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    raise SystemExit(0 if result.wasSuccessful() else 1)
