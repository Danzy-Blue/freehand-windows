"""The platform layer of the Windows port: process groups, file locks and the shell, on POSIX and on Windows.

Tests marked windows_only run on the Windows CI job; the rest run everywhere, and the Windows decisions that can be
made without Windows (which shell, which argv) are checked on any OS by pretending to be Windows."""
from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from freehand.runtime import oscompat

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows behaviour")
posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX behaviour")


def alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.OpenProcess(0x1000, False, pid)   # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return code.value == 259                             # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:   # a zombie no init has reaped yet (containers) is gone for every purpose here
        return Path(f"/proc/{pid}/stat").read_text().split(") ", 1)[1][0] != "Z"
    except (OSError, IndexError):
        return True


def wait_gone(pid: int, seconds: float = 10) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return False


# --------------------------------------------------------------------------------------------------------------- #
# process groups

def test_group_kwargs_match_the_platform():
    kw = oscompat.group_kwargs()
    if os.name == "nt":
        assert kw["creationflags"] & oscompat.CREATE_NEW_PROCESS_GROUP
        assert kw["creationflags"] & oscompat.CREATE_NO_WINDOW
        assert not oscompat.group_kwargs(console=True)["creationflags"] & oscompat.CREATE_NO_WINDOW
    else:
        assert kw == {"start_new_session": True} == oscompat.detached_kwargs()


def test_kill_group_stops_the_whole_tree(tmp_path):
    """What the bash tool's timeout and Esc rely on: a grandchild the command started goes too."""
    pidfile = tmp_path / "grandchild.pid"
    script = tmp_path / "parent.py"
    script.write_text(textwrap.dedent(f"""
        import subprocess, sys, time
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open({str(pidfile)!r}, "w").write(str(child.pid))
        time.sleep(60)
    """), encoding="utf-8")
    proc = subprocess.Popen([sys.executable, str(script)], **oscompat.group_kwargs())
    end = time.monotonic() + 20
    while not (pidfile.exists() and pidfile.read_text()) and time.monotonic() < end:
        time.sleep(0.05)
    grandchild = int(pidfile.read_text())
    assert alive(grandchild)
    oscompat.kill_group(proc.pid)
    proc.wait(10)
    assert wait_gone(grandchild), "the grandchild outlived its group"


def test_kill_group_of_a_finished_process_is_not_an_error():
    proc = subprocess.Popen([sys.executable, "-c", "pass"], **oscompat.group_kwargs())
    proc.wait(10)
    oscompat.kill_group(proc.pid)
    oscompat.kill_group(proc.pid, force=False)


def test_stop_group_asks_then_forces():
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], **oscompat.group_kwargs())
    started = time.monotonic()
    oscompat.stop_group(proc, grace_s=1)
    assert proc.poll() is not None and time.monotonic() - started < 15


# --------------------------------------------------------------------------------------------------------------- #
# file locks

HOLD = """
import sys, time
sys.path.insert(0, {src!r})
from freehand.runtime import oscompat
f = open({path!r}, "a+")
oscompat.lock(f)
print("held", flush=True)
sys.stdin.readline()
oscompat.unlock(f)
print("released", flush=True)
time.sleep(0.2)
"""


def holder(path: Path) -> subprocess.Popen:
    src = str(Path(oscompat.__file__).resolve().parents[2])
    proc = subprocess.Popen([sys.executable, "-c", HOLD.format(src=src, path=str(path))], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True)
    assert proc.stdout.readline().strip() == "held"
    return proc


def test_lock_excludes_another_process_and_is_released(tmp_path):
    path = tmp_path / "session.lock"
    other = holder(path)
    try:
        assert oscompat.is_locked(path)
        with open(path, "a+") as f:
            with pytest.raises(BlockingIOError):
                oscompat.lock(f, blocking=False)
        other.stdin.write("\n")
        other.stdin.flush()
        assert other.stdout.readline().strip() == "released"
        assert not oscompat.is_locked(path)
        with open(path, "a+") as f:
            oscompat.lock(f, blocking=False)
            oscompat.unlock(f)
    finally:
        other.kill()
        other.wait()


