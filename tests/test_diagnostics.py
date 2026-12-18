"""Verify the actual hooks and report boundary, including values never permitted in a log."""
import ctypes
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mouseshare import __version__, remote_actions
from mouseshare.config import Settings
from mouseshare.diagnostics import DiagnosticLog, app_version, diagnostics
from mouseshare.engine import Engine
from mouseshare.input.base import MARKER, NullBackend
from mouseshare.macro_log import macro_log


@pytest.fixture
def log(monkeypatch):
    fresh = DiagnosticLog()
    monkeypatch.setattr(diagnostics, "_events", fresh._events)
    return diagnostics


def test_concurrent_bounded_history():
    history = DiagnosticLog()

    def append(i):
        history.record("test", n=i)
        assert len(history.snapshot()) <= 400

    with ThreadPoolExecutor(8) as workers:
        list(workers.map(append, range(1000)))
    rows = history.snapshot()
    assert len(rows) == len({row["n"] for row in rows}) == 400
    assert all(datetime.fromisoformat(row["time"]).tzinfo for row in rows)


def test_snapshot_uses_only_public_fields(tmp_path, log):
    settings = Settings(tmp_path)
    settings.set(name="控制端", clipboard="PRIVATE-text", token="PRIVATE-token", cert="PRIVATE-cert",
                 auth_hash="PRIVATE-hash", private_key="PRIVATE-key", pairing_code="PRIVATE-code")
    engine = Engine(settings, local_id="a" * 64)
    engine.backend = NullBackend(engine.enqueue)
    engine.backend.configure(forward_injected=True, passthrough_triggers=["RAlt", "X1", "A", "0", "Grave"])
    session = SimpleNamespace(peer_name="B", connected=True, peer_version=__version__, code="PRIVATE-sas",
                              token="PRIVATE-token", peer_id="b" * 64)
    engine.sessions[session.peer_id] = engine.session = session
    engine.flow = "PRIVATE-flow"
    engine.state = "sending"
    # Include even targets which would normally fail validation before storage.
    base = dict(id="PRIVATE-id", name="PRIVATE-rule", peer_id=session.peer_id, enabled=True,
                trigger=dict(kind="key", hid=230, modifiers=[]), action_type="open_url")
    settings.values["remote_actions"] = [
        dict(base, target="https://PRIVATE-user:PRIVATE-pass@example.com/x?token=PRIVATE-query#PRIVATE-f"),
        dict(base, target="https://[::1]:8080/a#PRIVATE-f", trigger=dict(kind="key", hid=4)),
        dict(base, action_type="launch_app", target=r"C:\Users\PRIVATE-account\Example.exe",
             trigger=dict(kind="button", button=5)),
        dict(base, action_type="launch_app", target="/Users/PRIVATE-account/Example.app"),
        dict(base, target="https://[PRIVATE-url"),
    ]
    text = log.report(engine)
    assert "PRIVATE" not in text
    snapshot = json.loads(text)["snapshot"]
    assert snapshot["name"] == "控制端" and snapshot["version"] == __version__
    assert snapshot["device_id"] == engine.local_id and snapshot["platform"] and snapshot["system_version"]
    assert isinstance(snapshot["administrator"], bool)
    assert snapshot["peers"] == [dict(device_id=session.peer_id, name="B", version=__version__,
                                      control_state="sending", available=None)]
    assert snapshot["passthrough_hids"] == [230] and snapshot["passthrough_buttons"] == [4]
    assert [r["target"] for r in snapshot["rules"]] == [
        "https://example.com/x", "https://[::1]:8080/a", "Example.exe", "Example.app", "[redacted]"]
    assert [r["trigger"] for r in snapshot["rules"][:3]] == [{"hid": 230}, {"kind": "redacted"}, {"button": 5}]
    for value in (None, [], "0.7.16\nPRIVATE", "PRIVATE-token", 1):
        assert app_version(value) is None


