#!/bin/bash
# Dynamic Power & Performance Profile for Intel N150 (Alder Lake-N / Twin Lake) Mini PC.
#
# Installs /usr/local/sbin/minipc-power-mode.sh (high | low | status) plus a scoped
# passwordless sudoers rule so screen_server.py automatically switches:
#   - high: active remote desktop -> 25W PL1/PL2, performance governor/EPP, 3.6 GHz turbo, GPU 600-1000 MHz
#   - low : idle / 5-min standby / tab hidden / disconnected / boot -> 6W PL1, powersave + EPP=power,
#           min_perf_pct=0, GPU RPn floor (~300 MHz), deep CPU/iGPU idle states
# Wi-Fi power saving stays OFF in both modes (~0.2W) so wake-up and SSH reconnect stay instant.

set -euo pipefail

install_power_helper() {
    cat <<'EOF' > /usr/local/sbin/minipc-power-mode.sh
#!/bin/bash
# Switch Intel N150 Mini PC hardware power profile between 'high' (active) and 'low' (idle).
set -euo pipefail

MODE="${1:-status}"

keep_wifi_responsive() {
    if command -v iw >/dev/null 2>&1; then
        for dev in $(iw dev | awk '$1=="Interface"{print $2}'); do
            iw dev "$dev" set power_save off 2>/dev/null || true
        done
    fi
    if [ -f /sys/class/net/wlo1/device/power/control ]; then
        echo on > /sys/class/net/wlo1/device/power/control 2>/dev/null || true
    fi
}

apply_high() {
    if command -v powerprofilesctl >/dev/null 2>&1; then
        powerprofilesctl set performance 2>/dev/null || true
    fi

    # CPU: full performance governor + EPP + 100% min_perf_pct + turbo enabled
    if [ -f /sys/devices/system/cpu/intel_pstate/no_turbo ]; then
        echo 0 > /sys/devices/system/cpu/intel_pstate/no_turbo 2>/dev/null || true
    fi
    for cpu in /sys/devices/system/cpu/cpu[0-9]*; do
        [ -f "$cpu/cpufreq/scaling_governor" ] && echo performance > "$cpu/cpufreq/scaling_governor" 2>/dev/null || true
        [ -f "$cpu/cpufreq/energy_performance_preference" ] && echo performance > "$cpu/cpufreq/energy_performance_preference" 2>/dev/null || true
    done
    if [ -f /sys/devices/system/cpu/intel_pstate/min_perf_pct ]; then
        echo 100 > /sys/devices/system/cpu/intel_pstate/min_perf_pct 2>/dev/null || true
    fi

    # RAPL: unlock sustained 25W PL1 + 25W PL2
    for rapl in /sys/class/powercap/intel-rapl:0 /sys/class/powercap/intel-rapl-mmio:0; do
        if [ -d "$rapl" ]; then
            [ -f "$rapl/constraint_0_power_limit_uw" ] && echo 25000000 > "$rapl/constraint_0_power_limit_uw" 2>/dev/null || true
            [ -f "$rapl/constraint_1_power_limit_uw" ] && echo 25000000 > "$rapl/constraint_1_power_limit_uw" 2>/dev/null || true
        fi
    done

    # Intel i915 iGPU: raise max/boost first, then floor to 600 MHz for instant VA-API & 3D response
    if [ -d /sys/class/drm/card0 ]; then
        RP0=$(cat /sys/class/drm/card0/gt_RP0_freq_mhz 2>/dev/null || echo 1000)
        HIGH_MIN=600
        [ "$HIGH_MIN" -gt "$RP0" ] && HIGH_MIN="$RP0"
        [ -f /sys/class/drm/card0/gt_max_freq_mhz ] && echo "$RP0" > /sys/class/drm/card0/gt_max_freq_mhz 2>/dev/null || true
        [ -f /sys/class/drm/card0/gt_boost_freq_mhz ] && echo "$RP0" > /sys/class/drm/card0/gt_boost_freq_mhz 2>/dev/null || true
        [ -f /sys/class/drm/card0/gt_min_freq_mhz ] && echo "$HIGH_MIN" > /sys/class/drm/card0/gt_min_freq_mhz 2>/dev/null || true
    fi

    keep_wifi_responsive
}

apply_low() {
    if command -v powerprofilesctl >/dev/null 2>&1; then
        powerprofilesctl set power-saver 2>/dev/null || true
    fi

    # CPU: release min_perf_pct floor and switch to powersave BEFORE setting EPP=power
    # (intel_pstate rejects EPP != performance while governor is still performance).
    if [ -f /sys/devices/system/cpu/intel_pstate/min_perf_pct ]; then
        echo 0 > /sys/devices/system/cpu/intel_pstate/min_perf_pct 2>/dev/null || true
    fi
    for cpu in /sys/devices/system/cpu/cpu[0-9]*; do
        [ -f "$cpu/cpufreq/scaling_governor" ] && echo powersave > "$cpu/cpufreq/scaling_governor" 2>/dev/null || true
        [ -f "$cpu/cpufreq/energy_performance_preference" ] && echo power > "$cpu/cpufreq/energy_performance_preference" 2>/dev/null || true
    done

    # RAPL: cap sustained PL1 back to N150 ultra-low 6W TDP (10W short burst for instant wake/SSH)
    for rapl in /sys/class/powercap/intel-rapl:0 /sys/class/powercap/intel-rapl-mmio:0; do
        if [ -d "$rapl" ]; then
            [ -f "$rapl/constraint_0_power_limit_uw" ] && echo 6000000 > "$rapl/constraint_0_power_limit_uw" 2>/dev/null || true
            [ -f "$rapl/constraint_1_power_limit_uw" ] && echo 10000000 > "$rapl/constraint_1_power_limit_uw" 2>/dev/null || true
        fi
    done

    # Intel i915 iGPU: lower min & boost floor back to RPn (~300 MHz) so RC6 deep sleep engages
    if [ -d /sys/class/drm/card0 ]; then
        RPN=$(cat /sys/class/drm/card0/gt_RPn_freq_mhz 2>/dev/null || echo 300)
        [ -f /sys/class/drm/card0/gt_min_freq_mhz ] && echo "$RPN" > /sys/class/drm/card0/gt_min_freq_mhz 2>/dev/null || true
        [ -f /sys/class/drm/card0/gt_boost_freq_mhz ] && echo "$RPN" > /sys/class/drm/card0/gt_boost_freq_mhz 2>/dev/null || true
    fi

    keep_wifi_responsive
}

show_status() {
    echo "Governor : $(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null || echo n/a)"
    echo "EPP      : $(cat /sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference 2>/dev/null || echo n/a)"
    echo "MinPerf  : $(cat /sys/devices/system/cpu/intel_pstate/min_perf_pct 2>/dev/null || echo n/a)%"
    echo "CPU kHz  : $(paste -sd' ' /sys/devices/system/cpu/cpu*/cpufreq/scaling_cur_freq 2>/dev/null || echo n/a)"
    if [ -f /sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw ]; then
        echo "RAPL PL1 : $(( $(cat /sys/class/powercap/intel-rapl:0/constraint_0_power_limit_uw) / 1000000 )) W"
        echo "RAPL PL2 : $(( $(cat /sys/class/powercap/intel-rapl:0/constraint_1_power_limit_uw) / 1000000 )) W"
    fi
    if [ -d /sys/class/drm/card0 ]; then
        echo "GPU MHz  : min=$(cat /sys/class/drm/card0/gt_min_freq_mhz 2>/dev/null) boost=$(cat /sys/class/drm/card0/gt_boost_freq_mhz 2>/dev/null) max=$(cat /sys/class/drm/card0/gt_max_freq_mhz 2>/dev/null)"
    fi
    if [ -f /sys/class/thermal/thermal_zone2/temp ]; then
        echo "Temp     : $(( $(cat /sys/class/thermal/thermal_zone2/temp) / 1000 )) C"
    fi
}

case "$MODE" in
    high)   apply_high ;;
    low)    apply_low ;;
    status) show_status ;;
    *)      echo "Usage: $0 {high|low|status}" >&2; exit 2 ;;
