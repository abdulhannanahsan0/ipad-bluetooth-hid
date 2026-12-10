#!/usr/bin/env python3
"""Turn this Linux laptop into a Bluetooth keyboard + mouse for an iPad.

Tap Right Ctrl (on its own) to switch input between Linux and the iPad.
While the iPad has control, the laptop's keyboard, touchpad and TrackPoint
are grabbed so Linux ignores them.

Run with:  sudo ./ipad_hid.py      (after: sudo ./setup.sh on)
"""
import argparse
import collections
import fcntl
import glob
import json
import os
import pwd
import select
import socket
import struct
import subprocess
import sys
import threading
import time

import dbus
import dbus.mainloop.glib
import dbus.service
import evdev
from evdev import ecodes as e
from gi.repository import GLib

MAX_INFLIGHT = 3
PSM_CTRL = 0x11
PSM_INTR = 0x13
HID_UUID = "00001124-0000-1000-8000-00805f9b34fb"
BT_SECURITY_MEDIUM = 2
ADDR_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ipad_address")

# Report 1: keyboard (mods, reserved, 6 keys) + LED output
# Report 2: mouse (5 buttons, 16-bit X/Y/wheel/pan) + resolution-multiplier feature
# Report 3: consumer control (one 16-bit usage: volume, media, brightness, home)
REPORT_DESCRIPTOR = "".join([
    # Keyboard, report 1
    "05010906a1018501",
    "050719e029e715002501750195088102",       # 8 modifier bits
    "950175088101",                           # reserved byte
    "950575010508190129059102",               # 5 LEDs (output)
    "950175039101",                           # LED padding
    "95067508150026ff00050719002aff008100",   # 6 key slots
    "c0",
    # Mouse, report 2
    "05010902a10185020901a100",
    "05091901290515002501950575018102",       # 5 buttons
    "950175038101",                           # padding
    "050109300931160180" "26ff7f751095028106",  # X, Y: 16-bit relative
    # Wheel and pan, each with a Resolution Multiplier feature (1 or 120).
    # If the iPad enables it, scrolling is sent in 1/120-notch steps (smooth).
    "a102" "0948150025013501457875029501b102" "35004500"
    "093816018026ff7f751095018106" "c0",
    "a102" "05010948150025013501457875029501b102" "35004500"
    "050c0a380216018026ff7f751095018106" "c0",
    "75049501b101",                           # feature padding
    "c0c0",
    # Consumer control, report 3
    "050c0901a1018503150026ff0319002aff03751095018100c0",
])

SDP_RECORD = """<?xml version="1.0" encoding="UTF-8" ?>
<record>
  <attribute id="0x0001"><sequence><uuid value="0x1124" /></sequence></attribute>
  <attribute id="0x0004"><sequence>
    <sequence><uuid value="0x0100" /><uint16 value="0x0011" /></sequence>
    <sequence><uuid value="0x0011" /></sequence>
  </sequence></attribute>
  <attribute id="0x0005"><sequence><uuid value="0x1002" /></sequence></attribute>
  <attribute id="0x0006"><sequence>
    <uint16 value="0x656e" /><uint16 value="0x006a" /><uint16 value="0x0100" />
  </sequence></attribute>
  <attribute id="0x0009"><sequence>
    <sequence><uuid value="0x1124" /><uint16 value="0x0101" /></sequence>
  </sequence></attribute>
  <attribute id="0x000d"><sequence><sequence>
    <sequence><uuid value="0x0100" /><uint16 value="0x0013" /></sequence>
    <sequence><uuid value="0x0011" /></sequence>
  </sequence></sequence></attribute>
  <attribute id="0x0100"><text value="{name}" /></attribute>
  <attribute id="0x0101"><text value="Keyboard and mouse" /></attribute>
  <attribute id="0x0102"><text value="Linux" /></attribute>
  <attribute id="0x0200"><uint16 value="0x0100" /></attribute>
  <attribute id="0x0201"><uint16 value="0x0111" /></attribute>
  <attribute id="0x0202"><uint8 value="0xc0" /></attribute>
  <attribute id="0x0203"><uint8 value="0x00" /></attribute>
  <attribute id="0x0204"><boolean value="true" /></attribute>
  <attribute id="0x0205"><boolean value="true" /></attribute>
  <attribute id="0x0206"><sequence><sequence>
    <uint8 value="0x22" /><text encoding="hex" value="{descriptor}" />
  </sequence></sequence></attribute>
  <attribute id="0x0207"><sequence><sequence>
    <uint16 value="0x0409" /><uint16 value="0x0100" />
  </sequence></sequence></attribute>
  <attribute id="0x0209"><boolean value="true" /></attribute>
  <attribute id="0x020a"><boolean value="false" /></attribute>
  <attribute id="0x020b"><uint16 value="0x0100" /></attribute>
  <attribute id="0x020c"><uint16 value="0x0c80" /></attribute>
  <attribute id="0x020d"><boolean value="true" /></attribute>
  <attribute id="0x020e"><boolean value="false" /></attribute>
</record>
"""

# --- evdev -> HID usage tables -------------------------------------------------

KEYMAP = {}
for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
    KEYMAP[getattr(e, "KEY_" + c)] = 0x04 + i
for i, c in enumerate("1234567890"):
    KEYMAP[getattr(e, "KEY_" + c)] = 0x1E + i
for i in range(12):
    KEYMAP[getattr(e, "KEY_F%d" % (i + 1))] = 0x3A + i
for i, c in enumerate("123456789"):
    KEYMAP[getattr(e, "KEY_KP" + c)] = 0x59 + i
KEYMAP.update({
    e.KEY_ENTER: 0x28, e.KEY_ESC: 0x29, e.KEY_BACKSPACE: 0x2A, e.KEY_TAB: 0x2B,
    e.KEY_SPACE: 0x2C, e.KEY_MINUS: 0x2D, e.KEY_EQUAL: 0x2E, e.KEY_LEFTBRACE: 0x2F,
    e.KEY_RIGHTBRACE: 0x30, e.KEY_BACKSLASH: 0x31, e.KEY_SEMICOLON: 0x33,
    e.KEY_APOSTROPHE: 0x34, e.KEY_GRAVE: 0x35, e.KEY_COMMA: 0x36, e.KEY_DOT: 0x37,
    e.KEY_SLASH: 0x38, e.KEY_CAPSLOCK: 0x39, e.KEY_SYSRQ: 0x46,
    e.KEY_SCROLLLOCK: 0x47, e.KEY_PAUSE: 0x48, e.KEY_INSERT: 0x49, e.KEY_HOME: 0x4A,
    e.KEY_PAGEUP: 0x4B, e.KEY_DELETE: 0x4C, e.KEY_END: 0x4D, e.KEY_PAGEDOWN: 0x4E,
    e.KEY_RIGHT: 0x4F, e.KEY_LEFT: 0x50, e.KEY_DOWN: 0x51, e.KEY_UP: 0x52,
    e.KEY_NUMLOCK: 0x53, e.KEY_KPSLASH: 0x54, e.KEY_KPASTERISK: 0x55,
    e.KEY_KPMINUS: 0x56, e.KEY_KPPLUS: 0x57, e.KEY_KPENTER: 0x58, e.KEY_KP0: 0x62,
    e.KEY_KPDOT: 0x63, e.KEY_102ND: 0x64, e.KEY_COMPOSE: 0x65, e.KEY_KPEQUAL: 0x67,
})

