"""User-operated PTYs. They do not send commands or output to the agent."""
from __future__ import annotations

import codecs
import os
import select
import signal
import struct
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any


class PosixTerminal:
    def __init__(self, cwd: Path, owner: str) -> None:
        if os.name != "posix":
            raise ValueError("Integrated terminals currently require macOS or Linux.")
        import fcntl
        import termios
        self.id, self.owner, self.cwd, self.name = uuid.uuid4().hex, owner, str(cwd), ""
        self.lock = threading.Lock()
        self.output, self.offset = "", 0
        self.started = time.time()
        self.fd, slave = os.openpty()
        try:
            os.set_blocking(self.fd, False)
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
            shell = os.environ.get("SHELL") or "/bin/bash"
            env = {**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"}
            command = ([sys.executable, "__terminal__", shell] if getattr(sys, "frozen", False)
                       else [sys.executable, "-m", "freehand.terminal_child", shell])
            self.process = subprocess.Popen(command, cwd=cwd, stdin=slave, stdout=slave, stderr=slave,
                                            start_new_session=True, env=env)
        except BaseException:
            os.close(self.fd)
            raise
        finally:
            os.close(slave)
        threading.Thread(target=self._read, daemon=True, name="freehand-terminal").start()

    def _read(self) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        try:
            while True:
                select.select([self.fd], [], [])
                try:
                    data = os.read(self.fd, 16384)
                except BlockingIOError:
                    continue
                if not data:
                    break
                with self.lock:
                    self.output += decoder.decode(data)
                    cut = max(0, len(self.output) - 1_000_000)
                    self.output = self.output[cut:]
                    self.offset += cut
        except OSError:
            pass
        finally:
            self.process.wait()
            os.close(self.fd)

    def read(self, after: int = 0) -> dict[str, Any]:
        with self.lock:
            return {"id": self.id, "cwd": self.cwd, "owner": self.owner, "started": self.started, "name": self.name,
                    "output": self.output[max(0, after - self.offset):], "reset": after < self.offset,
                    "cursor": self.offset + len(self.output), "exit": self.process.poll()}

    def write(self, text: str) -> None:
        if self.process.poll() is not None:
            raise ValueError("This terminal has exited. Start a new terminal.")
        data = text.encode()
        if len(data) > 65536:
            raise ValueError("Terminal input is limited to 64 KB.")
        deadline = time.monotonic() + 2
        while data:
            if time.monotonic() >= deadline:
                raise ValueError("Terminal input is blocked; only part of the paste may have been accepted.")
            try:
                data = data[os.write(self.fd, data):]
            except BlockingIOError:
                select.select([], [self.fd], [], 0.1)
            except OSError:
                raise ValueError("This terminal has closed.") from None

    def resize(self, rows: int, cols: int) -> None:
        import fcntl
        import termios
        if self.process.poll() is None:
            fcntl.ioctl(self.fd, termios.TIOCSWINSZ,
                        struct.pack("HHHH", max(2, min(rows, 200)), max(10, min(cols, 500)), 0, 0))
            os.killpg(self.process.pid, signal.SIGWINCH)

    def close(self) -> None:
        if self.process.poll() is not None:
            return
        try:
            os.killpg(self.process.pid, signal.SIGHUP)
            self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(timeout=2)
        except ProcessLookupError:
            pass


class _WinProcess:
    """What the rest of Freehand asks of a terminal's process (poll), for a ConPTY process."""

    def __init__(self, pty: Any) -> None:
        self.pty = pty
        self.pid = pty.pid

    def poll(self) -> int | None:
        if self.pty.isalive():
            return None
        status = self.pty.exitstatus
        return int(status) if status is not None else 0


def windows_terminal_shell() -> list[str]:
    """The shell a person's integrated terminal opens on Windows: FREEHAND_TERMINAL_SHELL, else PowerShell 7, else
    Windows PowerShell, else cmd.exe."""
    import shlex
    import shutil
    chosen = os.environ.get("FREEHAND_TERMINAL_SHELL")
    if chosen:
        return shlex.split(chosen, posix=False)
    for name in ("pwsh", "powershell"):
        found = shutil.which(name)
        if found:
            return [found, "-NoLogo"]
    return [os.environ.get("COMSPEC") or "cmd.exe"]


class WinTerminal:
    """A user-operated terminal on Windows, through ConPTY (the pywinpty package)."""

    def __init__(self, cwd: Path, owner: str) -> None:
        try:
            from winpty import PtyProcess  # type: ignore[import-not-found]
        except ImportError:
            raise ValueError("Integrated terminals on Windows need the pywinpty package: "
                             "pip install pywinpty") from None
        self.id, self.owner, self.cwd, self.name = uuid.uuid4().hex, owner, str(cwd), ""
        self.lock = threading.Lock()
        self.output, self.offset = "", 0
        self.started = time.time()
        env = {**os.environ, "TERM": "xterm-256color", "COLORTERM": "truecolor"}
        try:
            self.pty = PtyProcess.spawn(windows_terminal_shell(), cwd=str(cwd), env=env, dimensions=(30, 100))
        except Exception as exc:  # noqa: BLE001  (pywinpty raises its own error types)
            raise ValueError(f"Could not start a terminal: {exc}") from None
        self.process = _WinProcess(self.pty)
        threading.Thread(target=self._read, daemon=True, name="freehand-terminal").start()

    def _read(self) -> None:
        try:
            while True:
                try:
                    data = self.pty.read(16384)
                except EOFError:
                    break
                if not data:
                    if not self.pty.isalive():
                        break
                    time.sleep(0.01)
                    continue
                with self.lock:
                    self.output += data
                    cut = max(0, len(self.output) - 1_000_000)
                    self.output = self.output[cut:]
                    self.offset += cut
        except Exception:  # noqa: BLE001
            pass

    def read(self, after: int = 0) -> dict[str, Any]:
        with self.lock:
            return {"id": self.id, "cwd": self.cwd, "owner": self.owner, "started": self.started, "name": self.name,
                    "output": self.output[max(0, after - self.offset):], "reset": after < self.offset,
                    "cursor": self.offset + len(self.output), "exit": self.process.poll()}

    def write(self, text: str) -> None:
        if self.process.poll() is not None:
            raise ValueError("This terminal has exited. Start a new terminal.")
        if len(text.encode()) > 65536:
            raise ValueError("Terminal input is limited to 64 KB.")
        try:
            self.pty.write(text)
        except Exception:  # noqa: BLE001
            raise ValueError("This terminal has closed.") from None

    def resize(self, rows: int, cols: int) -> None:
        if self.process.poll() is None:
            self.pty.setwinsize(max(2, min(rows, 200)), max(10, min(cols, 500)))

    def close(self) -> None:
        if self.process.poll() is not None:
            return
        from freehand.runtime import oscompat
        oscompat.kill_group(self.pty.pid, force=True)
        try:
            self.pty.terminate(force=True)
        except Exception:  # noqa: BLE001
            pass


Terminal: Any = WinTerminal if os.name == "nt" else PosixTerminal
