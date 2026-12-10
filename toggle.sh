#!/bin/sh
# Bound to a Hyprland shortcut: start/stop the iPad bridge service.
if systemctl is-active --quiet ipad-hid.service; then
    systemctl stop ipad-hid.service && notify-send -a iPad -t 1500 iPad "iPad control off"
else
    systemctl start ipad-hid.service && notify-send -a iPad -t 1500 iPad "iPad control on - connecting..."
fi
