// Lockstep for Windows: the mouse follows the keyboard's Easy-Switch channel.
//
// When the keyboard leaves this PC (an Easy-Switch key was pressed), send the
// mouse to the other channel too. With --side-buttons, the mouse's Back and
// Forward send the keyboard and mouse to the previous or next listed channel:
// on Ctrl+click (--trigger ctrl, the default) or on a double-click (--trigger
// double). Same logic as linux/lockstep.py.
//
// Silent by design: no window, no network, no files written, and no unhandled
// exceptions (those would land in the Windows Event Log). Start it with
// --debug to write %LOCALAPPDATA%\lockstep.log.
//
// Arguments: [--to N] [--side-buttons [1,2]] [--trigger ctrl|double]
//            [--dry-run] [--debug]
// They can also be put in Lockstep.ini next to the exe.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Threading;

namespace Lockstep
{
    static class Program
    {
        const int RESCAN_EVERY_MS = 5000;   // look for new receivers / Bluetooth devices
        const int RETRY_EVERY_MS = 30000;   // re-probe while keyboard or mouse is unknown
        const int DOUBLE_CLICK_MS = 500;        // between the two presses of a side button
        const int OWN_SWITCH_WINDOW_MS = 3000;  // a keyboard we sent away didn't "leave"

        static TextWriter log;
        static int? argTo;
        static bool dryRun;
        static int[] sideButtons;                              // channels Back/Forward cycle through
        static bool doubleClick;                               // --trigger double, else Ctrl+click
        static bool ctrl;                                      // Ctrl trigger: is Ctrl held
        static int clicked;                                    // side button clicked while it was
        static HashSet<int> held = new HashSet<int>();         // diverted buttons currently down
        static Stopwatch sentKeyboard;
        static int firstCid;                                   // side button awaiting a second press
        static Stopwatch firstPress;
        static readonly HashSet<string> warned = new HashSet<string>();

        static List<Node> nodes = new List<Node>();
        static Device kbd, mouse;

        static void Log(string msg)
        {
            if (log == null) return;
            try { log.WriteLine(DateTime.Now.ToString("HH:mm:ss") + " " + msg); } catch { }
        }

        [STAThread]
        static void Main(string[] args)
        {
            try { Run(args); }
            catch (Exception e) { Log("fatal: " + e); }  // never let it reach the Event Log
        }

        /// Options from the settings file next to the exe: the same words as the
        /// command line, # starts a comment line. Read at startup, never written.
        static string[] SettingsArgs(string path)
        {
            try
            {
                if (!File.Exists(path)) return new string[0];
                return File.ReadAllLines(path)
                    .Select(line => line.Trim())
                    .Where(line => !line.StartsWith("#"))
                    .SelectMany(line => line.Split((char[])null, StringSplitOptions.RemoveEmptyEntries))
                    .ToArray();
            }
            catch { return new string[0]; }
        }

        static void Run(string[] args)
        {
            string settings = Path.ChangeExtension(Assembly.GetExecutingAssembly().Location, ".ini");
            args = SettingsArgs(settings).Concat(args).ToArray();  // the command line wins
            for (int i = 0; i < args.Length; i++)
            {
                if (args[i] == "--debug")
                {
                    string dir = Environment.GetEnvironmentVariable("LOCALAPPDATA") ?? Path.GetTempPath();
                    log = new StreamWriter(Path.Combine(dir, "lockstep.log"), true) { AutoFlush = true };
                }
                else if (args[i] == "--dry-run") dryRun = true;
                else if (args[i] == "--side-buttons")
                {
                    bool given = i + 1 < args.Length && !args[i + 1].StartsWith("--");
                    sideButtons = ParseChannels(given ? args[++i] : "1,2");
                }
                else if (args[i] == "--trigger" && i + 1 < args.Length)
                {
                    string how = args[++i].ToLowerInvariant();  // anything else: keep what we had
                    if (how == "ctrl" || how == "double") doubleClick = how == "double";
                }
                else if (args[i] == "--to" && i + 1 < args.Length)
                {
                    int t;
                    if (int.TryParse(args[++i], out t) && t >= 1 && t <= 3) argTo = t;
                }
            }

            bool first;
            using (new Mutex(true, @"Local\Lockstep", out first))
            {
                if (!first) { Log("already running"); return; }
                Follow();
            }
        }

        /// "1,2" or "1,2,3"; null (feature off) if it isn't two or three of 1-3.
        static int[] ParseChannels(string text)
        {
            var channels = new SortedSet<int>();
            foreach (var part in text.Split(','))
            {
                int c;
                if (!int.TryParse(part.Trim(), out c) || c < 1 || c > 3) return null;
                channels.Add(c);
            }
            return channels.Count >= 2 ? channels.ToArray() : null;
        }