MODIFIERS = {
    e.KEY_LEFTCTRL: 0x01, e.KEY_LEFTSHIFT: 0x02, e.KEY_LEFTALT: 0x04, e.KEY_LEFTMETA: 0x08,
    e.KEY_RIGHTCTRL: 0x10, e.KEY_RIGHTSHIFT: 0x20, e.KEY_RIGHTALT: 0x40, e.KEY_RIGHTMETA: 0x80,
}

CONSUMER = {
    e.KEY_VOLUMEUP: 0xE9, e.KEY_VOLUMEDOWN: 0xEA, e.KEY_MUTE: 0xE2,
    e.KEY_PLAYPAUSE: 0xCD, e.KEY_NEXTSONG: 0xB5, e.KEY_PREVIOUSSONG: 0xB6,
    e.KEY_STOPCD: 0xB7, e.KEY_BRIGHTNESSUP: 0x6F, e.KEY_BRIGHTNESSDOWN: 0x70,
    e.KEY_HOMEPAGE: 0x223, e.KEY_SEARCH: 0x221,
}

MOUSE_BUTTONS = {
    e.BTN_LEFT: 0x01, e.BTN_RIGHT: 0x02, e.BTN_MIDDLE: 0x04,
    e.BTN_SIDE: 0x08, e.BTN_EXTRA: 0x10,
}

FINGER_TOOLS = {
    e.BTN_TOOL_FINGER: 1, e.BTN_TOOL_DOUBLETAP: 2, e.BTN_TOOL_TRIPLETAP: 3,
    e.BTN_TOOL_QUADTAP: 4, e.BTN_TOOL_QUINTTAP: 5,
}


def log(msg):
    print(time.strftime("%H:%M:%S"), msg, flush=True)


NOTIFY_USER = None


def notify(msg):
    """Desktop popup for the logged-in user (we run as root)."""
    if not NOTIFY_USER:
        return
    try:
        uid = pwd.getpwnam(NOTIFY_USER).pw_uid
        subprocess.Popen(
            ["runuser", "-u", NOTIFY_USER, "--", "env",
             "DBUS_SESSION_BUS_ADDRESS=unix:path=/run/user/%d/bus" % uid,
             "notify-send", "-a", "iPad", "-t", "1500",
             "-h", "string:x-canonical-private-synchronous:ipad-hid", "iPad", msg],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (KeyError, OSError):
        pass


def keep_link_active(link, addr, still_connected):
    """Tune the iPad's Bluetooth link for the lowest latency, for as long as it
    is connected:

    1. No sniff (power-save) mode: in sniff the radio only wakes every few tens
       of ms, so mouse reports arrive in bursts. If the iPad forces it anyway,
       we exit it again.
    2. Become the link master: a slave may only transmit when the master polls
       it (often every ~25 ms); a master transmits in the next free slot.
    3. If the iPad refuses the role switch, ask it via QoS to poll us as often
       as possible, and failing that drop the link and reconnect from the
       laptop side - whoever initiates a connection becomes master.
    4. Report HCI "packets completed" to the link, so it never has more than
       one report in flight (no queue building up = no lag)."""
    dev_id = link.dev_id
    HCIGETCONNINFO = 0x800448D5
    OP_POLICY, OP_EXIT_SNIFF, OP_ROLE_DISC, OP_SWITCH_ROLE, OP_QOS = (
        0x080D, 0x0804, 0x0809, 0x080B, 0x0807)
    EVT_QOS_DONE, EVT_CMD_COMPLETE, EVT_CMD_STATUS, EVT_ROLE_CHANGE, EVT_MODE_CHANGE = (
        0x0D, 0x0E, 0x0F, 0x12, 0x14)
    EVT_PKTS_DONE, OP_DISCONNECT = 0x13, 0x0406

    def cmd(opcode, params):
        s.send(struct.pack("<BHB", 0x01, opcode, len(params)) + params)

    def become_master():
        if link.try_master_reconnect():
            log("Reconnecting from the laptop side so it controls the link timing")
            cmd(OP_DISCONNECT, struct.pack("<HB", handle, 0x13))

    def ask_qos():
        # flags, service type 2 (guaranteed), token rate, peak bandwidth,
        # latency 1250 us, delay variation: don't care
        cmd(OP_QOS, struct.pack("<HBBIIII", handle, 0, 2, 0xFFFFFFFF, 0xFFFFFFFF, 1250, 0xFFFFFFFF))

    try:
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI)
        s.bind((dev_id,))
        # HCI_FILTER: event packets, all events
        s.setsockopt(0, 2, struct.pack("<IIIH2x", 1 << 4, 0xFFFFFFFF, 0xFFFFFFFF, 0))
        bdaddr = bytes.fromhex(addr.replace(":", ""))[::-1]
        # struct hci_conn_info_req: bdaddr(6) type(1) pad(1), then hci_conn_info
        # whose first field (u16 handle) is 2-byte aligned -> offset 8
        req = bytearray(bdaddr + b"\x01" + bytes(1 + 16))       # ACL link
        fcntl.ioctl(s.fileno(), HCIGETCONNINFO, req)
        handle = struct.unpack_from("<H", req, 8)[0]
        # Link policy: role switch only (no sniff/hold/park)
        cmd(OP_POLICY, struct.pack("<HH", handle, 0x0001))
        cmd(OP_EXIT_SNIFF, struct.pack("<H", handle))
        cmd(OP_ROLE_DISC, struct.pack("<H", handle))
    except OSError as err:
        log("(could not tune the Bluetooth link: %s)" % err)
        return
    s.settimeout(1.0)
    while still_connected():
        try:
            pkt = s.recv(260)
        except socket.timeout:
            continue
        except OSError:
            break
        if len(pkt) < 4 or pkt[0] != 0x04:
            continue
        evt, p = pkt[1], pkt[3:]
        try:
            if evt == EVT_CMD_COMPLETE and len(p) >= 4:
                opcode, status = struct.unpack_from("<H", p, 1)[0], p[3]
                if opcode == OP_POLICY:
                    log("Bluetooth power-save (sniff) mode disabled" if status == 0
                        else "(controller refused to disable sniff mode: status 0x%02x)" % status)
                elif opcode == OP_ROLE_DISC and status == 0 and len(p) >= 7:
                    if p[6] == 0:
                        log("Laptop is the Bluetooth master - lowest latency")
                    else:
                        cmd(OP_SWITCH_ROLE, bdaddr + b"\x00")
            elif evt == EVT_CMD_STATUS and len(p) >= 4:
                status, opcode = p[0], struct.unpack_from("<H", p, 2)[0]
                if opcode == OP_SWITCH_ROLE and status != 0:
                    log("Role switch not possible (0x%02x) - requesting fast polling instead" % status)
                    ask_qos()
            elif evt == EVT_ROLE_CHANGE and len(p) >= 8 and p[1:7] == bdaddr:
                if p[0] == 0 and p[7] == 0:
                    log("Laptop is now the Bluetooth master - lowest latency")
                else:
                    log("iPad refused the role switch (0x%02x) - requesting fast polling instead" % p[0])
                    ask_qos()
            elif evt == EVT_QOS_DONE and len(p) >= 19 and struct.unpack_from("<H", p, 1)[0] == handle:
                if p[0] == 0:
                    log("iPad agreed to poll every %.2f ms" % (struct.unpack_from("<I", p, 13)[0] / 1000))
                else:
                    log("(fast polling request refused: 0x%02x)" % p[0])
                    become_master()
            elif evt == EVT_PKTS_DONE and len(p) >= 1:
                for i in range(p[0]):
                    if len(p) < 5 + 4 * i:
                        break
                    h, n = struct.unpack_from("<HH", p, 1 + 4 * i)
                    if h == handle:
                        link.packets_done(n)
            elif evt == EVT_MODE_CHANGE and len(p) >= 4:
                if p[0] == 0 and struct.unpack_from("<H", p, 1)[0] == handle and p[3] == 2:
                    log("iPad switched the link to sniff mode - switching back")
                    cmd(OP_EXIT_SNIFF, struct.pack("<H", handle))
        except OSError:
            pass
    s.close()


