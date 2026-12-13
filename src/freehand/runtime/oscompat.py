"""What differs between POSIX and Windows: process groups, file locks and the shell commands run in.

Standard library only and Python 3.9-compatible, like the rest of the runtime. On macOS and Linux every function
here does exactly what Freehand did before the Windows port (start_new_session, os.killpg, fcntl.flock, bash -lc).
"""
from __future__ import annotations

import errno
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import IO, Any, Dict, List, Optional, Union

IS_WINDOWS = os.name == "nt"

# Windows process creation flags (subprocess exposes them only on Windows).
CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
CREATE_NO_WINDOW = 0x08000000

try:
    import fcntl  # type: ignore[import-not-found]
except ImportError:        # Windows
    fcntl = None  # type: ignore[assignment]
try:
    import msvcrt  # type: ignore[import-not-found]
except ImportError:        # POSIX
    msvcrt = None  # type: ignore[assignment]

# ---------------------------------------------------------------------------------------------------------------- #
# Process groups
# ---------------------------------------------------------------------------------------------------------------- #


def group_kwargs(console: bool = False) -> Dict[str, Any]:
    """Popen keyword arguments that put the child (and what it starts) in a group of its own, so that the whole
    tree can be stopped at once. POSIX: a new session. Windows: a new process group, without a console window
    unless *console* (a GUI app such as the desktop app has none, and each command would flash one)."""
    if not IS_WINDOWS:
        return {"start_new_session": True}
    return {"creationflags": CREATE_NEW_PROCESS_GROUP | (0 if console else CREATE_NO_WINDOW)}


def detached_kwargs() -> Dict[str, Any]:
    """Popen keyword arguments for a background process that outlives the one that started it.

    On Windows it gets a hidden console of its own rather than none (DETACHED_PROCESS): the console programs it
    starts in turn (git, the shell) then share that hidden console instead of each opening a visible window."""
    if not IS_WINDOWS:
        return {"start_new_session": True}
    return {"creationflags": CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW}


# taskkill runs through the Popen this module saw at import: code (or a test) that wraps subprocess.Popen to start
# its own children must not see, or break, the stop of those same children.
_POPEN = subprocess.Popen


def _taskkill(pid: int, force: bool) -> None:
    args = ["taskkill", "/PID", str(int(pid)), "/T"] + (["/F"] if force else [])
    try:
        with _POPEN(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=CREATE_NO_WINDOW) as proc:
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
    except (OSError, subprocess.SubprocessError):
        pass


def kill_group(pid: int, force: bool = True) -> None:
    """Stop the group a process started with group_kwargs() leads: SIGKILL (or SIGTERM when not *force*) to the
    POSIX process group, `taskkill /T` (with /F when *force*) for the Windows process tree. A group that is
    already gone, or not ours to signal, is not an error."""
    if IS_WINDOWS:
        _taskkill(pid, force)
        if force:   # taskkill can miss a process that is still starting; the leader at least must go
            try:
                os.kill(pid, signal.SIGTERM)   # TerminateProcess on Windows
            except OSError:
                pass
        return
    try:
        os.killpg(pid, signal.SIGKILL if force else signal.SIGTERM)  # type: ignore[attr-defined]
    except (ProcessLookupError, PermissionError):
        pass


def stop_group(proc: "subprocess.Popen[Any]", grace_s: float = 2.0) -> None:
    """Ask the group to end, then force it after *grace_s* seconds, and reap the leader."""
    kill_group(proc.pid, force=False)
    try:
        proc.wait(grace_s)
    except subprocess.TimeoutExpired:
        kill_group(proc.pid, force=True)
    try:
        proc.wait(10)
    except subprocess.TimeoutExpired:
        pass


# ---------------------------------------------------------------------------------------------------------------- #
# File locks: advisory and per open file on POSIX (flock); on Windows a byte-range lock far past the end of the file,
# so the lock never blocks reading or writing the file's contents (Windows byte-range locks are mandatory).
# ---------------------------------------------------------------------------------------------------------------- #

