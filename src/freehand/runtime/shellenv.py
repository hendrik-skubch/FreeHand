"""The shell commands run in and the environment they get (`shell_environment_policy`). Standard library only.

Freehand does not sandbox commands, so this is not a security boundary; it keeps API keys and tokens out of commands
for people who ask for that, so the model does not see them in a command's output by accident.

On Windows the model's commands run in PowerShell 7 (pwsh), everywhere else in bash.
"""
from __future__ import annotations

import fnmatch
import os
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

CORE_ENV = {"HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "PATH", "SHELL", "TERM", "TMPDIR", "USER", "TZ",
            "FREEHAND_HOME", "FREEHAND_SESSION"}
DEFAULT_ENV_EXCLUDES = ("*KEY*", "*SECRET*", "*TOKEN*")


def filter_env(env: dict[str, str], env_policy: dict[str, Any] | None = None) -> dict[str, str]:
    """Subprocess environment filtering according to `shell_environment_policy`.

    Defaults to inherit="all" with ignore_default_excludes=True so user workflows keep working out of the box;
    setting ignore_default_excludes=False drops variables matching *KEY*, *SECRET*, *TOKEN* (case-insensitive).
    """
    if not isinstance(env_policy, dict) or not env_policy:
        return dict(env)
    inherit = str(env_policy.get("inherit") or "all").lower()
    if inherit == "none":
        out: dict[str, str] = {}
    elif inherit == "core":
        out = {k: v for k, v in env.items() if k in CORE_ENV}
    else:
        out = dict(env)
    ignore_defaults = env_policy.get("ignore_default_excludes", True)
    excludes = list(DEFAULT_ENV_EXCLUDES) if ignore_defaults is False else []
    excludes += [str(p) for p in (env_policy.get("exclude") or []) if isinstance(p, str)]
    if excludes:
        pats = [p.upper() for p in excludes]
        out = {k: v for k, v in out.items() if not any(fnmatch.fnmatchcase(k.upper(), p) for p in pats)}
    only = [str(p).upper() for p in (env_policy.get("include_only") or []) if isinstance(p, str)]
    if only:
        out = {k: v for k, v in out.items() if any(fnmatch.fnmatchcase(k.upper(), p) for p in only)}
    for k, v in (env_policy.get("set") or {}).items():
        if isinstance(k, str) and v is not None:
            out[k] = str(v)
    return out


def windows() -> bool:
    return os.name == "nt"


def shell_kind() -> str:
    """The tool the model is given: "powershell" on Windows, "bash" elsewhere."""
    return "powershell" if windows() else "bash"


PWSH_MISSING = ("PowerShell 7 (pwsh) is not installed or not on PATH; Freehand runs commands with it on Windows. "
                "Install it with: winget install --id Microsoft.PowerShell --source winget")


def powershell() -> str | None:
    """PowerShell 7, the only one supported: Windows PowerShell 5.1 lacks &&, ||, UTF-8 by default and much else."""
    return shutil.which("pwsh")


POWERSHELL_FLAGS = ["-NoLogo", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass"]
# Around the command: UTF-8 output (a console's OEM code page would write native output in another encoding), and an
# exit code like bash's: the failing native command's own code, 1 for a failed cmdlet, 0 otherwise (PowerShell's
# -Command gives 1 for any native failure, and -File 0 for a script that ran to its end). The head shares the
# command's first line, so the line numbers in PowerShell's error messages are those of the command.
PS_HEAD = ("try { [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false) } catch {}; "
           "$OutputEncoding = [Text.UTF8Encoding]::new($false); $global:LASTEXITCODE = 0; ")
PS_TAIL = "\nif ($?) { exit 0 }\nif ($global:LASTEXITCODE) { exit $global:LASTEXITCODE }\nexit 1\n"


def powershell_script(command: str) -> bytes:
    """The .ps1 a command runs as. A file, not -Command: no command-line quoting to get wrong, no 32K limit. The BOM
    keeps it UTF-8 for a pwsh that a policy or an alias swaps for Windows PowerShell."""
    return b"\xef\xbb\xbf" + (PS_HEAD + command + PS_TAIL).encode("utf-8")


def shell_argv(command: str, script: Path | None = None) -> list[str]:
    """How to run a command. On Windows the model's command is written to *script* (a .ps1) first; without one (the
    person's own short `!command`) it goes on the command line."""
    if shell_kind() != "powershell":
        return [shutil.which("bash") or shutil.which("sh") or "bash", "-lc", command]
    exe = powershell()
    if exe is None:
        raise FileNotFoundError(PWSH_MISSING)
    if script is None:
        return [exe, *POWERSHELL_FLAGS, "-Command", PS_HEAD + command + PS_TAIL]
    script.write_bytes(powershell_script(command))
    return [exe, *POWERSHELL_FLAGS, "-File", str(script)]


def group_kwargs() -> dict[str, Any]:
    """Popen arguments that put a command in a group of its own, so kill_tree() reaches what it started and the
    person's Ctrl-C does not reach it. On Windows it also gets a console without a window, so a run from the desktop
    app or a pythonw does not flash one open for every command."""
    if windows():
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x8000000)}
    return {"start_new_session": True}


def kill_tree(proc: Any) -> None:
    """Kill a command started with group_kwargs() and everything it started. Never raises."""
    if windows():
        try:
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x8000000))
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            proc.kill()                           # taskkill missing or refused: at least the shell itself
        except OSError:
            pass
        return
    try:
        os.killpg(proc.pid, getattr(signal, "SIGKILL", 9))
    except OSError:
        pass


# Python before 3.15 on Windows cannot interrupt one long wait (a process, a lock, a queue) with Ctrl+C: the
# KeyboardInterrupt comes when the wait ends. Short waits in a loop let it through.
SLICE_S = 0.25


def wait(proc: Any, timeout: float) -> int:
    """proc.wait(timeout) that Ctrl+C interrupts on every OS; raises subprocess.TimeoutExpired."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            return proc.wait(timeout=max(0.0, min(SLICE_S, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(proc.args, timeout) from None