def set_trackpoint_rate(rate):
    """TrackPoint reports 100 times/s by default; 200 halves its input latency.
    Returns the previous {path: rate} so it can be restored."""
    old = {}
    for path in glob.glob("/sys/bus/serio/devices/serio*/rate"):
        try:
            with open(path) as f:
                old[path] = f.read().strip()
            with open(path, "w") as f:
                f.write(str(rate))
        except OSError:
            pass
    return old


def restore_rates(old):
    for path, rate in old.items():
        try:
            with open(path, "w") as f:
                f.write(rate)
        except OSError:
            pass


# --- Bluetooth HID link ---------------------------------------------------------

class HidLink:
    def __init__(self, adapter_addr, dev_id, on_connect):
        self.adapter_addr = adapter_addr
        self.dev_id = dev_id
        self.on_connect = on_connect
        self.wake = threading.Event()
        self.lock = threading.Lock()
        self.ctrl = self.intr = None
        self.peer = None
        self.known_peer = self._load_peer()
        # Outgoing reports. Mouse motion is merged into the last queued report
        # while Bluetooth is busy, so the pointer catches up instead of lagging.
        self.queue = collections.deque()
        self.hires = False              # iPad accepted 1/120-notch scrolling
        self.multiplier_bits = 0
        self.stat_sent = self.stat_merged = 0
        self.stat_block_max = 0.0
        self.inflight = 0               # reports handed to the radio, not yet delivered
        self.completions = 0            # "packets completed" events seen on this link
        self.stat_timeouts = 0
        self.stat_since = time.monotonic()
        self.last_master_try = 0.0
        self.reconnect_soon = False
        self.queue_cv = threading.Condition()
        threading.Thread(target=self._send_loop, daemon=True).start()

    @property
    def connected(self):
        return self.intr is not None

    def _load_peer(self):
        try:
            with open(ADDR_FILE) as f:
                return f.read().strip() or None
        except OSError:
            return None

    def _socket(self):
        s = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_SEQPACKET, socket.BTPROTO_L2CAP)
        s.setsockopt(socket.SOL_BLUETOOTH, socket.BT_SECURITY,
                     struct.pack("BB", BT_SECURITY_MEDIUM, 0))
        return s

    def _listen(self, psm):
        s = self._socket()
        try:
            s.bind((self.adapter_addr, psm))
        except OSError as err:
            sys.exit("Cannot bind L2CAP PSM %d (%s).\n"
                     "bluetoothd's input plugin is still holding it - run: sudo ./setup.sh on"
                     % (psm, err))
        s.listen(1)
        return s

    def start(self, reconnect):
        ctrl_srv = self._listen(PSM_CTRL)
        intr_srv = self._listen(PSM_INTR)
        threading.Thread(target=self._serve, args=(ctrl_srv, intr_srv), daemon=True).start()
        if reconnect:
            threading.Thread(target=self._reconnect_loop, daemon=True).start()

    def _serve(self, ctrl_srv, intr_srv):
        while True:
            ctrl, peer = ctrl_srv.accept()
            addr = peer[0]
            intr_srv.settimeout(10)
            try:
                intr, _ = intr_srv.accept()
            except socket.timeout:
                ctrl.close()
                continue
            finally:
                intr_srv.settimeout(None)
            self._attach(ctrl, intr, addr)

    def _paired_ipads(self):
        """Paired devices with 'iPad' in their name - used until one connects as HID."""
        try:
            out = subprocess.run(["bluetoothctl", "devices", "Paired"], capture_output=True,
                                 text=True, timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        peers = []
        for line in out.splitlines():
            parts = line.split(" ", 2)
            if len(parts) == 3 and parts[0] == "Device" and "ipad" in parts[2].lower():
                peers.append(parts[1])
        return peers

    def _reconnect_loop(self):
        delay = 3
        last_err = None
        while True:
            self.wake.wait(delay)
            self.wake.clear()
            if self.reconnect_soon:
                self.reconnect_soon = False
                for _ in range(30):             # wait for the old link to drop
                    if not self.connected:
                        break
                    time.sleep(0.1)
                time.sleep(0.3)
            if self.connected:
                delay = 3
                continue
            peers = [self.known_peer] if self.known_peer else self._paired_ipads()
            for peer in peers:
                ctrl = intr = None
                try:
                    ctrl = self._socket()
                    ctrl.settimeout(8)
                    ctrl.connect((peer, PSM_CTRL))
                    intr = self._socket()
                    intr.settimeout(8)
                    intr.connect((peer, PSM_INTR))
                    ctrl.settimeout(None)
                    intr.settimeout(None)
                except OSError as err:
                    for s in (ctrl, intr):
                        if s:
                            s.close()
                    if str(err) != last_err:
                        last_err = str(err)
                        log("Connecting keyboard channel to %s failed: %s (retrying)" % (peer, err))
                    continue
                if self.connected:
                    ctrl.close()
                    intr.close()
                else:
                    self._attach(ctrl, intr, peer)
                break
            # back off so paging a sleeping iPad doesn't disturb headphone audio
            delay = 3 if self.connected else min(delay * 2, 60)

    def _attach(self, ctrl, intr, addr):
        with self.lock:
            self._close_locked()
            self.ctrl, self.intr, self.peer = ctrl, intr, addr
        if addr != self.known_peer:
            self.known_peer = addr
            try:
                with open(ADDR_FILE, "w") as f:
                    f.write(addr + "\n")
            except OSError:
                pass
        # A tiny send buffer keeps at most a few reports in flight; the rest
        # get merged in self.queue rather than piling up as latency.
        intr.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1024)
        with self.queue_cv:
            self.inflight = 0
            self.completions = 0
        threading.Thread(target=keep_link_active, daemon=True,
                         args=(self, addr, lambda: self.intr is intr)).start()
        log("iPad connected (%s). Tap Right Ctrl to control it." % addr)
        notify("Connected - tap Right Ctrl to control the iPad")
        threading.Thread(target=self._read_loop, args=(ctrl, intr), daemon=True).start()
        self.on_connect(addr)

    def _close_locked(self):
        for s in (self.ctrl, self.intr):
            if s:
                try:
                    s.close()
                except OSError:
                    pass
        self.ctrl = self.intr = self.peer = None

    def _detach(self, ctrl):
        with self.lock:
            if self.ctrl is not ctrl:
                return
            self._close_locked()
        with self.queue_cv:
            self.queue.clear()
        self.hires = False
        self.multiplier_bits = 0
        log("iPad disconnected.")
        notify("Disconnected")

    def _read_loop(self, ctrl, intr):
        try:
            while True:
                ready, _, _ = select.select([ctrl, intr], [], [])
                for s in ready:
                    msg = s.recv(64)
                    if not msg:
                        raise OSError("closed")
                    if s is ctrl:
                        self._handle_control(ctrl, msg)
        except (OSError, ValueError):
            self._detach(ctrl)

    def _handle_control(self, ctrl, msg):
        kind, param = msg[0] >> 4, msg[0] & 0x0F
        if kind == 0x1:                       # HID_CONTROL
            if param == 0x5:                  # virtual cable unplug
                raise OSError("unplugged")
            return
        rtype = param & 0x3                   # 1 input, 2 output, 3 feature
        if kind == 0x4:                       # GET_REPORT
            rid = msg[1] if len(msg) > 1 else 1
            if rtype == 3 and rid == 2:
                ctrl.send(bytes([0xA3, 2, self.multiplier_bits]))
            else:
                size = {1: 8, 2: 9, 3: 2}.get(rid, 8)
                ctrl.send(bytes([0xA0 | rtype, rid]) + bytes(size))
        elif kind == 0x5 and rtype == 3 and len(msg) >= 3 and msg[1] == 2:   # SET_REPORT feature
            self.multiplier_bits = msg[2] & 0x0F
            self.hires = bool(self.multiplier_bits & 0x03)
            log("iPad enabled smooth high-resolution scrolling" if self.hires
                else "iPad uses notch scrolling")
            ctrl.send(b"\x00")
        elif kind == 0x6:                     # GET_PROTOCOL -> report protocol
            ctrl.send(b"\xa0\x01")
        elif kind == 0x8:                     # GET_IDLE
            ctrl.send(b"\xa0\x00")
        else:                                 # SET_REPORT / SET_PROTOCOL / SET_IDLE / ...
            ctrl.send(b"\x00")

    def send(self, report):
        if self.intr is None:
            return
        with self.queue_cv:
            self.queue.append(report)
            self.queue_cv.notify()

    def send_mouse(self, buttons, dx, dy, wheel, pan):
        if self.intr is None:
            return
        with self.queue_cv:
            last = self.queue[-1] if self.queue else None
            if isinstance(last, list) and last[0] == buttons:
                self.stat_merged += 1
                last[1] += dx
                last[2] += dy
                last[3] += wheel
                last[4] += pan
            else:
                self.queue.append([buttons, dx, dy, wheel, pan])
                self.queue_cv.notify()

    def _send_loop(self):
        while True:
            t = time.monotonic()
            with self.queue_cv:
                while not self.queue:
                    if t - self.stat_since > 3:
                        self.stat_since = t
                    self.queue_cv.wait()
                    t = time.monotonic()
                # Keep at most MAX_INFLIGHT reports in the radio. While we wait,
                # new motion merges into the queued report, so what gets sent
                # next is always the latest position, not a stale one.
                # Only pace once completion events are actually arriving -
                # otherwise we'd just be waiting out timeouts.
                while self.completions and self.inflight >= MAX_INFLIGHT:
                    if not self.queue_cv.wait(0.03):
                        self.inflight = 0       # completion event lost: don't stall
                        self.stat_timeouts += 1
                        break
                item = self.queue.popleft()
                self.inflight += 1
                if isinstance(item, list):
                    buttons, dx, dy, w, p = item
                    x = max(-32767, min(32767, dx))
                    y = max(-32767, min(32767, dy))
                    w2 = max(-32767, min(32767, w))
                    p2 = max(-32767, min(32767, p))
                    if (x, y, w2, p2) != (dx, dy, w, p):    # too big for one report
                        self.queue.appendleft([buttons, dx - x, dy - y, w - w2, p - p2])
                    report = struct.pack("<BBhhhh", 2, buttons, x, y, w2, p2)
                else:
                    report = item
            intr = self.intr
            if intr is None:
                continue
            try:
                intr.send(b"\xa1" + report)
            except OSError:
                pass
            self.stat_sent += 1
            self.stat_block_max = max(self.stat_block_max, time.monotonic() - t)
            now = time.monotonic()
            if now - self.stat_since >= 3:
                log("link: %d reports/s, merged %d, max wait %.0f ms, completions %d, "
                    "timeouts %d" % (self.stat_sent / (now - self.stat_since), self.stat_merged,
                                     self.stat_block_max * 1000, self.completions,
                                     self.stat_timeouts))
                self.stat_sent = self.stat_merged = self.stat_timeouts = 0
                self.stat_block_max = 0.0
                self.stat_since = now

    def packets_done(self, n):
        with self.queue_cv:
            self.completions += n
            self.inflight = max(0, self.inflight - n)
            self.queue_cv.notify_all()

    def try_master_reconnect(self):
        """Allow one drop-and-reconnect per minute, then dial out right away."""
        now = time.monotonic()
        if now - self.last_master_try < 60:
            return False
        self.last_master_try = now
        self.reconnect_soon = True
        self.wake.set()
        return True


