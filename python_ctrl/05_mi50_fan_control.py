#!/usr/bin/env python3
"""
05_mi50_fan_control.py - Dieu phoi quat thong minh theo TAI GPU + CONG SUAT + NHIET DO AMD MI50 tren main X99.
- Giam sat ca 3 cam bien: Edge (temp1), Junction/Hotspot (temp2), HBM2 Memory (temp3, crit=94C).
- Ket hop GPU/Memory Busy (%) & Power (Watt) de don dau tai AI (Feed-Forward), tranh tre nhiet.
- Tang nhanh ngay khi co tai / tang nhiet; giu mat 18s sau tai roi ha em tung buoc nho (-4%/nhip).
- Thoat an toan -> tra cac kenh PWM mainboard X99 ve che do Auto BIOS.
"""

import argparse
import glob
import json
import os
import signal
import sys
import time

FAN_CFG_PATH = os.environ.get("MI50_FAN_CFG", "")
POWER_CFG_PATH = os.environ.get("MI50_POWER_CFG", "")


def _resolve_user_cfg(filename: str) -> str:
    sudo_user = os.environ.get("SUDO_USER", "").strip()
    if sudo_user and sudo_user != "root":
        return os.path.join(os.path.expanduser(f"~{sudo_user}"), filename)
    for hit in sorted(glob.glob(f"/home/*/{filename}")):
        return hit
    return os.path.join(os.path.expanduser("~"), filename)


def load_ui_fan_cfg() -> dict:
    p = FAN_CFG_PATH or _resolve_user_cfg(".mi50_fan_cfg.json")
    try:
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            return {"mode": str(d.get("mode", "auto")).lower(), "manual_pct": max(25, min(100, int(d.get("manual_pct", 65))))}
    except Exception:
        pass
    return {"mode": "auto", "manual_pct": 65}


def load_ui_power_cap(default_w: int = 190) -> int:
    p = POWER_CFG_PATH or _resolve_user_cfg(".mi50_power_cfg.json")
    try:
        if os.path.isfile(p):
            with open(p, "r", encoding="utf-8") as f:
                d = json.load(f)
            return max(120, min(190, int(d.get("cap_w", default_w))))
    except Exception:
        pass
    return default_w

# Duong cong nhiet do rieng tung vung (do C -> % quat) cho cau hinh Can Bang Ly Tuong (MI50 gfx906)
EDGE_CURVE = [(45, 32), (53, 48), (61, 68), (68, 85), (75, 100)]
JUNCTION_CURVE = [(50, 32), (60, 50), (69, 72), (76, 88), (82, 100)]
HBM_CURVE = [(48, 32), (56, 52), (64, 72), (70, 88), (76, 100)]

# San quat don dau theo tai GPU (%) va cong suat PPT (Watt)
LOAD_IDLE_PCT = 32
HOLD_SECONDS = 18.0
COOL_STEP_PCT = 4
DEADBAND_PCT = 3

# Bao ve nhiet dong: mac dinh 190W/card (tran VBIOS), nong tu ha 150W -> 120W
MIN_CARD_POWER_W = 120
MAX_CARD_POWER_W = 190
THERM_CAP_WARN_W = 150
THERM_CAP_CRIT_W = 120
THERM_COOL_HOLD_S = 18.0

RUNNING = True


def handle_exit(signum, frame):
    global RUNNING
    RUNNING = False


signal.signal(signal.SIGINT, handle_exit)
signal.signal(signal.SIGTERM, handle_exit)


def read_int(path: str, default: int = 0) -> int:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return int(f.read().strip())
    except Exception:
        return default


def read_str(path: str, default: str = "") -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception:
        return default


def write_str(path: str, val: str) -> bool:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(val)
        return True
    except Exception:
        return False


def interp_curve(val: float, curve: list) -> int:
    if val <= curve[0][0]:
        return curve[0][1]
    if val >= curve[-1][0]:
        return curve[-1][1]
    for i in range(len(curve) - 1):
        x0, y0 = curve[i]
        x1, y1 = curve[i + 1]
        if x0 <= val <= x1:
            return int(round(y0 + ((val - x0) / (x1 - x0)) * (y1 - y0)))
    return 100


def calc_load_floor(gpu_busy: int, mem_busy: int, power_w: float) -> int:
    """Don dau cong suat AI: vao tai la nang san quat ngay khong cho nong moi chay duoi."""
    busy = max(gpu_busy, mem_busy)
    if busy >= 75 or power_w >= 120.0:
        return 68
    if busy >= 25 or power_w >= 55.0:
        return 52
    if busy >= 8 or power_w >= 30.0:
        return 40
    return LOAD_IDLE_PCT


def read_mi50_metrics() -> list:
    """Doc Edge, Junction, HBM2, GPU%, MEM%, Power(W) cho tat ca card MI50 (1002:66a1)."""
    cards = []
    for dev in sorted(glob.glob("/sys/bus/pci/devices/0000:*/")):
        if "66a1" not in read_str(os.path.join(dev, "device")).lower():
            continue
        bdf = os.path.basename(dev.rstrip("/"))
        edge = junction = hbm = 0
        power_w = 0.0
        pcap_path = ""
        pcap_w = 0
        pcap_min_w = MIN_CARD_POWER_W
        pcap_max_w = MAX_CARD_POWER_W
        for hw in sorted(glob.glob(os.path.join(dev, "hwmon", "hwmon*"))):
            for tf in sorted(glob.glob(os.path.join(hw, "temp*_input"))):
                base = tf[:-6]
                lbl = read_str(base + "_label").lower()
                val = read_int(tf, 0) // 1000
                if not (0 < val < 150):
                    continue
                if lbl == "edge" or (not lbl and tf.endswith("temp1_input")):
                    edge = max(edge, val)
                elif lbl == "junction" or (not lbl and tf.endswith("temp2_input")):
                    junction = max(junction, val)
                elif lbl == "mem" or (not lbl and tf.endswith("temp3_input")):
                    hbm = max(hbm, val)
            for pf in ("power1_input", "power1_average"):
                pp = os.path.join(hw, pf)
                if os.path.exists(pp):
                    uw = read_int(pp, 0)
                    if uw > 0:
                        power_w = max(power_w, uw / 1_000_000.0)
                        break
            cp = os.path.join(hw, "power1_cap")
            if os.path.exists(cp) and not pcap_path:
                pcap_path = cp
                pcap_w = read_int(cp, 0) // 1_000_000
                cmin = os.path.join(hw, "power1_cap_min")
                if os.path.exists(cmin):
                    mw_min = read_int(cmin, 0) // 1_000_000
                    if mw_min > 0:
                        pcap_min_w = max(MIN_CARD_POWER_W, mw_min)
                cm = os.path.join(hw, "power1_cap_max")
                if os.path.exists(cm):
                    mw = read_int(cm, 0) // 1_000_000
                    if mw > 0:
                        pcap_max_w = max(pcap_min_w, min(MAX_CARD_POWER_W, mw))

        gpu_busy = read_int(os.path.join(dev, "gpu_busy_percent"), 0)
        mem_busy = read_int(os.path.join(dev, "mem_busy_percent"), 0)
        cards.append({
            "bdf": bdf,
            "edge": edge,
            "junction": junction,
            "hbm": hbm,
            "gpu_busy": max(0, min(100, gpu_busy)),
            "mem_busy": max(0, min(100, mem_busy)),
            "power_w": round(power_w, 1),
            "pcap_path": pcap_path,
            "pcap_w": pcap_w,
            "pcap_min_w": pcap_min_w,
            "pcap_max_w": pcap_max_w,
        })
    return cards


def compute_desired_percent(cards: list) -> int:
    """Tinh % quat muc tieu tu nhiet (Edge/Junction/HBM2) + san don tai GPU/Watt."""
    if not cards:
        return 65
    best = 0
    has_temp = False
    for c in cards:
        if c["edge"] > 0 or c["junction"] > 0 or c["hbm"] > 0:
            has_temp = True
        p_edge = interp_curve(c["edge"], EDGE_CURVE) if c["edge"] > 0 else LOAD_IDLE_PCT
        p_junc = interp_curve(c["junction"], JUNCTION_CURVE) if c["junction"] > 0 else LOAD_IDLE_PCT
        p_hbm = interp_curve(c["hbm"], HBM_CURVE) if c["hbm"] > 0 else LOAD_IDLE_PCT
        p_load = calc_load_floor(c["gpu_busy"], c["mem_busy"], c["power_w"])
        best = max(best, p_edge, p_junc, p_hbm, p_load)
    return best if has_temp else max(65, best)


def find_pwm_controls(include_cpu_fan: bool = False, include_gpu_pwm: bool = False):
    """Tim tat ca kenh PWM dieu khien duoc tren main X99 (bo qua CPU_FAN & MI50 khong co quat)."""
    controls = []
    for hw in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
        name = read_str(os.path.join(hw, "name"), "unknown")
        if name == "amdgpu" and not include_gpu_pwm:
            continue
        for pwm_path in sorted(glob.glob(os.path.join(hw, "pwm[0-9]"))):
            idx = pwm_path[-1]
            enable_path = os.path.join(hw, f"pwm{idx}_enable")
            fan_input = os.path.join(hw, f"fan{idx}_input")
            rpm = read_int(fan_input, -1) if os.path.exists(fan_input) else -1
            if not include_cpu_fan and name != "amdgpu" and idx == "1":
                continue
            if os.path.exists(enable_path):
                controls.append({
                    "chip": name,
                    "pwm": pwm_path,
                    "enable": enable_path,
                    "rpm_path": fan_input if os.path.exists(fan_input) else None,
                    "rpm": rpm,
                    "orig_enable": read_str(enable_path, "2"),
                })
    return controls


def format_rpm_summary(controls: list) -> str:
    rpms = []
    for c in controls:
        if c["rpm_path"]:
            r = read_int(c["rpm_path"], -1)
            if r > 0:
                rpms.append(f"{os.path.basename(c['rpm_path']).split('_')[0]}={r}RPM")
    return ", ".join(rpms) if rpms else "N/A"


def scan_mode(include_cpu_fan: bool = False, include_gpu_pwm: bool = False):
    print("=== QUET CAM BIEN TAI/NHIET MI50 & CONG QUAT PWM TREN MAIN X99 ===")
    cards = read_mi50_metrics()
    if not cards:
        print("[!] Khong thay card MI50 nao!")
    else:
        for c in cards:
            cap_txt = f" | Cap={c['pcap_w']}W/{c['pcap_max_w']}W" if c.get("pcap_w") else ""
            print(
                f"  GPU {c['bdf']} : Edge={c['edge']}C | Junction={c['junction']}C | HBM2={c['hbm']}C"
                f" | Tai={c['gpu_busy']}% (MEM {c['mem_busy']}%) | {c['power_w']}W{cap_txt}"
            )
        print(f"  -> Muc quat muc tieu de xuat: {compute_desired_percent(cards)}%")

    all_pwms = find_pwm_controls(include_cpu_fan=True, include_gpu_pwm=True)
    if not all_pwms:
        print("\n[!] Khong thay kenh PWM nao! Thu: sudo modprobe nct6775 || sudo modprobe it87")
        return

    active_set = {c["pwm"] for c in find_pwm_controls(include_cpu_fan=include_cpu_fan, include_gpu_pwm=include_gpu_pwm)}
    print("\nCac kenh PWM tim thay:")
    for c in all_pwms:
        rpm_txt = f"{c['rpm']} RPM" if c["rpm"] >= 0 else "N/A"
        tag = "[DIEU KHIEN]" if c["pwm"] in active_set else "[BO QUA]"
        print(f"  - {tag:12s} {c['chip']:8s} | {c['pwm']} | Enable={c['orig_enable']} | {rpm_txt}")


class FanSmoother:
    """Tang nhanh ngay khi nong/co tai, giu mat HOLD_SECONDS roi moi ha em tung buoc nho."""

    def __init__(self, hold_sec: float = HOLD_SECONDS, cool_step: int = COOL_STEP_PCT):
        self.hold_sec = hold_sec
        self.cool_step = cool_step
        self.current_pct = -1
        self.peak_hold_until = 0.0

    def step(self, desired_pct: int, now: float) -> int:
        if self.current_pct < 0:
            self.current_pct = desired_pct
            self.peak_hold_until = now + self.hold_sec
            return self.current_pct

        if desired_pct > self.current_pct:
            self.current_pct = desired_pct
            self.peak_hold_until = now + self.hold_sec
            return self.current_pct

        if desired_pct == self.current_pct:
            if desired_pct >= 50:
                self.peak_hold_until = max(self.peak_hold_until, now + min(6.0, self.hold_sec))
            return self.current_pct

        if now < self.peak_hold_until:
            return self.current_pct

        self.current_pct = max(desired_pct, self.current_pct - self.cool_step)
        return self.current_pct


