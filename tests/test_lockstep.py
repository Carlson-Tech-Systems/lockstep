"""Tests for linux/lockstep.py against a simulated HID++ receiver.

Run from the repository root:  python3 -m unittest discover tests
"""
import collections
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "linux"))
import lockstep  # noqa: E402

SHORT, LONG = lockstep.SHORT, lockstep.LONG
NAME_FEATURE, HOST_FEATURE = 1, 2  # feature indexes our fake devices use
REPROG_FEATURE, STATUS_FEATURE = 3, 4
BACK, FORWARD = 0x53, 0x56


class FakeDevice:
    def __init__(self, name, kind, channel, channels=3):
        self.name, self.kind = name.encode(), kind
        self.channel, self.channels = channel, channels  # channel is 1-based
        self.online = True
        self.switched_to = []  # 0-based hosts sent via setCurrentHost
        self.diverted = set()  # control ids taken over via setCidReporting

    def reply(self, feat, fn, params):
        if feat == 0 and fn == 0:  # root: getFeature
            fid = params[0] << 8 | params[1]
            return [{lockstep.F_DEVICE_NAME_TYPE: NAME_FEATURE,
                     lockstep.F_CHANGE_HOST: HOST_FEATURE,
                     lockstep.F_REPROG_CONTROLS: REPROG_FEATURE,
                     lockstep.F_WIRELESS_STATUS: STATUS_FEATURE}.get(fid, 0)]
        if feat == REPROG_FEATURE and fn == 3:  # setCidReporting
            cid = params[0] << 8 | params[1]
            assert params[2] & 0x02, "divert bit not marked valid"
            (self.diverted.add if params[2] & 0x01 else self.diverted.discard)(cid)
            return list(params[:5])
        if feat == 0 and fn == 1:  # root: ping, protocol 4.5
            return [4, 5, params[2]]
        if feat == NAME_FEATURE:
            return {0: [len(self.name)],
                    1: list(self.name[params[0]:params[0] + 16]),
                    2: [self.kind]}[fn]
        if feat == HOST_FEATURE and fn == 0:
            return [self.channels, self.channel - 1]
        if feat == HOST_FEATURE and fn == 1:  # setCurrentHost: device leaves
            self.switched_to.append(params[0])
            self.online = False
            return None
        raise AssertionError(f"unexpected request {feat}/{fn}")


class FakeReceiver:
    """Stands in for lockstep.Node: answers HID++ requests from FakeDevices."""

    receiver, label, key = True, "Fake Receiver", "/dev/fake"

    def __init__(self, devices):
        self.devices = devices  # slot -> FakeDevice
        self.pending = collections.deque()
        self.inbox = collections.deque()

    def write(self, data):
        data = bytes(data)
        rid, idx, feat, fnsw = data[:4]
        if idx == 0xFF and rid == SHORT:  # receiver register access
            if feat == 0x81:
                self.inbox.append(bytes([SHORT, 0xFF, 0x81, 0x00, 0, 0x09, 0]))
            return
        dev = self.devices.get(idx)
        if dev is None or not dev.online:
            self.inbox.append(bytes([SHORT, idx, 0x8F, feat, fnsw, 0x09, 0]))
            return
        payload = dev.reply(feat, fnsw >> 4, data[4:])
        if payload is not None:
            self.inbox.append(bytes([LONG, idx, feat, fnsw] + payload).ljust(20, b"\0"))

    def read(self, timeout):
        return self.inbox.popleft() if self.inbox else None

    def next(self, timeout=0):
        return self.pending.popleft() if self.pending else self.read(timeout)

    def close(self):
        pass

    def press(self, idx, *cids):
        """Queue the event listing the diverted buttons held down (none: released)."""
        held = b"".join(c.to_bytes(2, "big") for c in cids)
        self.inbox.append((bytes([LONG, idx, REPROG_FEATURE, 0x00]) + held).ljust(20, b"\0"))

    def notify(self, idx, online):
        """Queue the receiver's connection notification for slot idx."""
        self.devices[idx].online = online
        flags = 0x00 if online else lockstep.LINK_DOWN
        self.inbox.append(bytes([SHORT, idx, 0x41, 0x04, flags, 0x78, 0xB3]))