def test_hook_filters_text_even_when_configured_as_local_trigger(windows_hooks, tmp_path, log):
    hooks = windows_hooks.WindowsBackend(Mock())
    hooks.captured = True
    triggers = ["A", "1", "Comma", "Num1", "RAlt", "PRIVATE"]
    hooks.configure(forward_injected=True, passthrough_triggers=triggers, macro_diagnostics=True)
    macro_log.configure(True, tmp_path, forward_injected=True, passthrough_triggers=triggers)
    try:
        for vk, scan in [(65, 30), (49, 2), (188, 51), (0x61, 0x4F), (0xE7, ord("密")), (65, 0x38)]:
            for flags in (0, 0x10):
                if vk == 0xE7 and not flags:
                    continue
                data = windows_hooks.KeyHook(vkCode=vk, scanCode=scan, flags=flags)
                hooks.key_proc(0, 0x100, ctypes.addressof(data))
        assert log.snapshot() == []
    finally:
        macro_log.configure(False)
    rows = [json.loads(line) for line in (tmp_path / "macro-diagnostics.log").read_text().splitlines()]
    assert rows[0]["passthrough_triggers"] == ["RAlt"]
    assert not any("scan" in row or "vk" in row or row.get("active_passthrough") for row in rows)


def test_windows_injected_routes_and_altgr(windows_hooks, log):
    emit = Mock()
    hooks = windows_hooks.WindowsBackend(emit)
    hooks.captured = True

    def key(vk=0xA5, scan=0, flags=0x10, extra=0):
        data = windows_hooks.KeyHook(vkCode=vk, scanCode=scan, flags=flags, dwExtraInfo=extra)
        return hooks.key_proc(0, 0x104, ctypes.addressof(data))

    assert key() == 0
    assert key(extra=MARKER) == 0
    assert key(0xA2, 0x21D, 0) == 1
    hooks.configure(forward_injected=True, passthrough_triggers=["RAlt"])
    assert key(flags=1) == 0
    emit.assert_not_called()
    hooks.configure(forward_injected=True)
    assert key() == 1
    emit.assert_called_once_with(dict(type="key", key=230, down=True, _injected=True))
    rows = log.snapshot()
    assert [row["result"] for row in rows] == [
        "injected_ignored", "self_injected_ignored", "altgr_fake_ctrl_filtered", "passthrough", "forwarded_injected"]
    assert rows[-1]["injected"] and not rows[-1]["extended"] and rows[-1]["hid"] == 230
    assert (rows[-1]["vk"], rows[-1]["scan"], rows[-1]["flags"]) == (165, 0, 16)
    assert rows[-2]["extended"]


def test_unmapped_function_key_and_no_local_keystrokes(windows_hooks, log):
    hooks = windows_hooks.WindowsBackend(Mock())
    windows_hooks.U.MapVirtualKeyW.return_value = 0
    data = windows_hooks.KeyHook(vkCode=0x70, scanCode=0, flags=0x10)
    assert hooks.key_proc(0, 0x100, ctypes.addressof(data)) == 0
    assert not log.snapshot()
    hooks.configure(forward_injected=True)
    hooks.captured = True
    assert hooks.key_proc(0, 0x100, ctypes.addressof(data)) == 1
    assert log.snapshot()[-1]["result"] == "swallowed_unmapped_injected"


@pytest.mark.parametrize("msg,button", [(0x201, None), (0x207, 3), (0x20B, 4), (0x20C, 5)])
def test_mouse_candidates_only(windows_hooks, log, msg, button):
    hooks = windows_hooks.WindowsBackend(Mock())
    hooks.captured = True
    data = windows_hooks.MouseHook(mouseData=(1 if button == 4 else 2) << 16, flags=1)
    hooks.mouse_proc(0, msg, ctypes.addressof(data))
    assert [row["button"] for row in log.snapshot()] == ([button] if button else [])
    if button:
        assert log.snapshot()[0]["result"] == "injected_ignored"


def test_send_and_receive_allowlist(tmp_path, log, monkeypatch):
    engine = Engine(Settings(tmp_path))
    engine.session = SimpleNamespace(peer_id="b" * 64, send=Mock(return_value=True))
    monkeypatch.setattr(remote_actions, "submit", Mock())
    for code in [*range(4, 40), *range(44, 57), *range(84, 88), *range(89, 101)]:
        engine.send(dict(type="key", key=code, down=True))
        engine.remote_actions.intercept("key", code, True, "b" * 64, lambda: True, set)
    engine.send(dict(type="text", unit=ord("密")))
    engine.send(dict(type="button", button=1, down=True))
    assert not log.snapshot()
    for code in [230, 58, 69, 80]:
        engine.send(dict(type="key", key=code, down=True))
    engine.send(dict(type="button", button=4, down=True))
    assert [row.get("hid") for row in log.snapshot()] == [230, 58, 69, 80, None]
    assert all(row["modifiers"] == [230] and row["queued"] for row in log.snapshot())