# --- HID report builders --------------------------------------------------------

class KeyboardOut:
    def __init__(self, link, ctrl_is_cmd):
        self.link = link
        self.mods = 0
        self.keys = []
        self.swap = {}
        if ctrl_is_cmd:
            self.swap = {e.KEY_LEFTCTRL: e.KEY_LEFTMETA, e.KEY_LEFTMETA: e.KEY_LEFTCTRL,
                         e.KEY_RIGHTCTRL: e.KEY_RIGHTMETA, e.KEY_RIGHTMETA: e.KEY_RIGHTCTRL}

    def key(self, code, down):
        code = self.swap.get(code, code)
        if code in MODIFIERS:
            bit = MODIFIERS[code]
            self.mods = (self.mods | bit) if down else (self.mods & ~bit)
        elif code in KEYMAP:
            usage = KEYMAP[code]
            if down and usage not in self.keys:
                self.keys = (self.keys + [usage])[-6:]
            elif not down and usage in self.keys:
                self.keys.remove(usage)
            else:
                return
        elif code in CONSUMER:
            self.link.send(struct.pack("<BH", 3, CONSUMER[code] if down else 0))
            return
        else:
            return
        self._send()

    def _send(self):
        keys = self.keys + [0] * (6 - len(self.keys))
        self.link.send(bytes([1, self.mods, 0] + keys))

    def release_all(self):
        self.mods = 0
        self.keys = []
        self._send()
        self.link.send(struct.pack("<BH", 3, 0))