        /// Open HID++ nodes (receivers, Bluetooth devices) not already open.
        static List<Node> OpenNodes()
        {
            var have = new HashSet<string>(nodes.Select(n => n.Key));
            var groups = new Dictionary<string, List<HidCollection>>();
            var info = new Dictionary<string, KeyValuePair<ushort, string>>();
            foreach (var path in Native.HidPaths())
            {
                if (path.IndexOf("vid_046d", StringComparison.OrdinalIgnoreCase) < 0) continue;
                Native.HIDD_ATTRIBUTES attr; Native.HIDP_CAPS caps; string product;
                if (!Native.Describe(path, out attr, out caps, out product)) continue;
                // HID++ lives on vendor page 0xFF00 (USB receivers) or 0xFF43 (Bluetooth)
                if (caps.UsagePage != 0xFF00 && caps.UsagePage != 0xFF43) continue;
                Log(string.Format("hid {0:x4} page {1:x4} usage {2:x4} in {3} out {4} {5} {6}", attr.ProductID, caps.UsagePage,
                    caps.Usage, caps.InputReportByteLength, caps.OutputReportByteLength, product, path));
                if (caps.InputReportByteLength == 0 && caps.OutputReportByteLength < 7) continue;
                string key = Node.GroupKey(path);
                if (have.Contains(key)) continue;
                List<HidCollection> list;
                if (!groups.TryGetValue(key, out list)) groups[key] = list = new List<HidCollection>();
                list.Add(new HidCollection { Path = path, InLen = caps.InputReportByteLength, OutLen = caps.OutputReportByteLength });
                info[key] = new KeyValuePair<ushort, string>(attr.ProductID, product);
            }
            var opened = new List<Node>();
            foreach (var g in groups)
            {
                ushort pid = info[g.Key].Key;
                string label = string.IsNullOrEmpty(info[g.Key].Value) ? "046d:" + pid.ToString("x4") : info[g.Key].Value;
                try { opened.Add(new Node(g.Key, label, Hidpp.ReceiverPids.Contains(pid), g.Value)); }
                catch (Exception e) { if (warned.Add(g.Key)) Log("cannot open " + label + ": " + e.Message); }
            }
            return opened;
        }

        /// Turn on connect/disconnect notifications (register 0x00: wireless + software present).
        static void EnableReceiverNotifications(Node node)
        {
            try
            {
                node.Write(new byte[] { Hidpp.SHORT, 0xFF, 0x81, 0x00, 0, 0, 0 });
                var sw = Stopwatch.StartNew();
                while (sw.ElapsedMilliseconds < 500)
                {
                    var r = node.Read(500 - (int)sw.ElapsedMilliseconds);
                    if (r == null) continue;
                    if (r[0] == Hidpp.SHORT && r[1] == 0xFF && r[2] == 0x81 && r[3] == 0x00)
                    {
                        node.Write(new byte[] { Hidpp.SHORT, 0xFF, 0x80, 0x00, r[4], (byte)(r[5] | 0x09), r[6] });
                        return;
                    }
                    node.Pending.Enqueue(r);
                }
            }
            catch (Exception e) { Log("could not enable notifications on " + node.Label + ": " + e.Message); }
        }

        /// Probe every slot of every node; return the devices that answered.
        static List<Device> Scan(IEnumerable<Node> which)
        {
            var devices = new List<Device>();
            foreach (var node in which)
            {
                var slots = node.Receiver ? new byte[] { 1, 2, 3, 4, 5, 6 } : new[] { Hidpp.BLUETOOTH_INDEX };
                foreach (var idx in slots)
                {
                    try
                    {
                        var d = new Device(node, idx);
                        if (d.Probe()) devices.Add(d);
                    }
                    catch (NodeGone) { break; }
                    catch (HidppError) { }
                }
            }
            return devices;
        }

        /// Remember d as the keyboard or mouse.
        static void Adopt(Device d, bool replace)
        {
            if (d.Kind == Hidpp.KEYBOARD && (replace || kbd == null)) { kbd = d; Log("keyboard here: " + d); }
            else if (Hidpp.IsPointer(d.Kind) && (replace || mouse == null)) { mouse = d; Log("mouse here:    " + d); SetupSideButtons(); }
        }

        static void AddNodes(List<Node> fresh)
        {
            foreach (var n in fresh) if (n.Receiver) EnableReceiverNotifications(n);
            nodes.AddRange(fresh);
            foreach (var d in Scan(fresh)) Adopt(d, false);
        }

        /// Channel (1-3) to send the mouse to: --to, else the other of 1 and 2.
        static int TargetChannel()
        {
            if (argTo.HasValue) return argTo.Value;
            int here = mouse.Host >= 0 ? mouse.Host + 1 : 1;
            return here == 1 ? 2 : 1;
        }

        /// Whether Back and Forward should be ours right now.
        static bool ButtonsWanted() { return doubleClick || ctrl; }

