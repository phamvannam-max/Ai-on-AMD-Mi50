#!/usr/bin/env python3
"""
09_mi50_boot_guardian.py - Chuong trinh tu dong bao ve & khoi phuc card AMD MI50 (1002:66a1)
moi khi tat/khoi dong lai may Ubuntu tren main X99.

Chuc nang:
  1. --install : Cai dat tham so chong treo reset vao GRUB + modprobe.d + 2 service systemd:
       - mi50-boot-guardian.service     (chay khi bat may: rescan PCIe / go-nap lai card loi)
       - mi50-shutdown-clean.service    (chay truoc reboot/poweroff: xa VRAM/ROCm sach se)
  2. --phase boot     : Kiem tra so card MI50 nhan duoc, tu dong rescan/rebind neu thieu card.
  3. --phase shutdown : Dung sach llama-server/lms/ROCm va luu so card hien tai truoc khi tat.
  4. --status         : Xem trang thai card, GRUB flags va log gan nhat.
  5. --reset-count    : Dat lai moc so card ky vong bang so card hien tai (khi thao bot card).
"""

import argparse
import glob
import json
import os
import re
import subprocess
import sys
import time

STATE_FILE = "/var/lib/mi50_guardian_state.json"
LOG_FILE = "/var/log/mi50_guardian.log"
GRUB_FILE = "/etc/default/grub"
MODPROBE_FILE = "/etc/modprobe.d/amdgpu-mi50.conf"

REQUIRED_KERNEL_FLAGS = [
    "pcie_aspm=off",
    "amdgpu.runpm=0",
    "amdgpu.aspm=0",
    "amdgpu.bapm=0",
    "amdgpu.gpu_recovery=1",
    "amdgpu.ppfeaturemask=0xffffffff",
    "iommu=pt",
    "reboot=cold,pci",
]

REMOVE_KERNEL_FLAGS = {"pci=realloc"}
MIN_CARD_POWER_W = 120   # Muc san bao ve nhiet trong dai ha nhiet 120W-190W/card
MAX_CARD_POWER_W = 190   # Muc cong suat mac dinh khi mat (190W/card = tran VBIOS D1640700)
VBIOS_MAX_POWER_W = 190  # Gioi han vat ly VBIOS MI50 / Pro VII (D1640700)


