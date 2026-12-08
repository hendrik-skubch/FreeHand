"""Windows support: the model's commands run in PowerShell 7. The PowerShell side runs on any OS where pwsh is
installed (GitHub's Linux and Windows runners have it); the rest fakes the platform."""
from __future__ import annotations

import json
import shutil
import sys
import threading

import pytest

from fakes import FakeResponses, call, load_runtime, make_session, say, transcript
from freehand import cli, mcp, session
from freehand.runtime import filelock, shellenv
from freehand.runtime.agent import tool_specs

PWSH = shutil.which("pwsh")
needs_pwsh = pytest.mark.skipif(PWSH is None, reason="PowerShell 7 (pwsh) is not installed")


def powershell_agent(tmp_path, monkeypatch, steps, **config):
    srv = FakeResponses(steps)
    h = make_session(tmp_path, srv.url, **config)
    mod = load_runtime(h)
    monkeypatch.setattr(mod._shellenv, "shell_kind", lambda: "powershell")
    return srv, h, mod


def outputs(h):
    return [i["output"] for i in transcript(h) if i.get("type") == "function_call_output"]


def journal_tools(h):
    lines = (h / "log" / "journal.jsonl").read_text().splitlines()
    return [e.get("tool") for e in map(json.loads, lines) if e.get("kind") == "tool_call"]


def test_the_powershell_tool_speaks_powershell_and_bash_stays_as_it_was():
    ps, bash = tool_specs("someone", "powershell")[0], tool_specs("someone")[0]
    assert ps["name"] == "powershell" and bash["name"] == "bash"
    assert "Run a PowerShell 7 command (pwsh -NoProfile) as someone" in ps["description"]
    assert "Start-Process PROGRAM -ArgumentList 'ARGS'" in ps["description"] and "nohup" not in ps["description"]
    assert ps["parameters"]["required"] == ["command", "description"]
    hint = ps["parameters"]["properties"]["description"]["description"]
    assert "Get-ChildItem -Recurse -Filter *.tmp | Remove-Item" in hint and "find . -name" not in hint
    assert "bash -lc" in bash["description"] and "find . -name" in bash["parameters"]["properties"]["description"][
        "description"]


def test_a_powershell_script_keeps_the_commands_line_numbers_and_bash_like_exit_codes():
    script = shellenv.powershell_script("Write-Output é\nexit 3")
    assert script.startswith(b"\xef\xbb\xbf")                  # UTF-8 for any PowerShell that reads it
    lines = script[3:].decode().splitlines()
    assert lines[0].endswith("Write-Output é") and lines[1] == "exit 3"
    assert "if ($?) { exit 0 }" in lines and "exit 1" in lines


def test_without_pwsh_the_model_is_told_how_to_install_it(tmp_path, monkeypatch):
    srv, h, mod = powershell_agent(tmp_path, monkeypatch, [[call("powershell", 1, command="Get-Date")], [say("ok")]])
    monkeypatch.setattr(mod._shellenv, "powershell", lambda: None)
    try:
        agent = mod.Agent(h)
        assert [t["name"] for t in agent.tools] == ["powershell"]
        assert agent.run() == 0
        sent = srv.requests[0]
    finally:
        srv.close()
    assert outputs(h)[0].startswith("powershell: PowerShell 7 (pwsh) is not installed")
    assert "winget install --id Microsoft.PowerShell" in outputs(h)[0]
    assert "Tool: powershell." in sent["instructions"] and "Tool: bash." not in sent["instructions"]
    assert [t["name"] for t in sent["tools"]] == ["powershell"]


def test_on_windows_bash_is_an_unknown_tool(tmp_path, monkeypatch):
    srv, h, mod = powershell_agent(tmp_path, monkeypatch, [[call("bash", 1, command="echo hi")], [say("ok")]])
    try:
        assert mod.Agent(h).run() == 0
    finally:
        srv.close()
    assert outputs(h) == ["unknown tool bash"]


@needs_pwsh
def test_powershell_runs_the_command_and_the_journal_calls_it_bash(tmp_path, monkeypatch):
    cmd = "Set-Content -Path hello.txt -Value 'héllo'\nGet-Content hello.txt\nWrite-Error 'to stderr'"
    srv, h, mod = powershell_agent(tmp_path, monkeypatch, [[call("powershell", 1, command=cmd)], [say("done")]])
    try:
        assert mod.Agent(h).run() == 0
    finally:
        srv.close()
    out = outputs(h)[0]
    assert "héllo" in out and "to stderr" in out and out.endswith("s]") and "[exit 1," in out
    assert (tmp_path / "work" / "hello.txt").read_text(encoding="utf-8-sig").strip() == "héllo"
    assert journal_tools(h) == ["bash"]
    assert (h / "log" / "outputs" / "t001_c1.ps1").exists()


@needs_pwsh
@pytest.mark.parametrize("command,code", [("exit 4", 4), ("Get-Item ./no-such-file", 1), ("Write-Output fine", 0)])
def test_powershell_exit_codes(tmp_path, monkeypatch, command, code):
    srv, h, mod = powershell_agent(tmp_path, monkeypatch, [[call("powershell", 1, command=command)], [say("ok")]])
    try:
        assert mod.Agent(h).run() == 0
    finally:
        srv.close()
    assert f"[exit {code}," in outputs(h)[0]