class MouseOut:
    def __init__(self, link):
        self.link = link
        self.held = {}
        self.fx = self.fy = 0.0
        self.wheel = self.pan = 0.0     # in notches
        self.dirty = False
        self.on_motion = None

    def button(self, bit, down):
        n = self.held.get(bit, 0) + (1 if down else -1)
        self.held[bit] = max(n, 0)
        self.dirty = True

    def move(self, dx, dy):
        self.fx += dx
        self.fy += dy

    def scroll(self, v=0.0, h=0.0):
        """v/h in wheel notches (may be fractional)."""
        self.wheel += v
        self.pan += h

    def _buttons(self):
        return sum(bit for bit, n in self.held.items() if n > 0)

    def flush(self):
        dx, dy = int(self.fx), int(self.fy)
        self.fx -= dx
        self.fy -= dy
        unit = 120 if self.link.hires else 1
        w, p = int(self.wheel * unit), int(self.pan * unit)
        self.wheel -= w / unit
        self.pan -= p / unit
        if not (dx or dy or w or p or self.dirty):
            return
        self.link.send_mouse(self._buttons(), dx, dy, w, p)
        self.dirty = False
        if self.on_motion and dx:
            self.on_motion(dx)

    def release_all(self):
        self.held.clear()
        self.fx = self.fy = 0.0
        self.wheel = self.pan = 0.0
        self.dirty = True
        self.flush()


# --- Input device handlers ------------------------------------------------------

class RelMouse:
    """External mouse or TrackPoint (middle button + stick = scroll, like on Linux)."""

    def __init__(self, dev, mouse, args):
        self.mouse = mouse
        self.speed = args.pointer_speed
        self.invert = -1 if args.invert_scroll else 1
        self.trackpoint = "trackpoint" in dev.name.lower()
        self.hires_wheel = e.REL_WHEEL_HI_RES in dev.capabilities().get(e.EV_REL, [])
        self.mid_held = self.mid_scrolled = False

    def handle(self, ev):
        m = self.mouse
        if ev.type == e.EV_REL:
            if self.mid_held:
                self.mid_scrolled = True
                if ev.code == e.REL_Y:
                    m.scroll(v=-ev.value / 8.0 * self.invert)
                elif ev.code == e.REL_X:
                    m.scroll(h=ev.value / 8.0 * self.invert)
            elif ev.code == e.REL_X:
                m.move(ev.value * self.speed, 0)
            elif ev.code == e.REL_Y:
                m.move(0, ev.value * self.speed)
            elif ev.code == e.REL_WHEEL_HI_RES:
                m.scroll(v=ev.value / 120.0)
            elif ev.code == e.REL_HWHEEL_HI_RES:
                m.scroll(h=ev.value / 120.0)
            elif ev.code == e.REL_WHEEL and not self.hires_wheel:
                m.scroll(v=ev.value)
            elif ev.code == e.REL_HWHEEL and not self.hires_wheel:
                m.scroll(h=ev.value)
        elif ev.type == e.EV_KEY and ev.code in MOUSE_BUTTONS and ev.value != 2:
            if self.trackpoint and ev.code == e.BTN_MIDDLE:
                if ev.value:
                    self.mid_held, self.mid_scrolled = True, False
                    return
                self.mid_held = False
                if self.mid_scrolled:
                    return
                m.button(MOUSE_BUTTONS[e.BTN_MIDDLE], True)
                m.flush()
                m.button(MOUSE_BUTTONS[e.BTN_MIDDLE], False)
            else:
                m.button(MOUSE_BUTTONS[ev.code], bool(ev.value))
        elif ev.type == e.EV_SYN and ev.code == e.SYN_REPORT:
            m.flush()

    def reset(self):
        self.mid_held = self.mid_scrolled = False


class Touchpad:
    """1 finger moves, 2 fingers scroll, tap = click (1/2/3 fingers = left/right/middle),
    pressing the pad with 2 fingers down = right click."""

    def __init__(self, dev, mouse, input_mgr, args):
        self.mouse = mouse
        self.input_mgr = input_mgr
        ax, ay = dev.absinfo(e.ABS_X), dev.absinfo(e.ABS_Y)
        self.res_x = ax.resolution or max((ax.max - ax.min) / 100.0, 1)
        self.res_y = ay.resolution or max((ay.max - ay.min) / 60.0, 1)
        self.gain = 10.0 * args.touchpad_speed      # HID counts per mm
        self.scroll_step = 1.5 / args.scroll_speed   # mm per wheel tick
        self.invert = -1 if args.invert_scroll else 1
        self.tap = not args.no_tap
        self.link = input_mgr.link
        self.reset()

    def reset(self):
        self.x = self.y = self.lx = self.ly = None
        self.touching = False
        self.fingers = 0
        self.tap_start = None
        self.tap_fingers = 0
        self.travel = 0.0
        self.click_bit = None
        self.mode = None            # "move" / "scroll" / None
        self.pending_mode = None
        self.frame_times = []

    def handle(self, ev):
        m = self.mouse
        if ev.type == e.EV_ABS:
            if ev.code == e.ABS_X:
                self.x = ev.value
            elif ev.code == e.ABS_Y:
                self.y = ev.value
        elif ev.type == e.EV_KEY:
            if ev.code == e.BTN_TOUCH:
                self.touching = bool(ev.value)
                self.lx = None
                if ev.value:
                    self.tap_start = time.monotonic()
                    self.tap_fingers = max(self.fingers, 1)
                    self.travel = 0.0
                    self.frame_times = []
                    self.mouse.wheel = self.mouse.pan = 0.0
                else:
                    self._maybe_tap()
                    self._log_gesture()
                    self.mode = self.pending_mode = None
            elif ev.code in FINGER_TOOLS:
                n = FINGER_TOOLS[ev.code]
                if ev.value:
                    self.fingers = n
                    self.tap_fingers = max(self.tap_fingers, n)
                elif self.fingers == n:
                    self.fingers = 0
                self.lx = None      # the tracked contact may have changed: don't jump
            elif ev.code == e.BTN_LEFT and ev.value != 2:   # physical clickpad press
                self.tap_start = None
                if ev.value:
                    self.click_bit = MOUSE_BUTTONS[e.BTN_RIGHT if self.fingers >= 2 else e.BTN_LEFT]
                    m.button(self.click_bit, True)
                elif self.click_bit:
                    m.button(self.click_bit, False)
                    self.click_bit = None
            elif ev.code in MOUSE_BUTTONS and ev.value != 2:
                m.button(MOUSE_BUTTONS[ev.code], bool(ev.value))
        elif ev.type == e.EV_SYN and ev.code == e.SYN_REPORT:
            self._frame()
            m.flush()

    def _frame(self):
        if not self.touching or self.x is None or self.y is None:
            return
        self.frame_times.append(time.monotonic())
        # Finger count often flickers for a frame (thumb resting, fingers close
        # together). Only switch between moving and scrolling once the new count
        # has held for 2 frames, so the pointer doesn't hiccup.
        want = "scroll" if self.fingers == 2 else "move" if self.fingers == 1 else None
        if self.mode is None or want == self.mode:
            self.mode, self.pending_mode = want, None
        elif want == self.pending_mode:
            self.mode, self.pending_mode = want, None
            self.lx = None
        else:
            self.pending_mode = want
        if self.lx is None:
            self.lx, self.ly = self.x, self.y
            return
        dx_mm = (self.x - self.lx) / self.res_x
        dy_mm = (self.y - self.ly) / self.res_y
        self.lx, self.ly = self.x, self.y
        self.travel += abs(dx_mm) + abs(dy_mm)
        if self.mode == "scroll" and self.click_bit is None:
            self.mouse.scroll(-dy_mm / self.scroll_step * self.invert,
                              dx_mm / self.scroll_step * self.invert)
        elif self.mode == "move" or self.click_bit is not None:
            self.mouse.move(dx_mm * self.gain, dy_mm * self.gain)

    def _log_gesture(self):
        t = self.frame_times
        if len(t) < 15:
            return
        gaps = [(b - a) * 1000 for a, b in zip(t, t[1:])]
        log("touchpad: %d frames, %.0f Hz, max gap %.0f ms"
            % (len(t), 1000 / (sum(gaps) / len(gaps)), max(gaps)))

    def _maybe_tap(self):
        start, self.tap_start = self.tap_start, None
        if not self.tap or start is None or self.click_bit is not None:
            return
        now = time.monotonic()
        if now - start > 0.2 or self.travel > 2.0:
            return
        if now - self.input_mgr.last_typing < 0.4:      # palm while typing
            return
        bit = {1: 0x01, 2: 0x02, 3: 0x04}.get(self.tap_fingers)
        if bit:
            self.mouse.button(bit, True)
            self.mouse.flush()
            self.mouse.button(bit, False)
            self.mouse.flush()


