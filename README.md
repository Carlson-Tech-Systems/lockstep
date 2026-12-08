# Lockstep

Your Logitech mouse follows your keyboard between computers.

Press an Easy-Switch key on the keyboard, and the mouse switches to the same
computer a moment later. Lockstep runs quietly on each computer: a small
Python script on Linux and a small `.exe` on Windows.

**New: [switch from the mouse](#switching-with-the-mouses-side-buttons).**
Hold Ctrl and click a side button, and the keyboard and mouse move together.
Prefer a double-click? That's [an option](#choosing-the-trigger).

Lockstep is not affiliated with, endorsed by, or supported by Logitech.
"Logitech", "Logi Bolt", "Unifying" and "Easy-Switch" are Logitech's
trademarks, used here only to describe compatible hardware.

## Why

Logitech's own software can link a keyboard and mouse across computers
(Logi Flow in Logi Options+), but it only runs on Windows and macOS, and its
network protocol is closed. Lockstep does the one piece most people want,
"the mouse goes where the keyboard goes", on Linux and Windows, without any
network.

## How it works

Every Logitech device with Easy-Switch remembers up to three computers
("channels") and can be told to switch channel over the HID++ protocol.

1. Lockstep watches the Logitech receiver (or Bluetooth device) on its own
   computer.
2. When you press an Easy-Switch key, the keyboard drops off that computer.
   The receiver reports it right away.
3. Lockstep then tells the mouse, which is still connected there, to switch
   to the other channel.

Each copy only ever sends devices *away* from its own computer. It cannot
pull them in, because a computer can't reach a device that is connected
somewhere else. So install Lockstep on every computer that shares the
keyboard and mouse.

## Switching with the mouse's side buttons

The mouse's own channel button is on its underside. Start Lockstep with
`--side-buttons` and you can switch from the side instead, taking the keyboard
and the mouse together: **hold Ctrl, click Back or Forward, then let go of
Ctrl**. Without Ctrl the two buttons work as Back and Forward as usual.

Turn it on for each computer: on [Linux](#linux) add the option to the
service, and on [Windows](#windows) put it in `Lockstep.ini`.

- A stray thumb press can't switch, because it takes Ctrl as well.
- The switch happens when you let go of Ctrl, so no computer is left thinking
  Ctrl is still held down.
- Back goes to the previous channel and Forward to the next, wrapping around.
- The default is channels 1 and 2, so with two computers either button flips
  between them. For three computers use `--side-buttons 1,2,3`.
- Only list channels whose computer runs Lockstep. Anywhere else the side
  buttons can't bring you back.
- It is off unless you ask for it.

With three computers, note that the keyboard's Easy-Switch keys still send the
mouse to "the other one of channels 1 and 2" (or to `--to N`). Use the side
buttons to switch both devices reliably.

### Choosing the trigger

`--trigger` picks what makes a side button switch. Each computer has its own
setting.

| Trigger | To switch | Back and Forward the rest of the time |
|---|---|---|
| `ctrl` (default) | Hold Ctrl, click a side button, let go of Ctrl | Work as usual |
| `double` | Double-click a side button. No keyboard needed | **Stop working**: a single click does nothing |

### How Ctrl is seen

With the `ctrl` trigger, Lockstep has to know when Ctrl is held. With `double`
it never looks.

- **Linux** reads the Logitech keyboard's input and looks only at the Ctrl
  keys. Nothing else in it is looked at, kept or logged. Ctrl on another
  brand of keyboard doesn't count.
- **Windows** asks the system whether Ctrl is down, and nothing else. It
  installs no keyboard hook, and Ctrl on any keyboard counts. While a program
  running as administrator has focus, Windows may hide Ctrl from Lockstep, and
  the buttons then just act as Back and Forward.

## Tested setup

| | |
|---|---|
| Linux | Ubuntu 26.04 LTS (GNOME, Wayland) |
| Windows | Windows 11 |
| Keyboard | MX Keys S |
| Mouse | MX Master 3S |
| Connection | Logi Bolt USB receiver on each computer |

It should work with any HID++ 2.0 Logitech keyboard and mouse that support
Easy-Switch, on Bolt or Unifying receivers. Bluetooth connections are handled
in the code but have not been tested yet. Reports are welcome.

A keyboard going to sleep does **not** look like switching away. In testing,
a keyboard left idle for over 10 minutes caused no false switch.

## Requirements

- The keyboard and mouse paired to the same channel number for each computer.
  For example, channel 1 is the Windows PC and channel 2 is the Linux PC, on
  both devices.
- By default the mouse goes to "the other one of channels 1 and 2". For a
  third computer, or a different layout, use `--to N`.
- Linux: Python 3.8 or newer. No extra packages.
- Windows: Windows 10 or 11. .NET Framework 4.8 is already built in.
- If Logi Options+ is installed, turn **Flow** off so the two don't both
  move the mouse.

## Linux

1. Give your desktop user access to Logitech devices:

   ```sh
   sudo cp linux/70-lockstep.rules /etc/udev/rules.d/
   sudo udevadm control --reload
   sudo udevadm trigger --subsystem-match=hidraw
   ```

   Know what this grants: every program you run can then talk to your Logitech
   devices directly, and that includes reading what you type on a Logitech
   keyboard. If that is not acceptable on your computer, don't install the
   rule.

2. Check that both devices show up. Switch both to this computer first.

   ```sh
   python3 linux/lockstep.py list
   ```

   ```
   Logitech USB Receiver (/dev/hidraw3)
      MX Keys S [keyboard] channel 2/3 via Logitech USB Receiver #3
      MX Master 3S [mouse] channel 2/3 via Logitech USB Receiver #4
   ```

3. Install and start it as a user service, so it runs at every login:

   ```sh
   install -Dm755 linux/lockstep.py ~/.local/bin/lockstep
   install -Dm644 linux/lockstep.service ~/.config/systemd/user/lockstep.service
   systemctl --user daemon-reload
   systemctl --user enable --now lockstep
   ```

   Its log: `journalctl --user -u lockstep -f`.
   To remove it: `systemctl --user disable --now lockstep`.

   To use the side buttons, add `--side-buttons` (and `--trigger double` if
   you want that instead of Ctrl+click) to the `ExecStart` line in
   `~/.config/systemd/user/lockstep.service`, then run
   `systemctl --user daemon-reload` and `systemctl --user restart lockstep`.

### Commands

| Command | What it does |
|---|---|
| `lockstep list` | Show the Logitech devices this computer can reach |
| `lockstep run` | Follow mode (the default) |
| `lockstep run --dry-run -v` | Log what would happen without moving the mouse |
| `lockstep run --to 3` | Always send the mouse to channel 3 |
| `lockstep run --side-buttons` | Ctrl+click Back/Forward to switch both devices between channels 1 and 2 |
| `lockstep run --side-buttons --trigger double` | The same, by double-click |
| `lockstep run --keyboard "MX Keys" --mouse "MX Master"` | Pick devices by name when several are paired |
| `lockstep switch-mouse 1` | Send the mouse to channel 1 right now, for testing |

## Windows

Lockstep for Windows is `Lockstep.exe`. It's under 30 KB, has nothing to
install, and is fully silent:

- no window or tray icon
- no network access
- writes no files and no Windows Event Log entries
- only one copy runs at a time

### Build

With the [.NET SDK](https://dotnet.microsoft.com/download) (tested with
version 10), on Linux or Windows:

```sh
cd windows
dotnet build -c Release
```

This gives `windows/bin/Lockstep.exe`. You only need that file. The
`Lockstep.exe.config` next to it is optional.

### Install

1. Copy `Lockstep.exe` to the Windows PC, for example to `C:\Tools\`.
   If Windows says it came from another computer, right-click it, choose
   Properties, and tick **Unblock**.
2. Press Win+R, type `shell:startup`, and add a shortcut to `Lockstep.exe`
   there.
3. Double-click the shortcut once to start it now.

To use the side buttons, put a text file named `Lockstep.ini` next to
`Lockstep.exe` with this line in it, then restart Lockstep:

```
--side-buttons 1,2
```

Add a second line, `--trigger double`, to switch by double-click instead of
Ctrl+click.

### Options

Give these on the command line, or in `Lockstep.ini` next to the `.exe` (lines
starting with `#` are comments). The command line wins over the file.

| Option | What it does |
|---|---|
| `--to N` | Always send the mouse to channel N |
| `--side-buttons [1,2]` | Back/Forward switch both devices through these channels |
| `--trigger ctrl\|double` | Switch on Ctrl+click (default) or on a double-click |
| `--dry-run` | Never switch a device (use with `--debug`) |
| `--debug` | Write a log to `%LOCALAPPDATA%\lockstep.log` |

To troubleshoot, end `Lockstep.exe` in Task Manager (Details tab), then run
`Lockstep.exe --debug` from a command prompt and read the log.

## Troubleshooting

- **Back/Forward do nothing after Lockstep was ended**: with
  `--trigger double`, ending the process on Windows can't hand the buttons
  back. Switch the mouse off and on.
- **Ctrl+click only goes Back or Forward**: check that Lockstep was started
  with `--side-buttons`, and leave those two buttons at their default in Logi
  Options+ if it is installed. On Linux the Ctrl key must be on a Logitech
  keyboard connected to that computer. On Windows, a program running as
  administrator may hide Ctrl while it has focus.
- **`no permission for /dev/hidrawN`**: the udev rule isn't installed, or
  you need to unplug and replug the receiver (or log out and back in).
- **Devices "not here yet"**: they are connected to another computer or
  asleep. Lockstep picks them up when they connect, and re-checks every
  30 seconds.
- **The mouse doesn't follow**: run with `-v` (Linux) or `--debug`
  (Windows). Press the keyboard's Easy-Switch key, then check for a
  `keyboard left` line.

## Development

The protocol logic is the same in both versions: `linux/lockstep.py` and
`windows/*.cs`. Tests run the Linux version against a simulated receiver:

```sh
python3 -m unittest discover tests
```

HID++ details used here: feature `0x0005` (device name and type), feature
`0x1814` (Change Host), `0x1B04` (taking over the side buttons), `0x1D4B`
(the device reconnected), and the receiver's `0x41` connection notification.
The [Solaar](https://github.com/pwr-Solaar/Solaar) project's documentation of
HID++ was a valuable reference.

## License

[MIT](LICENSE). Copyright (c) 2026 Carlson Tech Systems, LLC.
