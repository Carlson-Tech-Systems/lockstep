// One HID++ endpoint (a receiver or a Bluetooth device) and its HID collections.
using System;
using System.Collections.Concurrent;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;
using System.Threading;
using Microsoft.Win32.SafeHandles;

namespace Lockstep
{
    class NodeGone : Exception { public NodeGone(string m) : base(m) { } }

    /// One HID collection of a device, with its report sizes.
    class HidCollection { public string Path; public int InLen, OutLen; }

    /// A receiver or Bluetooth device. Windows splits HID++ short (7-byte) and
    /// long (20-byte) reports into separate collections; a Node holds them all.
    class Node
    {
        public readonly string Key, Label;
        public readonly bool Receiver;
        /// Reports read while waiting for a reply; the main loop handles them.
        public readonly Queue<byte[]> Pending = new Queue<byte[]>();
        readonly BlockingCollection<byte[]> incoming = new BlockingCollection<byte[]>();
        readonly List<KeyValuePair<SafeFileHandle, int>> writers = new List<KeyValuePair<SafeFileHandle, int>>();
        readonly List<SafeFileHandle> handles = new List<SafeFileHandle>();
        volatile bool gone;

        public Node(string key, string label, bool receiver, IEnumerable<HidCollection> cols)
        {
            Key = key; Label = label; Receiver = receiver;
            foreach (var c in cols)
            {
                // Separate handles for reading and writing: synchronous I/O on one
                // handle would queue every write behind the pending read.
                var w = Native.Open(c.Path, true);
                var r = Native.Open(c.Path, true);
                if (w.IsInvalid || r.IsInvalid) { w.Dispose(); r.Dispose(); Close(); throw new IOException("cannot open " + label); }
                handles.Add(w); handles.Add(r);
                if (c.OutLen >= 7) writers.Add(new KeyValuePair<SafeFileHandle, int>(w, c.OutLen));
                int inLen = c.InLen;
                new Thread(() => ReadLoop(r, inLen)) { IsBackground = true }.Start();
            }
        }

        /// Collections of one HID interface share a path except for "&colNN" and the
        /// collection number at the end of the instance id, e.g.
        ///   \\?\hid#vid_046d&amp;pid_c548&amp;mi_02&amp;col01#7&amp;2b6c1d0&amp;0&amp;0000#{4d1e55b2-...}
        ///   \\?\hid#vid_046d&amp;pid_c548&amp;mi_02&amp;col02#7&amp;2b6c1d0&amp;0&amp;0001#{4d1e55b2-...}
        public static string GroupKey(string path)
        {
            string key = Regex.Replace(path.ToLowerInvariant(), "&col[0-9a-f]+", "");
            return Regex.Replace(key, "&[0-9a-f]{4}(#\\{)", "$1");
        }

        void ReadLoop(SafeFileHandle h, int len)
        {
            try
            {
                var buf = new byte[Math.Max(len, 64)];
                while (!gone)
                {
                    int n;
                    if (!Native.ReadFile(h, buf, len, out n, IntPtr.Zero)) break;
                    if (n > 0) { var r = new byte[n]; Array.Copy(buf, r, n); incoming.Add(r); }
                }
            }
            catch { }
            gone = true;
            try { incoming.Add(null); } catch { }  // wake a waiting reader
        }

        public void Write(byte[] msg)
        {
            int want = msg[0] == Hidpp.LONG ? 20 : 7;
            // The exact-size collection if there is one, else the smallest that fits,
            // zero-padded (some receivers on Windows have no separate short one).
            var fit = writers.Where(x => x.Value >= want)
                .OrderBy(x => x.Value != want).ThenBy(x => x.Value)
                .Select(x => (KeyValuePair<SafeFileHandle, int>?)x).FirstOrDefault();
            if (fit == null) throw new HidppError("no collection for report 0x" + msg[0].ToString("x2"));
            var buf = new byte[fit.Value.Value];
            Array.Copy(msg, buf, Math.Min(msg.Length, buf.Length));
            int n;
            if (!Native.WriteFile(fit.Value.Key, buf, buf.Length, out n, IntPtr.Zero))
                throw new NodeGone(Label + " write failed (" + Marshal.GetLastWin32Error() + ")");
        }

        /// One raw report, or null after timeoutMs.
        public byte[] Read(int timeoutMs)
        {
            byte[] r;
            if (!incoming.TryTake(out r, Math.Max(timeoutMs, 0)))
            {
                if (gone) throw new NodeGone(Label + " gone");
                return null;
            }
            if (r == null) throw new NodeGone(Label + " gone");
            return r;
        }

        /// Next incoming report, queued ones first.
        public byte[] Next(int timeoutMs) { return Pending.Count > 0 ? Pending.Dequeue() : Read(timeoutMs); }

        public void Close()
        {
            gone = true;
            foreach (var h in handles) h.Dispose();
        }
    }
}
