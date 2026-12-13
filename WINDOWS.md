# Freehand for Windows (unofficial port)

This is an **unofficial native Windows port** of [microsoft/FreeHand](https://github.com/microsoft/FreeHand).
It is not made, reviewed or supported by Microsoft. Upstream says native Windows support is "coming soon"; when it
ships, prefer it. The code stays under upstream's MIT [LICENSE](LICENSE), and
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) applies unchanged.

> [!WARNING]
> **Freehand has no sandbox.** Every command the model runs executes with your full Windows user permissions:
> it can read, change and delete anything your account can, and reach the network. Run it only in folders and on
> machines where you accept that, and review what it is about to do. The Windows port changes nothing here.

## Install

**Desktop app.** Download `Freehand-Setup-<version>-x64.exe` from this repository's Actions run (artifact
`freehand-windows-installer`) or Releases, and run it. It installs per user (no administrator rights) under
`%LOCALAPPDATA%\Programs\Freehand`, with the CLI bundled at `resources\freehand\freehand.exe`. The installer is not
code-signed, so SmartScreen shows "Windows protected your PC": choose *More info*, then *Run anyway*.

**CLI from source** (PowerShell, with [uv](https://docs.astral.sh/uv/)):

```powershell
git clone <this repository> freehand-windows
cd freehand-windows
uv tool install --python 3.12 .
freehand doctor
```

Requirements: Windows 10 1809 or later (ConPTY), x64. **Git for Windows is strongly recommended**: the model writes
bash, and Git Bash is what runs it. Without Git Bash, commands run in PowerShell and the model is told so.

## What differs from macOS and Linux

| Area | macOS / Linux (upstream) | Windows port |
| --- | --- | --- |
| The model's command tool | `bash -lc` | Git Bash `bash -lc` when installed, else PowerShell 7 (`pwsh`), else Windows PowerShell. `FREEHAND_SHELL` picks one (`bash`, `powershell`, or a path). WSL's `System32\bash.exe` is never used. |
| Stopping a command (timeout, Esc) | `killpg` on its session | Own process group, whole tree ended with `taskkill /T /F` |
| Session / settings / auth locks | `fcntl.flock` | `msvcrt.locking` on a byte past the end of the file (contents stay readable) |
| Background web server | new session | new process group, hidden console (no window flashes) |
| Integrated terminal (web/desktop) | PTY, `$SHELL` | ConPTY via `pywinpty`; PowerShell, or `FREEHAND_TERMINAL_SHELL` |
| Clipboard images | osascript / wl-paste / xclip | PowerShell `System.Windows.Forms.Clipboard` |
| MCP servers | as configured | `npx` and other `.cmd` shims are found on PATH |
| Persistent MCP servers, ACP-supplied MCP servers | Unix domain sockets | not available yet (Python on Windows has no `AF_UNIX`): persistent servers run per session; ACP clients must not pass `mcpServers` |
| File permissions on `~/.freehand` | `chmod 700/600` | private through your user profile's ACLs |
| Desktop updates | from upstream releases | off: install a newer setup `.exe` |

All Windows-specific behaviour lives in [`src/freehand/runtime/oscompat.py`](src/freehand/runtime/oscompat.py).
On macOS and Linux every function there does exactly what upstream did, and upstream's test suite still passes.

## Build it yourself (on Windows)

```powershell
uv sync --python 3.12
cd desktop
npm ci
npm run dist:win     # PyInstaller CLI bundle, then the NSIS installer in desktop\dist
```

`npm run bundle:cli:win` builds only the CLI bundle (`desktop\runtime\freehand\freehand.exe`).

## Continuous integration

[`.github/workflows/windows.yml`](.github/workflows/windows.yml) runs on `windows-latest`: the platform-layer
tests, the bash tool end to end through Git Bash, the CLI, a PyInstaller bundle, the NSIS installer, a silent install
and a start of the installed CLI, and uploads the installer and CLI as artifacts. Upstream's Linux/macOS matrix
(`ci.yml`) runs only when started by hand or on a pull request, to save Actions minutes.

## Known gaps

- Many upstream tests drive POSIX terminals directly; the Windows job runs the full suite for information only.
- ACP-supplied MCP servers and persistent MCP daemons need a Windows transport (named pipes).
- The installer is unsigned and does not update itself.
