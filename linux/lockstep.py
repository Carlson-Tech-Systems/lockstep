#!/usr/bin/env python3
"""Lockstep: the mouse follows the keyboard's Easy-Switch channel.

Run one copy on every computer that shares a Logitech keyboard and mouse.
When the keyboard leaves this computer (an Easy-Switch key was pressed), this
copy tells the mouse to switch to the other channel too. There is no network:
each computer only ever pushes the mouse away from itself.

With --side-buttons, the mouse's Back and Forward can switch too: they send the
keyboard and the mouse to the previous or next listed channel. --trigger picks
how. "ctrl" (the default): click while holding Ctrl, and it switches as you let
go; without Ctrl the buttons are untouched, and to see Ctrl, Lockstep reads the
keyboard's input and looks at nothing else in it. "double": double-click; the
buttons then stop working as Back and Forward, and the keyboard is not read.

Linux version: talks HID++ to /dev/hidraw* directly (Python standard library
only) and needs the udev rule from this folder for access. The Windows
version lives in ../windows.

Commands:
  list               show the Logitech devices this computer can reach
  switch-mouse N     send the mouse to Easy-Switch channel N (1-3), for testing
  run                follow mode (the default command)
"""
import argparse
import collections
import glob
import os
import re
import select
import signal
import sys
import time

LOGITECH_VID = 0x046D
SHORT, LONG = 0x10, 0x11          # HID++ report ids: 7-byte and 20-byte messages
SW_ID = 0x0A                      # our software id, echoed back in replies
RECEIVER_PIDS = {0xC52B, 0xC52F, 0xC532, 0xC534, 0xC539, 0xC53A, 0xC53D,
                 0xC53F, 0xC541, 0xC545, 0xC547, 0xC548}  # Unifying, Bolt, ...
BLUETOOTH_INDEX = 0xFF            # device index for a directly connected device
KEYBOARD = 0
POINTER_KINDS = {3, 4, 5}         # mouse, trackpad, trackball
KINDS = {0: "keyboard", 1: "remote", 2: "numpad", 3: "mouse", 4: "trackpad",
         5: "trackball", 6: "presenter", 7: "receiver"}
F_DEVICE_NAME_TYPE = 0x0005       # HID++ 2.0 feature ids
F_CHANGE_HOST = 0x1814
F_REPROG_CONTROLS = 0x1B04        # lets software take over ("divert") buttons
F_WIRELESS_STATUS = 0x1D4B        # device says it reconnected and lost settings
SIDE_BUTTONS = {0x0053: ("back", -1), 0x0056: ("forward", 1)}  # control id
CONNECTION_NOTIFICATION = 0x41    # receiver: device link up/down
LINK_DOWN = 0x40
OWN_SWITCH_WINDOW = 3.0           # seconds: a keyboard we sent away didn't "leave"
TRIGGERS = ("ctrl", "double")     # what makes a side button switch
CTRL_KEYS = 0x11                  # both Ctrl keys in a keyboard's modifier byte
DOUBLE_CLICK = 0.5                # seconds between the two presses of a side button
PROBE_TIMEOUT = 1.5               # sleeping devices can take ~1 s to answer


def log(*parts):
    print(time.strftime("%H:%M:%S"), *parts, flush=True)


class HidppError(Exception):
    """The receiver or device answered with an error."""


class NodeGone(Exception):
    """The HID node disappeared (e.g. a Bluetooth device switched away)."""


class Node:
    """One HID++ endpoint on /dev/hidraw*: a receiver or a Bluetooth device."""

    def __init__(self, path, receiver, label):
        self.key, self.receiver, self.label = path, receiver, label
        self.pending = collections.deque()  # reports read while awaiting a reply
        self.fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)

    def write(self, data):
        try:
            os.write(self.fd, bytes(data))
        except OSError as e:
            raise NodeGone(str(e)) from e

    def read(self, timeout):
        """One raw report, or None after `timeout` seconds."""
        try:
            ready, _, _ = select.select([self.fd], [], [], timeout)
            return os.read(self.fd, 64) if ready else None
        except BlockingIOError:
            return None
        except OSError as e:
            raise NodeGone(str(e)) from e

    def next(self, timeout=0):
        """Next incoming report, queued ones first."""
        if self.pending:
            return self.pending.popleft()
        return self.read(timeout)

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


