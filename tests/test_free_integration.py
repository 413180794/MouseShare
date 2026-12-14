"""Offline checks across frozen Windows startup, login settings and Unicode forwarding."""
import subprocess
from types import SimpleNamespace

import pytest

import test_update_paths as paths
import test_windows_startup as login
from mouseshare import app as application, elevation, network, startup, updater
from mouseshare.config import Settings
from test_end_to_end import make_node, wait_for
from test_update_paths import MARKER, UNKNOWN, _mock_startup, _mode
from test_windows_startup import NAME, RUN, _window

# Reuse the synthetic executable, offscreen Qt application and fake registry.
exe, app, reg = paths.exe, login.app, login.reg


@pytest.mark.parametrize("installed", [True, False])
def test_login_uses_the_same_exe_as_recovery(tmp_path, exe, installed, monkeypatch, app, reg):
    alias = tmp_path / "MouseShare.exe"
    alias.symlink_to(exe)
    # Deliberately contradict the actual package flag in the link's directory.
    (exe if installed else alias).with_name("unins000.dat").write_bytes(b"fixture")
    monkeypatch.setattr(startup.sys, "executable", str(alias))
    mode = _mode(alias)
    assert mode.executable == exe
    assert mode.kind == ("windows_installer" if installed else "windows_portable")
    window = _window(tmp_path, False)
    try:
        window._startup_mode = mode
        window.startup.setChecked(True)
        window.save_settings()
        assert Settings(window.settings.directory).get("startup")
    finally:
        window.shutdown()
        window.close()
    expected = NAME if installed else startup.PORTABLE_RUN_VALUE
    assert [name for key, name in reg.values if key == RUN] == [expected]
    assert startup.split_command_line(reg.values[RUN, expected][0]) == [str(alias), "--minimized"]


@pytest.mark.parametrize("change", ["retarget", "replace", "install"])
def test_login_save_rejects_a_changed_startup_target(tmp_path, exe, change, monkeypatch, app, reg):
    alias = tmp_path / "MouseShare.exe"
    alias.symlink_to(exe)
    monkeypatch.setattr(startup.sys, "executable", str(alias))
    window = _window(tmp_path, False)
    try:
        window._startup_mode = _mode(alias)
        window.startup.setChecked(True)
        if change == "retarget":
            alias.unlink()
            other = tmp_path / "other.exe"
            other.write_bytes(b"new")
            alias.symlink_to(other)
        elif change == "replace":
            exe.rename(exe.with_suffix(".old"))
            exe.write_bytes(b"new")
        else:
            exe.with_name("unins000.exe").write_bytes(b"installer")
        window.save_settings()
        assert not reg.writes and not reg.values
        assert not Settings(window.settings.directory).get("startup")
        assert "无法核实程序路径" in window.notice_label.text()
    finally:
        window.shutdown()
        window.close()


def test_login_and_update_reentry_check_recovery_before_settings(tmp_path, exe, reg, monkeypatch):
    monkeypatch.setattr(startup.sys, "executable", str(exe))
    startup.set_enabled(True)
    values = dict(reg.values)
    command = startup.split_command_line(values[RUN, startup.PORTABLE_RUN_VALUE][0])
    receipt = tmp_path / "receipts"
    flags = command[1:] + ["--update-round", "a" * 32, "--update-receipt-dir", str(receipt)]
    target, elevated = elevation.build_relaunch_args(flags, frozen=True, executable=command[0])
    assert target == str(exe) and elevated == [*flags, "--elevated-attempt"]
    assert flags[0] == "--minimized"
    exe.with_name(MARKER).write_bytes(UNKNOWN)
    monkeypatch.setattr(application, "Settings", lambda: pytest.fail("unexpected configuration read"))
    monkeypatch.setattr(application, "relaunch_as_admin", lambda **kw: pytest.fail("unexpected UAC"))
    for args in (flags, elevated):
        alerts = _mock_startup(monkeypatch, exe, *args)
        assert application.main() == 1
        assert len(alerts) == 1 and "恢复标志" in str(alerts[0])
    assert not receipt.exists() and reg.values == values