class KeyboardDev:
    def __init__(self, keyboard):
        self.keyboard = keyboard

    def handle(self, ev):
        if ev.type == e.EV_KEY and ev.value != 2:   # iPad does its own key repeat
            self.keyboard.key(ev.code, bool(ev.value))

    def reset(self):
        pass


# --- Device discovery, grabbing and the Linux <-> iPad switch ------------------

class Hyprland:
    """Reads the Linux cursor position straight from Hyprland's IPC socket."""

    def __init__(self, user):
        self.uid = pwd.getpwnam(user).pw_uid if user else os.getuid()
        self.sock_path = None
        self.right = self.left = None
        self.last_lookup = 0.0

    def _request(self, cmd):
        if not self.sock_path or time.monotonic() - self.last_lookup > 30:
            paths = glob.glob("/run/user/%d/hypr/*/.socket.sock" % self.uid)
            self.sock_path = max(paths, key=os.path.getmtime) if paths else None
            self.last_lookup = time.monotonic()
            if self.sock_path:
                self._load_monitors()
        if not self.sock_path:
            return None
        s = socket.socket(socket.AF_UNIX)
        s.settimeout(0.05)
        try:
            s.connect(self.sock_path)
            s.sendall(cmd.encode())
            data = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            return json.loads(data)
        except (OSError, ValueError):
            self.sock_path = None
            return None
        finally:
            s.close()

    def _load_monitors(self):
        path = self.sock_path
        mons = None
        try:
            s = socket.socket(socket.AF_UNIX)
            s.settimeout(0.2)
            s.connect(path)
            s.sendall(b"j/monitors")
            data = b""
            while True:
                chunk = s.recv(65536)
                if not chunk:
                    break
                data += chunk
            s.close()
            mons = json.loads(data)
        except (OSError, ValueError):
            pass
        if mons:
            # Monitor sizes are in pixels; the cursor is in scaled (logical) units.
            def width(m):
                w = m["width"] if m.get("transform", 0) % 2 == 0 else m["height"]
                return w / m.get("scale", 1)
            self.left = min(m["x"] for m in mons)
            self.right = max(m["x"] + width(m) for m in mons) - 1

    def cursor_x(self):
        pos = self._request("j/cursorpos")
        return pos["x"] if pos else None


class EdgeSwitch:
    """Universal Control-style switching: push the pointer past the screen edge
    on the iPad's side to move onto the iPad, push back past the iPad's opposite
    edge to come back.

    We can't see where the iPad's pointer is, so on entry we slam it to the
    entry edge (a known position) and then track it from the motion we send.
    Motion away from the exit edge counts 10% extra, so iPad pointer
    acceleration can't make us switch back early - worst case you push a
    little further."""

    PUSH_TO_ENTER = 1        # cursor checks pinned at the edge (1 = as soon as it hits it)
    PUSH_TO_LEAVE = 60       # counts of extra push at the iPad's edge
    IPAD_WIDTH = 1600        # rough iPad width in pointer counts (clamp only)

    def __init__(self, mgr, side, user):
        self.mgr = mgr
        self.sign = 1 if side == "right" else -1    # direction towards the iPad
        self.hypr = Hyprland(user)
        self.last_check = 0.0
        self.toward = 0.0          # raw motion towards the iPad since last check
        self.hits = 0
        self.cooldown_until = 0.0
        self.abs_last = {}
        self.pos = 0.0             # estimated iPad pointer distance from the exit edge
        self.push = 0.0

    # Linux side ----------------------------------------------------------------
    def linux_event(self, fd, handler, ev):
        if ev.type == e.EV_REL and ev.code == e.REL_X:
            self.toward += ev.value * self.sign
        elif ev.type == e.EV_ABS and ev.code == e.ABS_X and isinstance(handler, Touchpad):
            last = self.abs_last.get(fd)
            if last is not None:
                self.toward += (ev.value - last) * self.sign
            self.abs_last[fd] = ev.value
        elif ev.type == e.EV_KEY and ev.code == e.BTN_TOUCH:
            self.abs_last.pop(fd, None)
        elif ev.type == e.EV_SYN and ev.code == e.SYN_REPORT and self.toward > 0:
            now = time.monotonic()
            if now - self.last_check < 0.015 or now < self.cooldown_until:
                return
            self.last_check = now
            x = self.hypr.cursor_x()
            edge = self.hypr.right if self.sign > 0 else self.hypr.left
            if x is None or edge is None:
                return
            at_edge = x >= edge if self.sign > 0 else x <= edge
            self.hits = self.hits + 1 if at_edge else 0
            self.toward = 0.0
            if self.hits >= self.PUSH_TO_ENTER:
                self.hits = 0
                self.enter()

    def enter(self):
        if not self.mgr.link.connected:
            self.mgr.link.wake.set()
            return
        self.mgr.set_active(True)
        if self.mgr.active:
            # Slam the iPad pointer against its entry edge: a known position.
            mouse = self.mgr.mouse
            mouse.on_motion = None
            mouse.move(-self.sign * 4000, 0)
            mouse.flush()
            mouse.move(self.sign * 20, 0)
            mouse.flush()
            mouse.on_motion = self.ipad_motion
            self.pos, self.push = 20.0, 0.0

    # iPad side -----------------------------------------------------------------
    def ipad_motion(self, dx):
        if not self.mgr.active or dx == 0:
            return
        d = dx * self.sign              # >0: moving away from the exit edge
        if d > 0:
            self.pos = min(self.pos + d * 1.1, self.IPAD_WIDTH)
            self.push = 0.0
        elif self.pos > 0:
            self.pos = max(self.pos + d, 0.0)
        else:
            self.push -= d
            if self.push >= self.PUSH_TO_LEAVE:
                self.push = 0.0
                self.cooldown_until = time.monotonic() + 0.5
                self.mgr.set_active(False)

    def reset(self):
        self.toward = 0.0
        self.hits = 0
        self.abs_last.clear()