def logitech_hidraw():
    """(path, bus, product id, uevent, report descriptor) per Logitech node."""
    for sysdir in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
        try:
            with open(os.path.join(sysdir, "device/uevent")) as f:
                uevent = f.read()
            with open(os.path.join(sysdir, "device/report_descriptor"), "rb") as f:
                desc = f.read()
        except OSError:
            continue
        ids = re.search(r"HID_ID=([0-9A-F]+):([0-9A-F]+):([0-9A-F]+)", uevent)
        if not ids or int(ids.group(2), 16) != LOGITECH_VID:
            continue
        path = "/dev/" + os.path.basename(sysdir)
        yield path, int(ids.group(1), 16), int(ids.group(3), 16), uevent, desc


def find_hidpp_nodes():
    """(path, is_receiver, label) for each Logitech HID++ hidraw node."""
    found = []
    for path, bus, pid, uevent, desc in logitech_hidraw():
        # HID++ lives on vendor usage page 0xFF00 with long report id 0x11
        if b"\x06\x00\xff" not in desc or b"\x85\x11" not in desc:
            continue
        receiver = bus == 0x03 and pid in RECEIVER_PIDS
        if not receiver and bus != 0x05:  # USB receivers and Bluetooth only
            continue
        name = re.search(r"HID_NAME=(.*)", uevent)
        found.append((path, receiver, name.group(1) if name else path))
    return found


def keyboard_report_id(desc):
    """For a descriptor with a keyboard whose report starts with the modifier
    keys: that report's id (0 if it has none). Otherwise None."""
    start = desc.find(b"\x05\x01\x09\x06\xa1\x01")  # generic desktop, keyboard
    mods = desc.find(b"\x19\xe0\x29\xe7", start)      # left Ctrl .. right GUI
    if start < 0 or mods < 0:
        return None
    i = desc.find(b"\x85", start, mods)
    return desc[i + 1] if i >= 0 else 0


class KeyNode:
    """A Logitech keyboard's ordinary input, read only to see whether Ctrl is
    down. Nothing else in a report is looked at, kept or logged."""

    def __init__(self, path, report_id):
        self.key, self.report_id = path, report_id
        self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)

    def read_ctrl(self):
        """Whether Ctrl is down in the next waiting report, or None."""
        try:
            r = os.read(self.fd, 64)
        except BlockingIOError:
            return None
        except OSError as e:
            raise NodeGone(str(e)) from e
        if self.report_id:
            if len(r) < 2 or r[0] != self.report_id:
                return None
            return bool(r[1] & CTRL_KEYS)
        return bool(r[0] & CTRL_KEYS) if r else None

    def close(self):
        try:
            os.close(self.fd)
        except OSError:
            pass


def open_keyboard_nodes(existing=()):
    """Open Logitech keyboard inputs not already in `existing`."""
    have = {n.key for n in existing}
    nodes = []
    for path, _bus, _pid, _uevent, desc in logitech_hidraw():
        report_id = keyboard_report_id(desc)
        if path in have or report_id is None:
            continue
        try:
            nodes.append(KeyNode(path, report_id))
        except OSError:
            pass
    return nodes


_warned = set()


def open_nodes(existing=()):
    """Open HID++ nodes not already in `existing`."""
    have = {n.key for n in existing}
    nodes = []
    for path, receiver, label in find_hidpp_nodes():
        if path in have:
            continue
        try:
            nodes.append(Node(path, receiver, label))
        except PermissionError:
            if path not in _warned:
                _warned.add(path)
                log(f"no permission for {path} ({label}); install 70-lockstep.rules")
        except OSError:
            pass
    return nodes