def log_msg(msg: str):
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line, flush=True)
    for target in (LOG_FILE, os.path.expanduser("~/mi50_guardian.log")):
        try:
            with open(target, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


def run_cmd(cmd: list, timeout: int = 15):
    try:
        p = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except Exception as e:
        return 1, "", str(e)


def read_text(path: str, default: str = "") -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return default


def write_text(path: str, content: str) -> bool:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return True
    except Exception:
        return False


def _read_link_pair(dev_path: str):
    """Doc (speed_gt, width) tu sysfs current_link_speed / current_link_width."""
    spd_raw = read_text(os.path.join(dev_path, "current_link_speed"), "")
    wid_raw = read_text(os.path.join(dev_path, "current_link_width"), "")
    spd = 0.0
    wid = 0
    m_s = re.search(r"([0-9]+(?:\.[0-9]+)?)", spd_raw)
    if m_s:
        try:
            spd = float(m_s.group(1))
        except Exception:
            spd = 0.0
    m_w = re.search(r"([0-9]+)", wid_raw)
    if m_w:
        try:
            wid = int(m_w.group(1))
        except Exception:
            wid = 0
    return spd, wid


def _calc_pcie_bw_gbps(spd_gt: float, width: int) -> float:
    if spd_gt <= 0 or width <= 0:
        return 0.0
    per_lane = 1.969 if spd_gt >= 16.0 else (0.985 if spd_gt >= 8.0 else (0.5 if spd_gt >= 5.0 else 0.25))
    return round(per_lane * width, 2)


def _get_effective_pcie_link(dev_dir: str) -> tuple:
    """Tra ve (slot_speed_gt, slot_width, bw_gbps, label) theo nut that thap nhat tu GPU -> cau -> Root Port."""
    paths = [dev_dir]
    try:
        real_dev = os.path.realpath(dev_dir)
        cur = os.path.dirname(real_dev)
        for _ in range(3):
            if os.path.exists(os.path.join(cur, "current_link_speed")):
                paths.append(cur)
            cur = os.path.dirname(cur)
    except Exception:
        pass
    pairs = [_read_link_pair(p) for p in paths]
    valid_pairs = [(s, w) for s, w in pairs if s > 0 and w > 0]
    if not valid_pairs:
        return 0.0, 0, 0.0, "Unknown x0"
    min_spd = min(s for s, _ in valid_pairs)
    min_wid = min(w for _, w in valid_pairs)
    bw = _calc_pcie_bw_gbps(min_spd, min_wid)
    return min_spd, min_wid, bw, f"{min_spd} GT/s PCIe x{min_wid} (~{bw} GB/s)"


def scan_mi50_cards():
    """Tra ve danh sach card MI50 (1002:66a1) va trang thai gan driver amdgpu."""
    cards = []
    for dev in sorted(glob.glob("/sys/bus/pci/devices/0000:*/")):
        did = read_text(os.path.join(dev, "device")).lower()
        vid = read_text(os.path.join(dev, "vendor")).lower()
        if "66a1" not in did or (vid and "1002" not in vid):
            continue
        bdf = os.path.basename(dev.rstrip("/"))
        vram_path = os.path.join(dev, "mem_info_vram_total")
        vram_mib = 0
        has_vram = False
        if os.path.exists(vram_path):
            try:
                vram_mib = int(read_text(vram_path, "0")) // (1024 * 1024)
                has_vram = vram_mib > 0
            except Exception:
                pass
        driver_link = os.path.join(dev, "driver")
        driver_name = os.path.basename(os.path.realpath(driver_link)) if os.path.islink(driver_link) else ""
        slot_spd, slot_wid, bw_gbps, link_lbl = _get_effective_pcie_link(dev)
        cards.append({
            "bdf": bdf,
            "driver": driver_name,
            "has_vram": has_vram,
            "vram_mib": vram_mib,
            "slot_speed": slot_spd,
            "slot_width": slot_wid,
            "bw_gbps": bw_gbps,
            "link": link_lbl,
        })
    return cards


def parse_pp_dpm_pcie(txt: str) -> list:
    """Phan tich bang pp_dpm_pcie cua amdgpu -> list[(idx, spd_gt, width, bw_gbps, active)]."""
    out = []
    for line in (txt or "").splitlines():
        m = re.match(r"^\s*(\d+)\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*GT/s,\s*x(\d+)(?:\s+\S+)*?(\s+\*)?\s*$", line, re.IGNORECASE)
        if not m:
            continue
        idx = int(m.group(1))
        spd = float(m.group(2))
        wid = int(m.group(3))
        bw = _calc_pcie_bw_gbps(spd, wid)
        out.append((idx, spd, wid, bw, bool(m.group(4))))
    return sorted(out, key=lambda x: (x[3], x[0]))


def equalize_pcie_for_x4(cards: list, state: dict = None, dev_root: str = "/sys/bus/pci/devices") -> dict:
    """Neu phat hien card cam khe PCIe x4 (hoac lech >= 2x bang thong), tu ha cac card con lai xuong muc PCIe DPM thap nhat co the nhan."""
    healthy = [c for c in cards if c.get("has_vram") and c.get("slot_width", 0) > 0 and c.get("bw_gbps", 0) > 0]
    if len(healthy) < 2:
        return {"active": False, "reason": "need_at_least_2_healthy_gpus", "changes": []}

    min_wid = min(c["slot_width"] for c in healthy)
    min_bw = min(c["bw_gbps"] for c in healthy)
    max_bw = max(c["bw_gbps"] for c in healthy)
    asymmetric = (min_wid <= 4) or (min_bw > 0 and max_bw / min_bw >= 2.0)

    if not asymmetric:
        restored = []
        if isinstance(state, dict) and state.get("pcie_equalization", {}).get("active"):
            for c in healthy:
                dpm_lvl = os.path.join(dev_root, c["bdf"], "power_dpm_force_performance_level")
                if os.path.exists(dpm_lvl) and read_text(dpm_lvl) == "manual":
                    if write_text(dpm_lvl, "auto\n"):
                        restored.append(c["bdf"])
        return {"active": False, "min_width": min_wid, "min_bw_gbps": min_bw, "restored": restored, "changes": []}

    changes = []
    for c in healthy:
        is_slow_slot = (c["slot_width"] <= min_wid) and (c["bw_gbps"] <= min_bw * 1.15)
        if is_slow_slot:
            changes.append({"bdf": c["bdf"], "role": "lowest_slot", "bw_gbps": c["bw_gbps"], "action": "keep_anchor"})
            continue

        dev_dir = os.path.join(dev_root, c["bdf"])
        dpm_lvl = os.path.join(dev_dir, "power_dpm_force_performance_level")
        dpm_pcie = os.path.join(dev_dir, "pp_dpm_pcie")
        states = parse_pp_dpm_pcie(read_text(dpm_pcie, ""))
        if not states or not os.path.exists(dpm_lvl):
            changes.append({"bdf": c["bdf"], "role": "fast_card", "action": "pp_dpm_pcie_unavailable_use_rocm_throttle"})
            continue

        # Chon muc bang thong thap nhat card/khe nhan duoc (uu tien >= 0.9 GB/s de tranh x1 qua nghen neu co muc x4/2.5GT)
        viable = [s for s in states if s[3] >= 0.9]
        target = viable[0] if viable else states[0]
        t_idx, t_spd, t_wid, t_bw, _ = target
        ok_lvl = write_text(dpm_lvl, "manual\n")
        ok_pcie = write_text(dpm_pcie, f"{t_idx}\n") if ok_lvl else False
        changes.append({
            "bdf": c["bdf"],
            "role": "fast_card_clamped" if ok_pcie else "fast_card_clamp_failed",
            "from_bw_gbps": c["bw_gbps"],
            "target_idx": t_idx,
            "target_link": f"{t_spd} GT/s x{t_wid} (~{t_bw} GB/s)",
            "ok": ok_pcie,
        })

    return {
        "active": True,
        "min_width": min_wid,
        "min_bw_gbps": min_bw,
        "max_bw_gbps": max_bw,
        "changes": changes,
    }


def load_state() -> dict:
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"expected_cards": 0, "last_cards": []}