esac
EOF
    chmod 0755 /usr/local/sbin/minipc-power-mode.sh
    chown root:root /usr/local/sbin/minipc-power-mode.sh
}

install_persistent() {
    # Stop thermald from overriding dynamic PL1 during 'high' mode (silicon TCC at 105C stays active).
    systemctl stop thermald 2>/dev/null || true
    systemctl disable thermald 2>/dev/null || true

    # Persist iwlmvm CAM mode (power_scheme=1) and disable iwlwifi power_save
    cat <<'EOF' > /etc/modprobe.d/iwlwifi-performance.conf
options iwlwifi power_save=0
options iwlmvm power_scheme=1
EOF

    # Persist NetworkManager wifi.powersave = 2 (off)
    if [ -f /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf ]; then
        sed -i 's/wifi.powersave = 3/wifi.powersave = 2/' /etc/NetworkManager/conf.d/default-wifi-powersave-on.conf
    fi

    # Allow screen_server.py (non-root user) to switch ONLY high/low/status without password
    TARGET_USER="${SUDO_USER:-}"
    TMP_SUDO=$(mktemp)
    {
        echo "# Managed by remote-screen ops/tune-minipc-perf.sh"
        if [ -n "$TARGET_USER" ] && [ "$TARGET_USER" != "root" ]; then
            echo "${TARGET_USER} ALL=(root) NOPASSWD: /usr/local/sbin/minipc-power-mode.sh high, /usr/local/sbin/minipc-power-mode.sh low, /usr/local/sbin/minipc-power-mode.sh status"
        fi
        echo "%sudo ALL=(root) NOPASSWD: /usr/local/sbin/minipc-power-mode.sh high, /usr/local/sbin/minipc-power-mode.sh low, /usr/local/sbin/minipc-power-mode.sh status"
    } > "$TMP_SUDO"
    chmod 0440 "$TMP_SUDO"
    if command -v visudo >/dev/null 2>&1; then
        visudo -cf "$TMP_SUDO" >/dev/null
    fi
    mv "$TMP_SUDO" /etc/sudoers.d/minipc-power-mode
    chown root:root /etc/sudoers.d/minipc-power-mode

    # Boot into ultra-low power by default; screen_server.py boosts to 'high' on active session
    cat <<'EOF' > /etc/systemd/system/minipc-max-perf.service
[Unit]
Description=Intel N150 Mini PC Dynamic Power Base Profile (boot low-power, Wi-Fi CAM)
After=multi-user.target NetworkManager.service power-profiles-daemon.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/minipc-power-mode.sh low
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
EOF
    systemctl daemon-reload
    systemctl enable minipc-max-perf.service >/dev/null 2>&1 || true
}

install_power_helper
install_persistent

INIT_MODE="low"
if [ "${1:-}" = "--high" ]; then
    INIT_MODE="high"
fi
/usr/local/sbin/minipc-power-mode.sh "$INIT_MODE"

echo "=== Intel N150 Dynamic Power Profile Installed (current: ${INIT_MODE}) ==="
echo "  screen_server.py will auto-switch: active -> high (25W/3.6GHz), idle/standby -> low (6W/powersave)"
/usr/local/sbin/minipc-power-mode.sh status