class InputManager:
    def __init__(self, link, args):
        self.link = link
        self.args = args
        self.hotkey = e.ecodes[args.hotkey]
        self.keyboard = KeyboardOut(link, args.ctrl_is_cmd)
        self.mouse = MouseOut(link)
        self.devices = {}          # fd -> (InputDevice, handler)
        self.ignored = set()
        self.active = False
        self.hk_down = self.hk_clean = False
        self.last_typing = 0.0
        self._toggle_pending = False
        self.edge = None
        if args.edge != "off":
            self.edge = EdgeSwitch(self, args.edge, args.notify_user)
            self.mouse.on_motion = self.edge.ipad_motion

    def _classify(self, dev):
        if dev.info.bustype == 0x05 or "(AVRCP)" in dev.name:   # Bluetooth devices
            return None
        caps = dev.capabilities()
        keys = set(caps.get(e.EV_KEY, []))
        if e.INPUT_PROP_DIRECT in dev.input_props():             # touchscreen
            return None
        if e.EV_ABS in caps and e.BTN_TOUCH in keys and e.BTN_TOOL_FINGER in keys:
            return Touchpad(dev, self.mouse, self, self.args)
        if e.REL_X in caps.get(e.EV_REL, []):
            return RelMouse(dev, self.mouse, self.args)
        if e.KEY_A in keys or keys & set(CONSUMER):
            return KeyboardDev(self.keyboard)
        return None

    def scan(self):
        known = {d.path for d, _ in self.devices.values()} | self.ignored
        for path in evdev.list_devices():
            if path in known:
                continue
            try:
                dev = evdev.InputDevice(path)
                handler = self._classify(dev)
            except OSError:
                continue
            if handler is None:
                self.ignored.add(path)
                dev.close()
                continue
            self.devices[dev.fd] = (dev, handler)
            log("  using %-40s (%s)" % (dev.name, type(handler).__name__))
            if self.active:
                self._grab(dev)

    def _grab(self, dev):
        try:
            dev.grab()
        except OSError:
            pass

    def _ungrab(self, dev):
        try:
            dev.ungrab()
        except OSError:
            pass

    def set_active(self, on):
        if on == self.active:
            return
        if on and not self.link.connected:
            log("iPad not connected yet - trying now, tap again in a moment.")
            notify("Not connected - connecting, tap Right Ctrl again in a moment")
            self.link.wake.set()
            return
        for dev, handler in self.devices.values():
            handler_reset = getattr(handler, "reset", None)
            if handler_reset:
                handler_reset()
            (self._grab if on else self._ungrab)(dev)
        if not on:
            self.keyboard.release_all()
            self.mouse.release_all()
        if self.edge:
            self.edge.reset()
        self.active = on
        log(">>> controlling the iPad" if on else "<<< back to Linux")
        notify("Controlling the iPad" if on else "Back to Linux")

    def _check_hotkey(self, ev):
        if ev.type != e.EV_KEY:
            return
        if ev.code == self.hotkey:
            if ev.value == 1:
                self.hk_down, self.hk_clean = True, True
            elif ev.value == 0 and self.hk_down:
                self.hk_down = False
                if self.hk_clean:
                    self._toggle_pending = True
        elif ev.value == 1:
            self.hk_clean = False
            if ev.code in KEYMAP:
                self.last_typing = time.monotonic()

    def run(self):
        last_scan = 0.0
        while True:
            now = time.monotonic()
            if now - last_scan > 2:
                self.scan()
                last_scan = now
            if self.active and not self.link.connected:
                self.set_active(False)
            try:
                ready, _, _ = select.select(list(self.devices), [], [], 0.5)
            except (OSError, ValueError):
                ready = []
            for fd in ready:
                dev, handler = self.devices[fd]
                try:
                    events = list(dev.read())
                except OSError:
                    log("  lost %s" % dev.name)
                    del self.devices[fd]
                    continue
                for ev in events:
                    self._toggle_pending = False
                    self._check_hotkey(ev)
                    if self.active:
                        handler.handle(ev)
                    elif self.edge and not isinstance(handler, KeyboardDev):
                        self.edge.linux_event(fd, handler, ev)
                    if self._toggle_pending:
                        self.set_active(not self.active)


# --- BlueZ D-Bus glue: SDP record, pairing agent, adapter settings --------------

class Profile(dbus.service.Object):
    @dbus.service.method("org.bluez.Profile1", in_signature="", out_signature="")
    def Release(self):
        pass

    @dbus.service.method("org.bluez.Profile1", in_signature="oha{sv}", out_signature="")
    def NewConnection(self, device, fd, props):
        os.close(fd.take())

    @dbus.service.method("org.bluez.Profile1", in_signature="o", out_signature="")
    def RequestDisconnection(self, device):
        pass


class Rejected(dbus.DBusException):
    _dbus_error_name = "org.bluez.Error.Rejected"


class Agent(dbus.service.Object):
    """Accepts pairing from the iPad without asking anything ("Just Works"), but
    refuses the iPad's audio/call profiles - otherwise iOS picks the laptop as
    a Bluetooth speaker. (Our HID link doesn't go through bluetoothd, so it
    isn't affected.)"""

    def __init__(self, bus, path, is_ipad):
        super().__init__(bus, path)
        self.is_ipad = is_ipad

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Release(self):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def AuthorizeService(self, device, uuid):
        if self.is_ipad(device):
            raise Rejected("audio from the iPad is disabled")

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="s")
    def RequestPinCode(self, device):
        log("Pairing: PIN 0000")
        return "0000"

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="u")
    def RequestPasskey(self, device):
        return dbus.UInt32(0)

    @dbus.service.method("org.bluez.Agent1", in_signature="ouq", out_signature="")
    def DisplayPasskey(self, device, passkey, entered):
        log("Pairing: type %06d on the iPad if asked" % passkey)

    @dbus.service.method("org.bluez.Agent1", in_signature="os", out_signature="")
    def DisplayPinCode(self, device, pincode):
        log("Pairing: PIN %s" % pincode)

    @dbus.service.method("org.bluez.Agent1", in_signature="ou", out_signature="")
    def RequestConfirmation(self, device, passkey):
        log("Pairing with %s (code %06d) - accepted" % (device.split("dev_")[-1], passkey))

    @dbus.service.method("org.bluez.Agent1", in_signature="o", out_signature="")
    def RequestAuthorization(self, device):
        pass

    @dbus.service.method("org.bluez.Agent1", in_signature="", out_signature="")
    def Cancel(self):
        log("Pairing cancelled")