def save_state(state: dict):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        log_msg(f"[WARN] Khong luu duoc {STATE_FILE}: {e}")


def update_grub_text(grub_text: str) -> tuple:
    """Them cac tham so chong treo MI50 vao GRUB_CMDLINE_LINUX_DEFAULT (idempotent)."""
    m = re.search(r'^(GRUB_CMDLINE_LINUX_DEFAULT=")([^"]*)(")', grub_text, flags=re.MULTILINE)
    if not m:
        return grub_text, False
    existing = m.group(2).split()
    changed = False
    filtered = [tok for tok in existing if tok not in REMOVE_KERNEL_FLAGS]
    if len(filtered) != len(existing):
        existing = filtered
        changed = True
    for flag in REQUIRED_KERNEL_FLAGS:
        key = flag.split("=")[0]
        matched_idx = next((i for i, tok in enumerate(existing) if tok.split("=")[0] == key), None)
        if matched_idx is None:
            existing.append(flag)
            changed = True
        elif existing[matched_idx] != flag:
            existing[matched_idx] = flag
            changed = True
    if not changed:
        return grub_text, False
    new_line = f'{m.group(1)}{" ".join(existing)}{m.group(3)}'
    updated = grub_text[:m.start()] + new_line + grub_text[m.end():]
    return updated, True


def stop_gpu_workloads():
    """Giai phong sach llama-server, LM Studio va tien trinh giu /dev/kfd truoc khi reset/tat may."""
    for unit in ("mi50-ai.service", "mi50-ubuntu-agent.service"):
        run_cmd(["systemctl", "stop", unit], timeout=8)
    run_cmd(["bash", "-c", "lms unload --all 2>/dev/null || true; lms daemon down 2>/dev/null || true"], timeout=8)
    run_cmd(["pkill", "-TERM", "-x", "llama-server"], timeout=5)
    time.sleep(1.5)
    run_cmd(["pkill", "-KILL", "-x", "llama-server"], timeout=5)
    run_cmd(["bash", "-c", "fuser -k -TERM /dev/kfd 2>/dev/null || true"], timeout=5)
    run_cmd(["sync"], timeout=5)


def detect_above4g_bar_issue(dmesg_txt: str, cards: list, expected: int) -> str:
    """Phat hien loi thieu Above 4G Decoding / tran cua so MMIO PCIe BAR hoac rot card sau warm reboot."""
    healthy = [c for c in cards if c.get("has_vram")]
    low = (dmesg_txt or "").lower()
    bar_patterns = (
        "no compatible bridge window",
        "failed to assign",
        "cannot allocate",
        "not enough mmio",
        "resource collision",
        "can't assign",
        "out of pci mem",
    )
    has_bar_err = any(re.search(pat, low) for pat in bar_patterns)
    if has_bar_err:
        return (
            "Phat hien loi cap phat PCIe BAR/MMIO trong kernel! "
            "Kiem tra BIOS Main X99: bat Above 4G Decoding = Enabled, tat Re-Size BAR = Disabled, "
            "CSM = Disabled, PCIe = Gen3, roi tat han nguon (poweroff) 15 giay bat lai."
        )
    if expected > 0 and len(healthy) < expected:
        if len(cards) < expected:
            return (
                f"Chi thay {len(cards)}/{expected} card MI50 o tang PCIe (card bi an tu BIOS POST). "
                "Tren X99: bat Above 4G Decoding = Enabled, Re-Size BAR = Disabled, dung Cold Shutdown (tat nguon 15s) thay vi warm reboot, va kiem tra day nguon 8-pin + khe PCIe."
            )
        return (
            f"Thay {len(cards)} card nhung chi {len(healthy)} card nap duoc VRAM. "
            "Thu chay 'sudo python3 09_mi50_boot_guardian.py --rescan' hoac poweroff 15s bat lai."
        )
    return ""


