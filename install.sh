#!/bin/sh
# One-time install: run the iPad bridge as a background service and allow
# toggling it from a keyboard shortcut without sudo.
#   sudo ./install.sh            install + start at boot
#   sudo ./install.sh remove     uninstall and restore normal Bluetooth
set -e
cd "$(dirname "$0")"

if [ "$1" = remove ]; then
    systemctl disable --now ipad-hid.service 2>/dev/null || true
    rm -f /etc/systemd/system/ipad-hid.service /etc/polkit-1/rules.d/50-ipad-hid.rules
    ./setup.sh off
    exit 0
fi

systemctl stop ipad-hid.service 2>/dev/null || true
pkill -9 -f ipad_hid.py 2>/dev/null || true
# Fill in the install path and the desktop user (the one who ran sudo).
USER_NAME="${SUDO_USER:-$(logname 2>/dev/null || echo root)}"
fill() { sed -e "s|@INSTALL_DIR@|$(pwd)|g" -e "s|@USER@|$USER_NAME|g" "$1"; }
fill systemd/ipad-hid.service > /etc/systemd/system/ipad-hid.service
fill systemd/50-ipad-hid.rules > /etc/polkit-1/rules.d/50-ipad-hid.rules
chmod 644 /etc/systemd/system/ipad-hid.service /etc/polkit-1/rules.d/50-ipad-hid.rules
./setup.sh on
systemctl daemon-reload
systemctl enable ipad-hid.service
systemctl restart ipad-hid.service
echo "Installed. Logs: journalctl -u ipad-hid -f"
