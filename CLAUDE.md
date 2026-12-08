# Lockstep

Cross-platform utility (Linux Python daemon + Windows .NET executable) that switches a Logitech mouse over HID++ when the paired keyboard switches host channels via Easy-Switch. Optionally, Ctrl+click (or a double-click) on a mouse side button switches both. Also called "the keyboard and mouse switching app".

Current features, decisions and open ideas:

@.claude/memory/MEMORY.md

## Architecture & Parity Rules

- Maintain protocol and behavior parity between `linux/lockstep.py` (Python 3.8+, zero external packages) and `windows/*.cs` (.NET Framework 4.8).
- Key HID++ details: feature `0x0005` (device name and type), `0x1814` (Change Host), `0x1B04` (side buttons), `0x1D4B` (reconnected), and receiver `0x41` connection notifications.
- Windows build (`Lockstep.exe`) must remain silent (no window/tray icon, no network access, writes no files unless `--debug`, no keyboard hook, single instance). It reads the optional `Lockstep.ini` beside it.

## Safety & Verification

- **System service / udev safety**: Do not make unapproved host modifications with `sudo`, `udevadm`, `systemctl`, or `/etc/udev/rules.d/` edits; ask the user before altering host udev rules or systemd units.
- Run tests against the simulated receiver:
  - `python3 -m unittest discover tests`
- Read-only device inspection:
  - `python3 linux/lockstep.py list`

## Shared Extension Teams & Memory Boundaries

- Shared extension teams (Project Delivery, Marketing, Research) must defer to this `CLAUDE.md` and keep protocol/device notes scoped to Lockstep.
- **Memory paths**:
  - Workspace-level memory: `.claude/memory/MEMORY.md`
  - Per-agent memory (`memory: project`): `.claude/agent-memory/<agent>/`
