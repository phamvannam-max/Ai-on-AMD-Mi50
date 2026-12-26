#!/bin/bash
echo "=========================================================="
echo "  [2] KIEM TRA PHAN CUNG MI50, KHE PCIE, ROCm & LOI AER"
echo "=========================================================="

echo ""
echo "[BUOC 1/5] Tham so Kernel (phai co pcie_aspm=off amdgpu.runpm=0 iommu=pt)..."
cat /proc/cmdline

echo ""
echo "[BUOC 2/5] Quet so card MI50 tren bus PCIe (1002:66a1)..."
CARDS=$(lspci -Dnn | grep -i "1002:66a1" | awk '{print $1}')
COUNT=$(echo "$CARDS" | grep -c .)
echo "-> Phat hien: $COUNT card MI50 / Radeon Pro VII"
lspci -Dnn | grep -i "1002:66a1" || true

echo "--- Trang thai cac khe CPU Root Port (00:01.0 / 00:02.0 / 00:03.0) ---"
for rp in 0000:00:01.0 0000:00:02.0 0000:00:03.0; do
  if [ -d "/sys/bus/pci/devices/$rp" ]; then
    spd=$(cat /sys/bus/pci/devices/$rp/current_link_speed 2>/dev/null)
    wid=$(cat /sys/bus/pci/devices/$rp/current_link_width 2>/dev/null)
    echo "  Khe $rp -> Toc do: $spd | Do rong: x$wid"
  else
    echo "  Khe $rp -> [KHONG THAY] (trong hoac BIOS an do loi nguon/chan cam)"
  fi
done

echo ""
echo "[BUOC 3/5] Chi tiet tung card (Link, VBIOS, VRAM, Nhiet do, Cong suat)..."
idx=1
for bdf in $CARDS; do
  dev="/sys/bus/pci/devices/$bdf"
  echo "--- Card #$idx @ $bdf ---"
  echo "  Link PCIe : $(cat $dev/current_link_speed 2>/dev/null) x$(cat $dev/current_link_width 2>/dev/null) (Max: $(cat $dev/max_link_speed 2>/dev/null) x$(cat $dev/max_link_width 2>/dev/null))"
  echo "  VBIOS     : $(cat $dev/vbios_version 2>/dev/null)"
  vram_tot=$(cat $dev/mem_info_vram_total 2>/dev/null)
  vram_use=$(cat $dev/mem_info_vram_used 2>/dev/null)
  if [ -n "$vram_tot" ]; then
    echo "  VRAM      : $((vram_use/1024/1024)) MiB / $((vram_tot/1024/1024)) MiB"
  else
    echo "  VRAM      : [WARN] Driver amdgpu chua gan vao card nay"
  fi
  for hw in $dev/hwmon/hwmon*; do
    [ -d "$hw" ] || continue
    for t in $hw/temp*_input; do
      [ -f "$t" ] || continue
      lbl=$(cat "${t%_input}_label" 2>/dev/null || basename "$t")
      val=$(($(cat "$t") / 1000))
      echo "  Nhiet do ($lbl): ${val} C"
    done
    pwr_file=""
    [ -f "$hw/power1_input" ] && pwr_file="$hw/power1_input"
    [ -z "$pwr_file" ] && [ -f "$hw/power1_average" ] && pwr_file="$hw/power1_average"
    if [ -n "$pwr_file" ]; then
      pwr=$(($(cat "$pwr_file") / 1000000))
      cap=$(($(cat "$hw/power1_cap" 2>/dev/null || echo 0) / 1000000))
      cmin=$(($(cat "$hw/power1_cap_min" 2>/dev/null || echo 0) / 1000000))
      cmax=$(($(cat "$hw/power1_cap_max" 2>/dev/null || echo 0) / 1000000))
      echo "  Cong suat : ${pwr} W (Gioi han: ${cap} W | VBIOS min..max: ${cmin}..${cmax} W)"
    fi
  done
  idx=$((idx+1))
done

echo ""
echo "[BUOC 4/5] Quyen truy cap (/dev/kfd, /dev/dri) & Loi AER/Reset trong dmesg..."
ls -la /dev/kfd /dev/dri/renderD* 2>/dev/null || true
AER_ERRS=$(sudo dmesg | grep -iE "AER|amdgpu.*(error|fail|reset|hang|overheat)|pcieport.*fatal" | tail -n 20)
if [ -n "$AER_ERRS" ]; then
  echo "[FAIL/WARN] Phat hien canh bao/loi trong dmesg:"
  echo "$AER_ERRS"
else
  echo "[PASS] Khong co loi AER hay crash amdgpu trong dmesg."
fi

echo ""
echo "[BUOC 5/5] Kiem tra ROCm (rocm-smi / rocminfo) & llama-server..."
if command -v rocm-smi >/dev/null 2>&1; then
  rocm-smi
else
  echo "[WARN] Chua co rocm-smi"
fi
if [ -x "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-server" ]; then
  echo "-> Thiet bi GPU ma llama-server ROCm gfx906 nhin thay:"
  LD_LIBRARY_PATH="/opt/rocm/lib:${LD_LIBRARY_PATH:-}" HSA_OVERRIDE_GFX_VERSION=9.0.6 \
    "$HOME/mi50_rocm_engine/llama.cpp/build/bin/llama-server" --list-devices 2>/dev/null || true
fi
echo "=========================================================="