def test_a_held_lock_does_not_block_reading_or_writing_the_file(tmp_path):
    """Windows byte-range locks are mandatory: the lock sits past the end, so the contents stay usable."""
    path = tmp_path / "auth.lock"
    path.write_text("data\n", encoding="utf-8")
    other = holder(path)
    try:
        assert path.read_text(encoding="utf-8") == "data\n"
        with open(path, "a", encoding="utf-8") as f:
            f.write("more\n")
        assert path.read_text(encoding="utf-8") == "data\nmore\n"
    finally:
        other.kill()
        other.wait()


def test_blocking_lock_waits_for_the_holder(tmp_path):
    path = tmp_path / "config.lock"
    other = holder(path)
    try:
        def release() -> None:
            time.sleep(0.5)
            other.stdin.write("\n")
            other.stdin.flush()
        import threading
        threading.Thread(target=release, daemon=True).start()
        started = time.monotonic()
        with open(path, "a+") as f:
            oscompat.lock(f)
            oscompat.unlock(f)
        assert time.monotonic() - started >= 0.3
    finally:
        other.kill()
        other.wait()


def test_is_locked_on_a_missing_file_is_false(tmp_path):
    assert oscompat.is_locked(tmp_path / "nothing.lock") is False


def test_lock_keeps_the_file_position(tmp_path):
    path = tmp_path / "x.lock"
    path.write_text("abcdef", encoding="utf-8")
    with open(path, "r+", encoding="utf-8") as f:
        f.read(3)
        oscompat.lock(f)
        assert f.read() == "def"
        oscompat.unlock(f)


def test_replace_moves_the_file(tmp_path):
    src, dst = tmp_path / "a.tmp", tmp_path / "a.json"
    src.write_text("{}", encoding="utf-8")
    oscompat.replace(src, dst)
    assert dst.read_text(encoding="utf-8") == "{}" and not src.exists()


# --------------------------------------------------------------------------------------------------------------- #
# the shell

@posix_only
def test_posix_shell_is_bash_login_as_before():
    kind, exe = oscompat.find_shell()
    assert kind == oscompat.BASH and Path(exe).name == "bash"
    assert oscompat.shell_argv("echo hi") == [exe, "-lc", "echo hi"]
    assert "commands run in bash -lc" in oscompat.shell_description()


def test_freehand_shell_names_a_shell_outright(tmp_path):
    env = {"FREEHAND_SHELL": str(tmp_path / "pwsh.exe"), "PATH": ""}
    assert oscompat.find_shell(env) == (oscompat.POWERSHELL, str(tmp_path / "pwsh.exe"))
    env = {"FREEHAND_SHELL": "/opt/bash/bin/bash", "PATH": ""}
    assert oscompat.find_shell(env) == (oscompat.BASH, "/opt/bash/bin/bash")


def test_powershell_argv_reads_back_as_utf8():
    argv = oscompat.shell_argv("Get-ChildItem", shell=(oscompat.POWERSHELL, "pwsh.exe"))
    assert argv[:5] == ["pwsh.exe", "-NoLogo", "-NoProfile", "-NonInteractive", "-Command"]
    assert argv[5].endswith("Get-ChildItem") and "UTF8" in argv[5]
    assert "PowerShell" in oscompat.shell_description((oscompat.POWERSHELL, "pwsh.exe"))


def _fake_windows(monkeypatch, tmp_path, *, git_bash: bool, wsl_bash: bool, pwsh: bool) -> dict:
    """A Windows layout under tmp_path: Program Files\\Git, System32\\bash.exe (WSL's), PowerShell 7."""
    monkeypatch.setattr(oscompat, "IS_WINDOWS", True)
    pf = tmp_path / "Program Files"
    bindir = tmp_path / "bin"
    bindir.mkdir()
    if git_bash:
        (pf / "Git" / "bin").mkdir(parents=True)
        (pf / "Git" / "bin" / "bash.exe").write_text("")
    found: dict[str, str] = {}
    if wsl_bash:
        sysdir = tmp_path / "Windows" / "System32"
        sysdir.mkdir(parents=True)
        (sysdir / "bash.exe").write_text("")
        found["bash"] = str(sysdir / "bash.exe")
    if pwsh:
        found["pwsh"] = str(bindir / "pwsh.exe")
    monkeypatch.setattr(oscompat.shutil, "which", lambda name, path=None: found.get(name))
    return {"ProgramFiles": str(pf), "PATH": str(bindir), "SystemRoot": str(tmp_path / "Windows")}