_WIN_LOCK_OFFSET = 0x7FFFFFF0
_WIN_POLL_S = 0.05

FileLike = Union[int, IO[Any]]


def _fd(f: FileLike) -> int:
    return f if isinstance(f, int) else f.fileno()


def _win_lock(fd: int, mode: int) -> None:
    pos = os.lseek(fd, 0, os.SEEK_CUR)
    os.lseek(fd, _WIN_LOCK_OFFSET, os.SEEK_SET)
    try:
        msvcrt.locking(fd, mode, 1)  # type: ignore[union-attr]
    finally:
        os.lseek(fd, pos, os.SEEK_SET)


def lock(f: FileLike, blocking: bool = True, shared: bool = False) -> None:
    """Lock an open file. Raises BlockingIOError when not *blocking* and another holder has it.

    *shared* asks for a shared lock where the platform has one (POSIX); on Windows every lock is exclusive, which
    is what callers that only probe for a holder need anyway."""
    fd = _fd(f)
    if fcntl is not None:
        flags = (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | (0 if blocking else fcntl.LOCK_NB)
        fcntl.flock(fd, flags)
        return
    if msvcrt is None:      # pragma: no cover  (neither POSIX nor Windows)
        return
    while True:
        try:
            _win_lock(fd, msvcrt.LK_NBLCK)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EDEADLK, getattr(errno, "EDEADLOCK", errno.EDEADLK)):
                raise
            if not blocking:
                raise BlockingIOError(errno.EAGAIN, "the file is locked by another process") from None
            time.sleep(_WIN_POLL_S)


def unlock(f: FileLike) -> None:
    fd = _fd(f)
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return
    if msvcrt is None:      # pragma: no cover
        return
    try:
        _win_lock(fd, msvcrt.LK_UNLCK)
    except OSError:
        pass                # not held (closing the handle releases it anyway)


def is_locked(path: Union[str, Path]) -> bool:
    """Whether another open file holds the lock on *path* now (looked at without keeping it)."""
    try:
        fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        return False
    try:
        try:
            lock(fd, blocking=False, shared=True)
        except OSError:
            return True
        unlock(fd)
        return False
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------------------------------------------- #
# The shell commands run in
# ---------------------------------------------------------------------------------------------------------------- #

BASH, POWERSHELL, SH = "bash", "powershell", "sh"
_WSL_LAUNCHERS = ("\\windows\\system32\\bash.exe", "\\windows\\sysnative\\bash.exe", "\\windowsapps\\bash.exe")


def _is_wsl_launcher(path: str) -> bool:
    """C:\\Windows\\System32\\bash.exe runs the command inside WSL, not on Windows: never the shell for a
    Windows workdir."""
    low = os.path.abspath(path).replace("/", "\\").lower()
    return any(low.endswith(tail) for tail in _WSL_LAUNCHERS)


def git_bash_candidates(env: Optional[Dict[str, str]] = None) -> List[str]:
    """Where Git for Windows keeps bash.exe, most specific first."""
    env = dict(os.environ) if env is None else env
    out: List[str] = []
    git = shutil.which("git", path=env.get("PATH"))
    if git:   # ...\Git\cmd\git.exe or ...\Git\bin\git.exe or ...\Git\mingw64\bin\git.exe
        root = Path(git).resolve().parent
        for up in (root.parent, root.parent.parent):
            out.append(str(up / "bin" / "bash.exe"))
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        if env.get(var):
            out.append(str(Path(env[var]) / "Git" / "bin" / "bash.exe"))
    if env.get("LOCALAPPDATA"):
        out.append(str(Path(env["LOCALAPPDATA"]) / "Programs" / "Git" / "bin" / "bash.exe"))
    if env.get("USERPROFILE"):
        out.append(str(Path(env["USERPROFILE"]) / "scoop" / "apps" / "git" / "current" / "bin" / "bash.exe"))
    on_path = shutil.which("bash", path=env.get("PATH"))
    if on_path:
        out.append(on_path)
    seen, unique = set(), []
    for c in out:
        key = os.path.normcase(c)
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


