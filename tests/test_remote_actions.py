"""Receiver authorization, native launch contracts and ownership transitions."""
import json
import logging
import os
import threading
from pathlib import PureWindowsPath
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mouseshare import remote_actions as actions
from mouseshare.config import Settings
from mouseshare.input.base import NullBackend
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
    for filename in ("bad.cmd", "bad.bat", "bad.ps1", "bad.py", "powershell.exe", "cmd.exe"):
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


@pytest.mark.parametrize("flags", [0x20, 0x200, 0x2000])
def test_shortcut_rejects_arguments_expansion_and_run_as(tmp_path, flags):
    path = tmp_path / "Test.lnk"
    path.write_bytes(b"L" + bytes(19) + flags.to_bytes(4, "little") + bytes(52))
    assert actions._shortcut_target(path) == ""


def test_windows_local_drive_and_shortcut_destinations(monkeypatch):
    class WindowsFile(PureWindowsPath):
        def resolve(self, strict):
            return self

        def is_file(self):
            return self.name != "missing.exe"

    kernel = SimpleNamespace(GetDriveTypeW=lambda root: 3 if root == "C:\\" else 4)
    monkeypatch.setattr(actions.ctypes, "windll", SimpleNamespace(kernel32=kernel), raising=False)
    monkeypatch.setattr(actions, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(actions, "Path", WindowsFile)
    safe = r"C:\Program Files\App.exe"
    assert actions.valid_target("launch_app", safe)
    for target in [safe, r"C:\missing.exe", r"C:\cmd.exe", r"C:\App.exe:stream.exe", r"C:\bad.cmd",
                   r"C:\another.lnk", r"Z:\remote.exe", r"\\host\share\app.exe", "https://x.test"]:
        monkeypatch.setattr(actions, "_shortcut_target", lambda _: target)
        assert actions.valid_target("launch_app", r"C:\Demo.lnk") == (target == safe)
    assert not actions.valid_target("launch_app", r"C:\App.exe -arg")
    assert not actions.valid_target("launch_app", r"\\?\C:\App.exe")
    assert not actions.valid_target("launch_app", "C:relative.exe")


@pytest.mark.parametrize("trigger", [
    dict(kind="button", button=b) for b in (True, 1, 2, 6, "4", 4.0)
] + [dict(kind="key", hid=code) for code in (0, 3, 232, True, 66.0, "66")] + [
    dict(kind="key", hid=4, modifiers="alt"), dict(kind="key", hid=4, modifiers=[{}, "shift"]),
    dict(kind="key", hid=4, modifiers=["control"]), dict(kind="button", button=4, modifiers=["alt"]),
])
def test_unsafe_trigger(trigger):
    assert actions.normalize_rule(rule(trigger=trigger)) is None


def test_safe_defaults_and_corrupt_rules(tmp_path):
    settings = Settings(tmp_path)
    assert settings.get("remote_actions_enabled") is False and settings.get("remote_actions") == []
    data = rule(peer_id="", trigger=dict(kind="key", hid=4, modifiers=["Alt", "CTRL", "alt"]))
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
    ("darwin", "launch_app", "/Applications/My App.app", ["open", "-a", "/Applications/My App.app"]),
    ("darwin", "launch_app", "/bin/ls", ["/bin/ls"]),
    ("darwin", "open_url", "https://a.test", ["open", "https://a.test"]),
    ("linux", "open_url", "http://a.test", ["xdg-open", "http://a.test"]),
    ("linux", "launch_app", "/opt/My App", ["/opt/My App"]),
])
def test_launch_arguments(monkeypatch, platform, kind, target, argv):
    popen = Mock()
    monkeypatch.setattr(actions, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(actions.subprocess, "Popen", popen)
    actions._launch(kind, target)
    popen.assert_called_once_with(argv, shell=False, close_fds=True)


def test_windows_shell_open_without_parameters(monkeypatch):
    monkeypatch.setattr(actions, "sys", SimpleNamespace(platform="win32"))
    start, shell = Mock(), Mock(return_value=33)
    monkeypatch.setattr(actions.os, "startfile", start, raising=False)
    monkeypatch.setattr(actions.ctypes, "windll", SimpleNamespace(shell32=SimpleNamespace(ShellExecuteW=shell)),
                        raising=False)
    actions._launch("open_url", "https://a.test")
    start.assert_called_once_with("https://a.test")
    actions._launch("launch_app", r"C:\App.lnk")
    shell.assert_called_once_with(None, "open", r"C:\App.lnk", None, None, 1)
    shell.return_value = 2
    with pytest.raises(OSError):
        actions._launch("launch_app", r"C:\App.lnk")


def test_execution_revalidates_target_and_redacts_errors(monkeypatch, tmp_path, caplog):
    caplog.set_level(logging.INFO, logger=actions.__name__)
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
                                    "unaccepted", "data", "replaced", "wrong_flow", "elevated"])
def test_only_current_paired_input_session(tmp_path, submitted, reason):
    peer = "other" if reason == "other" else "*"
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
    if reason == "elevated":
        e.backend.is_elevated = lambda: True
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
    send(e, ctrl, False)
    send(e)
    send(e, alt, False)
    send(e, down=False)
    submitted.assert_called_once()
    assert not e.backend.injected_keys and e.backend.key.call_count == 4


def test_entry_modifiers_after_swap_and_specific_rule_wins(tmp_path, submitted):
    trigger = dict(kind="key", hid=F9, modifiers=["ctrl"])
    e, _, _, _ = receiver(tmp_path, rule(id="all", peer_id="*", trigger=trigger),
                           rule(id="specific", trigger=trigger), modifiers=[227], swap=True)
    send(e)
    assert submitted.call_args.args[0]["id"] == "specific"
    assert e.backend.injected_keys == {224}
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
    assert e.backend.injected_keys == {224}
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
    e, session, _, enter = receiver(tmp_path, rule(), multi=False)
    started, resume = threading.Event(), threading.Event()
    owner = threading.get_ident()
    worker = []

    def validate(*_):
        worker.append(threading.get_ident())
        started.set()
        return resume.wait(3)

    launch = Mock()
    monkeypatch.setattr(actions, "valid_target", validate)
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
