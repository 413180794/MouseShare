"""Receiver authorization, native launch contracts and ownership transitions."""
import json
import logging
import os
import struct
import subprocess
import sys
import threading
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mouseshare import remote_actions as actions, windows_shell
from mouseshare.config import Settings
from mouseshare.diagnostics import diagnostics
from mouseshare.input.base import MARKER, NullBackend
from mouseshare.input.keymap import MENU_MASK_VKS
from mouseshare.macro_engine import MacroEngine
from mouseshare.protocol import valid_input

PEER = "a" * 64
FLOW = "b" * 32
F9 = 66


def rule(**overrides):
    return {**dict(id="bookmark", peer_id=PEER, enabled=True, trigger=dict(kind="key", hid=F9),
                   action_type="open_url", target="https://example.org/"), **overrides}


@pytest.mark.parametrize("target", [
    "https://example.org/", "http://localhost:80", "https://[::1]:8443/path",
    "https://例子.测试/链接?q=one%20two&lang=en",
    "https://example.com/#tab=1&id=2",
])
def test_bookmark(target):
    assert actions.valid_target("open_url", target)


@pytest.mark.parametrize("target", [
    None, {}, "", "example.org", "javascript:alert(1)", "file:///tmp/private", "ms-msdt:test",
    r"\\host\share", "https://", "http:///test", "https://:90", "https://[bad", "http://ex:99999",
    "\thttps://ok.test", "https://x.test/\n", "http://x.test/\0", "https://x.test/ a",
    "https://x.test/\x7f", "https://x.test/\u202e", "http://user@host", "http://a..b", "https://-bad.test",
    "https://x.test/|cmd", 'https://x.test/"', "https://x.test/&&run", "https://x.test/;run",
    "https://x.test/%xx", r"https://host\share", "https://x.test/$(run)",
    "http://x.test/%0d%0A", "http://x.test/&run", "http://a[::1]/",
])
def test_reject_bad_url(target):
    assert not actions.valid_target("open_url", target)


@pytest.mark.parametrize("target", [
    "", "./tool", r"C:relative.exe", r"\\host\tool.exe", "//host/tool.exe", "https://example.org/",
    "file:///usr/bin/tool", "/bin/sh", "/usr/bin/env", "/bin/bash", "tool.exe --user", "/bin/ls;exit",
])
def test_reject_bad_program(target):
    assert not actions.valid_target("launch_app", target)


def test_program_validation(tmp_path):
    path = tmp_path / ("Example App.exe" if os.name == "nt" else "Example App")
    assert not actions.valid_target("launch_app", str(path))
    path.write_bytes(b"binary")
    if os.name != "nt":
        path.chmod(0o600)
        assert not actions.valid_target("launch_app", str(path))
        path.chmod(0o700)
    assert actions.valid_target("launch_app", str(path))
    for suffix in (" -c run", " && run", " | run", "\0", '"'):
        assert not actions.valid_target("launch_app", str(path) + suffix)
    for filename in ("bad.cmd", "bad.bat", "bad.ps1", "bad.py", "powershell.exe", "cmd.exe",
                     "py.exe", "pyw.exe", "py", "pyw", "perl5.36", "perl5.40.exe"):
        other = tmp_path / filename
        other.write_bytes(b"binary")
        other.chmod(0o700)
        assert not actions.valid_target("launch_app", str(other))
    if os.name != "nt":
        path.write_bytes(b"#!/bin/sh\nexit 0")
        assert not actions.valid_target("launch_app", str(path))
        alias = tmp_path / "alias"
        alias.symlink_to("/bin/sh")
        assert not actions.valid_target("launch_app", str(alias))


@pytest.mark.skipif(os.name == "nt", reason="POSIX bundle path")
def test_mac_bundle(tmp_path, monkeypatch):
    app = tmp_path / "Example.app"
    (app / "Contents").mkdir(parents=True)
    monkeypatch.setattr(actions, "sys", SimpleNamespace(platform="darwin"))
    assert not actions.valid_target("launch_app", str(app))
    (app / "Contents/Info.plist").touch()
    assert actions.valid_target("launch_app", str(app))
    normalized = actions.normalize_rule(rule(action_type="launch_app", target=f"{app}/"))
    assert normalized["target"] == str(app.resolve())


