#!/bin/bash
# Switch headless Intel N150 Xorg from CPU dummy_drv (swrast/llvmpipe) to native
# Intel i915 GPU hardware 3D acceleration (modesetting + Glamor + DRI3 + Iris OpenGL)
# using forced HDMI-A-1 1920x1080@60Hz EDID.

set -euo pipefail

if [ ! -f /usr/lib/firmware/edid/1920x1080.bin ]; then
    echo "ERROR: /usr/lib/firmware/edid/1920x1080.bin missing"
    exit 1
fi

# 1. Runtime & boot helper script for i915 HDMI-A-1 1080p60 EDID + connector force-on
cat <<'EOF' > /usr/local/sbin/intel-virtual-hdmi.sh
#!/bin/bash
set -e
for d in /sys/kernel/debug/dri/*/HDMI-A-1; do
    if [ -f "$d/edid_override" ]; then
        cat /usr/lib/firmware/edid/1920x1080.bin > "$d/edid_override" 2>/dev/null || true
    fi
done
if [ -f /sys/class/drm/card0-HDMI-A-1/status ]; then
    echo on > /sys/class/drm/card0-HDMI-A-1/status 2>/dev/null || true
fi
EOF
chmod 0755 /usr/local/sbin/intel-virtual-hdmi.sh

cat <<'EOF' > /etc/systemd/system/intel-virtual-hdmi.service
[Unit]
Description=Force Intel i915 HDMI-A-1 1920x1080@60Hz Virtual EDID for Headless Hardware GPU Acceleration
DefaultDependencies=no
After=sysinit.target local-fs.target systemd-modules-load.service
Before=display-manager.service gdm.service plymouth-quit.service

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/intel-virtual-hdmi.sh
RemainAfterExit=yes

[Install]
WantedBy=sysinit.target multi-user.target
EOF

# 2. Move dummy Xorg config out of /etc/X11/xorg.conf.d/ and disable modesetting
#    direct PageFlip so DRI3 Present blits through the Glamor root pixmap (otherwise
#    Mutter flips scanout BOs past X11 ScreenPixmap and XShmGetImage reads black).
if [ -f /etc/X11/xorg.conf.d/01-dummy.conf ]; then
    mv /etc/X11/xorg.conf.d/01-dummy.conf /etc/X11/01-dummy.conf.bak
fi
rm -f /etc/X11/xorg.conf.d/01-dummy.conf.disabled /etc/X11/xorg.conf.d/10-intel-headless.conf

cat <<'EOF' > /etc/X11/xorg.conf.d/10-modesetting.conf
Section "OutputClass"
    Identifier "Intel Glamor NoPageFlip"
    MatchDriver "i915"
    Driver "modesetting"
    Option "AccelMethod" "glamor"
    Option "PageFlip" "false"
EndSection
EOF

# 3. Persist kernel cmdline fallback (video=HDMI-A-1:1920x1080@60D) in GRUB if not already present
if [ -f /etc/default/grub ] && ! grep -q "video=HDMI-A-1:1920x1080@60D" /etc/default/grub; then
    cp /etc/default/grub /etc/default/grub.bak.sshscreen
    sed -i 's/GRUB_CMDLINE_LINUX_DEFAULT="\([^"]*\)"/GRUB_CMDLINE_LINUX_DEFAULT="\1 drm.edid_firmware=HDMI-A-1:edid\/1920x1080.bin video=HDMI-A-1:1920x1080@60D"/' /etc/default/grub
    update-grub 2>/dev/null || true
fi

systemctl daemon-reload
systemctl enable intel-virtual-hdmi.service >/dev/null 2>&1 || true
/usr/local/sbin/intel-virtual-hdmi.sh

echo "DRM HDMI-A-1 status: $(cat /sys/class/drm/card0-HDMI-A-1/status)"
echo "DRM HDMI-A-1 modes : $(paste -sd' ' /sys/class/drm/card0-HDMI-A-1/modes)"

if [ "${1:-}" = "--restart" ]; then
    echo "Restarting gdm to activate Intel i915 GPU Xorg session..."
    systemctl restart gdm
    sleep 4
    loginctl list-sessions --no-legend
fi
