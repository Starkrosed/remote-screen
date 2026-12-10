#!/bin/bash
# Full-power performance profile for Intel N150 (Alder Lake-N / Twin Lake) Mini PC.
# Unlocks 25W sustained PL1 (matching factory 25W PL2), switches intel_pstate to
# 'performance' governor + 'performance' EPP (3.6 GHz turbo), raises i915 GPU
# minimum clock, disables Wi-Fi power saving (NetworkManager + iw + iwlmvm CAM),
# and installs a boot systemd unit so settings persist across reboots.

set -euo pipefail

apply_runtime() {
    # 1. Power Profiles Daemon -> performance
    if command -v powerprofilesctl >/dev/null 2>&1; then
        powerprofilesctl set performance 2>/dev/null || true
    fi

    # 2. CPU intel_pstate -> performance governor & performance EPP (3.6 GHz boost)
    for cpu in /sys/devices/system/cpu/cpu[0-9]*; do
        [ -f "$cpu/cpufreq/scaling_governor" ] && echo performance > "$cpu/cpufreq/scaling_governor" 2>/dev/null || true
        [ -f "$cpu/cpufreq/energy_performance_preference" ] && echo performance > "$cpu/cpufreq/energy_performance_preference" 2>/dev/null || true
    done
    if [ -f /sys/devices/system/cpu/intel_pstate/no_turbo ]; then
        echo 0 > /sys/devices/system/cpu/intel_pstate/no_turbo 2>/dev/null || true
    fi
    if [ -f /sys/devices/system/cpu/intel_pstate/min_perf_pct ]; then
        echo 100 > /sys/devices/system/cpu/intel_pstate/min_perf_pct 2>/dev/null || true
    fi

    # 3. Stop thermald from clamping PL1 back down to 6W-10W passive target;
    #    hardware TCC thermal protection at 105C remains active in silicon.
    systemctl stop thermald 2>/dev/null || true
    systemctl disable thermald 2>/dev/null || true

    # 4. Intel RAPL Package Power Limit: raise PL1 (long_term) from 10W -> 25W (matching PL2)
    for rapl in /sys/class/powercap/intel-rapl:0 /sys/class/powercap/intel-rapl-mmio:0; do
        if [ -d "$rapl" ]; then
            [ -f "$rapl/constraint_0_power_limit_uw" ] && echo 25000000 > "$rapl/constraint_0_power_limit_uw" 2>/dev/null || true
            [ -f "$rapl/constraint_1_power_limit_uw" ] && echo 25000000 > "$rapl/constraint_1_power_limit_uw" 2>/dev/null || true
        fi
    done

    # 5. Intel i915 Graphics: raise min/boost floor to 600-1000 MHz for instant VA-API & 3D response
    if [ -d /sys/class/drm/card0 ]; then
        [ -f /sys/class/drm/card0/gt_max_freq_mhz ] && echo 1000 > /sys/class/drm/card0/gt_max_freq_mhz 2>/dev/null || true
        [ -f /sys/class/drm/card0/gt_boost_freq_mhz ] && echo 1000 > /sys/class/drm/card0/gt_boost_freq_mhz 2>/dev/null || true
        [ -f /sys/class/drm/card0/gt_min_freq_mhz ] && echo 600 > /sys/class/drm/card0/gt_min_freq_mhz 2>/dev/null || true
    fi

    # 6. Wi-Fi & PCIe active power (zero radio micro-sleep)
    if command -v iw >/dev/null 2>&1; then
        for dev in $(iw dev | awk '$1=="Interface"{print $2}'); do
            iw dev "$dev" set power_save off 2>/dev/null || true
        done
    fi
    if [ -f /sys/class/net/wlo1/device/power/control ]; then
        echo on > /sys/class/net/wlo1/device/power/control 2>/dev/null || true
    fi
}

install_persistent() {
    # Persist iwlmvm CAM mode (power_scheme=1) and disable iwlwifi power_save
    cat <<'EOF' > /etc/modprobe.d/iwlwifi-performance.conf
options iwlwifi power_save=0
options iwlmvm power_scheme=1
EOF

    # Persist NetworkManager wifi.powersave = 2 (off)
    if [ -f /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf ]; then
        sed -i 's/wifi.powersave = 3/wifi.powersave = 2/' /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf
    fi

    # Copy self to /usr/local/sbin/minipc-max-perf.sh and register boot service
    install -m 0755 "$0" /usr/local/sbin/minipc-max-perf.sh
    cat <<'EOF' > /etc/systemd/system/minipc-max-perf.service
[Unit]
Description=Intel N150 Mini PC Full-Power Performance Profile (25W PL1, 3.6GHz, GPU 1GHz, Wi-Fi CAM)
After=multi-user.target NetworkManager.service power-profiles-daemon.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/minipc-max-perf.sh --runtime-only
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable minipc-max-perf.service >/dev/null 2>&1 || true
}

if [ "${1:-}" = "--runtime-only" ]; then
    apply_runtime
    exit 0
fi

apply_runtime
install_persistent

echo "=== Intel N150 Full-Power Profile Active ==="
echo "Governor : $(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor)"
echo "EPP      : $(cat /sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference)"
echo "CPU kHz  : $(paste -sd' ' /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq)"
echo "RAPL PL1 : $(( $(cat /sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw) / 1000000 )) W"
echo "RAPL PL2 : $(( $(cat /sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw) / 1000000 )) W"
echo "GPU MHz  : min=$(cat /sys/class/drm/card0/gt_min_freq_mhz) max=$(cat /sys/class/drm/card0/gt_max_freq_mhz) boost=$(cat /sys/class/drm/card0/gt_boost_freq_mhz)"
echo "Temp     : $(( $(cat /sys/class/thermal/thermal_zone2/temp) / 1000 )) C"
