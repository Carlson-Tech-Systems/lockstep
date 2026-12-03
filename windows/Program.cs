// Lockstep for Windows: the mouse follows the keyboard's Easy-Switch channel.
//
// When the keyboard leaves this PC (an Easy-Switch key was pressed), send the
// mouse to the other channel too. Same logic as linux/lockstep.py.
//
// Silent by design: no window, no network, no files, and no unhandled
// exceptions (those would land in the Windows Event Log). Start it with
// --debug to write %LOCALAPPDATA%\lockstep.log.
//
// Arguments: [--to N] [--dry-run] [--debug]
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Threading;

namespace Lockstep
{
    static class Program
    {
        const int RESCAN_EVERY_MS = 5000;   // look for new receivers / Bluetooth devices
        const int RETRY_EVERY_MS = 30000;   // re-probe while keyboard or mouse is unknown

        static TextWriter log;
        static int? argTo;
        static bool dryRun;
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

        static void Run(string[] args)
        {
            for (int i = 0; i < args.Length; i++)
            {
                if (args[i] == "--debug")
                {
                    string dir = Environment.GetEnvironmentVariable("LOCALAPPDATA") ?? Path.GetTempPath();
                    log = new StreamWriter(Path.Combine(dir, "lockstep.log"), true) { AutoFlush = true };
                }
                else if (args[i] == "--dry-run") dryRun = true;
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
            else if (Hidpp.IsPointer(d.Kind) && (replace || mouse == null)) { mouse = d; Log("mouse here:    " + d); }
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

        static void KeyboardLeft(string why)
        {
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

        /// Act on one incoming report: the receiver's connection notifications.
        static void Handle(Node node, byte[] r)
        {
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