def test_windows_prefers_git_bash(monkeypatch, tmp_path):
    env = _fake_windows(monkeypatch, tmp_path, git_bash=True, wsl_bash=True, pwsh=True)
    kind, exe = oscompat.find_shell(env)
    assert kind == oscompat.BASH and exe == str(tmp_path / "Program Files" / "Git" / "bin" / "bash.exe")
    assert "Git Bash" in oscompat.shell_description((kind, exe))


def test_windows_never_runs_commands_in_wsl_bash(monkeypatch, tmp_path):
    env = _fake_windows(monkeypatch, tmp_path, git_bash=False, wsl_bash=True, pwsh=True)
    assert oscompat.find_shell(env) == (oscompat.POWERSHELL, str(tmp_path / "bin" / "pwsh.exe"))


def test_windows_falls_back_to_windows_powershell(monkeypatch, tmp_path):
    env = _fake_windows(monkeypatch, tmp_path, git_bash=False, wsl_bash=False, pwsh=False)
    kind, exe = oscompat.find_shell(env)
    assert kind == oscompat.POWERSHELL and exe.endswith("powershell.exe")


def test_windows_can_be_told_to_use_powershell(monkeypatch, tmp_path):
    env = _fake_windows(monkeypatch, tmp_path, git_bash=True, wsl_bash=False, pwsh=True)
    env["FREEHAND_SHELL"] = "powershell"
    assert oscompat.find_shell(env)[0] == oscompat.POWERSHELL


def test_windows_resolves_cmd_shims(monkeypatch):
    monkeypatch.setattr(oscompat, "IS_WINDOWS", True)
    monkeypatch.setattr(oscompat.shutil, "which", lambda name, path=None: {"npx": r"C:\node\npx.cmd"}.get(name))
    assert oscompat.resolve_command(["npx", "-y", "server"]) == [r"C:\node\npx.cmd", "-y", "server"]
    assert oscompat.resolve_command(["missing", "x"]) == ["missing", "x"]


@posix_only
def test_posix_commands_are_not_rewritten():
    assert oscompat.resolve_command(["npx", "-y"]) == ["npx", "-y"]


def test_the_shell_runs_a_command(tmp_path):
    out = subprocess.run(oscompat.shell_argv("echo freehand-ok"), cwd=tmp_path, capture_output=True, timeout=60,
                         **oscompat.group_kwargs())
    assert out.returncode == 0 and b"freehand-ok" in out.stdout


# --------------------------------------------------------------------------------------------------------------- #
# Windows only (the Windows CI job)

@windows_only
def test_windows_finds_git_bash_on_the_runner():
    kind, exe = oscompat.find_shell()
    assert kind == oscompat.BASH and not oscompat._is_wsl_launcher(exe), exe


@windows_only
def test_windows_powershell_tool_round_trips_unicode(tmp_path):
    kind_exe = (oscompat.POWERSHELL, oscompat.shutil.which("pwsh") or oscompat.shutil.which("powershell"))
    out = subprocess.run(oscompat.shell_argv("Write-Output 'caf\u00e9 \u2713'", shell=kind_exe), cwd=tmp_path,
                         capture_output=True, timeout=60)
    assert out.returncode == 0 and "caf\u00e9 \u2713" in out.stdout.decode("utf-8")


@windows_only
def test_windows_integrated_terminal_echoes(tmp_path):
    from freehand.terminals import Terminal
    term = Terminal(tmp_path, "test")
    try:
        term.write("echo freehand-term\r\n")
        end = time.monotonic() + 30
        while "freehand-term" not in term.read()["output"].split("echo", 1)[-1] and time.monotonic() < end:
            time.sleep(0.1)
        assert "freehand-term" in term.read()["output"]
        term.resize(40, 120)
    finally:
        term.close()
    end = time.monotonic() + 10
    while term.read()["exit"] is None and time.monotonic() < end:
        time.sleep(0.1)
    assert term.read()["exit"] is not None


@windows_only
def test_windows_cli_starts():
    out = subprocess.run([sys.executable, "-m", "freehand", "--version"], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0 and "freehand" in out.stdout
