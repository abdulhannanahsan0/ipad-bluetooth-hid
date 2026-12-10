#!/bin/sh
# Toggle bluetoothd's "input" plugin. While it is loaded, bluetoothd owns the
# HID L2CAP ports (17/19) and ipad_hid.py cannot pretend to be a keyboard.
#   sudo ./setup.sh on    -> disable input plugin (laptop can act as keyboard/mouse)
#   sudo ./setup.sh off   -> restore normal bluetoothd (BT keyboards/mice work on Linux again)
set -e
DROPIN=/etc/systemd/system/bluetooth.service.d/ipad-hid.conf

case "$1" in
on)
    mkdir -p "$(dirname "$DROPIN")"
    printf '[Service]\nExecStart=\nExecStart=/usr/lib/bluetooth/bluetoothd -P input\n' > "$DROPIN"
    ;;
off)
    rm -f "$DROPIN"
    ;;
*)
    echo "usage: sudo $0 on|off"
    exit 1
    ;;
esac

systemctl daemon-reload
systemctl restart bluetooth
echo "bluetoothd restarted ($1)"
