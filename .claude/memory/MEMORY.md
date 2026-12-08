# Lockstep Workspace Memory

Project notes only: no personal names, machine names or home paths.

## What this project is

- Lockstep, also called "the keyboard and mouse switching app". Repo: github.com/Carlson-Tech-Systems/lockstep (public).
- `linux/lockstep.py` (Python 3.8+, stdlib only), run as the systemd user service `lockstep`.
- `windows/*.cs` (.NET Framework 4.8). Build with `dotnet build -c Release` in `windows/`.
- Tested with an MX Keys S and MX Master 3S on Logi Bolt receivers. Channel 1 is the Windows PC, channel 2 the Linux PC.
- Test suite: `python3 -m unittest discover tests` (Linux logic against a simulated receiver).

## Features (as of 2026-12-08, working on both PCs)

- Follow: when the keyboard leaves, the mouse is sent to the other of channels 1 and 2 (or `--to N`).
- `--side-buttons [1,2]` (opt-in): double-click the mouse's Back or Forward to move keyboard and mouse together. A single click does nothing.
- Windows reads options from `Lockstep.ini` beside the exe, so no shortcut is needed.
- HID++: `0x0005` (name/type), `0x1814` (Change Host), `0x1B04` (take over side buttons, control ids `0x53`/`0x56`), `0x1D4B` (reconnected), receiver `0x41` connection notification.

## Decisions

- Be cautious about accidental switches: weigh every new trigger against false ones.
- The keyboard does not follow the mouse's underside button. The computer likely sees only a disconnect, the same as power-off or a dead battery (not verified), and the button steps 1, 2, 3.
- Side buttons cycle the two PCs only for now. A third PC would use `--side-buttons 1,2,3`; the keyboard's own keys would still send the mouse to "the other of 1 and 2".
- The Windows exe stays silent. A first-run setup window was offered and declined.

## Open ideas (not decided)

- Rarely the mouse does not follow: retry until it has left.
- Wait about 1 s before following, and cancel if the keyboard comes back.
- Test whether the MX Keys S reports which Easy-Switch key was pressed. It advertises analytics events on `0xD1`-`0xD3`; another tool's README says it does not report.
- Side-button switching with a long-idle (sleeping) keyboard is not confirmed tested.

## Operational & Safety Boundaries

- Never run unapproved `sudo`, `udevadm`, or `systemctl` commands on the host; user installs `linux/70-lockstep.rules` and `linux/lockstep.service` explicitly.
- Keep workspace-level memory in `.claude/memory/MEMORY.md` and per-agent memory in `.claude/agent-memory/<agent>/`.