def find_shell(env: Optional[Dict[str, str]] = None) -> tuple:
    """(kind, executable) of the shell commands run in.

    POSIX: bash, else sh. Windows: Git Bash when installed (the model's commands are written for bash), else
    PowerShell 7 (pwsh), else Windows PowerShell. FREEHAND_SHELL overrides: "bash", "powershell", or a full path to
    a bash or PowerShell executable."""
    env = dict(os.environ) if env is None else env
    want = (env.get("FREEHAND_SHELL") or "").strip()
    if want and want.lower() not in (BASH, POWERSHELL, "pwsh"):
        name = Path(want).name.lower()
        kind = POWERSHELL if name.startswith(("pwsh", "powershell")) else BASH
        return kind, want
    if not IS_WINDOWS:
        found = shutil.which("bash", path=env.get("PATH"))
        if found:
            return BASH, found
        return SH, shutil.which("sh", path=env.get("PATH")) or "sh"
    if want.lower() not in (POWERSHELL, "pwsh"):
        for candidate in git_bash_candidates(env):
            if os.path.isfile(candidate) and not _is_wsl_launcher(candidate):
                return BASH, candidate
    for name in ("pwsh", "powershell"):
        found = shutil.which(name, path=env.get("PATH"))
        if found:
            return POWERSHELL, found
    root = env.get("SystemRoot") or "C:\\Windows"
    return POWERSHELL, str(Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")


# PowerShell 5.1 writes in the console's code page; the output is read back as UTF-8.
_PS_PREAMBLE = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; $OutputEncoding = "
                "[System.Text.Encoding]::UTF8; $ProgressPreference = 'SilentlyContinue'; ")


def shell_argv(command: str, shell: Optional[tuple] = None, login: bool = True) -> List[str]:
    """argv that runs *command* in the shell find_shell() picks (or *shell*)."""
    kind, exe = shell or find_shell()
    if kind == POWERSHELL:
        return [exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _PS_PREAMBLE + command]
    return [exe, "-lc" if login else "-c", command]


def shell_description(shell: Optional[tuple] = None) -> str:
    """One line for the model: what runs its commands."""
    kind, exe = shell or find_shell()
    if kind == POWERSHELL:
        return (f"{Path(exe).name} (commands run in PowerShell -Command on Windows; use PowerShell syntax, not bash; "
                "Git Bash was not found)")
    if IS_WINDOWS:
        return ("Git Bash (commands run in bash -lc on native Windows: POSIX syntax and coreutils work, paths look "
                "like /c/Users/...; Windows programs such as python, node, git and .exe/.cmd files run as usual)")
    return f"{Path(os.environ.get('SHELL') or 'sh').name} (commands run in bash -lc)"


def resolve_command(argv: List[str], env: Optional[Dict[str, str]] = None) -> List[str]:
    """On Windows, find argv[0] on PATH the way a shell would (npx is npx.cmd), since CreateProcess only tries
    .exe; elsewhere argv unchanged."""
    if not IS_WINDOWS or not argv:
        return list(argv)
    path = (env or os.environ).get("PATH")
    found = shutil.which(argv[0], path=path)
    return [found, *argv[1:]] if found else list(argv)


def replace(src: Union[str, Path], dst: Union[str, Path], attempts: int = 20) -> None:
    """os.replace, retried briefly on Windows, where it fails while another process has *dst* open (a reader of
    config.json in the web server, an antivirus scan)."""
    for i in range(attempts if IS_WINDOWS else 1):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if not IS_WINDOWS or i == attempts - 1:
                raise
            time.sleep(0.025 * (i + 1))


def ensure_utf8() -> None:
    """Windows consoles default to a legacy code page: write UTF-8 (Windows Terminal and conhost on Windows 10+
    show it), and have Python child processes do the same."""
    if not IS_WINDOWS:
        return
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass
