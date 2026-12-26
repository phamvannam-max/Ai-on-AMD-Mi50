#!/bin/bash
# 10_pcie_slot_check.sh - CHI DOC (khong sua he thong). Kiem tra MI50 co duoc nhan o tung khe PCIe hay khong.
# Mac dinh mong doi 3 card o khe: x16, x16, x8  (doi bang: EXPECT="16,16,8" ./10_pcie_slot_check.sh)
#
#   ./10_pcie_slot_check.sh            Chup anh trang thai hien tai + chan doan nguyen nhan neu thieu card
#   ./10_pcie_slot_check.sh --deep     Kiem tra ky 3 card (GRUB, Root Port PresDet, BAR/Above4G, ASPM, KFD, Power/Temp, ROCm, Auto-VRAM)
#   ./10_pcie_slot_check.sh --boot     Xem lich su LUC BOOT (lan boot nay & lan truoc) + log Guardian
#   ./10_pcie_slot_check.sh --watch 2  Theo doi lien tuc moi 2 giay (Ctrl+C dung), ghi ~/mi50_pcie_watch.log
# Ma thoat: 0 = du card & dung khe, 1 = thieu card / sai toc do / loi.

EXPECT="${EXPECT:-16,16,8}"
IFS=',' read -r -a EXP_W <<< "$EXPECT"
EXPECT_N=${#EXP_W[@]}
WATCH_LOG="$HOME/mi50_pcie_watch.log"
MODE="snap"; INTERVAL=2
case "$1" in
  --deep|--3card|--3cards) MODE="deep" ;;
  --boot)  MODE="boot" ;;
  --watch) MODE="watch"; INTERVAL="${2:-2}" ;;
  -h|--help) sed -n '2,10p' "$0"; exit 0 ;;
esac

rd() { cat "$1" 2>/dev/null | tr -d '\n'; }