class Bluez:
    def __init__(self, name):
        self.bus = dbus.SystemBus()
        mgr = dbus.Interface(self.bus.get_object("org.bluez", "/"),
                             "org.freedesktop.DBus.ObjectManager")
        self.adapter_path = None
        for path, ifaces in mgr.GetManagedObjects().items():
            if "org.bluez.Adapter1" in ifaces:
                self.adapter_path = path
                break
        if not self.adapter_path:
            sys.exit("No Bluetooth adapter found.")
        self.index = self.adapter_path.rsplit("hci", 1)[-1]
        self.props = dbus.Interface(self.bus.get_object("org.bluez", self.adapter_path),
                                    "org.freedesktop.DBus.Properties")
        get = lambda k: self.props.Get("org.bluez.Adapter1", k)
        self.address = str(get("Address"))
        self.orig_alias = str(get("Alias"))
        self.orig_class = int(get("Class"))
        self.name = name
        self.ipad_addr = lambda: None      # set by main() once the link exists

    def _set(self, key, value):
        self.props.Set("org.bluez.Adapter1", key, value)

    def _set_class(self, major, minor):
        subprocess.run(["btmgmt", "--index", self.index, "class", str(major), str(minor)],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)

    def setup(self, pairing):
        self._set("Powered", dbus.Boolean(True))
        self._set("Alias", dbus.String(self.name))
        # Major class 5 (peripheral), minor 0xC0 (keyboard + pointing device)
        self._set_class(5, 0xC0)
        if pairing:
            self._set("Pairable", dbus.Boolean(True))
            self._set("DiscoverableTimeout", dbus.UInt32(0))
            self._set("Discoverable", dbus.Boolean(True))

        self.profile = Profile(self.bus, "/ipadhid/profile")
        pm = dbus.Interface(self.bus.get_object("org.bluez", "/org/bluez"),
                            "org.bluez.ProfileManager1")
        pm.RegisterProfile("/ipadhid/profile", HID_UUID, {
            "ServiceRecord": SDP_RECORD.format(name=self.name, descriptor=REPORT_DESCRIPTOR),
            "Role": "server",
            "RequireAuthentication": False,
            "RequireAuthorization": False,
        })

        self.agent = Agent(self.bus, "/ipadhid/agent", self.is_ipad)
        am = dbus.Interface(self.bus.get_object("org.bluez", "/org/bluez"),
                            "org.bluez.AgentManager1")
        am.RegisterAgent("/ipadhid/agent", "NoInputNoOutput")
        am.RequestDefaultAgent("/ipadhid/agent")

    def _device_path(self, addr):
        return "%s/dev_%s" % (self.adapter_path, addr.replace(":", "_"))

    def is_ipad(self, device_path):
        addr = str(device_path).split("dev_")[-1].replace("_", ":")
        if addr == self.ipad_addr():
            return True
        try:
            name = dbus.Interface(self.bus.get_object("org.bluez", str(device_path)),
                                  "org.freedesktop.DBus.Properties").Get("org.bluez.Device1", "Name")
            return "ipad" in str(name).lower()
        except dbus.DBusException:
            return False

    def block_audio(self, addr):
        """Stop the iPad using the laptop as a speaker/headset: make it
        untrusted (so every profile needs our agent's OK, which it refuses) and
        drop any audio profile it already connected. Repeated a few times
        because iOS connects audio a moment after the link comes up."""
        path = self._device_path(addr)
        AUDIO = ["0000110a", "0000110b", "0000110c", "0000110d", "0000110e",
                 "0000111e", "0000111f", "00001108", "00001112"]

        def do():
            try:
                obj = self.bus.get_object("org.bluez", path)
                dbus.Interface(obj, "org.freedesktop.DBus.Properties").Set(
                    "org.bluez.Device1", "Trusted", dbus.Boolean(False))
                dev = dbus.Interface(obj, "org.bluez.Device1")
                for u in AUDIO:
                    try:
                        dev.DisconnectProfile(u + "-0000-1000-8000-00805f9b34fb")
                    except dbus.DBusException:
                        pass
            except dbus.DBusException:
                pass
            return False
        for delay in (0, 2000, 6000):
            GLib.timeout_add(delay, do)

    def restore(self):
        for step in (
            lambda: self._set("Discoverable", dbus.Boolean(False)),
            lambda: self._set("Alias", dbus.String(self.orig_alias)),
            lambda: self._set_class((self.orig_class >> 8) & 0x1F, self.orig_class & 0xFC),
        ):
            try:
                step()
            except Exception:
                pass


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--name", default="ThinkPad Keyboard", help="name the iPad will see")
    ap.add_argument("--hotkey", default="KEY_RIGHTCTRL",
                    help="key to tap alone to switch Linux <-> iPad (evdev name)")
    ap.add_argument("--ctrl-is-cmd", action="store_true",
                    help="swap Ctrl and Super so Ctrl+C/V/Z act as Cmd on the iPad")
    ap.add_argument("--pointer-speed", type=float, default=1.0, help="mouse/TrackPoint speed")
    ap.add_argument("--touchpad-speed", type=float, default=1.0)
    ap.add_argument("--scroll-speed", type=float, default=1.0)
    ap.add_argument("--invert-scroll", action="store_true", help="flip scroll direction")
    ap.add_argument("--no-tap", action="store_true", help="disable tap-to-click")
    ap.add_argument("--ipad", metavar="ADDR",
                    help="Bluetooth address of the iPad (default: last one / any paired 'iPad')")
    ap.add_argument("--edge", choices=["right", "left", "off"], default="off",
                    help="screen edge the iPad sits beyond (push the pointer past it to switch)")
    ap.add_argument("--pair", action="store_true",
                    help="make the laptop discoverable to pair a (new) iPad")
    ap.add_argument("--notify-user", default=os.environ.get("SUDO_USER"),
                    help="user to show desktop notifications to (default: who ran sudo)")
    ap.add_argument("--no-reconnect", action="store_true",
                    help="don't try to reconnect to the last iPad automatically")
    args = ap.parse_args()

    if os.geteuid() != 0:
        sys.exit("Run with sudo (binding the HID Bluetooth ports needs root).")
    lock = open(__file__)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit("ipad_hid.py is already running - stop it first: sudo pkill -f ipad_hid.py")
    if args.hotkey not in e.ecodes:
        sys.exit("Unknown key %s" % args.hotkey)

    dbus.mainloop.glib.DBusGMainLoop(set_as_default=True)
    bluez = Bluez(args.name)

    global NOTIFY_USER
    NOTIFY_USER = args.notify_user

    link = HidLink(bluez.address, int(bluez.index), on_connect=bluez.block_audio)
    bluez.ipad_addr = lambda: link.known_peer
    if args.ipad:
        link.known_peer = args.ipad.upper()
    link.start(reconnect=not args.no_reconnect)
    pairing = args.pair or not link.known_peer
    bluez.setup(pairing)

    inputs = InputManager(link, args)
    old_rates = set_trackpoint_rate(200)
    log("Bluetooth name: '%s' (%s)%s." % (args.name, bluez.address,
                                           " - discoverable for pairing" if pairing else ""))
    if pairing:
        log("On the iPad: Settings > Bluetooth > tap '%s' to pair." % args.name)
    if link.known_peer:
        log("Waiting for iPad %s (will keep trying to reconnect)." % link.known_peer)
    log("Tap %s alone to switch between Linux and the iPad. Ctrl+C here to quit."
        % args.hotkey.replace("KEY_", ""))

    loop = GLib.MainLoop()
    threading.Thread(target=inputs.run, daemon=True).start()
    try:
        from gi.repository import GLibUnix
        signal_add = GLibUnix.signal_add
    except ImportError:
        signal_add = GLib.unix_signal_add
    signal_add(GLib.PRIORITY_DEFAULT, 2, loop.quit)    # SIGINT
    signal_add(GLib.PRIORITY_DEFAULT, 15, loop.quit)   # SIGTERM
    try:
        loop.run()
    finally:
        if inputs.active:
            inputs.keyboard.release_all()
            inputs.mouse.release_all()
        bluez.restore()
        restore_rates(old_rates)
        log("Stopped.")


if __name__ == "__main__":
    main()