def shortcut_bytes(target=r"C:\Program Files\App.exe", flags=0, *, wide=False):
    clsid = bytes.fromhex("0114020000000000c000000000000046")
    header = struct.pack("<I16sI", 76, clsid, flags | 0x83) + bytes(52)
    id_list = struct.pack("<HH", 2, 0)
    volume = struct.pack("<IIII", 17, 3, 42, 16) + b"\0"
    base = target.encode("ascii", "replace") + b"\0"
    paths = base + b"\0"
    header_size = 36 if wide else 28
    offset = header_size + len(volume)
    extra = b""
    if wide:
        unicode = (target + "\0").encode("utf-16-le")
        extra = struct.pack("<II", offset + len(paths), offset + len(paths) + len(unicode))
        paths += unicode + b"\0\0"
    info = struct.pack("<7I", offset + len(paths), header_size, 1, header_size, offset, 0, offset + len(base))
    # StringData following LinkInfo must never supply a target or working directory.
    fields = [(0x04, "Desktop App"), (0x08, r"..\Other.exe"), (0x10, r"C:\Other"),
              (0x40, r"C:\Icons\Other.ico")]
    strings = b"".join(struct.pack("<H", len(text)) + text.encode("utf-16-le")
                       for bit, text in fields if flags & bit)
    return header + id_list + info + extra + volume + paths + strings + bytes(4)


@pytest.mark.parametrize("flags", [
    0x20, 0x100, 0x200, 0x400, 0x800, 0x1000, 0x2000, 0x4000, 0x8000, 0x10000, 0x20000,
    0x800000, 0x02000000, 0x04000000, 0x08000000, 0x10000000, 0x20000000, 0x40000000, 0x80000000,
])
def test_shortcut_rejects_unsafe_flags(tmp_path, flags):
    path = tmp_path / "Test.lnk"
    path.write_bytes(shortcut_bytes(flags=flags))
    assert actions._shortcut_target(path) == ""


def test_shortcut_still_requires_link_info(tmp_path):
    path = tmp_path / "Desktop.lnk"
    data = bytearray(shortcut_bytes(flags=0x08 | 0x10 | 0x40 | 0x80000))
    data[20] &= ~0x02
    path.write_bytes(data)
    assert actions._shortcut_target(path) == ""


@pytest.mark.parametrize("offset", [0, 4, 19, 76, 80, 84, 88, 92, 96, 100, 104, 108, 112])
def test_shortcut_rejects_bad_header_clsid_and_offsets(tmp_path, offset):
    path = tmp_path / "Test.lnk"
    data = bytearray(shortcut_bytes())
    data[offset] = 0xff
    path.write_bytes(data)
    assert actions._shortcut_target(path) == ""


def test_shortcut_unicode_and_truncation(tmp_path):
    path = tmp_path / "Test.lnk"
    target = r"C:\测试\App.exe"
    data = shortcut_bytes(target, wide=True)
    path.write_bytes(data)
    assert actions._shortcut_target(path) == target
    for size in (0, 75, 76, 80, 108, len(data) - 5):
        path.write_bytes(data[:size])
        assert actions._shortcut_target(path) == ""