@needs_pwsh
def test_a_native_commands_own_exit_code_comes_through(tmp_path, monkeypatch):
    native = f"& '{sys.executable}' -c 'import sys; sys.exit(7)'"
    srv, h, mod = powershell_agent(tmp_path, monkeypatch, [[call("powershell", 1, command=native)], [say("ok")]])
    try:
        assert mod.Agent(h).run() == 0
    finally:
        srv.close()
    assert "[exit 7," in outputs(h)[0]


@needs_pwsh
def test_a_powershell_command_past_its_timeout_is_killed(tmp_path, monkeypatch):
    srv, h, mod = powershell_agent(tmp_path, monkeypatch, [
        [call("powershell", 1, command="Start-Sleep 30; 'late'", timeout_s=2)], [say("ok")]])
    try:
        assert mod.Agent(h).run() == 0
    finally:
        srv.close()
    assert "[killed after 2s timeout]" in outputs(h)[0] and "late" not in outputs(h)[0]


@needs_pwsh
def test_the_persons_own_command_runs_in_powershell(tmp_path, monkeypatch):
    from freehand import inputs
    monkeypatch.setattr(shellenv, "shell_kind", lambda: "powershell")
    rc, out = inputs.run_shell("Write-Output ('a' + 'b'); exit 5", tmp_path)
    assert (rc, out.strip()) == (5, "ab")


def test_the_environment_and_mcp_note_name_powershell(tmp_path, monkeypatch):
    monkeypatch.setattr(shellenv, "shell_kind", lambda: "powershell")
    assert "shell: pwsh (commands run in PowerShell 7: pwsh -NoProfile)" in session.environment(tmp_path)
    assert "reached from powershell:" in mcp.note(["x"], "freehand mcp", "powershell")
    assert "reached from bash:" in mcp.note(["x"], "freehand mcp")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setattr(sys, "executable", r"C:\Users\o'neil\py\python.exe")
    assert session.own_command() == r"& 'C:\Users\o''neil\py\python.exe' -m freehand"


def test_windows_without_pwsh_refuses_to_start_with_the_install_command(monkeypatch, capsys):
    monkeypatch.setattr(shellenv, "windows", lambda: True)
    monkeypatch.setattr(shellenv, "powershell", lambda: None)
    assert cli.main(["-p", "hi"]) == 2
    assert "winget install --id Microsoft.PowerShell" in capsys.readouterr().err


def test_file_locks_conflict_like_flock_and_leave_the_file_readable(tmp_path):
    path = tmp_path / "session.lock"
    path.write_text("data")
    with open(path, "a+") as a, open(path, "a+") as b, open(path, "r") as c:
        filelock.lock(a, blocking=False)
        with pytest.raises(BlockingIOError):
            filelock.lock(b, blocking=False)
        with pytest.raises(BlockingIOError):
            filelock.lock(c, exclusive=False, blocking=False)
        assert path.read_text() == "data"                     # the lock is past the end of the file
        filelock.unlock(a)
        filelock.lock(b, exclusive=False, blocking=False)
        filelock.lock(c, exclusive=False, blocking=False)     # shared locks share
        with pytest.raises(BlockingIOError):
            filelock.lock(a, blocking=False)
        filelock.unlock(b)
        filelock.unlock(c)


def test_a_blocking_lock_waits_for_the_holder(tmp_path):
    path = tmp_path / "auth.lock"
    path.touch()
    got = threading.Event()
    with open(path, "a") as a:
        filelock.lock(a)

        def take():
            with open(path, "a") as b:
                filelock.lock(b)
                got.set()
                filelock.unlock(b)
        t = threading.Thread(target=take)
        t.start()
        assert not got.wait(0.3)
        filelock.unlock(a)
        assert got.wait(5)
        t.join()


@needs_pwsh
def test_a_timeout_kills_what_the_command_started_too(tmp_path, monkeypatch):
    late = tmp_path / "work" / "late.txt"
    child = f"import time; time.sleep(4); open(r'{late}', 'w').close()"
    cmd = f"& '{sys.executable}' -c \"{child}\""
    srv, h, mod = powershell_agent(tmp_path, monkeypatch,
                                   [[call("powershell", 1, command=cmd, timeout_s=1)], [say("ok")]])
    try:
        assert mod.Agent(h).run() == 0
    finally:
        srv.close()
    assert "[killed after 1s timeout]" in outputs(h)[0]
    import time
    time.sleep(5)
    assert not late.exists()