class ThermalPowerGuard:
    """Mac dinh 190W/card khi mat; tu ha 150W -> 120W rieng tung card theo Edge/Junction/HBM2."""

    def __init__(self, hold_sec: float = THERM_COOL_HOLD_S):
        self.hold_sec = hold_sec
        self.base_cap_w = {}
        self.active_cap_w = {}
        self.hold_until = {}
        self.pcap_paths = {}

    def evaluate(self, card: dict, now: float):
        bdf = card["bdf"]
        min_w = max(MIN_CARD_POWER_W, int(card.get("pcap_min_w") or 0))
        max_w = max(min_w, min(MAX_CARD_POWER_W, int(card.get("pcap_max_w") or MAX_CARD_POWER_W)))
        cur_w = int(card.get("pcap_w") or 0)
        if card.get("pcap_path"):
            self.pcap_paths[bdf] = card["pcap_path"]
        if bdf not in self.base_cap_w:
            self.base_cap_w[bdf] = max_w
            self.active_cap_w[bdf] = cur_w if cur_w > 0 else max_w

        base_w = self.base_cap_w[bdf]
        prev_w = self.active_cap_w[bdf]
        edge, junc, hbm = int(card.get("edge", 0)), int(card.get("junction", 0)), int(card.get("hbm", 0))
        if edge <= 0 and junc <= 0 and hbm <= 0:
            return prev_w, False, ""

        reason = ""
        if junc >= 88 or hbm >= 80 or edge >= 78:
            target_w = max(min_w, min(base_w, THERM_CAP_CRIT_W))
            self.hold_until[bdf] = now + self.hold_sec
            reason = f"NONG MUC CAO (E={edge} J={junc} HBM={hbm}C)"
        elif junc >= 82 or hbm >= 74 or edge >= 72:
            target_w = max(min_w, min(prev_w, min(base_w, THERM_CAP_WARN_W)))
            self.hold_until[bdf] = now + self.hold_sec
            reason = f"NONG MUC CANH BAO (E={edge} J={junc} HBM={hbm}C)"
        elif prev_w > max_w:
            target_w = base_w
            reason = f"KHOA TRAN TOI DA {max_w}W/card"
        elif junc <= 72 and hbm <= 66 and edge <= 62:
            if prev_w < base_w and now >= self.hold_until.get(bdf, 0.0):
                target_w = base_w
                reason = f"MAT ON DINH -> {base_w}W (E={edge} J={junc} HBM={hbm}C)"
            else:
                target_w = prev_w
        else:
            target_w = prev_w

        target_w = max(min_w, min(target_w, max_w))
        if target_w != prev_w:
            self.active_cap_w[bdf] = target_w
            return target_w, True, reason
        return target_w, False, ""