class FakeKeys:
    """Stands in for lockstep.KeyNode: a queue of Ctrl states."""

    key = "/dev/fakekeys"

    def __init__(self):
        self.inbox = collections.deque()

    def read_ctrl(self):
        return self.inbox.popleft() if self.inbox else None

    def close(self):
        pass


class LockstepTest(unittest.TestCase):
    def setUp(self):
        self.logged = []
        self._log = lockstep.log
        lockstep.log = lambda *parts: self.logged.append(" ".join(map(str, parts)))
        # This computer is channel 2 on both devices, like the tested setup.
        self.kbd = FakeDevice("MX Keys S", lockstep.KEYBOARD, channel=2)
        self.mouse = FakeDevice("MX Master 3S", 3, channel=2)
        self.node = FakeReceiver({3: self.kbd, 4: self.mouse})

    def tearDown(self):
        lockstep.log = self._log

    def follower(self, **kw):
        f = lockstep.Follower(**kw)
        self.keys = FakeKeys()
        f.key_nodes = [self.keys]
        f.add_nodes([self.node])
        return f

    def drain(self, f):
        while f.poll():
            pass

    def test_scan_identifies_devices(self):
        devices = lockstep.scan([self.node])
        self.assertEqual([(d.idx, d.name, d.kind, d.host, d.hosts) for d in devices],
                         [(3, "MX Keys S", 0, 1, 3), (4, "MX Master 3S", 3, 1, 3)])

    def test_keyboard_leaving_sends_mouse_to_other_channel(self):
        f = self.follower()
        self.assertIs(f.kbd.idx, 3)
        self.assertIs(f.mouse.idx, 4)
        self.node.notify(3, online=False)
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [0])  # channel 1

    def test_from_channel_1_sends_mouse_to_channel_2(self):
        self.mouse.channel = self.kbd.channel = 1  # e.g. the Windows side
        f = self.follower()
        self.node.notify(3, online=False)
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [1])  # channel 2

    def test_to_overrides_target(self):
        f = self.follower(to=3)
        self.node.notify(3, online=False)
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [2])

    def test_dry_run_never_switches(self):
        f = self.follower(dry_run=True)
        self.node.notify(3, online=False)
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [])
        self.assertTrue(any("would send mouse to channel 1" in m for m in self.logged))

    def test_mouse_leaving_does_nothing(self):
        f = self.follower()
        self.node.notify(4, online=False)
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [])
        self.assertIsNotNone(f.kbd)

    def test_keyboard_arriving_later_is_adopted(self):
        self.kbd.online = False
        f = self.follower()
        self.assertIsNone(f.kbd)
        self.node.notify(3, online=True)
        self.drain(f)
        self.assertEqual(f.kbd.name, "MX Keys S")
        self.node.notify(3, online=False)
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [0])

    def test_keyboard_filter(self):
        f = self.follower(keyboard="Craft")
        self.assertIsNone(f.kbd)
        self.node.notify(3, online=False)
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [])

    def test_notification_during_request_is_not_lost(self):
        f = self.follower()
        self.node.inbox.append(bytes([SHORT, 3, 0x41, 0x04, lockstep.LINK_DOWN, 0x78, 0xB3]))
        self.kbd.online = False
        f.mouse.ping()  # reads past the notification, which must be queued
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [0])

    def test_offline_slot_fails_fast(self):
        self.assertFalse(lockstep.Device(self.node, 5).probe())

    def click(self, f, cid):
        self.node.press(4, cid)
        self.node.press(4)
        self.drain(f)

    def ctrl(self, f, down):
        self.keys.inbox.append(down)
        self.drain(f)

    def ctrl_click(self, f, cid):
        self.ctrl(f, True)
        self.click(f, cid)
        self.ctrl(f, False)

    def test_side_buttons_left_alone_by_default(self):
        f = self.follower()
        self.ctrl(f, True)
        self.assertEqual(self.mouse.diverted, set())

    def test_buttons_are_ours_only_while_ctrl_is_held(self):
        f = self.follower(side_buttons=[1, 2])
        self.assertEqual(self.mouse.diverted, set())
        self.ctrl(f, True)
        self.assertEqual(self.mouse.diverted, {BACK, FORWARD})
        self.ctrl(f, False)
        self.assertEqual(self.mouse.diverted, set())
        self.assertEqual(self.mouse.switched_to, [])

    def test_ctrl_click_switches_keyboard_and_mouse(self):
        for button in (BACK, FORWARD):  # two PCs: both go to the other one
            self.setUp()
            self.ctrl_click(self.follower(side_buttons=[1, 2]), button)
            self.assertEqual(self.kbd.switched_to, [0])
            self.assertEqual(self.mouse.switched_to, [0])

    def test_switch_waits_for_ctrl_to_be_let_go(self):
        f = self.follower(side_buttons=[1, 2])
        self.ctrl(f, True)
        self.click(f, BACK)
        self.assertEqual((self.kbd.switched_to, self.mouse.switched_to), ([], []))
        self.ctrl(f, False)
        self.assertEqual(self.mouse.switched_to, [0])

    def test_click_without_ctrl_switches_nothing(self):
        f = self.follower(side_buttons=[1, 2])
        self.click(f, BACK)  # a late report after the buttons were given back
        self.ctrl(f, True)
        self.ctrl(f, False)
        self.assertEqual(self.mouse.switched_to, [])

    def test_back_and_forward_cycle_three_channels(self):
        for here, button, target in [(2, BACK, 1), (2, FORWARD, 3),
                                     (1, BACK, 3), (3, FORWARD, 1)]:
            self.setUp()
            self.kbd.channel = self.mouse.channel = here
            self.ctrl_click(self.follower(side_buttons=[1, 2, 3]), button)
            self.assertEqual(self.mouse.switched_to, [target - 1], (here, button))

    def test_own_switch_does_not_trigger_follow(self):
        f = self.follower(side_buttons=[1, 2, 3])
        self.ctrl_click(f, FORWARD)
        self.node.notify(3, online=False)  # the keyboard we just sent away
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [2])  # not also to channel 1

    def test_follow_still_works_after_returning(self):
        f = self.follower(side_buttons=[1, 2])
        self.ctrl_click(f, BACK)
        self.node.notify(3, online=False)
        self.drain(f)
        self.node.notify(3, online=True)
        self.node.notify(4, online=True)
        self.drain(f)
        self.node.notify(3, online=False)
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [0, 0])

    def test_keyboard_leaving_with_ctrl_held_cancels_the_click(self):
        f = self.follower(side_buttons=[1, 2, 3])
        self.ctrl(f, True)
        self.click(f, FORWARD)
        self.node.notify(3, online=False)  # Easy-Switch key pressed meanwhile
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [0])  # followed, not cycled
        self.assertFalse(f.ctrl)

    def test_mouse_left_behind_can_still_be_sent_over(self):
        f = self.follower(side_buttons=[1, 2])
        self.kbd.online = False
        self.ctrl_click(f, BACK)
        self.assertEqual(self.kbd.switched_to, [])
        self.assertEqual(self.mouse.switched_to, [0])

    def test_reconnected_mouse_matches_ctrl(self):
        f = self.follower(side_buttons=[1, 2])
        self.ctrl(f, True)
        self.mouse.diverted.clear()  # the device forgets when it reconnects
        self.node.inbox.append(bytes([LONG, 4, STATUS_FEATURE, 0, 1, 1]).ljust(20, b"\0"))
        self.drain(f)
        self.assertEqual(self.mouse.diverted, {BACK, FORWARD})

    def test_stopping_gives_the_buttons_back(self):
        f = self.follower(side_buttons=[1, 2])
        self.ctrl(f, True)
        f.divert_side_buttons(False)
        self.drain(f)
        self.assertEqual(self.mouse.diverted, set())

    def test_dry_run_never_switches_on_ctrl_click(self):
        f = self.follower(side_buttons=[1, 2], dry_run=True)
        self.ctrl_click(f, BACK)
        self.assertEqual(sum("would switch" in m for m in self.logged), 1)
        self.assertEqual(self.mouse.switched_to, [])

    def double(self, **kw):
        return self.follower(side_buttons=[1, 2], trigger="double", **kw)

    def double_click(self, f, cid):
        self.click(f, cid)
        self.click(f, cid)

    def test_double_trigger_takes_the_buttons_for_good(self):
        f = self.double()
        self.assertEqual(self.mouse.diverted, {BACK, FORWARD})
        self.ctrl(f, True)
        self.ctrl(f, False)
        self.assertEqual(self.mouse.diverted, {BACK, FORWARD})

    def test_double_click_switches_keyboard_and_mouse(self):
        for button in (BACK, FORWARD):
            self.setUp()
            self.double_click(self.double(), button)
            self.assertEqual(self.kbd.switched_to, [0])
            self.assertEqual(self.mouse.switched_to, [0])

    def test_one_click_or_a_held_button_does_nothing(self):
        f = self.double()
        for _ in range(3):  # repeated reports while it stays down
            self.node.press(4, BACK)
        self.drain(f)
        self.assertEqual(self.mouse.switched_to, [])

    def test_slow_or_mixed_clicks_do_nothing(self):
        f = self.double()
        self.click(f, BACK)
        cid, when = f.first_press
        f.first_press = (cid, when - lockstep.DOUBLE_CLICK - 0.1)
        self.click(f, BACK)
        self.click(f, FORWARD)
        self.assertEqual(self.mouse.switched_to, [])

    def test_ctrl_click_is_not_a_double_click(self):
        f = self.follower(side_buttons=[1, 2])
        self.ctrl(f, True)
        self.click(f, BACK)
        self.click(f, BACK)
        self.assertEqual(self.mouse.switched_to, [])  # still waits for Ctrl

    def test_double_trigger_retakes_buttons_after_reconnect(self):
        f = self.double()
        self.mouse.diverted.clear()
        self.node.inbox.append(bytes([LONG, 4, STATUS_FEATURE, 0, 1, 1]).ljust(20, b"\0"))
        self.drain(f)
        self.assertEqual(self.mouse.diverted, {BACK, FORWARD})

    def test_mouse_gone_before_ctrl_is_let_go(self):
        f = self.follower(side_buttons=[1, 2])
        self.ctrl(f, True)
        self.click(f, BACK)
        f.mouse = None  # a Bluetooth mouse disappeared
        self.ctrl(f, False)
        self.assertEqual(self.kbd.switched_to, [])

    def test_trigger_option(self):
        seen = []
        orig = lockstep.cmd_run
        lockstep.cmd_run = seen.append
        try:
            lockstep.main(["--side-buttons"])
            lockstep.main(["--side-buttons", "--trigger", "double"])
        finally:
            lockstep.cmd_run = orig
        self.assertEqual([a.trigger for a in seen], ["ctrl", "double"])

    def test_double_trigger_never_opens_the_keyboard(self):
        orig = lockstep.open_keyboard_nodes
        lockstep.open_keyboard_nodes = lambda existing: self.fail("keyboard opened")
        try:
            lockstep.Follower(side_buttons=[1, 2], trigger="double").add_key_nodes()
        finally:
            lockstep.open_keyboard_nodes = orig

    def test_finds_the_keyboard_report(self):
        bolt = bytes.fromhex("05010906a1019508750115002501050719e029e78102")
        with_id = bytes.fromhex("05010906a1018501050719e029e78102")
        mouse = bytes.fromhex("05010902a10185020901a100")
        self.assertEqual([lockstep.keyboard_report_id(d) for d in (bolt, with_id, mouse)],
                         [0, 1, None])

    def test_reads_only_ctrl_from_a_report(self):
        cases = [(0, "01000000", True), (0, "10000600", True),  # left, right Ctrl
                 (0, "02000600", False),                        # Shift
                 (1, "01010000", True), (1, "02010000", None)]  # other report id
        for report_id, report, expected in cases:
            with tempfile.NamedTemporaryFile() as f:
                f.write(bytes.fromhex(report))
                f.flush()
                node = lockstep.KeyNode(f.name, report_id)
                self.assertIs(node.read_ctrl(), expected, (report_id, report))
                node.close()

    def test_side_buttons_option(self):
        seen = []
        orig = lockstep.cmd_run
        lockstep.cmd_run = seen.append
        try:
            lockstep.main(["--side-buttons"])
            lockstep.main(["run", "--side-buttons", "3,1,2"])
            lockstep.main([])
        finally:
            lockstep.cmd_run = orig
        self.assertEqual([a.side_buttons for a in seen], [[1, 2], [1, 2, 3], None])

    def test_default_command_is_run(self):
        seen = []
        orig = lockstep.cmd_run
        lockstep.cmd_run = seen.append
        try:
            lockstep.main(["-v", "--dry-run"])
        finally:
            lockstep.cmd_run = orig
        self.assertEqual((seen[0].cmd, seen[0].verbose, seen[0].dry_run), ("run", 1, True))


if __name__ == "__main__":
    unittest.main()