        /// On a mouse that just (re)connected: look up what we need, and take
        /// Back and Forward if they should be ours, else give them back.
        static void SetupSideButtons()
        {
            if (sideButtons == null || mouse == null) return;
            try
            {
                mouse.Feature(Hidpp.F_WIRELESS_STATUS);  // remember both indexes
                if (mouse.Feature(Hidpp.F_REPROG_CONTROLS) == 0) Log("side buttons: " + mouse.Name + " cannot reprogram buttons");
            }
            catch (Exception e) { Log("side buttons not set up: " + e.Message); }
            DivertSideButtons(ButtonsWanted());
        }

        /// Take over Back and Forward on the mouse, or give them back.
        static void DivertSideButtons(bool on)
        {
            held.Clear();
            firstCid = 0;
            if (sideButtons == null || mouse == null) return;
            try
            {
                mouse.Divert(Hidpp.BACK_BUTTON, on);
                mouse.Divert(Hidpp.FORWARD_BUTTON, on);
            }
            catch (Exception e) { Log("side buttons not " + (on ? "taken: " : "released: ") + e.Message); }
        }

        /// Ctrl trigger: Back and Forward are ours only while Ctrl is held. A click
        /// in that time switches when Ctrl is let go, so no computer is left with
        /// it stuck down.
        static void CtrlChanged(bool down)
        {
            if (down == ctrl || doubleClick) return;
            ctrl = down;
            DivertSideButtons(down);
            int cid = clicked;
            clicked = 0;
            if (cid != 0 && !down) Cycle(cid);
        }

        /// A list of the diverted buttons now held down; act on new presses.
        static void OnButtons(byte[] r)
        {
            var now = new HashSet<int>();
            for (int i = 4; i < 12; i += 2)
            {
                int cid = r[i] << 8 | r[i + 1];
                if (cid != 0) now.Add(cid);
            }
            var before = held;
            held = now;
            if (now.Contains(Hidpp.BACK_BUTTON) && !before.Contains(Hidpp.BACK_BUTTON)) OnPress(Hidpp.BACK_BUTTON);
            else if (now.Contains(Hidpp.FORWARD_BUTTON) && !before.Contains(Hidpp.FORWARD_BUTTON)) OnPress(Hidpp.FORWARD_BUTTON);
        }

        /// Ctrl trigger: note the click. Double-click trigger: two presses of the
        /// same side button in quick succession switch; one alone never does.
        static void OnPress(int cid)
        {
            if (!doubleClick)
            {
                if (ctrl) clicked = cid;
                return;
            }
            if (firstCid == cid && firstPress.ElapsedMilliseconds <= DOUBLE_CLICK_MS)
            {
                firstCid = 0;
                Cycle(cid);
            }
            else
            {
                firstCid = cid;
                firstPress = Stopwatch.StartNew();
            }
        }

        /// The channel after (step 1) or before (step -1) here, wrapping around;
        /// 0 if there is nowhere else to go.
        static int CycleChannel(int here, int step, int[] channels)
        {
            var others = channels.Where(c => c != here).OrderBy(c => c * step).ToList();
            if (others.Count == 0) return 0;
            var ahead = others.Where(c => (c - here) * step > 0).ToList();
            return ahead.Count > 0 ? ahead[0] : others[0];
        }

        /// A side button: send the keyboard and the mouse to another channel.
        static void Cycle(int cid)
        {
            if (mouse == null || mouse.Host < 0) return;
            int step = cid == Hidpp.BACK_BUTTON ? -1 : 1;
            string button = cid == Hidpp.BACK_BUTTON ? "back" : "forward";
            string how = doubleClick ? button + " double-click" : "ctrl+" + button;
            int target = CycleChannel(mouse.Host + 1, step, sideButtons);
            if (target == 0) return;
            if (dryRun) { Log(how + "; dry run, would switch to channel " + target); return; }
            Log(how + "; switching to channel " + target);
            if (kbd != null)  // keyboard first: if it is elsewhere, the mouse still goes
            {
                try
                {
                    kbd.Ping();
                    kbd.SetHost(target - 1);
                    sentKeyboard = Stopwatch.StartNew();
                }
                catch (Exception e) { Log("keyboard not switched: " + e.Message); }
            }
            try { mouse.SetHost(target - 1); }
            catch (Exception e) { Log("switch failed: " + e.Message); }
        }