def phase_shutdown():
    log_msg("=== [SHUTDOWN] Giai phong GPU MI50 & luu trang thai truoc khi tat/reboot ===")
    stop_gpu_workloads()
    cards = scan_mi50_cards()
    healthy = [c for c in cards if c["has_vram"]]
    state = load_state()
    prev_exp = int(state.get("expected_cards", 0))
    new_exp = max(prev_exp, len(healthy), len(cards))
    state["expected_cards"] = new_exp
    state["last_cards"] = cards
    state["last_shutdown"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_state(state)
    log_msg(f"[SHUTDOWN] Da dung workload GPU. So card hien co: {len(cards)} (ky vong lan boot toi: {new_exp}).")


def force_pci_power_on(bdf: str):
    """Tat che do ngu dong D3cold/runtime-PM tren card MI50, cau PCIe 14a0/14a1 va Root Port."""
    dev_dir = f"/sys/bus/pci/devices/{bdf}"
    try:
        real_path = os.path.realpath(dev_dir)
    except Exception:
        real_path = dev_dir
    cur = real_path
    for _ in range(5):
        if not cur or cur == "/sys/devices":
            break
        ctrl = os.path.join(cur, "power", "control")
        d3 = os.path.join(cur, "d3cold_allowed")
        if os.path.exists(ctrl):
            write_text(ctrl, "on\n")
        if os.path.exists(d3):
            write_text(d3, "0\n")
        cur = os.path.dirname(cur)


def find_mi50_upstream_bridge(bdf: str) -> str:
    """Tim cau PCIe noi bo cua MI50 (1002:14a0) hoac Root Port cha de reset toan nhanh."""
    try:
        real_dev = os.path.realpath(f"/sys/bus/pci/devices/{bdf}")
        p1 = os.path.dirname(real_dev)
        p2 = os.path.dirname(p1)
        for cand in (p2, p1):
            vid = read_text(os.path.join(cand, "vendor")).lower()
            did = read_text(os.path.join(cand, "device")).lower()
            if "1002" in vid and ("14a0" in did or "14a1" in did):
                return os.path.basename(cand)
    except Exception:
        pass
    return ""


def wait_for_amdgpu_probe(expected: int, timeout_s: float = 8.0):
    """Cho kernel nap xong amdgpu (tranh bao sai khi boot song song nhieu card)."""
    deadline = time.time() + timeout_s
    cards = scan_mi50_cards()
    while time.time() < deadline:
        healthy = [c for c in cards if c["has_vram"]]
        if len(healthy) >= expected and all(c["has_vram"] for c in cards):
            return cards
        if not any(not c["has_vram"] for c in cards) and len(cards) >= expected:
            return cards
        time.sleep(1.0)
        cards = scan_mi50_cards()
    return cards


def try_pci_recovery(cards: list, expected: int):
    """Thu phuc hoi card bi thieu hoac treo amdgpu bang phan mem (power on / rescan / reset / bridge-rescan / modprobe)."""
    for c in cards:
        force_pci_power_on(c["bdf"])

    broken = [c for c in cards if not c["has_vram"]]
    if len(cards) < expected or broken:
        log_msg(f"[BOOT] Phat hien bat thuong ({len(cards)}/{expected} card, {len(broken)} card loi driver). Dang rescan PCIe...")
        write_text("/sys/bus/pci/rescan", "1\n")
        time.sleep(2.5)
        cards = scan_mi50_cards()
        for c in cards:
            force_pci_power_on(c["bdf"])
        broken = [c for c in cards if not c["has_vram"]]

    if broken:
        for c in broken:
            bdf = c["bdf"]
            log_msg(f"[BOOT] Thu bind/reset/remove-rescan card loi: {bdf} ...")
            if not c["driver"]:
                write_text("/sys/bus/pci/drivers/amdgpu/bind", bdf + "\n")
                time.sleep(1.5)
                if scan_mi50_cards() and all(x["has_vram"] for x in scan_mi50_cards() if x["bdf"] == bdf):
                    continue
            write_text(f"/sys/bus/pci/devices/{bdf}/remove", "1\n")
            time.sleep(1.0)
        write_text("/sys/bus/pci/rescan", "1\n")
        cards = wait_for_amdgpu_probe(expected, timeout_s=5.0)
        broken = [c for c in cards if not c["has_vram"]]

    if broken:
        bridges = []
        for c in broken:
            br = find_mi50_upstream_bridge(c["bdf"])
            if br and br not in bridges:
                bridges.append(br)
        if bridges:
            for br in bridges:
                log_msg(f"[BOOT] Thu reset cau PCIe noi bo MI50 ({br}) -> rescan...")
                write_text(f"/sys/bus/pci/devices/{br}/remove", "1\n")
                time.sleep(1.0)
            write_text("/sys/bus/pci/rescan", "1\n")
            cards = wait_for_amdgpu_probe(expected, timeout_s=6.0)
            broken = [c for c in cards if not c["has_vram"]]

    if broken:
        log_msg("[BOOT] Thu nap lai module amdgpu (modprobe amdgpu)...")
        run_cmd(["modprobe", "amdgpu"], timeout=15)
        cards = wait_for_amdgpu_probe(expected, timeout_s=4.0)

    for c in cards:
        force_pci_power_on(c["bdf"])
    return cards


def enforce_single_ai_controller():
    """Chan xung dot tu mi50-ai.service va LM Studio (lms/llmster) de chi dung 1 trinh dieu khien duy nhat."""
    for act in (["systemctl", "disable", "--now", "mi50-ai.service"], ["systemctl", "mask", "mi50-ai.service"]):
        run_cmd(act, timeout=8)
    run_cmd(["bash", "-c", "lms unload --all 2>/dev/null || true; lms daemon down 2>/dev/null || true; pkill -9 -x llmster 2>/dev/null || true; pkill -9 -x lm-studio 2>/dev/null || true; pkill -9 -f '/04_web_dashboard\\.py' 2>/dev/null || true"], timeout=8)


def enforce_max_power_cap(cards: list, max_w: int = MAX_CARD_POWER_W) -> list:
    """Dat cong suat mac dinh 190W/card luc boot (khong vuot tran VBIOS 190W, ton trong power1_cap_min)."""
    req_w = max(MIN_CARD_POWER_W, min(int(max_w), MAX_CARD_POWER_W))
    limit_uw = req_w * 1000000
    notes = []
    for c in cards:
        if not c.get("has_vram"):
            continue
        for pcap_path in sorted(glob.glob(f"/sys/bus/pci/devices/{c['bdf']}/hwmon/hwmon*/power1_cap")):
            try:
                hw_dir = os.path.dirname(pcap_path)
                min_hw_uw = int(read_text(os.path.join(hw_dir, "power1_cap_min"), "0") or 0)
                max_hw_uw = int(read_text(os.path.join(hw_dir, "power1_cap_max"), "0") or 0)
                cur_uw = int(read_text(pcap_path, "0") or 0)
                target_uw = max(min_hw_uw, limit_uw)
                if max_hw_uw > 0:
                    target_uw = min(target_uw, max_hw_uw)
                if cur_uw != target_uw:
                    if write_text(pcap_path, str(target_uw)):
                        notes.append(f"{c['bdf']}: power1_cap {cur_uw // 1000000}W -> {target_uw // 1000000}W")
                        cur_uw = target_uw
                c["power_cap_w"] = cur_uw // 1000000 if cur_uw > 0 else (target_uw // 1000000)
            except Exception:
                pass
    return notes


def disable_pcie_aspm_l1(cards: list) -> list:
    """Tat cuong buc ASPM L0s/L1 tren MI50 & chuoi bridge/root port (BIOS X99 hay ep L1 du GRUB da tat)."""
    seen_bdfs = []
    for c in cards:
        dev_real = os.path.realpath(f"/sys/bus/pci/devices/{c['bdf']}")
        cur = dev_real
        for _ in range(4):
            bn = os.path.basename(cur)
            if re.match(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]$", bn, re.IGNORECASE) and bn not in seen_bdfs:
                seen_bdfs.append(bn)
            cur = os.path.dirname(cur)

    changes = []
    for bdf in seen_bdfs:
        dev_dir = f"/sys/bus/pci/devices/{bdf}"
        for lfile in ("link/l1_aspm", "link/l0s_aspm"):
            lp = os.path.join(dev_dir, lfile)
            if os.path.exists(lp) and read_text(lp) != "0":
                write_text(lp, "0\n")
        rc, out, _ = run_cmd(["setpci", "-s", bdf, "CAP_EXP+0x10.b"], timeout=5)
        if rc == 0 and out:
            try:
                val = int(out.strip().splitlines()[-1], 16)
                if val & 0x03:
                    new_val = val & ~0x03
                    wrc, _, _ = run_cmd(["setpci", "-s", bdf, f"CAP_EXP+0x10.b={new_val:02x}"], timeout=5)
                    if wrc == 0:
                        changes.append(f"{bdf}: ASPM 0x{val:02x}->0x{new_val:02x}")
            except Exception:
                pass
    return changes


def phase_boot():
    log_msg("=== [BOOT] Kiem tra & phuc hoi card MI50 khi khoi dong ===")
    enforce_single_ai_controller()
    state = load_state()
    expected = max(1, int(state.get("expected_cards", 0)))
    cards = wait_for_amdgpu_probe(expected, timeout_s=6.0)
    healthy = [c for c in cards if c["has_vram"]]

    if len(cards) > expected:
        expected = len(cards)

    if len(healthy) < expected or any(not c["has_vram"] for c in cards):
        cards = try_pci_recovery(cards, expected)
        healthy = [c for c in cards if c["has_vram"]]
    else:
        for c in cards:
            force_pci_power_on(c["bdf"])

    aspm_notes = disable_pcie_aspm_l1(cards)
    for an in aspm_notes:
        log_msg(f"[ASPM-OFF] {an}")
    eq_info = equalize_pcie_for_x4(cards, state=state)
    pwr_notes = enforce_max_power_cap(cards, max_w=MAX_CARD_POWER_W)
    for pn in pwr_notes:
        log_msg(f"[POWER-GUARD] {pn} (tran toi da {MAX_CARD_POWER_W}W/card)")
    if eq_info.get("active"):
        log_msg(f"[PCIE-SYNC] Phat hien card khe thap (x{eq_info['min_width']} ~{eq_info['min_bw_gbps']} GB/s). Da ha bang thong cac card con lai ve muc thap nhat:")
        for ch in eq_info.get("changes", []):
            log_msg(f"  * {ch['bdf']}: {ch.get('role')} -> {ch.get('target_link', ch.get('action'))}")
    elif eq_info.get("restored"):
        log_msg(f"[PCIE-SYNC] Cac card da dong deu, khoi phuc DPM auto cho: {', '.join(eq_info['restored'])}")

    state["expected_cards"] = max(expected, len(healthy))
    state["last_cards"] = cards
    state["pcie_equalization"] = eq_info
    state["last_boot"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_state(state)

    for c in cards:
        log_msg(f"  -> Card {c['bdf']}: driver={c['driver'] or 'NONE'} | VRAM={c['vram_mib']} MiB | link={c['link']}")

    _, dmesg_out, _ = run_cmd(["bash", "-c", "dmesg | grep -iE '1002|66a1|amdgpu.*(err|fail|psp)|BAR|AER|pcieport|bridge window|cannot allocate' | tail -n 16"], timeout=8)
    bios_warn = detect_above4g_bar_issue(dmesg_out, cards, expected)
    state["bios_warning"] = bios_warn
    save_state(state)

    if len(healthy) >= expected and expected > 0 and not bios_warn:
        log_msg(f"[PASS] San sang {len(healthy)}/{expected} card MI50!")
        return 0

    log_msg(f"[WARN] Chi nhan {len(healthy)}/{expected} card MI50 sau khi rescan phan mem!")
    if bios_warn:
        log_msg(f"[BIOS-ABOVE4G] {bios_warn}")
    if dmesg_out:
        log_msg("[DMESG]\n" + dmesg_out)
    return 0


def phase_rescan():
    """Quet & phuc hoi nong card MI50 bi rot driver/PCIe ma khong can reboot."""
    log_msg("=== [RESCAN] Dang thu quet & phuc hoi card MI50 ===")
    state = load_state()
    expected = max(1, int(state.get("expected_cards", 0)))
    cards = scan_mi50_cards()
    cards = try_pci_recovery(cards, expected)
    disable_pcie_aspm_l1(cards)
    eq_info = equalize_pcie_for_x4(cards, state=state)
    enforce_max_power_cap(cards, max_w=MAX_CARD_POWER_W)
    healthy = [c for c in cards if c["has_vram"]]
    _, dmesg_out, _ = run_cmd(["bash", "-c", "dmesg | grep -iE '1002|66a1|amdgpu.*(err|fail|psp)|BAR|AER|pcieport|bridge window|cannot allocate' | tail -n 16"], timeout=8)
    bios_warn = detect_above4g_bar_issue(dmesg_out, cards, expected)
    state["last_cards"] = cards
    state["pcie_equalization"] = eq_info
    state["bios_warning"] = bios_warn
    save_state(state)
    print(f"Detected: {len(cards)} PCI | Healthy: {len(healthy)}/{expected} VRAM OK")
    if bios_warn:
        print("[BIOS-ABOVE4G]", bios_warn)
    return 0 if len(healthy) >= expected else 1


def install_all(script_path: str):
    if os.geteuid() != 0:
        print("[LOI] Hay chay voi sudo: sudo python3 09_mi50_boot_guardian.py --install")
        sys.exit(1)

    log_msg("-> [1/4] Kiem tra & cap nhat GRUB chong treo reset MI50...")
    grub_txt = read_text(GRUB_FILE)
    if grub_txt:
        new_grub, changed = update_grub_text(grub_txt)
        if changed:
            if not os.path.exists(GRUB_FILE + ".bak_guardian"):
                write_text(GRUB_FILE + ".bak_guardian", grub_txt)
            write_text(GRUB_FILE, new_grub)
            rc, out, err = run_cmd(["update-grub"], timeout=60)
            log_msg(f"   Da cap nhat GRUB & update-grub (rc={rc}). Can reboot 1 lan de ap dung tham so moi.")
        else:
            log_msg("   GRUB da co du tham so bao ve MI50.")

    log_msg("-> [2/4] Ghi cau hinh driver /etc/modprobe.d/amdgpu-mi50.conf & cap nhat initramfs...")
    modprobe_cfg = "options amdgpu runpm=0 aspm=0 bapm=0 gpu_recovery=1 ppfeaturemask=0xffffffff\n"
    if read_text(MODPROBE_FILE) != modprobe_cfg.strip():
        write_text(MODPROBE_FILE, modprobe_cfg)
        rc_init, _, _ = run_cmd(["update-initramfs", "-u"], timeout=120)
        log_msg(f"   Da cap nhat initramfs cho amdgpu (rc={rc_init}).")

    log_msg("-> [3/4] Tao service systemd cho Boot Guardian & Shutdown Clean...")
    boot_unit = f"""[Unit]
Description=AMD MI50 Boot PCIe Guardian (Auto-Rescan & Driver Recovery)
After=systemd-udev-settle.service local-fs.target
Before=mi50-fan.service mi50-ubuntu-agent.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -u {script_path} --phase boot
RemainAfterExit=yes
TimeoutStartSec=45

[Install]
WantedBy=multi-user.target
"""
    shutdown_unit = f"""[Unit]
Description=AMD MI50 Clean GPU/ROCm Before Reboot or Poweroff
DefaultDependencies=no
Before=shutdown.target reboot.target halt.target poweroff.target

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -u {script_path} --phase shutdown
TimeoutStartSec=25

[Install]
WantedBy=halt.target reboot.target shutdown.target poweroff.target
"""
    write_text("/etc/systemd/system/mi50-boot-guardian.service", boot_unit)
    write_text("/etc/systemd/system/mi50-shutdown-clean.service", shutdown_unit)

    cards = scan_mi50_cards()
    healthy = [c for c in cards if c["has_vram"]]
    state = load_state()
    state["expected_cards"] = max(int(state.get("expected_cards", 0)), len(healthy), len(cards))
    state["last_cards"] = cards
    save_state(state)

    log_msg("-> [4/4] Kich hoat service & chay kiem tra ngay...")
    run_cmd(["systemctl", "daemon-reload"])
    run_cmd(["systemctl", "enable", "mi50-boot-guardian.service", "mi50-shutdown-clean.service"])
    run_cmd(["systemctl", "start", "mi50-boot-guardian.service"], timeout=45)
    log_msg(f"[OK] Da cai xong MI50 Boot Guardian! So card dang ghi nhan: {len(healthy)} (moc ky vong: {state['expected_cards']}).")


def set_mi50_dpm_profile(mode: str = "high") -> dict:
    """Dat muc xung HBM2/GPU DPM ('high' khi chay AI de giu HBM2 1000MHz ~1TB/s, 'auto' khi nghi).
    KHONG bao gio vuot tran cong suat an toan MAX_CARD_POWER_W (190W/card)."""
    target = "high" if str(mode or "").strip().lower() == "high" else "auto"
    updated = []
    for c in scan_mi50_cards():
        if not c.get("has_vram"):
            continue
        bdf = c["bdf"]
        dpm_path = f"/sys/bus/pci/devices/{bdf}/power_dpm_force_performance_level"
        if os.path.exists(dpm_path):
            try:
                with open(dpm_path, "w", encoding="utf-8") as f:
                    f.write(target + "\n")
                updated.append({"bdf": bdf, "dpm": target, "ok": True})
            except Exception as e:
                updated.append({"bdf": bdf, "dpm": target, "ok": False, "err": str(e)})
    return {"mode": target, "max_power_w": MAX_CARD_POWER_W, "cards": updated}


def show_status():
    cards = scan_mi50_cards()
    state = load_state()
    cmdline = read_text("/proc/cmdline")
    missing_flags = [f for f in REQUIRED_KERNEL_FLAGS if f not in cmdline]
    print(f"Expected cards : {state.get('expected_cards', 0)}")
    print(f"Detected cards : {len(cards)} ({sum(1 for c in cards if c['has_vram'])} healthy)")
    for c in cards:
        pcap_paths = sorted(glob.glob(f"/sys/bus/pci/devices/{c['bdf']}/hwmon/hwmon*/power1_cap"))
        pcap_w = f"{int(read_text(pcap_paths[0], '0') or 0) // 1000000}W" if pcap_paths else "?"
        print(f"  - {c['bdf']}: driver={c['driver'] or 'NONE'} | VRAM={c['vram_mib']} MiB | Cap={pcap_w} (mac dinh {MAX_CARD_POWER_W}W | bao ve nhiet {MIN_CARD_POWER_W}-{MAX_CARD_POWER_W}W) | {c['link']}")
    print(f"GRUB flags OK  : {not missing_flags}" + (f" (Thieu khi boot hien tai: {missing_flags})" if missing_flags else ""))
    eq = state.get("pcie_equalization") or {}
    if eq.get("active"):
        print(f"PCIe x4 Sync   : ACTIVE (min x{eq.get('min_width')} ~{eq.get('min_bw_gbps')} GB/s -> cac card con lai da ha ve muc thap nhat)")
    else:
        print("PCIe x4 Sync   : OFF (bang thong cac card dong deu)")
    print(f"Last shutdown  : {state.get('last_shutdown', 'Chua co')}")
    print(f"Last boot      : {state.get('last_boot', 'Chua co')}")
    if state.get("bios_warning"):
        print(f"BIOS Warning   : {state['bios_warning']}")


def main():
    ap = argparse.ArgumentParser(description="MI50 Boot & Shutdown Guardian")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--phase", choices=["boot", "shutdown"])
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--rescan", action="store_true", help="Quet lai PCIe & phuc hoi nong card MI50")
    ap.add_argument("--equalize-pcie", action="store_true", help="Kiem tra & can bang bang thong khi co card PCIe x4")
    ap.add_argument("--dpm", choices=["high", "auto"], help="Khoa xung HBM2/GPU o muc high (luc chay AI) hoac auto (luc nghi)")
    ap.add_argument("--reset-count", action="store_true")
    args = ap.parse_args()

    if args.install:
        install_all(os.path.abspath(__file__))
    elif args.phase == "boot":
        sys.exit(phase_boot())
    elif args.phase == "shutdown":
        phase_shutdown()
    elif args.rescan:
        sys.exit(phase_rescan())
    elif args.equalize_pcie:
        cards = scan_mi50_cards()
        st = load_state()
        eq = equalize_pcie_for_x4(cards, state=st)
        st["pcie_equalization"] = eq
        save_state(st)
        print(json.dumps(eq, indent=2))
    elif args.dpm:
        res = set_mi50_dpm_profile(args.dpm)
        print(json.dumps(res, indent=2))
    elif args.reset_count:
        cards = scan_mi50_cards()
        save_state({"expected_cards": len(cards), "last_cards": cards, "reset_at": time.strftime("%Y-%m-%d %H:%M:%S")})
        print(f"Da dat lai moc ky vong = {len(cards)} card.")
    else:
        show_status()


if __name__ == "__main__":
    main()