@pytest.fixture
def windows_files(monkeypatch, tmp_path):
    shortcut = tmp_path / "Demo.lnk"

    class WindowsFile(PureWindowsPath):
        def resolve(self, strict):
            return self

        def is_file(self):
            return self.name != "missing.exe"

        def open(self, mode):
            assert self.name == "Demo.lnk"
            return shortcut.open(mode)

    kernel = SimpleNamespace(GetDriveTypeW=lambda root: 3 if root == "C:\\" else 4)
    monkeypatch.setattr(actions.ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    monkeypatch.setattr(actions, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(actions, "Path", WindowsFile)
    monkeypatch.setattr(actions, "is_elevated", lambda: False)
    return shortcut


def test_windows_local_drive_and_shortcut_destinations(windows_files):
    safe = r"C:\Program Files\App.exe"
    assert actions.valid_target("launch_app", safe)
    for target in [safe, r"C:\missing.exe", r"C:\cmd.exe", r"C:\App.exe:stream.exe", r"C:\bad.cmd",
                   r"C:\another.lnk", r"Z:\remote.exe", r"\\host\share\app.exe", "https://x.test"]:
        windows_files.write_bytes(shortcut_bytes(target))
        assert actions.valid_target("launch_app", r"C:\Demo.lnk") == (target == safe)
    assert not actions.valid_target("launch_app", r"C:\App.exe -arg")
    assert not actions.valid_target("launch_app", r"\\?\C:\App.exe")
    assert not actions.valid_target("launch_app", "C:relative.exe")


@pytest.mark.parametrize(("flags", "wide"), [
    (0, False),
    (0x08 | 0x10 | 0x40 | 0x80000, False),
    (0x04 | 0x08 | 0x10 | 0x40 | 0x40000 | 0x80000 | 0x100000 | 0x200000 | 0x400000 | 0x01000000, True),
], ids=["minimal", "desktop", "desktop-with-tracking"])
def test_shortcut_launch_uses_only_authorized_exe(monkeypatch, windows_files, flags, wide):
    popen = Mock()
    monkeypatch.setattr(actions.subprocess, "Popen", popen)
    windows_files.write_bytes(shortcut_bytes(flags=flags, wide=wide))
    raw = rule(action_type="launch_app", target=r"C:\Demo.lnk")
    saved = actions.normalize_rule(raw)
    assert saved["target"] == r"C:\Program Files\App.exe"
    actions.execute(raw, lambda: True)
    windows_files.write_bytes(shortcut_bytes(r"C:\Other.exe"))
    actions.execute(saved, lambda: True)
    assert popen.call_count == 2
    for call in popen.call_args_list:
        assert call.args == ([saved["target"]],)
        assert call.kwargs == dict(cwd=r"C:\Program Files", shell=False, close_fds=True,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    with pytest.raises(ValueError):
        actions._launch("launch_app", raw["target"])


@pytest.mark.parametrize("trigger", [
    dict(kind="button", button=b) for b in (True, 1, 2, 6, "4", 4.0)
] + [dict(kind="key", hid=code) for code in (0, 3, 232, True, 66.0, "66")] + [
    dict(kind="key", hid=4, modifiers="alt"), dict(kind="key", hid=4, modifiers=[{}, "shift"]),
    dict(kind="key", hid=4, modifiers=["control"]), dict(kind="button", button=4, modifiers=["alt"]),
    dict(kind="key", hid=228, modifiers=["ctrl"]),
])
def test_unsafe_trigger(trigger):
    assert actions.normalize_rule(rule(trigger=trigger)) is None


@pytest.mark.parametrize("peer", ["", " ", "other", "a" * 63, "g" * 64, "a" * 65])
def test_invalid_source_never_becomes_wildcard(peer):
    assert actions.normalize_rule(rule(peer_id=peer)) is None


def test_safe_defaults_and_corrupt_rules(tmp_path):
    settings = Settings(tmp_path)
    assert settings.get("remote_actions_enabled") is False and settings.get("remote_actions") == []
    data = rule(peer_id="*", trigger=dict(kind="key", hid=4, modifiers=["Alt", "CTRL", "alt"]))
    bad = [None, {}, [], rule(enabled=1), rule(action_type=[]), rule(target="\ud800"),
           rule(target="file://a"), rule(id="a\n"), rule(peer_id=[]), rule(name=1), rule(trigger=[]),
           {k: v for k, v in rule().items() if k != "peer_id"}]
    settings.path.write_text(json.dumps(dict(remote_actions_enabled="true", remote_actions=[
        *bad, data, rule(target="https://duplicate.test")], name="Test")))
    loaded = Settings(tmp_path)
    assert not loaded.get("remote_actions_enabled")
    assert loaded.get("name") == "Test"
    assert loaded.get("remote_actions") == [
        rule(peer_id="*", name="", trigger=dict(kind="key", hid=4, modifiers=["ctrl", "alt"]))]
    loaded.set(remote_actions_enabled=True, remote_actions=[data])
    data["target"] = "https://changed.test"
    assert loaded.get("remote_actions") == Settings(tmp_path).get("remote_actions")
    for invalid in (None, {}, bad, [rule(), rule()]):
        with pytest.raises(ValueError):
            loaded.set(remote_actions=invalid)
    assert Settings(tmp_path).get("remote_actions_enabled") is True


@pytest.mark.parametrize("raw", [b'{"remote_actions_enabled":true,', b'[]', b'\xff'])
def test_corrupt_config_starts_safe_and_preserves_original(tmp_path, raw):
    path = tmp_path / "settings.json"
    path.write_bytes(raw)
    cfg = Settings(tmp_path)
    assert not cfg.get("remote_actions_enabled") and not cfg.get("remote_actions") and not cfg.get("peers")
    assert path.read_bytes() == raw
    cfg.set(name="Local")
    assert next(tmp_path.glob("settings.corrupt-*")).read_bytes() == raw
    assert Settings(tmp_path).get("name") == "Local"


@pytest.mark.parametrize(("platform", "kind", "target", "argv"), [
    ("win32", "launch_app", r"C:\My App.exe", [r"C:\My App.exe"]),
    ("darwin", "launch_app", "/Applications/My App.app", ["open", "-a", str(Path("/Applications/My App.app"))]),
    ("darwin", "launch_app", "/Applications/My App.app/", ["open", "-a", str(Path("/Applications/My App.app"))]),
    ("darwin", "launch_app", "/bin/ls", ["/bin/ls"]),
    ("darwin", "open_url", "https://a.test", ["open", "https://a.test"]),
    ("linux", "open_url", "http://a.test", ["xdg-open", "http://a.test"]),
    ("linux", "launch_app", "/opt/My App", ["/opt/My App"]),
])
def test_launch_arguments(monkeypatch, platform, kind, target, argv):
    popen = Mock()
    monkeypatch.setattr(actions, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(actions.subprocess, "Popen", popen)
    invoked = threading.Event()
    popen.return_value.wait.side_effect = invoked.set
    actions._launch(kind, target)
    expected = dict(shell=False, close_fds=True, stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if platform == "win32":
        expected["cwd"] = str(PureWindowsPath(target).parent)
        popen.return_value.wait.assert_not_called()
    else:
        expected["cwd"] = str(Path.home() if kind == "open_url" else Path(target).parent)
        expected["start_new_session"] = True
        assert invoked.wait(2)
    popen.assert_called_once_with(argv, **expected)


@pytest.mark.parametrize("original", [None, "/lib/previous"])
def test_linux_frozen_launcher_restores_library_search(monkeypatch, original):
    monkeypatch.setattr(actions, "sys", SimpleNamespace(platform="linux", frozen=True))
    monkeypatch.setenv("LD_LIBRARY_PATH", "/app/_internal")
    if original:
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", original)
    else:
        monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    popen = Mock()
    monkeypatch.setattr(actions.subprocess, "Popen", popen)
    actions._launch("open_url", "https://a.test")
    child = popen.call_args.kwargs["env"]
    assert child.get("LD_LIBRARY_PATH") == original
    assert "LD_LIBRARY_PATH_ORIG" not in child
    assert os.environ["LD_LIBRARY_PATH"] == "/app/_internal"


@pytest.mark.parametrize(("result", "error"), [(0, False), (1, False), (0, True), (-2147417850, False)])
def test_windows_url_balances_com_without_mutating_shell(monkeypatch, result, error):
    monkeypatch.setattr(actions, "sys", SimpleNamespace(platform="win32"))
    ole = Mock()
    ole.CoInitializeEx.return_value = result
    library = Mock(return_value=ole)
    monkeypatch.setattr(actions.ctypes, "WinDLL", library, raising=False)
    shell = SimpleNamespace(ShellExecuteW=object())
    monkeypatch.setattr(actions.ctypes, "windll", SimpleNamespace(shell32=shell), raising=False)
    start = Mock(side_effect=OSError if error else None)
    monkeypatch.setattr(actions.os, "startfile", start, raising=False)
    if error:
        with pytest.raises(OSError):
            actions._launch("open_url", "https://a.test")
    else:
        actions._launch("open_url", "https://a.test")
    library.assert_called_once_with("ole32", use_last_error=True)
    ole.CoInitializeEx.assert_called_once_with(None, 6)
    start.assert_called_once_with("https://a.test")
    if result < 0:
        ole.CoUninitialize.assert_not_called()
    else:
        ole.CoUninitialize.assert_called_once_with()


@pytest.mark.parametrize("action,target", [
    ("open_url", "https://example.org/?a=1&b=2"),
    ("launch_app", r"C:\Program Files\App.exe"),
    ("launch_app", r"C:\Demo.lnk"),
])
@pytest.mark.parametrize("outcome", ["desktop", "no_shell", "failed", "com_error", "expired"])
def test_elevated_windows_launch(monkeypatch, windows_files, caplog, action, target, outcome):
    windows_files.write_bytes(shortcut_bytes())
    expected = target if action == "open_url" else r"C:\Program Files\App.exe"
    monkeypatch.setattr(actions, "is_elevated", lambda: True)
    start, popen = Mock(), Mock()
    monkeypatch.setattr(actions.os, "startfile", start, raising=False)
    monkeypatch.setattr(actions.subprocess, "Popen", popen)
    ole, auto = Mock(), Mock()
    ole.CoInitializeEx.return_value = -1 if outcome == "com_error" else 1
    auto.SysAllocString.return_value = 1234
    libraries = {"ole32": ole, "oleaut32": auto}
    monkeypatch.setattr(actions.ctypes, "WinDLL", lambda name, **kw: libraries[name], raising=False)
    live = True
    acquired, released = [], []

    def acquire(*args):
        if outcome == "no_shell" and acquired:
            return 1  # S_FALSE from FindWindowSW.
        acquired.append(len(acquired) + 1)
        args[-1]._obj.value = acquired[-1]
        return 0

    ole.CoCreateInstance.side_effect = acquire
    execute = Mock(return_value=-1 if outcome == "failed" else 0)

    def method(obj, slot, *types):
        nonlocal live
        if slot == 2:
            return lambda ptr: released.append(ptr.value)
        if slot == 31:
            if outcome == "expired":
                live = False
            return execute
        return acquire

    monkeypatch.setattr(windows_shell, "_method", method)
    actions.execute(rule(action_type=action, target=target), lambda: live)
    report = diagnostics.snapshot()[-1]
    assert report["result"] == ("cancelled" if outcome == "expired" else "submitted")
    if outcome != "expired":
        direct = "ShellExecuteW" if action == "open_url" else "Popen"
        assert report["method"] == ("IShellDispatch2" if outcome == "desktop" else direct)
    if outcome in {"failed", "com_error", "no_shell"}:
        previous = diagnostics.snapshot()[-2]
        assert previous["result"] == "desktop_failed"
        assert previous["hresult"] == ("0x00000001" if outcome == "no_shell" else "0xFFFFFFFF")
    assert released == acquired[::-1]
    assert target not in caplog.text
    if outcome == "com_error":
        ole.CoUninitialize.assert_not_called()
    else:
        assert ole.CoUninitialize.call_count == 1 + (action == "open_url" and outcome in {"no_shell", "failed"})
    if outcome not in {"no_shell", "com_error"}:
        auto.SysAllocString.assert_called_once_with(expected)
        auto.SysFreeString.assert_called_once_with(1234)
    if outcome in {"desktop", "failed"}:
        execute.assert_called_once()
        _, filename, args, directory, verb, show = execute.call_args.args
        assert filename == 1234 and (args.vt, directory.vt, verb.vt, show.value) == (0, 0, 0, 1)
    else:
        execute.assert_not_called()
    if outcome in {"desktop", "expired"}:
        start.assert_not_called()
        popen.assert_not_called()
    elif action == "open_url":
        start.assert_called_once_with(expected)
        popen.assert_not_called()
    else:
        start.assert_not_called()
        popen.assert_called_once_with([expected], shell=False, close_fds=True, cwd=r"C:\Program Files",
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


@pytest.mark.skipif(sys.platform != "win32", reason="Requires the Windows desktop shell")
def test_windows_desktop_dispatch_without_launch():
    import ctypes

    user = ctypes.WinDLL("user32")
    user.GetShellWindow.restype = ctypes.c_void_p
    if not user.GetShellWindow():
        pytest.skip("No interactive desktop")
    # Exercise the actual COM identifiers and vtables, cancelling just before ShellExecute.
    current = Mock(return_value=False)
    assert not windows_shell.open_on_desktop("https://example.org/", current)
    current.assert_called_once_with()


def test_execution_revalidates_target_and_redacts_errors(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=actions.__name__)
    monkeypatch.setattr(actions, "is_elevated", lambda: False)
    launch = Mock(side_effect=OSError("private.example"))
    monkeypatch.setattr(actions, "_launch", launch)
    actions.execute(rule(action_type="launch_app", target=str(tmp_path / "private.exe")), lambda: True)
    launch.assert_not_called()
    actions.execute(rule(target="https://private.example"), lambda: True)
    launch.assert_called_once()
    assert "id=bookmark type=open_url result=OSError" in caplog.text
    assert "private" not in caplog.text


def receiver(tmp_path, *rules, enabled=True, multi=True, modifiers=(), swap=False):
    cfg = Settings(tmp_path)
    cfg.trust(PEER, "Source", "localhost")
    cfg.set(remote_actions_enabled=enabled, remote_actions=list(rules), swap_ctrl_meta=swap)
    now = [100.]
    engine = MacroEngine(cfg, clock=lambda: now[0])
    engine.backend = backend = NullBackend(lambda event: True)
    backend.is_elevated = lambda: False  # Simulated regular user, even on root CI runners.
    backend.running = True
    backend.key = Mock(wraps=backend.key)
    backend.button_at = Mock(wraps=backend.button_at)
    session = SimpleNamespace(peer_id=PEER, peer_name="Source", connected=True, accepted=True, lane="input",
                              stopped=threading.Event(), peer_features=["multi-v1"] if multi else [],
                              send=Mock(return_value=True))
    engine.handle(dict(type="connected", session=session))
    enter = dict(type="enter", edge="left", position=.5, modifiers=list(modifiers))
    if multi:
        enter["flow"] = FLOW
    engine.receive(enter, session)
    assert engine.state == "receiving"
    return engine, session, now, enter


def send(engine, code=F9, down=True, kind="key", **fields):
    msg = {"type": kind, kind: code, "down": down, **fields}
    if engine.flow:
        msg.setdefault("flow", engine.flow)
    assert valid_input(msg)
    engine.handle(dict(type="network", message=msg, session=engine.session))


@pytest.fixture
def submitted(monkeypatch):
    submit = Mock()
    monkeypatch.setattr(actions, "submit", submit)
    return submit


def test_ralt_diagnostic_decisions_and_master(tmp_path, submitted):
    trigger = dict(kind="key", hid=230, modifiers=[])
    e, session, _, enter = receiver(
        tmp_path, rule(id="off", enabled=False, trigger=trigger),
        rule(id="other", peer_id="f" * 64, trigger=trigger),
        rule(id="combo", trigger=dict(trigger, modifiers=["shift"])),
        rule(trigger=trigger, target="https://example.com/"))
    for down in (True, False, True, False):
        send(e, 230, down)
    submitted.assert_called_once()
    assert submitted.call_args.args[0]["target"] == "https://example.com/"
    decisions = [row for row in diagnostics.snapshot() if row["event"] == "decision"][-8:]
    reasons = ["skipped_rule_disabled", "skipped_peer_mismatch", "skipped_modifier_mismatch"]
    assert [r["result"] for r in decisions] == [*reasons, "matched", *reasons, "cooldown_suppressed"]
    assert all(r["active_modifiers"] == [] and r["peer_id"] == PEER and r["hid"] == 230 for r in decisions)
    e.release()
    e.settings.set(remote_actions_enabled=False)
    e.receive(enter, session)
    send(e, 230)
    assert diagnostics.snapshot()[-1]["result"] == "master_disabled"
    submitted.assert_called_once()


def test_launch_report_keeps_error_codes_without_exception_text(monkeypatch, windows_files):
    monkeypatch.setattr(actions, "is_elevated", lambda: True)
    failure = windows_shell.ShellError("ShellExecute", -2147024891)
    monkeypatch.setattr(actions, "open_on_desktop", Mock(side_effect=failure))
    error = OSError(13, "PRIVATE-token", "C:/Users/PRIVATE-user/app.exe")
    error.winerror = 5
    monkeypatch.setattr(actions, "_launch", Mock(side_effect=error))
    config = rule(target="https://example.org/?token=PRIVATE-secret")
    actions.execute(config, lambda: True)
    recheck, desktop, fallback = diagnostics.snapshot()[-3:]
    assert recheck["authorized"] and recheck["result"] == "recheck"
    assert desktop["method"] == "IShellDispatch2" and desktop["hresult"] == "0x80070005"
    assert fallback["method"] == "ShellExecuteW" and fallback["winerror"] == 5 and fallback["errno"] == 13
    assert "PRIVATE" not in json.dumps([recheck, desktop, fallback])
    actions.execute(config, lambda: False)
    assert diagnostics.snapshot()[-1]["result"] == "cancelled"
    actions.execute(dict(config, trigger=dict(kind="key", hid=4)), lambda: True)
    assert diagnostics.snapshot()[-1]["result"] == "cancelled"


@pytest.mark.parametrize("update", [dict(remote_actions_enabled=True), dict(remote_actions_enabled=False),
                                    dict(remote_actions=[]), dict(remote_actions=[rule(enabled=False)]),
                                    dict(remote_actions=[rule(id="new")])])
def test_write_gate_including_direct_settings(tmp_path, update):
    engine, _, _, _ = receiver(tmp_path, rule())
    before = engine.settings.path.read_bytes()
    with pytest.raises(PermissionError):
        engine.settings.set(**update)
    assert before == engine.settings.path.read_bytes()
    assert engine.settings.get("remote_actions_enabled") is True
    engine.release()
    engine.settings.set(**update)


@pytest.mark.parametrize("reason", ["disabled", "rule_off", "other", "forgotten", "closed", "not_connected",
                                    "unaccepted", "data", "replaced", "wrong_flow"])
def test_only_current_paired_input_session(tmp_path, submitted, reason):
    peer = "f" * 64 if reason == "other" else "*"
    e, session, _, _ = receiver(tmp_path, rule(peer_id=peer, enabled=reason != "rule_off"),
                                enabled=reason != "disabled")
    if reason == "forgotten":
        e.settings.forget(PEER)
    if reason == "closed":
        session.stopped.set()
    if reason == "not_connected":
        session.connected = False
    if reason == "unaccepted":
        session.accepted = False
    if reason == "data":
        session.lane = "data"
    if reason == "replaced":
        e.sessions[PEER] = object()
    send(e, flow="c" * 32 if reason == "wrong_flow" else FLOW)
    submitted.assert_not_called()
    assert e.backend.injected_keys == (set() if reason == "wrong_flow" else {F9})


@pytest.mark.parametrize(("kind", "code"), [("key", F9), ("button", 3), ("button", 4), ("button", 5)])
def test_press_repeat_release_and_cooldown(tmp_path, submitted, kind, code):
    trigger = dict(kind="key", hid=code) if kind == "key" else dict(kind="button", button=code)
    e, _, now, _ = receiver(tmp_path, rule(peer_id="*", trigger=trigger))
    for down in (True, True, False, True, False):
        send(e, code, down, kind)
    submitted.assert_called_once()
    now[0] += .5
    send(e, code, True, kind)
    now[0] += 1
    send(e, code, True, kind)
    send(e, code, False, kind)
    assert submitted.call_count == 2
    e.backend.key.assert_not_called()
    e.backend.button_at.assert_not_called()
    for button in (1, 2):
        for down in (True, False):
            send(e, button, down, "button")
            e.backend.button_at.assert_called_with(button, down, e.remote_position)
    for down in (True, True, False):
        send(e, 4, down)
        e.backend.key.assert_called_with(4, down)
    assert submitted.call_count == 2


def test_exact_modifiers_repeat_does_not_steal_a_press(tmp_path, submitted):
    e, _, _, _ = receiver(tmp_path, rule(), rule(id="mouse", trigger=dict(kind="button", button=3)))
    send(e, 224)
    send(e)
    send(e, 3, True, "button")
    send(e, 224, False)
    send(e)
    send(e, 3, True, "button")
    send(e, down=False)
    send(e, 3, False, "button")
    submitted.assert_not_called()
    assert not e.backend.injected_keys and not e.backend.injected_buttons
    assert e.backend.key.call_count == 5 and e.backend.button_at.call_count == 3


def test_network_extra_fields_never_select_action_or_target(tmp_path, submitted):
    e, _, _, _ = receiver(tmp_path, rule())
    send(e, action_type="launch_app", target="/some/other/file", args=["-x"])
    submitted.assert_called_once()
    assert submitted.call_args.args[0] == actions.normalize_rule(rule())


def test_local_key_never_matches_and_old_session_cannot_trigger(tmp_path, submitted):
    e, s, _, _ = receiver(tmp_path, rule())
    e.receive(dict(type="key", key=F9, down=True, flow=FLOW), SimpleNamespace(peer_id=PEER))
    e.release()
    e.physical(dict(type="key", key=F9, down=True))
    e.receive(dict(type="key", key=F9, down=True, flow=FLOW), s)
    submitted.assert_not_called()


@pytest.mark.parametrize(("ctrl", "alt"), [(224, 226), (228, 230)])
def test_combo_left_right_and_modifier_release(tmp_path, submitted, ctrl, alt):
    e, _, _, _ = receiver(tmp_path, rule(trigger=dict(kind="key", hid=F9, modifiers=["ctrl", "alt"])))
    send(e, ctrl)
    send(e, alt)
    send(e)
    assert e.remote_actions.remote_pressed_hids == {ctrl, alt, F9}
    assert not e.backend.injected_keys
    send(e, ctrl, False)
    send(e)
    send(e, alt, False)
    send(e, down=False)
    submitted.assert_called_once()
    assert not e.backend.injected_keys and e.backend.key.call_count == 4


@pytest.mark.parametrize("code", [224, 225, 226, 227, 228, 229, 230, 231])
def test_windows_combo_masks_before_release_and_submission(tmp_path, windows_hooks, submitted, code):
    native = windows_hooks
    mod = actions.MODIFIER_HIDS[code]
    e, _, _, _ = receiver(tmp_path, rule(trigger=dict(kind="key", hid=F9, modifiers=[mod])))
    b = e.backend
    events = []
    b.key = native.WindowsBackend.key.__get__(b)
    b.mask_action_menu = native.WindowsBackend.mask_action_menu.__get__(b)
    b.send = lambda value: events.append((value.ki.wVk, value.ki.dwFlags, value.ki.dwExtraInfo))
    submitted.side_effect = lambda *_: events.append(("submit", set(b.injected_keys), threading.get_ident()))
    send(e, code)
    send(e)
    send(e, code)  # An auto-repeat must not re-inject the modifier.
    send(e, F9, False)
    send(e, code, False)
    assert events[-1] == ("submit", set(), threading.get_ident())
    assert events[0][0] == events[-2][0] == 0
    assert not events[0][1] & 2 and events[-2][1] & 2
    if mod in {"alt", "meta"}:
        vk = events[1][0]
        assert vk in MENU_MASK_VKS
        assert events[1:-2] == [(vk, 0, MARKER), (vk, 2, MARKER)]
    else:
        assert len(events) == 3
    assert not e.remote_actions.remote_pressed_hids and not e.remote_actions.released_modifiers


def test_swallowed_modifier_never_qualifies_a_chord(tmp_path, submitted):
    e, _, _, _ = receiver(tmp_path, rule(id="ctrl", trigger=dict(kind="key", hid=224)),
                           rule(id="chord", trigger=dict(kind="key", hid=F9, modifiers=["ctrl"])), rule())
    send(e, 224)
    send(e)
    assert [item.args[0]["id"] for item in submitted.call_args_list] == ["ctrl", "bookmark"]
    send(e, 224, False)
    send(e, F9, False)
    e.backend.key.assert_not_called()


def test_held_modifier_restored_only_for_next_unbound_input(tmp_path, submitted):
    e, _, _, _ = receiver(tmp_path, rule(trigger=dict(kind="key", hid=F9, modifiers=["ctrl"])))
    send(e, 224)
    send(e)
    send(e, F9, False)
    assert not e.backend.injected_keys
    send(e, 4)
    assert e.backend.injected_keys == {224, 4}
    send(e, 4, False)
    send(e, 224, False)
    assert not e.backend.injected_keys


def test_modifier_release_failure_cancels_submission(tmp_path, submitted):
    e, _, _, _ = receiver(tmp_path, rule(trigger=dict(kind="key", hid=F9, modifiers=["alt"])))
    send(e, 226)
    e.backend.mask_action_menu = Mock(side_effect=OSError)
    with pytest.raises(OSError):
        send(e)
    submitted.assert_not_called()
    e.release()
    assert not e.backend.injected_keys


@pytest.mark.parametrize("ready", [True, False])
def test_standby_resume_never_exposes_editable_transition(tmp_path, ready):
    e, s, _, enter = receiver(tmp_path, rule())
    e.receive(dict(type="standby", flow=FLOW), s)
    observed = []

    def check():
        observed.append(e.state)
        with pytest.raises(PermissionError):
            e.settings.set(remote_actions_enabled=False)
        return ready

    e.backend.ready = check
    e.receive(enter, s)
    assert observed == ["standby"]
    assert e.state == ("receiving" if ready else "local")
    assert e.settings.get("remote_actions_enabled")


def test_posix_root_consumes_and_submits(tmp_path, monkeypatch, submitted):
    e, _, _, _ = receiver(tmp_path, rule())
    del e.backend.is_elevated
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    assert e.backend.is_elevated()
    send(e)
    send(e, down=False)
    e.backend.key.assert_not_called()
    submitted.assert_called_once()
    assert submitted.call_args.args[1]()
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    assert not e.backend.is_elevated()


def test_entry_modifiers_after_swap_and_specific_rule_wins(tmp_path, submitted):
    trigger = dict(kind="key", hid=F9, modifiers=["ctrl"])
    e, _, _, _ = receiver(tmp_path, rule(id="all", peer_id="*", trigger=trigger),
                           rule(id="specific", trigger=trigger), modifiers=[227], swap=True)
    send(e)
    assert submitted.call_args.args[0]["id"] == "specific"
    assert not e.backend.injected_keys and e.remote_actions.remote_pressed_hids == {224, F9}
    send(e, 227, False)
    assert not e.backend.injected_keys


@pytest.mark.parametrize("end", ["release", "disconnect", "standby", "panic", "stop", "blocked", "physical"])
def test_reset_cancels_pending_and_releases_injected_modifiers(tmp_path, monkeypatch, submitted, end):
    e, s, _, enter = receiver(tmp_path, rule(trigger=dict(kind="key", hid=F9, modifiers=["ctrl"])),
                               rule(id="mouse", trigger=dict(kind="button", button=5)))
    send(e, 5, True, "button")
    send(e, 224)
    send(e)
    state = e.remote_actions
    assert state.swallowed_keys == {F9} and state.swallowed_buttons == {5}
    assert not e.backend.injected_keys and state.released_modifiers == {224}
    if end == "disconnect":
        e.handle(dict(type="disconnected", session=s))
    elif end in ("panic", "stop"):
        e.handle_command(dict(action=end))
    elif end == "physical":
        e.physical(dict(type="button", button=1, down=True))
    else:
        e.receive(dict(type=end, flow=FLOW))
    assert not state.swallowed_keys and not state.swallowed_buttons
    assert not state.remote_pressed_hids and not state.remote_pressed_buttons
    assert not e.backend.injected_keys and not e.backend.injected_buttons
    if end in ("release", "standby"):
        e.receive(enter, s)  # even a reused peer-supplied flow cannot revive a job
    launch = Mock()
    monkeypatch.setattr(actions, "_launch", launch)
    assert submitted.call_count == 2
    for call in submitted.call_args_list:
        actions.execute(*call.args)
    launch.assert_not_called()


@pytest.mark.parametrize("cancel", ["forget", "close", "replace", "change_flow"])
def test_pending_work_checks_live_session_again(tmp_path, submitted, cancel):
    e, s, _, _ = receiver(tmp_path, rule())
    send(e)
    _, current = submitted.call_args.args
    assert current()
    if cancel == "forget":
        e.settings.forget(PEER)
    if cancel == "close":
        s.stopped.set()
    if cancel == "replace":
        e.sessions[PEER] = object()
    if cancel == "change_flow":
        e.flow = "d" * 32
    assert not current()


def test_legacy_peer_async_recheck_after_slow_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(actions, "is_elevated", lambda: False)
    e, session, _, enter = receiver(tmp_path, rule(), multi=False)
    started, resume = threading.Event(), threading.Event()
    owner = threading.get_ident()
    worker = []

    def validate(*_):
        worker.append(threading.get_ident())
        started.set()
        return rule()["target"] if resume.wait(3) else None

    launch = Mock()
    monkeypatch.setattr(actions, "resolve_target", validate)
    monkeypatch.setattr(actions, "_launch", launch)
    try:
        send(e)
        assert started.wait(2) and worker[0] != owner
        e.release()
        e.receive(enter, session)
    finally:
        resume.set()
    actions._POOL.submit(lambda: None).result(timeout=2)
    launch.assert_not_called()
    send(e, down=False)
    e.remote_actions.last_run.clear()
    send(e)
    actions._POOL.submit(lambda: None).result(timeout=2)
    launch.assert_called_once_with("open_url", rule()["target"])