        static void KeyboardLeft(string why)
        {
            clicked = 0;
            CtrlChanged(false);  // a keyboard that left isn't holding Ctrl here
            var sent = sentKeyboard;
            sentKeyboard = null;
            if (sent != null && sent.ElapsedMilliseconds < OWN_SWITCH_WINDOW_MS) return;  // a side button sent it
            if (mouse == null) { Log("keyboard left (" + why + "); mouse is not here, nothing to do"); return; }
            int target = TargetChannel();
            if (dryRun) { Log("keyboard left (" + why + "); dry run, would send mouse to channel " + target); return; }
            Log("keyboard left (" + why + "); sending " + mouse.Name + " to channel " + target);
            try
            {
                var t0 = Stopwatch.StartNew();
                try { mouse.Ping(); Log("mouse awake after " + t0.ElapsedMilliseconds + " ms"); }  // a sleeping mouse can miss the switch
                catch (Exception e) { Log("mouse ping failed: " + e.Message); }
                mouse.SetHost(target - 1);
                if (log != null) LogRepliesAfterSwitch(mouse);
            }
            catch (Exception e) { Log("switch failed: " + e.Message); }
        }

        /// Debug only: show any error the receiver sends back for the switch.
        static void LogRepliesAfterSwitch(Device m)
        {
            var sw = Stopwatch.StartNew();
            while (sw.ElapsedMilliseconds < 500)
            {
                var r = m.Node.Read(500 - (int)sw.ElapsedMilliseconds);
                if (r == null) continue;
                if (r.Length >= 6 && r[1] == m.Idx) Log("after switch: " + BitConverter.ToString(r));
                m.Node.Pending.Enqueue(r);
            }
        }

        static void OnNodeGone(Node node)
        {
            Log(node.Label + " disappeared");
            nodes.Remove(node);
            node.Close();
            if (mouse != null && mouse.Node == node) mouse = null;
            if (kbd != null && kbd.Node == node) { kbd = null; KeyboardLeft("bluetooth device gone"); }
        }

        /// Act on one incoming report: a side button, or the receiver's
        /// connection notifications.
        static void Handle(Node node, byte[] r)
        {
            if (sideButtons != null && mouse != null && mouse.Node == node && r.Length >= 12 &&
                r[0] == Hidpp.LONG && r[1] == mouse.Idx && r[3] == 0)  // an event from the mouse
            {
                if (r[2] != 0 && r[2] == mouse.KnownFeature(Hidpp.F_REPROG_CONTROLS)) { OnButtons(r); return; }
                if (r[2] != 0 && r[2] == mouse.KnownFeature(Hidpp.F_WIRELESS_STATUS)) { DivertSideButtons(ButtonsWanted()); return; }
            }
            if (!node.Receiver || r.Length < 5 || r[0] != Hidpp.SHORT || r[2] != Hidpp.CONNECTION_NOTIFICATION) return;
            byte idx = r[1];
            bool online = (r[4] & Hidpp.LINK_DOWN) == 0;
            bool isKbd = kbd != null && kbd.Node == node && kbd.Idx == idx;
            Log(node.Label + " #" + idx + (online ? " connected" : " disconnected") +
                " (" + BitConverter.ToString(r) + ")" + (isKbd ? " = keyboard" : ""));
            if (online)
            {
                Thread.Sleep(100);  // let the link settle before probing
                var d = new Device(node, idx);
                if (d.Probe()) Adopt(d, true);
            }
            else if (isKbd) KeyboardLeft("receiver link lost");
        }

        static void Follow()
        {
            AddNodes(OpenNodes());
            Log("keyboard: " + (kbd != null ? kbd.ToString() : "not here yet"));
            Log("mouse:    " + (mouse != null ? mouse.ToString() : "not here yet"));
            if (sideButtons != null) Log("side buttons: " + (doubleClick ? "double-click" : "Ctrl+click") + ", channels " + string.Join(",", sideButtons));
            var sinceRescan = Stopwatch.StartNew();
            var sinceRetry = Stopwatch.StartNew();

            while (true)
            {
                bool busy = false;
                try
                {
                    foreach (var node in nodes.ToList())
                    {
                        byte[] r;
                        try { r = node.Next(0); }
                        catch (NodeGone) { OnNodeGone(node); continue; }
                        if (r == null) continue;
                        busy = true;
                        Handle(node, r);
                    }
                    // after the mouse's reports, so a click made before Ctrl was let go counts
                    if (!busy && sideButtons != null && !doubleClick) CtrlChanged(Native.CtrlDown());
                    if ((kbd == null || mouse == null) && sinceRetry.ElapsedMilliseconds > RETRY_EVERY_MS)
                    {
                        sinceRetry.Restart();  // catch devices that were asleep at startup
                        foreach (var d in Scan(nodes)) Adopt(d, false);
                    }
                    if (sinceRescan.ElapsedMilliseconds > RESCAN_EVERY_MS)
                    {
                        sinceRescan.Restart();  // Bluetooth reconnects, replugged receivers
                        AddNodes(OpenNodes());
                    }
                }
                catch (Exception e)
                {
                    Log("error: " + e.Message);
                    Thread.Sleep(1000);
                }
                if (!busy) Thread.Sleep(20);
            }
        }
    }
}