def main():
    parser = argparse.ArgumentParser(description="Dieu khien quat X99 theo tai & nhiet do AMD MI50")
    parser.add_argument("--scan", action="store_true", help="Quet cam bien tai/nhiet & cong quat PWM")
    parser.add_argument("--include-cpu-fan", action="store_true", help="Dieu khien ca pwm1 (thuong la CPU_FAN)")
    parser.add_argument("--include-gpu-pwm", action="store_true", help="Ghi ca kenh pwm1 tren card amdgpu")
    parser.add_argument("--interval", type=float, default=2.0, help="Chu ky kiem tra (giay)")
    args = parser.parse_args()

    if args.scan:
        scan_mode(include_cpu_fan=args.include_cpu_fan, include_gpu_pwm=args.include_gpu_pwm)
        return

    if os.geteuid() != 0:
        print("[LOI] Can chay bang quyen root (sudo) de dieu khien toc do quat PWM!")
        sys.exit(1)

    try:
        _up = float(open("/proc/uptime", "r", encoding="utf-8").read().split()[0])
        if 30.0 - _up > 0.5:
            print(f"-> Cho du 30s sau khi mo may (uptime={_up:.1f}s) truoc khi bat quat MI50...", flush=True)
            time.sleep(30.0 - _up)
    except Exception:
        pass

    controls = find_pwm_controls(include_cpu_fan=args.include_cpu_fan, include_gpu_pwm=args.include_gpu_pwm)
    if not controls:
        print("[LOI] Khong tim thay kenh PWM nao tren main X99. Hay chay '--scan' de kiem tra.")
        sys.exit(1)

    print("==================================================================")
    print("  MI50 SMART FAN CONTROL (TAI GPU + WATT + EDGE/JUNCTION/HBM2)")
    for c in controls:
        write_str(c["enable"], "1")
        print(f"   -> {c['chip']} ({c['pwm']}) | RPM hien tai: {c['rpm']}")
    print("==================================================================")

    smoother = FanSmoother()
    power_guard = ThermalPowerGuard()
    last_written_pct = -1
    try:
        while RUNNING:
            now = time.time()
            cards = read_mi50_metrics()
            fan_cfg = load_ui_fan_cfg()
            desired = compute_desired_percent(cards)
            if fan_cfg["mode"] == "cool":
                desired = min(100, desired + 12)
            elif fan_cfg["mode"] == "quiet":
                desired = max(25, desired - 8)
            elif fan_cfg["mode"] == "manual":
                max_junc = max((c.get("junction", 0) for c in cards), default=0)
                max_hbm = max((c.get("hbm", 0) for c in cards), default=0)
                if max_junc >= 82 or max_hbm >= 74:
                    desired = max(desired, fan_cfg["manual_pct"])
                else:
                    desired = fan_cfg["manual_pct"]
            target_pct = smoother.step(desired, now)

            ui_cap_w = load_ui_power_cap(MAX_CARD_POWER_W)
            for card in cards:
                power_guard.base_cap_w[card["bdf"]] = min(ui_cap_w, int(card.get("pcap_max_w") or MAX_CARD_POWER_W))
                old_w = power_guard.active_cap_w.get(card["bdf"], card.get("pcap_w") or MAX_CARD_POWER_W)
                tgt_w, p_changed, p_reason = power_guard.evaluate(card, now)
                if p_changed and card.get("pcap_path"):
                    if write_str(card["pcap_path"], str(tgt_w * 1_000_000)):
                        print(f"[THERM-CAP] {card['bdf']}: power1_cap {old_w}W -> {tgt_w}W | {p_reason}", flush=True)

            should_write = (
                last_written_pct < 0
                or target_pct == 100
                or target_pct > last_written_pct
                or abs(target_pct - last_written_pct) >= DEADBAND_PCT
                or target_pct == LOAD_IDLE_PCT and last_written_pct != LOAD_IDLE_PCT
            )
            if should_write and target_pct != last_written_pct:
                pwm_val = int(round(target_pct * 255 / 100))
                for c in controls:
                    write_str(c["enable"], "1")
                    write_str(c["pwm"], str(pwm_val))
                gpu_txt = ", ".join(
                    f"{x['bdf']}[E:{x['edge']} J:{x['junction']} M:{x['hbm']}C {x['gpu_busy']}% {x['power_w']}W]"
                    for x in cards
                )
                rpm_txt = format_rpm_summary(controls)
                print(f"[{gpu_txt}] -> Quat: {target_pct}% (PWM {pwm_val}/255 | {rpm_txt})")
                last_written_pct = target_pct

            time.sleep(args.interval)
    finally:
        print("\n-> Dang tra cac kenh PWM ve che do Auto ban dau...")
        for bdf, cap_path in power_guard.pcap_paths.items():
            base_w = power_guard.base_cap_w.get(bdf, MAX_CARD_POWER_W)
            if power_guard.active_cap_w.get(bdf, base_w) != base_w:
                write_str(cap_path, str(min(base_w, MAX_CARD_POWER_W) * 1_000_000))
        for c in controls:
            write_str(c["enable"], c["orig_enable"] if c["orig_enable"] in ("0", "2", "5") else "2")
        print("[OK] Da thoat an toan.")


if __name__ == "__main__":
    main()