# Tra ve cac dong: BDF|RootPort|slotSpeed|slotWidth|slotMaxW|cardSpeed|cardWidth|driver|vramMiB
scan_cards() {
  local bdf dev real rp drv vt
  for dev in /sys/bus/pci/devices/*; do
    [ "$(rd $dev/vendor)" = "0x1002" ] && [ "$(rd $dev/device)" = "0x66a1" ] || continue
    bdf=$(basename "$dev")
    real=$(readlink -f "$dev")
    rp=$(echo "$real" | grep -oE '0000:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9]' | head -n 1)
    drv=""; [ -L "$dev/driver" ] && drv=$(basename "$(readlink -f $dev/driver)")
    vt=$(rd "$dev/mem_info_vram_total"); [ -n "$vt" ] && vt=$((vt/1024/1024))
    echo "$bdf|$rp|$(rd /sys/bus/pci/devices/$rp/current_link_speed)|$(rd /sys/bus/pci/devices/$rp/current_link_width)|$(rd /sys/bus/pci/devices/$rp/max_link_width)|$(rd $dev/current_link_speed)|$(rd $dev/current_link_width)|${drv:-NONE}|${vt:-0}"
  done
}

# Cau noi PCIe cua card (1002:14a0/14a1) thay nhung GPU 66a1 khong thay -> card cam duoc nhung GPU khong phan hoi
count_bridges() { lspci -Dnn 2>/dev/null | grep -ciE '1002:14a[01]'; }

diagnose() {
  local rc=0 n=0 widths=() line
  local lines; lines=$(scan_cards)
  [ -n "$lines" ] && n=$(echo "$lines" | grep -c .)
  echo "Mong doi: $EXPECT_N card (do rong khe: $EXPECT) | Thuc te nhan duoc: $n card (1002:66a1)"
  printf "%-13s %-13s %-22s %-18s %-8s %s\n" "CARD" "ROOT PORT" "LINK KHE (cpu->khe)" "LINK TREN CARD" "DRIVER" "VRAM"
  while IFS='|' read -r bdf rp ss sw smw cs cw drv vt; do
    [ -n "$bdf" ] || continue
    src="CPU"; echo "$rp" | grep -qE '^0000:[0-9a-f]{2}:0[1-3]\.[0-9]$' || src="PCH?"
    printf "%-13s %-13s %-22s %-18s %-8s %s [%s]\n" "$bdf" "$rp" "${ss:-?} x${sw:-?} (max x${smw:-?})" "${cs:-?} x${cw:-?}" "$drv" "${vt} MiB" "$src"
    widths+=("${sw:-0}")
    [ "$drv" = "NONE" ] && { echo "   [LOI] $bdf thay tren bus nhung amdgpu CHUA gan -> chay: sudo python3 09_mi50_boot_guardian.py --phase boot"; rc=1; }
    [ "${vt:-0}" = "0" ] && [ "$drv" != "NONE" ] && { echo "   [LOI] $bdf amdgpu da gan nhung VRAM = 0 (card chet nua chung)"; rc=1; }
    if [ "$src" = "CPU" ]; then
      echo "$ss" | grep -qE '^(8|16|32)\.0' || { echo "   [CANH BAO] $bdf khe CPU chay '$ss' < Gen3 (8GT/s): dat BIOS PCIe = Gen3 co dinh, kiem tra riser/day"; rc=1; }
    else
      echo "   [LUU Y] $bdf di qua chipset X99 (PCH, chi PCIe 2.0 = 5GT/s, toi da x4/x8 chung bang thong) -> de rot/cham hon khe CPU"
    fi
  done <<< "$lines"

  # So sanh do rong khe theo thu tu giam dan voi mong doi
  if [ "$n" -gt 0 ]; then
    local sorted_act sorted_exp
    sorted_act=$(printf '%s\n' "${widths[@]}" | sort -rn | tr '\n' ' ')
    sorted_exp=$(printf '%s\n' "${EXP_W[@]}" | sort -rn | tr '\n' ' ')
    if [ "$sorted_act" != "$sorted_exp" ]; then
      echo "   [CANH BAO] Do rong khe thuc te: ${sorted_act}| mong doi: ${sorted_exp}-> khe bi ha toc (downtrain) hoac thieu card"
      rc=1
    fi
  fi

  if [ "$n" -lt "$EXPECT_N" ]; then
    rc=1
    local br need_br=$((EXPECT_N * 2))
    br=$(count_bridges)
    echo "[THIEU CARD] Chi nhan $n/$EXPECT_N. Chan doan:"
    if [ "$br" -ge "$need_br" ]; then
      echo "   - Cau noi 14a0/14a1 thay du ($br/$need_br) nhung GPU 66a1 khong len: loi reset/BACO -> sudo poweroff, doi 10s, bat lai (khong dung reboot)."
    else
      echo "   - Chi thay $br/$need_br cau noi 14a0/14a1 (moi card co 2 cau): BIOS/phan cung khong thay card thieu o tang PCIe. Kiem tra theo thu tu:"
      echo "       1) Cap nguon 8-pin EPS/PCIe cua card thieu (cap long -> mat card khi boot)"
      echo "       2) Rut card thieu, cam lai chac khe; thu doi khe khac de biet loi khe hay loi card"
      echo "       3) BIOS: Above 4G Decoding=Enabled, CSM=Disabled, PCIe speed=Gen3 co dinh"
      echo "       4) Khe x8 (qua PCH) hay rot hon khe x16 (CPU): thu doi card nghi ngo sang khe x16"
    fi
    echo "   Root Port dang co thiet bi phia duoi (de biet khe nao con song):"
    for rp in /sys/bus/pci/devices/*; do
      [ -e "$rp/secondary_bus_number" ] || continue
      ls -d $rp/0000:* >/dev/null 2>&1 || continue
      echo "       $(basename $rp): $(rd $rp/current_link_speed) x$(rd $rp/current_link_width)"
    done | head -n 12
  fi

  [ "$rc" -eq 0 ] && echo "[PASS] Du $n/$EXPECT_N card, dung khe, driver amdgpu da gan, co VRAM."
  return $rc
}

boot_report() {
  local pat='amdgpu|pcieport|AER|BAR [0-9]+.*(failed|no space)|failed to assign|link (down|training)|Fatal|ring .* timeout|GPU reset|probe .* failed|SMU|D3cold'
  echo "=== LAN BOOT NAY: su kien PCIe/amdgpu (dmesg) ==="
  (sudo dmesg 2>/dev/null || dmesg 2>/dev/null) | grep -iE "$pat" | head -n 60
  if command -v journalctl >/dev/null 2>&1; then
    echo; echo "=== LAN BOOT TRUOC (journalctl -k -b -1): loi PCIe/amdgpu ==="
    sudo journalctl -k -b -1 --no-pager 2>/dev/null | grep -iE "$pat" | head -n 40 || echo "(khong co journal boot truoc)"
    echo; echo "=== Boot Guardian log ==="
  fi
  tail -n 30 /var/log/mi50_guardian.log 2>/dev/null || echo "(chua co /var/log/mi50_guardian.log)"
  echo; echo "=== Trang thai hien tai ==="
  diagnose
}

watch_loop() {
  echo "Theo doi moi ${INTERVAL}s, ghi vao $WATCH_LOG (Ctrl+C de dung). Bat dau NGAY luc bat may/load model."
  local prev=""
  while true; do
    local lines cur n
    lines=$(scan_cards); n=0; [ -n "$lines" ] && n=$(echo "$lines" | grep -c .)
    cur="cards=$n|$(echo "$lines" | awk -F'|' '{printf "%s:x%s:%s:%sMiB ", $1,$4,$8,$9}')"
    if [ "$cur" != "$prev" ]; then
      local ts; ts=$(date '+%F %T')
      local tag="OK"; [ "$n" -lt "$EXPECT_N" ] && tag="THIEU"
      echo "[$ts] [$tag] $cur" | tee -a "$WATCH_LOG"
      prev="$cur"
    fi
    sleep "$INTERVAL"
  done
}

deep_report() {
  local script_dir; script_dir=$(cd "$(dirname "$0")" && pwd)
  local rc=0 cmdline
  cmdline=$(cat /proc/cmdline 2>/dev/null)
  echo "=================================================================="
  echo "  KIEM TRA KY HE THONG MI50 DA CARD (MONG DOI: $EXPECT_N CARD [$EXPECT])"
  echo "=================================================================="

  echo ""; echo "[1/7] GRUB & Tham so Kernel:"
  echo "  $cmdline"
  for f in pcie_aspm=off amdgpu.runpm=0 amdgpu.aspm=0 amdgpu.bapm=0 amdgpu.gpu_recovery=1 iommu=pt; do
    echo "$cmdline" | grep -q "$f" || { echo "  [CANH BAO] Thieu co bat buoc: $f"; rc=1; }
  done
  echo "$cmdline" | grep -q "pci=realloc" && { echo "  [LOI] Co 'pci=realloc' trong GRUB (cam tren X99 -> de mat LAN/WiFi)"; rc=1; }

  echo ""; echo "[2/7] Tat ca khe Root Port PCIe (kiem tra PresDet & Link Speed/Width):"
  local rp
  for rp in /sys/bus/pci/devices/0000:00:01.* /sys/bus/pci/devices/0000:00:02.* /sys/bus/pci/devices/0000:00:03.*; do
    [ -e "$rp" ] || continue
    local rbdf; rbdf=$(basename "$rp")
    local cap_w cur_s cur_w info
    cap_w=$(rd "$rp/max_link_width")
    cur_s=$(rd "$rp/current_link_speed")
    cur_w=$(rd "$rp/current_link_width")
    info=$(lspci -vv -s "$rbdf" 2>/dev/null | grep -E "SltSta:|LnkSta:" | tr '\n' ' ' | sed 's/[[:space:]]\+/ /g')
    echo "  $rbdf (max x${cap_w:-?}) -> ${cur_s:-?} x${cur_w:-?} | ${info:-khong doc duoc chi tiet (can sudo)}"
  done

  echo ""; echo "[3/7] Chan doan khe MI50 & cau noi (1002:66a1 / 1002:14a0..14a1):"
  diagnose || rc=1

  echo ""; echo "[4/7] Chi tiet tung card (BAR/Above4G, ASPM, VBIOS, Nhiet do, Power Cap <= 190W):"
  local bdf dev idx=0 cap_sum=0 kfd_ok=0
  [ -e /dev/kfd ] && kfd_ok=1
  local render_n; render_n=$(ls -1 /dev/dri/renderD* 2>/dev/null | wc -l)
  echo "  /dev/kfd: $([ "$kfd_ok" -eq 1 ] && echo OK || echo THIEU) | /dev/dri/renderD*: $render_n node (can >= $EXPECT_N)"
  [ "$kfd_ok" -eq 0 ] || [ "$render_n" -lt "$EXPECT_N" ] && rc=1
  for bdf in $(lspci -D -d 1002:66a1 2>/dev/null | awk '{print $1}'); do
    idx=$((idx+1))
    dev="/sys/bus/pci/devices/$bdf"
    echo "  --- Card #$idx @ $bdf ---"
    echo "    VBIOS : $(rd "$dev/vbios_version")"
    local vv; vv=$(sudo -n lspci -vv -s "$bdf" 2>/dev/null || lspci -vv -s "$bdf" 2>/dev/null)
    local bar_line aspm_line rbar_line
    bar_line=$(echo "$vv" | grep -E "Memory at .*pref" | head -n 1 | xargs)
    aspm_line=$(echo "$vv" | grep -E "LnkCtl:" | head -n 1 | xargs)
    rbar_line=$(echo "$vv" | grep -E "BAR=.*current" | head -n 1 | xargs)
    [ -n "$bar_line" ] && echo "    BAR   : $bar_line"
    [ -n "$rbar_line" ] && echo "    ReBAR : $rbar_line"
    echo "$rbar_line" | grep -qE 'BAR=16384M' && echo "    [LUU Y X99] Re-Size BAR dang bat 16384M: neu khoi dong hay mat card thu 2/3, hay tat Re-Size BAR = Disabled trong BIOS (van giu Above 4G = Enabled)."
    if [ -n "$aspm_line" ]; then
      echo "    LnkCtl: $aspm_line"
      echo "$aspm_line" | grep -qiE "ASPM L0s|ASPM L1|ASPM Enabled" && echo "    [CANH BAO] ASPM van bat o PCIe -> chay Boot Guardian de ep tat ASPM L1"
    fi
    local hw
    for hw in "$dev"/hwmon/hwmon*; do
      [ -d "$hw" ] || continue
      local temps="" t lbl val
      for t in "$hw"/temp*_input; do
        [ -f "$t" ] || continue
        lbl=$(rd "${t%_input}_label")
        val=$(($(rd "$t") / 1000))
        temps="$temps ${lbl:-temp}:${val}C"
      done
      local pf="" pw=0 cap=0 cmax=0
      [ -f "$hw/power1_input" ] && pf="$hw/power1_input"
      [ -z "$pf" ] && [ -f "$hw/power1_average" ] && pf="$hw/power1_average"
      [ -n "$pf" ] && pw=$(($(rd "$pf") / 1000000))
      [ -f "$hw/power1_cap" ] && cap=$(($(rd "$hw/power1_cap") / 1000000))
      [ -f "$hw/power1_cap_max" ] && cmax=$(($(rd "$hw/power1_cap_max") / 1000000))
      cap_sum=$((cap_sum + cap))
      echo "    Nhiet :$temps"
      echo "    Nguon : ${pw}W | Cap: ${cap}W (VBIOS max: ${cmax}W)"
      [ "$cap" -gt 190 ] && echo "    [CANH BAO] power1_cap=${cap}W > 190W (vuot tran an toan MI50)"
    done
  done
  [ "$idx" -ge 2 ] && echo "  Tong Power Cap $idx card: ${cap_sum}W (+ CPU/Main ~150W => can nguon >= $((cap_sum + 250))W)"

  echo ""; echo "[5/7] Loi kernel dmesg (BAR / AER / NBIF / ATHUB / GPU reset):"
  local errs
  errs=$({ sudo -n dmesg 2>/dev/null || dmesg 2>/dev/null; } | grep -iE "BAR [0-9]+.*(failed|no space)|cannot allocate|pcieport.*AER|Fatal|NBIF|ATHUB|ring .* timeout|GPU reset|probe .* failed" | tail -n 15)
  if [ -n "$errs" ]; then
    echo "$errs"
    rc=1
  else
    echo "  [PASS] Khong thay loi BAR/AER/NBIF/GPU reset trong dmesg."
  fi

  echo ""; echo "[6/7] ROCm & llama-server (--list-devices):"
  local real_home="$HOME"
  if [ -n "${SUDO_USER:-}" ]; then
    real_home=$(getent passwd "$SUDO_USER" 2>/dev/null | cut -d: -f6)
    [ -n "$real_home" ] || real_home="/home/$SUDO_USER"
  fi
  command -v rocm-smi >/dev/null 2>&1 && rocm-smi --showid --showtemp --showuse --showmeminfo vram 2>/dev/null || echo "  (khong co rocm-smi)"
  local lbin="$real_home/mi50_rocm_engine/llama.cpp/build/bin/llama-server"
  if [ -x "$lbin" ]; then
    LD_LIBRARY_PATH="/opt/rocm/lib:${LD_LIBRARY_PATH:-}" HSA_OVERRIDE_GFX_VERSION=9.0.6 HSA_ENABLE_SDMA=0 \
      "$lbin" --list-devices 2>/dev/null || true
  fi

  echo ""; echo "[7/7] Boot Guardian, Service & Bang Auto-VRAM:"
  for svc in mi50-fan.service mi50-boot-guardian.service mi50-relay-hub.service mi50-ubuntu-agent.service cloudflared.service; do
    printf "  %-28s %s\n" "$svc" "$(systemctl is-active "$svc" 2>/dev/null || echo unknown)"
  done
  [ -f "$script_dir/09_mi50_boot_guardian.py" ] && HOME="$real_home" python3 "$script_dir/09_mi50_boot_guardian.py" --status || true
  [ -f "$script_dir/MI50_Relay_Hub/ubuntu_agent.py" ] && HOME="$real_home" python3 "$script_dir/MI50_Relay_Hub/ubuntu_agent.py" --print-plan || true
  if [ "$idx" -ge 3 ]; then
    echo "  -> Neu da nhan du 3 card nhung Guardian Expected cards < 3, chay: sudo python3 $script_dir/09_mi50_boot_guardian.py --install"
  fi
  echo "=================================================================="
  return $rc
}

case "$MODE" in
  snap)  diagnose; exit $? ;;
  deep)  deep_report; exit $? ;;
  boot)  boot_report; exit $? ;;
  watch) watch_loop ;;
esac