class Device:
    """A HID++ 2.0 device behind a node (receiver slot 1-6, or Bluetooth)."""

    def __init__(self, node, idx):
        self.node, self.idx = node, idx
        self.features = {}
        self.name, self.kind = "?", None
        self.hosts = self.host = None  # Easy-Switch channel count, current (0-based)

    def request(self, feat_idx, fn, params=b"", timeout=1.0):
        """Send a HID++ 2.0 request and return the reply payload."""
        msg = bytes([LONG, self.idx, feat_idx, (fn << 4) | SW_ID]) + bytes(params)
        msg = msg.ljust(20, b"\0")
        self.node.write(msg)
        end = time.monotonic() + timeout
        while (left := end - time.monotonic()) > 0:
            r = self.node.read(left)
            if not r:
                continue
            if len(r) >= 6 and r[1] == self.idx:
                if r[0] == SHORT and r[2] == 0x8F and r[3] == feat_idx:
                    raise HidppError(f"receiver error 0x{r[5]:02x}")  # e.g. offline
                if r[0] == LONG and r[2] == 0xFF and r[3] == feat_idx and r[4] == msg[3]:
                    raise HidppError(f"device error 0x{r[5]:02x}")
                if r[0] == LONG and r[2] == feat_idx and r[3] == msg[3]:
                    return r[4:]
            self.node.pending.append(r)  # a notification; the main loop handles it
        raise TimeoutError("no answer")

    def ping(self, timeout=PROBE_TIMEOUT):
        """HID++ protocol version (major); also wakes a sleeping device."""
        return self.request(0, 1, [0, 0, 0x5A], timeout=timeout)[0]

    def feature(self, fid):
        """Feature index for feature id `fid`, or None if unsupported."""
        if fid not in self.features:
            self.features[fid] = self.request(0, 0, [fid >> 8, fid & 0xFF])[0] or None
        return self.features[fid]

    def probe(self, timeout=PROBE_TIMEOUT):
        """Identify the device. False if it is offline or not HID++ 2.0."""
        try:
            if self.ping(timeout) < 2:
                return False
            fi = self.feature(F_DEVICE_NAME_TYPE)
            if fi:
                length = self.request(fi, 0)[0]
                name = b""
                while len(name) < length:
                    chunk = self.request(fi, 1, [len(name)])[: length - len(name)]
                    if not chunk.strip(b"\0"):
                        break
                    name += chunk
                self.name = name.rstrip(b"\0").decode(errors="replace")
                self.kind = self.request(fi, 2)[0]
            ch = self.feature(F_CHANGE_HOST)
            if ch:
                self.hosts, self.host = self.request(ch, 0)[:2]
            return True
        except (HidppError, TimeoutError):
            return False

    def set_host(self, host0):
        """Switch to Easy-Switch channel host0 (0-based). No reply: it leaves."""
        ch = self.feature(F_CHANGE_HOST)
        if not ch:
            raise HidppError(f"{self.name} has no Change Host feature")
        self.node.write(bytes([LONG, self.idx, ch, (1 << 4) | SW_ID, host0]).ljust(20, b"\0"))

    def divert(self, cid, on):
        """Take over button `cid` (it reports to us instead of acting), or give
        it back. Temporary. No waiting for the reply: this runs on every Ctrl."""
        rc = self.features.get(F_REPROG_CONTROLS)
        if rc:
            self.node.write(bytes([LONG, self.idx, rc, (3 << 4) | SW_ID, cid >> 8,
                                   cid & 0xFF, 0x03 if on else 0x02]).ljust(20, b"\0"))

    def __str__(self):
        kind = KINDS.get(self.kind, f"type{self.kind}")
        chan = f"channel {self.host + 1}/{self.hosts}" if self.hosts else "no Easy-Switch"
        where = f"#{self.idx}" if self.node.receiver else "(bluetooth)"
        return f"{self.name} [{kind}] {chan} via {self.node.label} {where}"


def enable_receiver_notifications(node):
    """Turn on connect/disconnect notifications (register 0x00: wireless and
    software-present bits). The Linux kernel driver usually does this already."""
    try:
        node.write(bytes([SHORT, 0xFF, 0x81, 0x00, 0, 0, 0]))
        end = time.monotonic() + 0.5
        while (left := end - time.monotonic()) > 0:
            r = node.read(left)
            if r and r[:4] == bytes([SHORT, 0xFF, 0x81, 0x00]):
                node.write(bytes([SHORT, 0xFF, 0x80, 0x00, r[4], r[5] | 0x09, r[6]]))
                return
            if r:
                node.pending.append(r)
    except (NodeGone, HidppError):
        pass


def scan(nodes):
    """Probe every slot of every node; return the devices that answered."""
    devices = []
    for node in nodes:
        for idx in (range(1, 7) if node.receiver else [BLUETOOTH_INDEX]):
            try:
                d = Device(node, idx)
                if d.probe():
                    devices.append(d)
            except NodeGone:
                break
    return devices


def cycle_channel(here, step, channels):
    """The channel after (step 1) or before (step -1) `here` in `channels`,
    wrapping around. None if there is nowhere else to go."""
    others = sorted(set(channels) - {here}, reverse=step < 0)
    ahead = [c for c in others if (c - here) * step > 0]
    return (ahead or others or [None])[0]