def test_update_handoff_preserves_minimized_login_and_settings(tmp_path, exe, reg, monkeypatch):
    monkeypatch.setattr(startup.sys, "executable", str(exe))
    startup.set_enabled(True)
    values = dict(reg.values)
    settings = Settings(tmp_path / "config")
    settings.set(run_as_admin=True, forward_injected=True, startup=True)
    before = settings.path.read_bytes()
    receipt = tmp_path / "O'Brien 中文" / "handoff"
    flags = ["--minimized", "--update-round", "b" * 32, "--update-receipt-dir", str(receipt)]
    alerts = _mock_startup(monkeypatch, exe, *flags)
    monkeypatch.setattr(application, "Settings", lambda: settings)
    monkeypatch.setattr(application, "is_elevated", lambda: False)
    calls = []

    def elevate(**kwargs):
        calls.append(elevation.build_relaunch_args(flags, frozen=True, **kwargs))
        return True

    monkeypatch.setattr(application, "relaunch_as_admin", elevate)
    assert application.main() == 0 and not alerts
    assert len(calls) == 1 and calls[0][0] == str(exe)
    assert startup.split_command_line(subprocess.list2cmdline(calls[0][1])) == [
        *flags, "--wait-pid", str(application.os.getpid()), "--elevated-attempt"]
    records = updater.read_update_handoff_receipts(receipt)
    assert [(r["state"], r["round_id"]) for r in records] == [("elevated_handoff", "b" * 32)]
    assert reg.values == values and settings.path.read_bytes() == before


def test_macro_save_keeps_legacy_login_until_explicit_migration(tmp_path, app, reg, monkeypatch):
    monkeypatch.setattr(startup, "_proven_portable", lambda executable=None: True)
    cmd = subprocess.list2cmdline(startup.command())
    reg.values[RUN, NAME] = cmd, reg.REG_SZ
    window = _window(tmp_path, True)
    try:
        original = dict(reg.values)
        window.settings.set(peers={"a" * 64: {"name": "fixture"}}, extension="sentinel")
        window.forward_injected.setChecked(True)
        window.passthrough_triggers.setText("X1; F1")
        window.save_settings()
        assert reg.values == original and not reg.writes
        window.startup_migrate.click()
        window.save_settings()
        assert (RUN, NAME) not in reg.values
        assert reg.values[RUN, startup.PORTABLE_RUN_VALUE] == (cmd, reg.REG_SZ)
        saved = Settings(window.settings.directory)
        assert saved.get("startup") and saved.get("forward_injected")
        assert saved.get("passthrough_triggers") == ["X1", "F1"]
        assert saved.get("extension") == "sentinel" and saved.get("peers") == {"a" * 64: {"name": "fixture"}}
    finally:
        window.shutdown()
        window.close()


def test_cancelled_unicode_across_tls_reconnect(tmp_path, monkeypatch):
    # Advertise the Windows feature without changing the native input backend.
    source, a = make_node(tmp_path / "a", "source", "right")
    target, b = make_node(tmp_path / "b", "target", "left")
    now = [100.0]
    units = []

    def connect_and_enter():
        a.connect("127.0.0.1", b.port, b.identity.id)
        wait_for(lambda: source.peer_available and target.peer_available)
        source.enqueue(dict(type="move", x=1919, y=500, dx=5, dy=0))
        wait_for(lambda: source.state == "sending" and target.state == "receiving")
        assert source.text_forward_supported()

    def text(unit):
        source.enqueue(dict(type="text", unit=unit, _injected=True))

    try:
        monkeypatch.setattr(network, "platform", SimpleNamespace(system=lambda: "Windows"))
        source.clock = lambda: now[0]
        source.settings.set(forward_injected=True)
        source.command("changed")
        target.backend.text_unit = units.append
        connect_and_enter()
        first = source.session
        text(0xD83D)
        wait_for(lambda: source._text_high is not None)
        first.stop()
        wait_for(lambda: source.session is None and target.session is None)
        assert source._text_guard_until == 101.0
        now[0] = 100.5
        connect_and_enter()
        assert source.session is not first and source._text_guard_until == 101.0
        text(0xDE00)
        text(0x5C3E)
        wait_for(lambda: source.text_overflow_dropped >= 2)
        now[0] = 101.0
        for unit in (0x4F60, 0xD83D, 0xDE00):
            text(unit)
        wait_for(lambda: len(units) >= 3)
        assert units == [0x4F60, 0xD83D, 0xDE00]
        assert not source.error and not target.error
    finally:
        source.stop()
        target.stop()
        a.stop()
        b.stop()
