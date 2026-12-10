<div align="center">

# iPad Bluetooth HID Bridge

**Use a Linux laptop's keyboard, touchpad and TrackPoint on an iPad. The laptop pretends to be a Bluetooth keyboard and mouse, so the iPad needs no app.**

![Python](https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white)
![Linux](https://img.shields.io/badge/platform-Linux%20%7C%20BlueZ-FCC624?logo=linux&logoColor=black)
![Bluetooth](https://img.shields.io/badge/Bluetooth-Classic%20HID%20(L2CAP)-0082FC?logo=bluetooth&logoColor=white)
![License](https://img.shields.io/badge/license-MIT-blue)

</div>

---

Tap **Right Ctrl** to send the keyboard and pointer to the iPad, and tap it again to bring them back. While the iPad has control, the laptop's input devices are grabbed so Linux ignores them. It works like a one-way Universal Control.

## Features

- **Keyboard, mouse and media keys** in one composite HID device: an 8-modifier, 6-key rollover keyboard; a 5-button mouse with 16-bit motion; and consumer control (volume, play/pause, brightness, Home, Search).
- **Smooth scrolling.** The report descriptor declares a *Resolution Multiplier* feature, so iPadOS can scroll in 1/120-notch steps instead of whole notches.
- **Native touchpad gestures, translated:** one finger moves, two scroll, taps with 1/2/3 fingers give left/right/middle click, and a two-finger press gives a right click.
- **TrackPoint support**, including middle-button + stick scrolling. The TrackPoint report rate is raised from 100 to 200 Hz while the bridge runs, then restored.
- **Edge switching (optional).** Push the pointer past a screen edge to move onto the iPad and push back to return. The Linux cursor position comes from Hyprland's IPC socket. The iPad's pointer position is dead-reckoned from the motion sent after it is "slammed" to a known edge on entry.
- **Auto-reconnect** to the last iPad, and desktop notifications when it connects or disconnects.
- **Ctrl → ⌘ remap** (`--ctrl-is-cmd`), so Ctrl+C/V/Z work as on a Mac keyboard.

## How it works

```mermaid
sequenceDiagram
    participant Dev as evdev<br/>(keyboard / touchpad / TrackPoint)
    participant Br as ipad_hid.py
    participant Bz as BlueZ (D-Bus)
    participant iPad
    Br->>Bz: Register HID SDP record + pairing agent
    iPad->>Br: L2CAP connect, PSM 17 (control) + 19 (interrupt)
    Br->>Br: Tune link (exit sniff, role switch, QoS)
    Dev->>Br: Input events (grabbed while iPad has focus)
    Br->>iPad: HID input reports (keyboard / mouse / consumer)
    iPad->>Br: LED output report (Caps Lock)
```

- **Being a HID device on Linux.** `bluetoothd`'s `input` plugin normally owns L2CAP PSMs 17 and 19. `setup.sh` restarts it with `-P input` so this program can bind them. An **SDP record** with the HID descriptor is registered over BlueZ's D-Bus `ProfileManager1`.
- **Pairing.** A custom BlueZ agent accepts "Just Works" pairing but **rejects the iPad's audio and call profiles**. Without that, iOS picks the laptop as a Bluetooth speaker.
- **Latency.** By default the link delivers mouse reports in bursts tens of milliseconds apart. The bridge talks to the controller over a raw HCI socket to:
  1. disable and exit **sniff mode**, so the radio stays awake;
  2. request the **master role**, since a slave can only transmit when polled. If the iPad refuses, it reconnects from the laptop side, because the side that initiates becomes master;
  3. fall back to a guaranteed-service **QoS** request with 1.25 ms latency;
  4. use HCI *Number of Completed Packets* to keep **at most one report in flight**, so a queue never builds up.
- It also runs as a systemd service with real-time `SCHED_RR` priority, so system load doesn't delay forwarded input.

## Install

Requirements: Linux with BlueZ 5, Python 3.10+, `python-dbus`, `python-gobject` and `python-evdev`. The Hyprland integration is optional.

```bash
git clone https://github.com/abdulhannanahsan0/ipad-bluetooth-hid
cd ipad-bluetooth-hid

# Try it once in the foreground
sudo ./setup.sh on            # let the bridge own the HID ports
sudo ./ipad_hid.py --pair     # on the iPad: Settings > Bluetooth > "ThinkPad Keyboard"

# Or install as a service (starts at boot; toggle.sh can be bound to a hotkey)
sudo ./install.sh
sudo ./install.sh remove      # uninstall and restore normal Bluetooth input
```

> While the bridge is installed, Bluetooth keyboards and mice can't connect *to Linux*, because the input plugin is off. `sudo ./setup.sh off` restores it.

## Options

| Flag | Default | Meaning |
|---|---|---|
| `--name` | `ThinkPad Keyboard` | Name shown on the iPad |
| `--hotkey` | `KEY_RIGHTCTRL` | Key that switches focus when tapped alone |
| `--edge right\|left` | off | Switch by pushing the pointer past this screen edge |
| `--ctrl-is-cmd` | off | Swap Ctrl and Super |
| `--pointer-speed`, `--touchpad-speed`, `--scroll-speed` | 1.0 | Sensitivity |
| `--invert-scroll`, `--no-tap` | off | Touchpad behaviour |
| `--ipad ADDR` | last used | Bluetooth address to connect to |
| `--pair` | auto | Make the laptop discoverable |
| `--no-reconnect` | off | Don't auto-reconnect |

## Files

| File | Purpose |
|---|---|
| `ipad_hid.py` | The bridge: HID descriptor, SDP record, L2CAP link, HCI tuning, evdev input, gesture handling |
| `setup.sh` | Toggles `bluetoothd`'s input plugin via a systemd drop-in |
| `install.sh` | Installs the systemd service and a polkit rule (start/stop without a password) |
| `toggle.sh` | Starts or stops the service, for binding to a keyboard shortcut |
| `systemd/` | Service and polkit templates |

## License

MIT. See [LICENSE](LICENSE).