class Follower:
    """Tracks this computer's keyboard and mouse; moves the mouse away when the
    keyboard leaves."""

    RESCAN_EVERY = 5    # seconds: look for new receivers / Bluetooth devices
    RETRY_EVERY = 30    # seconds: re-probe while keyboard or mouse is unknown

    def __init__(self, to=None, keyboard=None, mouse=None, dry_run=False, verbose=0,
                 side_buttons=None, trigger="ctrl"):
        self.to, self.dry_run, self.verbose = to, dry_run, verbose
        self.side_buttons = side_buttons  # channels Back/Forward cycle through
        self.trigger = trigger            # one of TRIGGERS
        self.first_press = None           # (button, time) awaiting a second press
        self.held = set()                 # diverted buttons currently down
        self.ctrl = False                 # is Ctrl held on the keyboard
        self.clicked = None               # side button clicked while it was
        self.key_nodes = []
        self.sent_keyboard_at = None
        self.keyboard_filter, self.mouse_filter = keyboard, mouse
        self.nodes, self.kbd, self.mouse = [], None, None
        self.last_rescan = self.last_retry = time.monotonic()

    def adopt(self, d, replace=True):
        """Remember `d` as the keyboard or mouse if it matches the filters."""
        def wanted(name_filter):
            return not name_filter or name_filter.lower() in d.name.lower()

        if d.kind == KEYBOARD and wanted(self.keyboard_filter) and (replace or not self.kbd):
            self.kbd = d
            log("keyboard here:", d)
        elif d.kind in POINTER_KINDS and wanted(self.mouse_filter) and (replace or not self.mouse):
            self.mouse = d
            log("mouse here:   ", d)
            self.setup_side_buttons()

    def watches_ctrl(self):
        return bool(self.side_buttons) and self.trigger == "ctrl"

    def buttons_wanted(self):
        """Whether Back and Forward should be ours right now."""
        return self.trigger == "double" or self.ctrl

    def add_key_nodes(self):
        if self.watches_ctrl():
            self.key_nodes.extend(open_keyboard_nodes(self.key_nodes))

    def add_nodes(self, nodes):
        for n in nodes:
            if n.receiver:
                enable_receiver_notifications(n)
        self.nodes.extend(nodes)
        for d in scan(nodes):
            self.adopt(d, replace=False)

    def target_channel(self):
        """Channel (1-3) to send the mouse to: --to, else the other of 1 and 2."""
        if self.to:
            return self.to
        here = self.mouse.host + 1 if self.mouse and self.mouse.host is not None else 1
        return 2 if here == 1 else 1

    def setup_side_buttons(self):
        """On a mouse that just (re)connected: look up what we need, and take
        Back and Forward if they should be ours, else give them back."""
        if not (self.side_buttons and self.mouse):
            return
        try:
            self.mouse.feature(F_WIRELESS_STATUS)  # remember both indexes
            if not self.mouse.feature(F_REPROG_CONTROLS):
                log(f"side buttons: {self.mouse.name} cannot reprogram buttons")
        except (NodeGone, HidppError, TimeoutError) as e:
            log("side buttons not set up:", e)
        self.divert_side_buttons(self.buttons_wanted())

    def divert_side_buttons(self, on):
        """Take over Back and Forward on the mouse, or give them back."""
        self.held, self.first_press = set(), None
        if not (self.side_buttons and self.mouse):
            return
        try:
            for cid in SIDE_BUTTONS:
                self.mouse.divert(cid, on)
        except (NodeGone, HidppError) as e:
            log(f"side buttons {'not taken' if on else 'not released'}:", e)

    def ctrl_changed(self, down):
        """Ctrl trigger: Back and Forward are ours only while Ctrl is held. A click
        in that time switches when Ctrl is let go, so no computer is left with it
        stuck down."""
        if down == self.ctrl or self.trigger != "ctrl":
            return
        self.ctrl = down
        self.divert_side_buttons(down)
        clicked, self.clicked = self.clicked, None
        if clicked and not down:
            button, step = SIDE_BUTTONS[clicked]
            self.cycle(f"ctrl+{button}", step)

    def button_event(self, r):
        """A list of the diverted buttons now held down; act on new presses."""
        held = {r[i] << 8 | r[i + 1] for i in range(4, 12, 2)} - {0}
        pressed, self.held = held - self.held, held
        for cid in pressed & set(SIDE_BUTTONS):
            if self.trigger == "double":
                self.double_press(cid)
            elif self.ctrl:
                self.clicked = cid

    def double_press(self, cid):
        """Two presses of the same side button in quick succession switch; one
        alone never does."""
        now = time.monotonic()
        first, self.first_press = self.first_press, (cid, now)
        if first and first[0] == cid and now - first[1] <= DOUBLE_CLICK:
            self.first_press = None
            button, step = SIDE_BUTTONS[cid]
            self.cycle(f"{button} double-click", step)

    def cycle(self, how, step):
        """A side button: send the keyboard and the mouse to another channel."""
        if not self.mouse or self.mouse.host is None:
            return
        target = cycle_channel(self.mouse.host + 1, step, self.side_buttons)
        if target is None:
            return
        if self.dry_run:
            log(f"{how}; dry run, would switch to channel {target}")
            return
        log(f"{how}; switching to channel {target}")
        if self.kbd:  # keyboard first: if it is elsewhere, the mouse still goes
            try:
                self.kbd.ping()
                self.kbd.set_host(target - 1)
                self.sent_keyboard_at = time.monotonic()
            except (NodeGone, HidppError, TimeoutError) as e:
                log("keyboard not switched:", e)
        try:
            self.mouse.set_host(target - 1)
        except (NodeGone, HidppError, TimeoutError) as e:
            log("switch failed:", e)

    def keyboard_left(self, why):
        self.clicked = None
        self.ctrl_changed(False)  # a keyboard that left isn't holding Ctrl here
        sent, self.sent_keyboard_at = self.sent_keyboard_at, None
        if sent is not None and time.monotonic() - sent < OWN_SWITCH_WINDOW:
            return  # a side button sent it; the mouse already has its orders
        if not self.mouse:
            log(f"keyboard left ({why}); mouse is not here, nothing to do")
            return
        target = self.target_channel()
        if self.dry_run:
            log(f"keyboard left ({why}); dry run, would send mouse to channel {target}")
            return
        log(f"keyboard left ({why}); sending {self.mouse.name} to channel {target}")
        try:
            try:
                self.mouse.ping()  # a sleeping mouse can miss the switch command
            except (HidppError, TimeoutError) as e:
                log("mouse ping failed:", e)
            self.mouse.set_host(target - 1)
        except (NodeGone, HidppError) as e:
            log("switch failed:", e)

    def node_gone(self, node):
        log(f"{node.label} disappeared")
        self.nodes.remove(node)
        node.close()
        if self.mouse and self.mouse.node is node:
            self.mouse = None
        if self.kbd and self.kbd.node is node:
            self.kbd = None
            self.keyboard_left("bluetooth device gone")

    def handle(self, node, r):
        """Act on one incoming report."""
        m = self.mouse
        if (self.side_buttons and m and m.node is node and len(r) >= 12
                and r[0] == LONG and r[1] == m.idx and r[3] == 0):  # an event
            if r[2] == m.features.get(F_REPROG_CONTROLS):
                self.button_event(r)
                return
            if r[2] == m.features.get(F_WIRELESS_STATUS):
                self.divert_side_buttons(self.buttons_wanted())
                return
        if not (node.receiver and len(r) >= 5 and r[0] == SHORT
                and r[2] == CONNECTION_NOTIFICATION):
            if self.verbose > 1:
                log(f"{node.label} raw {r.hex()}")
            return
        idx, online = r[1], not (r[4] & LINK_DOWN)
        is_kbd = self.kbd is not None and self.kbd.node is node and self.kbd.idx == idx
        if self.verbose:
            state = "connected" if online else "disconnected"
            log(f"{node.label} #{idx} {state} ({r.hex()}){' = keyboard' if is_kbd else ''}")
        if online:
            time.sleep(0.1)  # let the link settle before probing
            d = Device(node, idx)
            if d.probe():
                self.adopt(d)
        elif is_kbd:
            self.keyboard_left("receiver link lost")

    def poll(self):
        """Handle one report per node. True if anything arrived."""
        busy = False
        for node in list(self.nodes):
            try:
                r = node.next(0)
            except NodeGone:
                self.node_gone(node)
                continue
            if r:
                busy = True
                self.handle(node, r)
        if busy:
            return True  # the mouse's reports go before newer keyboard ones
        for keys in list(self.key_nodes):
            try:
                down = keys.read_ctrl()
            except NodeGone:
                self.key_nodes.remove(keys)
                keys.close()
                self.clicked = None
                self.ctrl_changed(False)
                continue
            if down is not None:
                busy = True
                self.ctrl_changed(down)
        return busy

    def housekeeping(self):
        now = time.monotonic()
        if (not self.kbd or not self.mouse) and now - self.last_retry > self.RETRY_EVERY:
            self.last_retry = now  # catch devices that were asleep at startup
            for d in scan(self.nodes):
                self.adopt(d, replace=False)
        if now - self.last_rescan > self.RESCAN_EVERY:
            self.last_rescan = now  # Bluetooth reconnects, replugged receivers
            self.add_nodes(open_nodes(self.nodes))
            self.add_key_nodes()

    def run(self):
        self.add_nodes(open_nodes())
        self.add_key_nodes()
        if self.side_buttons:
            how = "Ctrl+click" if self.trigger == "ctrl" else "double-click"
            log(f"side buttons: {how}, channels", ",".join(map(str, self.side_buttons)))
        if self.watches_ctrl() and not self.key_nodes:
            log("side buttons: no keyboard input to watch for Ctrl")
        log("keyboard:", self.kbd or "not here yet")
        log("mouse:   ", self.mouse or "not here yet")
        try:
            while True:
                if not self.poll():
                    time.sleep(0.02)
                self.housekeeping()
        finally:
            self.divert_side_buttons(False)  # Back/Forward work normally again


