#!/usr/bin/env bash
# ==============================================================================
# check_mi50_p2p.sh - Kiem tra phan cung, Topology, PCIe & P2P cho 2x AMD MI50
# Thuoc goi nang cap mode-mi50 (ROCm 6.3 + llama.cpp Pipeline Parallelism)
# ==============================================================================
set -uo pipefail

echo "=================================================================="
echo "  [mode-mi50] KIEM TRA PHAN CUNG, TOPOLOGY & P2P TREN AMD MI50"
echo "=================================================================="

echo ""
echo "[1/4] Xac nhan nhan dien GPU & kien truc gfx906:"
if command -v rocm-smi >/dev/null 2>&1; then
    rocm-smi --showid --showproductname --showtemp --showmeminfo vram 2>&1 || true
else
    echo "[LOI] Khong tim thay rocm-smi! Hay cai ROCm 6.3 truoc."
fi

if command -v rocminfo >/dev/null 2>&1; then
    echo "--- rocminfo (Name / Marketing Name) ---"
    rocminfo 2>&1 | grep -E "Name:|Marketing Name:" | head -n 20 || true
fi

echo ""
echo "[2/4] Kiem tra Topology & P2P (rocm-smi --showtopo --showtopoweight):"
if command -v rocm-smi >/dev/null 2>&1; then
    rocm-smi --showtopo --showtopoweight 2>&1 || true
fi

echo ""
echo "[3/4] Kiem tra toc do khe PCIe thuc te (LnkSta & sysfs):"
if command -v lspci >/dev/null 2>&1; then
    lspci -vvv -d 1002:66a1 2>/dev/null | grep -iE "^[0-9a-f]|LnkCap:|LnkSta:" || true
fi
echo "--- Sysfs PCIe Link ---"
GPU_COUNT=0
MIN_WIDTH=16
for d in /sys/class/drm/card*/device; do
    [ -f "$d/vendor" ] || continue
    grep -qi "0x1002" "$d/vendor" 2>/dev/null || continue
    vram_b=$(cat "$d/mem_info_vram_total" 2>/dev/null || echo 0)
    [ "${vram_b:-0}" -gt 0 ] || continue
    GPU_COUNT=$((GPU_COUNT + 1))
    bdf=$(basename "$(readlink -f "$d")")
    spd=$(cat "$d/current_link_speed" 2>/dev/null || echo "?")
    wid=$(cat "$d/current_link_width" 2>/dev/null || echo "?")
    max_s=$(cat "$d/max_link_speed" 2>/dev/null || echo "?")
    max_w=$(cat "$d/max_link_width" 2>/dev/null || echo "?")
    vram_gb=$(awk "BEGIN{printf \"%.1f\", ${vram_b}/1073741824}")
    echo "  GPU $((GPU_COUNT - 1)) ($bdf): ${vram_gb} GB | Hien tai: ${spd} x${wid} (Toi da: ${max_s} x${max_w})"
    if [[ "$wid" =~ ^[0-9]+$ ]] && [ "$wid" -lt "$MIN_WIDTH" ]; then
        MIN_WIDTH="$wid"
    fi
done

echo ""
echo "[4/4] Kiem tra Kernel GRUB & Driver amdgpu (IOMMU / P2P):"
CMDLINE=$(cat /proc/cmdline 2>/dev/null || true)
echo "  /proc/cmdline: $CMDLINE"
IOMMU_OK=0
if echo "$CMDLINE" | grep -q "iommu=pt"; then
    echo "  [OK] Da co 'iommu=pt' trong GRUB -> khong bi chan P2P boi IOMMU."
    IOMMU_OK=1
else
    echo "  [CANH BAO] Chua co 'iommu=pt' trong /proc/cmdline!"
fi
echo "--- dmesg (iommu / p2p / amdgpu) ---"
(dmesg 2>/dev/null || sudo -n dmesg 2>/dev/null || true) | grep -iE "iommu|p2p|amdgpu:.*(BAR|VRAM|Peer)" | tail -n 15 || true

echo ""
echo "=================================================================="
echo "  KET LUAN & HUONG DAN XU LY NHANH (mode-mi50)"
echo "=================================================================="
if [ "$GPU_COUNT" -ge 2 ] && [ "$IOMMU_OK" -eq 1 ] && [ "$MIN_WIDTH" -ge 8 ]; then
    echo "  [SAN SANG] $GPU_COUNT card MI50 (PCIe x${MIN_WIDTH}+, iommu=pt)."
    echo "  -> Nen chay --split-mode layer + NCCL_P2P_DISABLE=0 + -fa on."
else
    echo "  [CAN KIEM TRA] So GPU=$GPU_COUNT | Min PCIe=x${MIN_WIDTH} | iommu=pt=$IOMMU_OK"
    echo "  Huong dan sua nhanh:"
    echo "    1. BIOS X99: Bat Above 4G Decoding = Enabled, CSM = Disabled, PCIe = Gen3."
    echo "    2. /etc/default/grub: Them 'iommu=pt pcie_aspm=off amdgpu.runpm=0 amdgpu.aspm=0' (KHONG them pci=realloc!)."
    echo "    3. Chay: sudo update-grub && sudo update-initramfs -u && sudo poweroff (cho 10s roi bat lai)."
fi
echo "=================================================================="
