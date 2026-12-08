// HID++ 2.0 protocol: constants and a device behind a Node.
using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Linq;
using System.Text;

namespace Lockstep
{
    class HidppError : Exception { public HidppError(string m) : base(m) { } }

    static class Hidpp
    {
        public const byte SHORT = 0x10, LONG = 0x11;   // 7-byte and 20-byte report ids
        public const byte SW_ID = 0x0A;                // our software id, echoed in replies
        public const byte BLUETOOTH_INDEX = 0xFF;      // device index for a directly connected device
        public const byte CONNECTION_NOTIFICATION = 0x41, LINK_DOWN = 0x40;
        public const int F_DEVICE_NAME_TYPE = 0x0005, F_CHANGE_HOST = 0x1814;
        public const int F_REPROG_CONTROLS = 0x1B04;   // lets software take over ("divert") buttons
        public const int F_WIRELESS_STATUS = 0x1D4B;   // device says it reconnected and lost settings
        public const int BACK_BUTTON = 0x0053, FORWARD_BUTTON = 0x0056;  // control ids
        public const int KEYBOARD = 0;
        public const int PROBE_TIMEOUT_MS = 1500;      // sleeping devices can take ~1 s to answer
        public static readonly HashSet<ushort> ReceiverPids = new HashSet<ushort> {
            0xC52B, 0xC52F, 0xC532, 0xC534, 0xC539, 0xC53A, 0xC53D, 0xC53F, 0xC541, 0xC545, 0xC547, 0xC548 };
        public static readonly string[] Kinds = { "keyboard", "remote", "numpad", "mouse", "trackpad", "trackball", "presenter", "receiver" };
        public static bool IsPointer(int kind) { return kind == 3 || kind == 4 || kind == 5; }
    }

    /// A HID++ 2.0 device: a receiver slot (1-6) or a Bluetooth device.
    class Device
    {
        public readonly Node Node;
        public readonly byte Idx;
        public string Name = "?";
        public int Kind = -1, Hosts = -1, Host = -1;  // Host: current Easy-Switch channel, 0-based
        readonly Dictionary<int, byte> features = new Dictionary<int, byte>();

        public Device(Node node, byte idx) { Node = node; Idx = idx; }

        /// Send a HID++ 2.0 message without waiting for any reply.
        byte[] Send(byte feat, int fn, byte[] p = null)
        {
            var msg = new byte[20];
            msg[0] = Hidpp.LONG; msg[1] = Idx; msg[2] = feat; msg[3] = (byte)((fn << 4) | Hidpp.SW_ID);
            if (p != null) Array.Copy(p, 0, msg, 4, p.Length);
            Node.Write(msg);
            return msg;
        }

        /// Send a HID++ 2.0 request and return the reply payload.
        public byte[] Request(byte feat, int fn, byte[] p = null, int timeoutMs = 1000)
        {
            var msg = Send(feat, fn, p);
            var sw = Stopwatch.StartNew();
            while (true)
            {
                int left = timeoutMs - (int)sw.ElapsedMilliseconds;
                if (left <= 0) throw new TimeoutException("no answer");
                var r = Node.Read(left);
                if (r == null) continue;
                if (r.Length >= 6 && r[1] == Idx)
                {
                    if (r[0] == Hidpp.SHORT && r[2] == 0x8F && r[3] == feat)
                        throw new HidppError("receiver error 0x" + r[5].ToString("x2"));  // e.g. offline
                    if (r[0] == Hidpp.LONG && r[2] == 0xFF && r[3] == feat && r[4] == msg[3])
                        throw new HidppError("device error 0x" + r[5].ToString("x2"));
                    if (r[0] == Hidpp.LONG && r[2] == feat && r[3] == msg[3])
                    {
                        var o = new byte[r.Length - 4];
                        Array.Copy(r, 4, o, 0, o.Length);
                        return o;
                    }
                }
                Node.Pending.Enqueue(r);  // a notification; the main loop handles it
            }
        }

        /// HID++ protocol version (major); also wakes a sleeping device.
        public int Ping(int timeoutMs = Hidpp.PROBE_TIMEOUT_MS)
        {
            return Request(0, 1, new byte[] { 0, 0, 0x5A }, timeoutMs)[0];
        }

        /// Feature index for a feature id, or 0 if unsupported.
        public byte Feature(int fid)
        {
            byte idx;
            if (!features.TryGetValue(fid, out idx))
            {
                idx = Request(0, 0, new[] { (byte)(fid >> 8), (byte)(fid & 0xFF) })[0];
                features[fid] = idx;
            }
            return idx;
        }

        /// Identify the device. False if it is offline or not HID++ 2.0.
        public bool Probe()
        {
            try
            {
                if (Ping() < 2) return false;
                byte fi = Feature(Hidpp.F_DEVICE_NAME_TYPE);
                if (fi != 0)
                {
                    int length = Request(fi, 0)[0];
                    var name = new List<byte>();
                    while (name.Count < length)
                    {
                        var chunk = Request(fi, 1, new[] { (byte)name.Count });
                        int take = Math.Min(chunk.Length, length - name.Count);
                        if (take <= 0 || chunk.Take(take).All(b => b == 0)) break;
                        name.AddRange(chunk.Take(take));
                    }
                    Name = Encoding.UTF8.GetString(name.ToArray()).TrimEnd('\0');
                    Kind = Request(fi, 2)[0];
                }
                byte ch = Feature(Hidpp.F_CHANGE_HOST);
                if (ch != 0)
                {
                    var h = Request(ch, 0);
                    Hosts = h[0]; Host = h[1];
                }
                return true;
            }
            catch (HidppError) { return false; }
            catch (TimeoutException) { return false; }
        }

        /// Switch to Easy-Switch channel host0 (0-based). No reply: the device leaves.
        public void SetHost(int host0)
        {
            byte ch = Feature(Hidpp.F_CHANGE_HOST);
            if (ch == 0) throw new HidppError(Name + " has no Change Host feature");
            Send(ch, 1, new[] { (byte)host0 });
        }

        /// Index of a feature already looked up, or 0.
        public byte KnownFeature(int fid)
        {
            byte idx;
            return features.TryGetValue(fid, out idx) ? idx : (byte)0;
        }

        /// Take over button cid (it reports to us instead of acting), or give it
        /// back. Temporary. No waiting for the reply: this runs on every Ctrl.
        public void Divert(int cid, bool on)
        {
            byte rc = KnownFeature(Hidpp.F_REPROG_CONTROLS);
            if (rc != 0) Send(rc, 3, new byte[] { (byte)(cid >> 8), (byte)(cid & 0xFF), (byte)(on ? 0x03 : 0x02) });
        }

        public override string ToString()
        {
            string kind = Kind >= 0 && Kind < Hidpp.Kinds.Length ? Hidpp.Kinds[Kind] : "type" + Kind;
            string chan = Hosts > 0 ? "channel " + (Host + 1) + "/" + Hosts : "no Easy-Switch";
            return Name + " [" + kind + "] " + chan + " via " + Node.Label + (Node.Receiver ? " #" + Idx : " (bluetooth)");
        }
    }
}