@needs_pwsh
def test_headless_cli_run_in_powershell(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(shellenv, "shell_kind", lambda: "powershell")
    work = tmp_path / "proj"
    work.mkdir()
    srv = FakeResponses([[call("powershell", 1, command="(Get-Location).Path; 1 + 1", description="Show folder")],
                         [say("all done")]])
    try:
        session.save_setting("api_base", srv.url)
        monkeypatch.chdir(work)
        assert cli.main(["-p", "hi"]) == 0
    finally:
        srv.close()
    first = srv.requests[0]
    assert [t["name"] for t in first["tools"]] == ["powershell"]
    assert "Tool: powershell." in first["instructions"]
    assert "commands run in PowerShell 7" in first["input"][0]["content"][0]["text"]
    result = next(i for i in srv.requests[1]["input"] if i.get("type") == "function_call_output")["output"]
    assert str(work.resolve()) in result and "\n2\n" in result and "[exit 0," in result
    assert "all done" in capsys.readouterr().out


def test_windows_line_ends_reach_the_model_as_plain_newlines(tmp_path, monkeypatch):
    srv, h, mod = powershell_agent(tmp_path, monkeypatch, [[call("powershell", 1, command="x")], [say("ok")]])
    py = ("import sys; sys.stdout.buffer.write(b'one\\r\\ntwo\\r\\nbar 50%\\rbar 100%\\r\\n')")
    monkeypatch.setattr(mod._shellenv, "shell_argv", lambda cmd, script=None: [sys.executable, "-c", py])
    try:
        assert mod.Agent(h).run() == 0
    finally:
        srv.close()
    assert outputs(h)[0].startswith("one\ntwo\nbar 50%\rbar 100%\n[exit 0,")


def test_on_windows_a_session_moves_to_the_trash_after_its_lock_is_let_go(tmp_path, monkeypatch):
    monkeypatch.setattr(shellenv, "windows", lambda: True)
    d = session.create(tmp_path, interactive=True)
    moved = session.trash(d)
    assert not d.exists() and moved.is_dir()
    e = session.create(tmp_path, interactive=True)

    def held(_):                               # Windows: a turn that started meanwhile keeps a file open in it
        raise PermissionError(32, "being used by another process")
    monkeypatch.setattr(session, "_move_to_trash", held)
    with pytest.raises(RuntimeError, match="working in that session"):
        session.trash(e)


@needs_pwsh
@pytest.mark.skipif(sys.platform != "win32", reason="the description's Start-Process recipe is for Windows")
def test_the_described_detached_job_outlives_its_command(tmp_path, monkeypatch):
    out = tmp_path / "work" / "bg.log"
    job = (f"Start-Process '{sys.executable}' -ArgumentList '-c \"import time; time.sleep(2); print(42)\"' "
           f"-WindowStyle Hidden -RedirectStandardOutput '{out}' -RedirectStandardError '{out}.err'\n'started'")
    srv, h, mod = powershell_agent(tmp_path, monkeypatch, [[call("powershell", 1, command=job)], [say("ok")]])
    try:
        assert mod.Agent(h).run() == 0
    finally:
        srv.close()
    assert "started" in outputs(h)[0] and "[exit 0," in outputs(h)[0]
    import time
    deadline = time.time() + 15
    while time.time() < deadline and not (out.exists() and out.read_text().strip()):
        time.sleep(0.2)
    assert out.read_text().strip() == "42"


def test_waits_come_in_short_slices_so_ctrl_c_gets_through(monkeypatch):
    """Python before 3.15 on Windows delivers Ctrl+C only when a wait ends; no wait may be long."""
    import subprocess

    class Proc:
        args, waits = ["x"], []

        def wait(self, timeout=None):
            self.waits.append(timeout)
            raise subprocess.TimeoutExpired(self.args, timeout)
    proc = Proc()
    with pytest.raises(subprocess.TimeoutExpired):
        shellenv.wait(proc, 0.6)
    assert len(proc.waits) >= 3 and max(proc.waits) <= shellenv.SLICE_S
    done = subprocess.Popen([sys.executable, "-c", "raise SystemExit(3)"])
    assert shellenv.wait(done, 30) == 3


def test_ctrl_c_during_the_browser_sign_in_cancels_it(monkeypatch, capsys):
    from freehand.runtime import auth
    waits, closed = [], []

    class Done:
        def wait(self, timeout=None):
            waits.append(timeout)
            if len(waits) == 3:
                raise KeyboardInterrupt
            return False

    class Callback:
        def __init__(self, state, port):
            self.done, self.redirect_uri = Done(), "http://127.0.0.1:1/cb"

        def close(self):
            closed.append(True)
    monkeypatch.setattr(auth, "_Callback", Callback)
    assert cli.main(["login", "--no-browser"]) == 1
    assert "Sign-in cancelled." in capsys.readouterr().err
    assert closed and max(waits) <= 0.25


def test_an_mcp_reply_is_waited_for_in_short_slices(monkeypatch):
    import queue

    class Inbox:
        timeouts = []

        def get(self, timeout=None):
            self.timeouts.append(timeout)
            raise queue.Empty
    server = mcp.Stdio.__new__(mcp.Stdio)
    server.inbox, server.said = Inbox(), lambda: ""
    with pytest.raises(mcp.McpError, match="no answer from the server in 0.6 seconds"):
        server.receive(0.6)
    assert len(Inbox.timeouts) >= 3 and max(Inbox.timeouts) <= 0.25