def first(devices, kinds, name_filter=None):
    for d in devices:
        if d.kind in kinds and (not name_filter or name_filter.lower() in d.name.lower()):
            return d
    return None


def cmd_list(args):
    nodes = open_nodes()
    if not nodes:
        log("no Logitech receivers or Bluetooth devices found")
        return 1
    for n in nodes:
        print(f"{n.label} ({n.key})")
    devices = scan(nodes)
    for d in devices:
        print("  ", d)
    if not devices:
        print("   nothing online; switch the keyboard and mouse to this computer")
    return 0


def cmd_switch_mouse(args):
    mouse = first(scan(open_nodes()), POINTER_KINDS, args.mouse)
    if not mouse:
        log("no mouse online here")
        return 1
    log(f"sending {mouse.name} to channel {args.channel}")
    mouse.set_host(args.channel - 1)
    return 0


def channel_list(text):
    channels = sorted({int(c) for c in text.split(",")})
    if len(channels) < 2 or channels[0] < 1 or channels[-1] > 3:
        raise argparse.ArgumentTypeError("list two or three of the channels 1-3, like 1,2")
    return channels


def cmd_run(args):
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # let run() clean up
    Follower(to=args.to, keyboard=args.keyboard, mouse=args.mouse,
             dry_run=args.dry_run, verbose=args.verbose,
             side_buttons=args.side_buttons, trigger=args.trigger).run()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="show reachable Logitech devices")
    s = sub.add_parser("switch-mouse", help="send the mouse to a channel")
    s.add_argument("channel", type=int, choices=[1, 2, 3])
    s.add_argument("--mouse", help="only a mouse whose name contains this")
    r = sub.add_parser("run", help="follow mode (default)")
    r.add_argument("--to", type=int, choices=[1, 2, 3],
                   help="channel to send the mouse to (default: the other of 1 and 2)")
    r.add_argument("--keyboard", help="only a keyboard whose name contains this")
    r.add_argument("--mouse", help="only a mouse whose name contains this")
    r.add_argument("--dry-run", action="store_true", help="log, but never switch a device")
    r.add_argument("--side-buttons", nargs="?", const="1,2", type=channel_list,
                   metavar="CHANNELS",
                   help="the mouse's Back/Forward switch keyboard and mouse "
                        "through these channels (default 1,2); see --trigger")
    r.add_argument("--trigger", choices=TRIGGERS, default="ctrl",
                   help="how a side button switches: Ctrl+click (ctrl, the default) "
                        "or a double-click (double; the buttons then stop being "
                        "Back/Forward)")
    r.add_argument("-v", "--verbose", action="count", default=0,
                   help="log connect/disconnect events (-vv: every report)")
    argv = list(sys.argv[1:] if argv is None else argv)
    if not any(a in sub.choices or a in ("-h", "--help") for a in argv):
        argv.insert(0, "run")
    args = ap.parse_args(argv)
    commands = {"list": cmd_list, "switch-mouse": cmd_switch_mouse, "run": cmd_run}
    try:
        return commands[args.cmd](args)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
