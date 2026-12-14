"""Portable login startup uses its own Run value. The registry here is fake.

These tests do not open the host registry, install anything, or talk to a
running MouseShare. Packaging proof uses a temporary directory. Migration
tests use Windows path strings on every platform.
"""
import ntpath
import os
import subprocess
import types

import pytest

import mouseshare.startup as startup
from mouseshare.config import Settings
from mouseshare.updater import detect_install_mode
from test_windows_startup import (
    APPROVED,
    NAME,
    RUN,
    _get,
    _window,
)

import test_windows_startup as login

app, reg, win = login.app, login.reg, login.win

EXE = r"C:\用户\桌面\鼠标 共享\MouseShare.exe"
OLD = r"D:\旧位置\MouseShare\MouseShare.exe"
_REAL_PROVEN = startup._proven_portable
POLICY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
DISABLED = bytes((3, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0))


def _command(path, *args):
    return subprocess.list2cmdline([path, *args])


def _named(reg, name):
    return reg.values.get((RUN, name))


def _marker(reg, name):
    return reg.values.get((APPROVED, name))


def _put_named(reg, name, value, kind, approved=None):
    reg.keys.add(RUN)
    reg.values[(RUN, name)] = (value, kind)
    if approved is not None:
        reg.keys.add(APPROVED)
        reg.values[(APPROVED, name)] = (approved, reg.REG_BINARY)


def _windows_portable(monkeypatch):
    monkeypatch.setattr(startup, "_proven_portable", lambda executable=None: True)
    monkeypatch.setattr(startup.sys, "executable", EXE, raising=False)
    monkeypatch.setattr(startup.sys, "frozen", True, raising=False)


def _real_exe(tmp_path, *parts):
    directory = tmp_path.joinpath(*parts)
    directory.mkdir(parents=True)
    exe = directory / "MouseShare.exe"
    exe.write_bytes(b"portable")
    return exe


def test_old_name_delete_removes_a_shared_registration_and_not_the_portable_name(reg, win):
    shared = _command(EXE, "--minimized")
    _put_named(reg, NAME, shared, reg.REG_SZ, approved=DISABLED)
    _put_named(reg, startup.PORTABLE_RUN_VALUE, shared, reg.REG_SZ, approved=bytes((2, 0)))
    values = dict(reg.values)
    assert (RUN, NAME) in values
    del values[(RUN, NAME)]
    assert (RUN, startup.PORTABLE_RUN_VALUE) in values
    assert values[(APPROVED, NAME)][0] == DISABLED
    assert (RUN, NAME) not in values


def test_unproven_path_and_source_checkout_keep_the_shared_name(reg, win, tmp_path, monkeypatch):
    startup.set_enabled(True)
    shared = _command(startup.sys.executable, "--minimized")
    assert _get(reg, RUN) == (shared, reg.REG_SZ)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None

    missing = r"D:\不存在\MouseShare.exe"
    monkeypatch.setattr(startup.sys, "executable", missing, raising=False)
    reg.values.clear()
    startup.set_enabled(True)
    assert _named(reg, NAME)[0] == _command(missing, "--minimized")
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None

    exe = _real_exe(tmp_path, "源码")
    monkeypatch.setattr(startup.sys, "frozen", False, raising=False)
    monkeypatch.setattr(startup.sys, "executable", str(exe), raising=False)
    reg.values.clear()
    startup.set_enabled(True)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    assert "-m" in _named(reg, NAME)[0]


def test_packaging_flag_matches_the_updater_and_ignores_install_txt(reg, win, tmp_path, monkeypatch):
    exe = _real_exe(tmp_path, "桌面", "鼠标 共享")
    (exe.parent / "INSTALL.txt").write_text("both packages have this\n", encoding="utf-8")
    monkeypatch.setattr(startup.sys, "executable", str(exe), raising=False)
    mode = detect_install_mode(platform_name="win32", frozen=True, executable=exe)
    assert mode.kind == "windows_portable"
    assert startup._proven_portable(str(exe)) is True
    startup.set_enabled(True)
    stored = _named(reg, startup.PORTABLE_RUN_VALUE)
    assert stored[1] == reg.REG_SZ
    assert _named(reg, NAME) is None
    assert startup.split_command_line(stored[0]) == [str(exe), "--minimized"]
    assert "鼠标 共享" in stored[0]
    assert stored[0].startswith('"')
    quoted_exe = _real_exe(tmp_path, "O'Brien 目录 中文")
    assert detect_install_mode(
        platform_name="win32", frozen=True, executable=quoted_exe).kind == "windows_portable"
    assert startup._proven_portable(str(quoted_exe)) is True
    monkeypatch.setattr(startup.sys, "executable", str(quoted_exe), raising=False)
    reg.values.clear()
    startup.set_enabled(True)
    text = _named(reg, startup.PORTABLE_RUN_VALUE)[0]
    assert startup.split_command_line(text) == [str(quoted_exe), "--minimized"]
    startup.set_enabled(True)
    startup.set_enabled(False)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    assert startup.is_enabled() is False

    for flag in ("unins000.exe", "unins000.dat"):
        install = _real_exe(tmp_path, "Program Files", "MouseShare-" + flag)
        (install.parent / flag).write_bytes(b"unins")
        monkeypatch.setattr(startup.sys, "executable", str(install), raising=False)
        assert detect_install_mode(
            platform_name="win32", frozen=True, executable=install).kind == "windows_installer"
        assert startup._proven_portable(str(install)) is False
        reg.values.clear()
        startup.set_enabled(True)
        assert _named(reg, NAME)[0] == _command(str(install), "--minimized")
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is None


def test_embedded_double_quote_round_trips_in_a_synthetic_login_command(reg, win, monkeypatch):
    # A literal double quote is valid command-line data but cannot name a Windows directory.
    _windows_portable(monkeypatch)
    exe = r'C:\桌面\引号"目录 中文\MouseShare.exe'
    monkeypatch.setattr(startup.sys, "executable", exe)
    startup.set_enabled(True)
    stored = _named(reg, startup.PORTABLE_RUN_VALUE)
    assert stored == (r'"C:\桌面\引号\"目录 中文\MouseShare.exe" --minimized', reg.REG_SZ)
    assert startup.split_command_line(stored[0]) == [exe, "--minimized"]
    assert startup.is_enabled() is True
    startup.set_enabled(True)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) == stored
    startup.set_enabled(False)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    assert startup.is_enabled() is False


def test_unreadable_packaging_directory_keeps_the_shared_name(reg, win, tmp_path, monkeypatch):
    exe = _real_exe(tmp_path, "可读")
    monkeypatch.setattr(startup.sys, "executable", str(exe), raising=False)

    original_lstat = startup.Path.lstat

    def deny(self):
        if self.name in ("unins000.exe", "unins000.dat"):
            raise OSError("unreadable")
        return original_lstat(self)

    monkeypatch.setattr(startup.Path, "lstat", deny)
    assert startup._proven_portable(str(exe)) is False
    startup.set_enabled(True)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    assert _named(reg, NAME) is not None


def test_explicit_check_migrates_only_a_proven_plain_command(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((2, 1)))
    assert startup.registration_status() == "legacy"
    assert startup.is_enabled() is True
    checked, hint = startup.checkbox_state(False)
    assert checked is True
    assert "旧值名" in hint and "不会迁移" in hint and "迁到独立登录值名" in hint
    before = dict(reg.values)
    startup.apply_checkbox(True, saved=True)
    startup.apply_checkbox(False, saved=False, explicit=False)
    assert dict(reg.values) == before
    startup.set_enabled(False)
    assert _named(reg, NAME) is None
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((2, 1)))
    startup.set_enabled(True)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) == (command, reg.REG_SZ)
    assert (RUN, NAME) not in reg.values
    assert (APPROVED, NAME) not in reg.values
    assert startup.is_enabled() is True


def test_saving_other_settings_does_not_migrate_or_enable(reg, win, tmp_path, app, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, NAME, command, reg.REG_SZ, approved=DISABLED)
    window = _window(tmp_path, True)
    try:
        assert window.startup.isChecked() is False
        assert "禁用" in window.startup.toolTip()
        window.device_name.setText("只改名称")
        window.save_settings()
        assert _named(reg, NAME) == (command, reg.REG_SZ)
        assert reg.values[(APPROVED, NAME)][0] == DISABLED
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
        assert Settings(window.settings.directory).get("name") == "只改名称"
    finally:
        window.shutdown()
        window.close()


def test_disabled_legacy_migrates_only_after_an_explicit_enable(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, NAME, command, reg.REG_SZ, approved=DISABLED)
    assert startup.registration_status() == "disabled"
    startup.set_enabled(False)
    assert _named(reg, NAME)[0] == command
    assert reg.values[(APPROVED, NAME)][0] == DISABLED
    startup.set_enabled(True)
    assert startup.is_enabled() is True
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == command
    assert (RUN, NAME) not in reg.values
    assert (APPROVED, NAME) not in reg.values


def test_expand_sz_and_unproven_path_are_not_migrated(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, NAME, command, reg.REG_EXPAND_SZ)
    assert startup.registration_status() == "protected"
    assert startup.checkbox_state(False)[0] is True
    assert "任务管理器" in startup.checkbox_state(False)[1]
    with pytest.raises(OSError):
        startup.set_enabled(True)
    with pytest.raises(OSError) as caught:
        startup.set_enabled(False)
    assert "任务管理器" in str(caught.value)
    assert _named(reg, NAME) == (command, reg.REG_EXPAND_SZ)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None

    short = _command(r"C:\用户\桌面\MOUSES~1\MouseShare.exe", "--minimized")
    _put_named(reg, NAME, short, reg.REG_SZ)
    assert startup._windows_path_key(r"C:\用户\桌面\MOUSES~1\MouseShare.exe") != startup._windows_path_key(EXE)
    assert startup.registration_status() == "stale"
    startup.set_enabled(True)
    assert _named(reg, NAME)[0] == short
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == _command(EXE, "--minimized")

    extended = "\\\\?\\" + EXE
    monkeypatch.setattr(startup.sys, "executable", extended, raising=False)
    reg.values.clear()
    exact = _command(extended, "--minimized")
    _put_named(reg, NAME, exact, reg.REG_SZ)
    assert startup._windows_path_key(extended) is None
    assert startup.registration_status() == "protected"
    assert startup.checkbox_state(False)[0] is True
    with pytest.raises(OSError) as caught:
        startup.set_enabled(False)
    assert "任务管理器" in str(caught.value)
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert _named(reg, NAME)[0] == exact
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None


def test_move_writes_the_new_path_and_leaves_a_missing_old_command(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    old = _command(OLD, "--minimized")
    _put_named(reg, NAME, old, reg.REG_SZ)
    assert startup.registration_status() == "stale"
    startup.set_enabled(False)
    assert _named(reg, NAME)[0] == old
    startup.set_enabled(True)
    assert _named(reg, NAME)[0] == old
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == _command(EXE, "--minimized")
    assert startup.is_enabled() is True


def test_a_copy_left_behind_is_not_replaced(reg, win, tmp_path, monkeypatch):
    exe = _real_exe(tmp_path, "新位置", "鼠标 共享")
    other = _real_exe(tmp_path, "旧位置", "MouseShare")
    monkeypatch.setattr(startup.sys, "executable", str(exe), raising=False)
    quoted = _command(str(other), "--minimized")
    _put_named(reg, NAME, quoted, reg.REG_SZ)
    assert startup.registration_status() == "foreign"
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert _named(reg, NAME)[0] == quoted
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    startup.set_enabled(False)
    assert _named(reg, NAME)[0] == quoted


def test_second_copy_cannot_take_either_value_name(reg, win, tmp_path, monkeypatch):
    first = _real_exe(tmp_path, "便携甲")
    second = _real_exe(tmp_path, "便携乙")
    monkeypatch.setattr(startup.sys, "executable", str(first), raising=False)
    startup.set_enabled(True)
    first_command = _named(reg, startup.PORTABLE_RUN_VALUE)[0]
    monkeypatch.setattr(startup.sys, "executable", str(second), raising=False)
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == first_command
    assert _named(reg, NAME) is None

    installed = _real_exe(tmp_path, "Program Files", "MouseShare")
    (installed.parent / "unins000.exe").write_bytes(b"unins")
    monkeypatch.setattr(startup.sys, "executable", str(installed), raising=False)
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert _named(reg, NAME) is None
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == first_command


def test_installed_copy_refuses_a_second_value_when_the_portable_name_is_itself(reg, win, tmp_path, monkeypatch):
    installed = _real_exe(tmp_path, "Program Files", "MouseShare")
    (installed.parent / "unins000.dat").write_bytes(b"dat")
    monkeypatch.setattr(startup.sys, "executable", str(installed), raising=False)
    command = _command(str(installed), "--minimized")
    _put_named(reg, startup.PORTABLE_RUN_VALUE, command, reg.REG_SZ)
    assert startup.registration_status() == "paired"
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert _named(reg, NAME) is None
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == command


def test_disabled_other_copy_does_not_block_and_is_not_enabled(reg, win, tmp_path, monkeypatch):
    exe = _real_exe(tmp_path, "这份")
    other = _real_exe(tmp_path, "另一份")
    monkeypatch.setattr(startup.sys, "executable", str(exe), raising=False)
    quoted = _command(str(other), "--minimized")
    _put_named(reg, NAME, quoted, reg.REG_SZ, approved=DISABLED)
    startup.set_enabled(True)
    assert startup.is_enabled() is True
    assert _named(reg, NAME) == (quoted, reg.REG_SZ)
    assert _marker(reg, NAME)[0] == DISABLED
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == _command(str(exe), "--minimized")


def test_failed_legacy_delete_restores_the_new_value(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((4, 5)))
    original = reg.DeleteValue

    def deny(key, name):
        if key.subkey == RUN and name == NAME:
            raise PermissionError("denied")
        return original(key, name)

    reg.DeleteValue = deny
    with pytest.raises(OSError) as caught:
        startup.set_enabled(True)
    assert "恢复" in str(caught.value)
    assert _named(reg, NAME) == (command, reg.REG_SZ)
    assert _marker(reg, NAME) == (bytes((4, 5)), reg.REG_BINARY)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    assert (APPROVED, startup.PORTABLE_RUN_VALUE) not in reg.values


def test_legacy_change_before_delete_keeps_the_new_command_and_rolls_back(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    other = _command(OLD, "--minimized")
    _put_named(reg, NAME, command, reg.REG_SZ)
    real_status = startup.registration_status
    real_read = startup._read_named_value
    armed = {"on": False}

    def status():
        result = real_status()
        if result == "current":
            armed["on"] = True
        return result

    def read(subkey, name=NAME):
        if armed["on"] and subkey == RUN and name == NAME:
            reg.values[(RUN, NAME)] = (other, reg.REG_SZ)
            armed["on"] = False
        return real_read(subkey, name)

    monkeypatch.setattr(startup, "registration_status", status)
    monkeypatch.setattr(startup, "_read_named_value", read)
    with pytest.raises(OSError) as caught:
        startup.set_enabled(True)
    assert "恢复" in str(caught.value)
    assert _named(reg, NAME) == (other, reg.REG_SZ)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None


def test_uncheck_removes_both_owned_names_and_leaves_a_foreign_name(reg, win, tmp_path, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, startup.PORTABLE_RUN_VALUE, command, reg.REG_SZ)
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((6,)))
    assert startup.is_enabled() is True
    checked, hint = startup.checkbox_state(True)
    assert checked is True
    assert "旧值名" in hint
    startup.set_enabled(False)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    assert _named(reg, NAME) is None
    assert (APPROVED, NAME) not in reg.values

    exe = _real_exe(tmp_path, "便携")
    other = _real_exe(tmp_path, "安装残留")
    monkeypatch.setattr(startup, "_proven_portable", _REAL_PROVEN)
    monkeypatch.setattr(startup.sys, "executable", str(exe), raising=False)
    foreign = _command(str(other), "--minimized")
    reg.values.clear()
    startup.set_enabled(True)
    _put_named(reg, NAME, foreign, reg.REG_SZ, approved=bytes((2, 0)))
    assert "另一份" in startup.checkbox_state(True)[1]
    startup.set_enabled(False)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    assert _named(reg, NAME) == (foreign, reg.REG_SZ)
    assert reg.values[(APPROVED, NAME)][0] == bytes((2, 0))


def test_policy_blocks_migration(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, NAME, command, reg.REG_SZ)
    reg.keys.add(POLICY)
    reg.values[(POLICY, "DisableCurrentUserRun")] = (1, 4)
    with pytest.raises(OSError) as caught:
        startup.set_enabled(True)
    assert "策略" in str(caught.value)
    assert _named(reg, NAME) == (command, reg.REG_SZ)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None


def test_orphan_marker_stays_when_its_delete_fails(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    marker = bytes((8, 8))
    _put_named(reg, NAME, command, reg.REG_SZ, approved=marker)
    original = reg.DeleteValue

    def deny_marker(key, name):
        if key.subkey == APPROVED:
            raise PermissionError("marker")
        return original(key, name)

    reg.DeleteValue = deny_marker
    startup.set_enabled(True)
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == command
    assert (RUN, NAME) not in reg.values
    assert _marker(reg, NAME) == (marker, reg.REG_BINARY)


def test_failed_legacy_delete_on_uncheck_restores_this_value(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, startup.PORTABLE_RUN_VALUE, command, reg.REG_SZ)
    _put_named(reg, NAME, command, reg.REG_SZ)
    original = reg.DeleteValue

    def deny(key, name):
        if key.subkey == RUN and name == NAME:
            raise PermissionError("denied")
        return original(key, name)

    reg.DeleteValue = deny
    with pytest.raises(OSError) as caught:
        startup.set_enabled(False)
    assert "恢复" in str(caught.value)
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == command
    assert _named(reg, NAME)[0] == command


def test_new_value_write_failure_leaves_the_old_name(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((1, 2)))
    reg.fail_writes = True
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert _named(reg, NAME) == (command, reg.REG_SZ)
    assert _marker(reg, NAME) == (bytes((1, 2)), reg.REG_BINARY)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None


def test_mismatch_arguments_migrate_to_the_canonical_command(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    _put_named(reg, NAME, _command(EXE, "--demo"), reg.REG_SZ)
    assert startup.registration_status() == "legacy"
    startup.set_enabled(True)
    assert startup.split_command_line(_named(reg, startup.PORTABLE_RUN_VALUE)[0]) == [EXE, "--minimized"]
    assert (RUN, NAME) not in reg.values


def _windows_paths(monkeypatch):
    monkeypatch.setattr(startup, "os", types.SimpleNamespace(path=ntpath, environ=os.environ))


def test_nonascii_case_is_not_deleted_or_shown_off(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    _windows_paths(monkeypatch)
    upper = r"D:\Ärger\MouseShare.exe"
    lower = r"D:\ärger\MouseShare.exe"
    monkeypatch.setattr(startup.sys, "executable", upper, raising=False)
    command = _command(lower, "--minimized")
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((2, 0)))
    assert startup._windows_path_key(upper) != startup._windows_path_key(lower)
    assert startup.registration_status() == "protected"
    assert startup.checkbox_state(False)[0] is True
    before = dict(reg.values)
    with pytest.raises(OSError) as caught:
        startup.set_enabled(False)
    assert "任务管理器" in str(caught.value)
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert dict(reg.values) == before


def test_disabled_uncertain_value_is_not_reenabled(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, NAME, command, reg.REG_EXPAND_SZ, approved=DISABLED)
    assert startup.registration_status() == "protected"
    assert startup.checkbox_state(True)[0] is False
    assert "重新启用" in startup.checkbox_state(True)[1]
    startup.set_enabled(False)
    assert _named(reg, NAME) == (command, reg.REG_EXPAND_SZ)
    assert _marker(reg, NAME)[0] == DISABLED
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert _marker(reg, NAME)[0] == DISABLED
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None


def test_ui_legacy_stays_checked_until_one_uncheck_or_explicit_migrate(reg, win, tmp_path, app, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((2, 0)))
    window = _window(tmp_path, False)
    try:
        assert window.startup.isChecked() is True
        assert window.startup_migrate.isHidden() is False
        assert "迁到独立登录值名" in window.startup_hint.text()
        before = dict(reg.values)
        window.device_name.setText("只改名称")
        window.save_settings()
        assert dict(reg.values) == before
        assert Settings(window.settings.directory).get("name") == "只改名称"
        assert window.startup.isChecked() is True
        window.startup.setChecked(False)
        assert window.startup_migrate.isHidden() is True
        window.save_settings()
        assert _named(reg, NAME) is None
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
        assert window.startup.isChecked() is False
    finally:
        window.shutdown()
        window.close()

    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((2, 0)))
    again = _window(tmp_path, False)
    try:
        assert again.startup.isChecked() is True
        assert again.startup_migrate.isHidden() is False
        again.device_name.setText("仍然不迁移")
        again.save_settings()
        assert _named(reg, NAME)[0] == command
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
        again.startup_migrate.click()
        assert any(button.isEnabled() for button in again.save_buttons)
        again.save_settings()
        assert _named(reg, NAME) is None
        assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == command
        assert again.startup.isChecked() is True
        assert again.startup_migrate.isHidden() is True
    finally:
        again.shutdown()
        again.close()

    reopened = _window(tmp_path, True)
    try:
        assert reopened.startup.isChecked() is True
        assert reopened.startup_migrate.isHidden() is True
        assert startup.is_enabled() is True
    finally:
        reopened.shutdown()
        reopened.close()


def test_ui_protected_uncheck_stays_checked_and_unchanged(reg, win, tmp_path, app, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, NAME, command, reg.REG_EXPAND_SZ, approved=bytes((2, 0)))
    window = _window(tmp_path, False)
    try:
        assert window.startup.isChecked() is True
        assert window.startup_migrate.isHidden() is True
        assert "任务管理器" in window.startup_hint.text()
        window.startup.setChecked(False)
        window.save_settings()
        assert "任务管理器" in window.notice_label.text()
        assert "设置已保存" not in window.notice_label.text()
        assert window.startup.isChecked() is True
        assert _named(reg, NAME) == (command, reg.REG_EXPAND_SZ)
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    finally:
        window.shutdown()
        window.close()


def test_installed_uncheck_removes_both_owned_names_and_rereads(reg, win, monkeypatch):
    installed = r"C:\Program Files\MouseShare\MouseShare.exe"
    monkeypatch.setattr(startup, "_proven_portable", lambda executable=None: False)
    monkeypatch.setattr(startup.sys, "executable", installed, raising=False)
    command = _command(installed, "--minimized")
    marker = bytes((2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0))
    _put_named(reg, NAME, command, reg.REG_SZ, approved=marker)
    _put_named(reg, startup.PORTABLE_RUN_VALUE, command, reg.REG_SZ, approved=marker)
    assert startup.registration_status() == "current"
    assert startup.checkbox_state(False)[0] is True
    startup.set_enabled(False)
    assert _named(reg, NAME) is None
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    assert _marker(reg, NAME) is None
    assert _marker(reg, startup.PORTABLE_RUN_VALUE) is None
    assert startup.is_enabled() is False
    assert startup.registration_status() == "absent"


def test_installed_uncheck_rolls_back_when_the_second_name_cannot_be_deleted(reg, win, monkeypatch):
    installed = r"C:\Program Files\MouseShare\MouseShare.exe"
    monkeypatch.setattr(startup, "_proven_portable", lambda executable=None: False)
    monkeypatch.setattr(startup.sys, "executable", installed, raising=False)
    command = _command(installed, "--minimized")
    portable_marker = bytes((4, 4))
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((2, 0)))
    _put_named(reg, startup.PORTABLE_RUN_VALUE, command, reg.REG_SZ, approved=portable_marker)
    original = reg.DeleteValue

    def deny(key, name):
        if key.subkey == RUN and name == startup.PORTABLE_RUN_VALUE:
            raise PermissionError("denied")
        return original(key, name)

    reg.DeleteValue = deny
    with pytest.raises(OSError) as caught:
        startup.set_enabled(False)
    assert "恢复" in str(caught.value)
    assert _named(reg, NAME)[0] == command
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == command
    assert _marker(reg, startup.PORTABLE_RUN_VALUE)[0] == portable_marker


def test_installed_uncheck_leaves_a_foreign_name_and_a_disabled_name(reg, win, monkeypatch):
    installed = r"C:\Program Files\MouseShare\MouseShare.exe"
    other = r"D:\另一份\MouseShare.exe"
    monkeypatch.setattr(startup, "_proven_portable", lambda executable=None: False)
    monkeypatch.setattr(startup.sys, "executable", installed, raising=False)
    own = _command(installed, "--minimized")
    foreign = _command(other, "--minimized")
    _put_named(reg, NAME, own, reg.REG_SZ, approved=bytes((2, 0)))
    _put_named(reg, startup.PORTABLE_RUN_VALUE, foreign, reg.REG_SZ, approved=bytes((2, 0)))
    startup.set_enabled(False)
    assert _named(reg, NAME) is None
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == foreign
    assert _marker(reg, startup.PORTABLE_RUN_VALUE)[0] == bytes((2, 0))

    reg.values.clear()
    _put_named(reg, NAME, own, reg.REG_SZ, approved=bytes((2, 0)))
    _put_named(reg, startup.PORTABLE_RUN_VALUE, own, reg.REG_SZ, approved=DISABLED)
    startup.set_enabled(False)
    assert _named(reg, NAME) is None
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == own
    assert _marker(reg, startup.PORTABLE_RUN_VALUE)[0] == DISABLED


def test_paired_plain_value_can_be_turned_off_and_expand_cannot(reg, win, monkeypatch):
    installed = r"C:\Program Files\MouseShare\MouseShare.exe"
    monkeypatch.setattr(startup, "_proven_portable", lambda executable=None: False)
    monkeypatch.setattr(startup.sys, "executable", installed, raising=False)
    command = _command(installed, "--minimized")
    _put_named(reg, startup.PORTABLE_RUN_VALUE, command, reg.REG_SZ, approved=bytes((2, 0)))
    assert startup.registration_status() == "paired"
    assert startup.checkbox_state(False)[0] is True
    startup.set_enabled(False)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    assert _named(reg, NAME) is None
    assert startup.is_enabled() is False

    monkeypatch.setenv("InstallDir", r"C:\Program Files")
    expand = r'"%InstallDir%\MouseShare\MouseShare.exe" --minimized'
    _put_named(reg, startup.PORTABLE_RUN_VALUE, expand, reg.REG_EXPAND_SZ, approved=bytes((2, 0)))
    assert startup.checkbox_state(False)[0] is True
    before = dict(reg.values)
    with pytest.raises(OSError) as caught:
        startup.set_enabled(False)
    assert "任务管理器" in str(caught.value)
    assert dict(reg.values) == before


def test_ui_migrate_failure_restores_and_reopen_stays_checked(reg, win, tmp_path, app, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    marker = bytes((6, 1))
    _put_named(reg, NAME, command, reg.REG_SZ, approved=marker)
    original = reg.DeleteValue

    def deny(key, name):
        if key.subkey == RUN and name == NAME:
            raise PermissionError("denied")
        return original(key, name)

    reg.DeleteValue = deny
    window = _window(tmp_path, False)
    try:
        assert window.startup.isChecked() is True
        window.startup_migrate.click()
        window.save_settings()
        assert "恢复" in window.notice_label.text()
        assert "设置已保存" not in window.notice_label.text()
        assert window.startup.isChecked() is True
        assert _named(reg, NAME) == (command, reg.REG_SZ)
        assert _marker(reg, NAME)[0] == marker
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
        window.device_name.setText("失败后的其他设置")
        window.save_settings()
        assert _named(reg, NAME)[0] == command
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    finally:
        window.shutdown()
        window.close()


def _legacy_window(reg, tmp_path, command):
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((2, 0)))
    window = _window(tmp_path, False)
    assert window.startup.isChecked() is True
    assert window.startup_migrate.isHidden() is False
    return window


@pytest.mark.parametrize("change", ["disable", "delete", "rewrite", "policy", "unreadable"])
def test_stale_migration_save_without_reopen_does_not_enable(reg, win, tmp_path, app, monkeypatch, change):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    window = _legacy_window(reg, tmp_path, command)
    try:
        window.device_name.setText("保存时不迁移")
        window.startup_migrate.click()
        assert window._startup_migrate is True
        if change == "disable":
            reg.values[(APPROVED, NAME)] = (DISABLED, reg.REG_BINARY)
        elif change == "delete":
            del reg.values[(RUN, NAME)]
        elif change == "rewrite":
            reg.values[(RUN, NAME)] = (_command(EXE, "--other"), reg.REG_SZ)
        elif change == "policy":
            reg.keys.add(POLICY)
            reg.values[(POLICY, "DisableCurrentUserRun")] = (1, 4)
        else:
            def unreadable(*_args, **_kwargs):
                raise OSError("unreadable")
            monkeypatch.setattr(startup, "_read_named_value", unreadable)
        snap = dict(reg.values)
        window.save_settings()
        assert dict(reg.values) == snap
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
        assert window._startup_migrate is False
        assert window.device_name.text() == "保存时不迁移"
        assert Settings(window.settings.directory).get("name") == "保存时不迁移"
        if change == "unreadable":
            assert "无法读取" in window.notice_label.text()
        else:
            assert "未覆盖" in window.notice_label.text()
        assert "设置已保存" not in window.notice_label.text()
        if change == "rewrite":
            assert window.startup.isChecked() is True
            assert _named(reg, NAME)[0] == _command(EXE, "--other")
        elif change == "policy":
            assert window.startup.isChecked() is True
        elif change == "disable":
            assert window.startup.isChecked() is False
    finally:
        window.shutdown()
        window.close()


def test_reopen_drops_expired_migration_and_keeps_other_edits(reg, win, tmp_path, app, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    window = _legacy_window(reg, tmp_path, command)
    try:
        window.device_name.setText("重开后还在")
        window.startup_migrate.click()
        window.hide()
        reg.values[(APPROVED, NAME)] = (DISABLED, reg.REG_BINARY)
        snap = dict(reg.values)
        window.show_normal()
        window.hide()
        window.show_normal()
        assert window.device_name.text() == "重开后还在"
        assert window.startup.isChecked() is False
        assert window._startup_migrate is False
        assert "已选择迁到独立登录值名" not in window.startup_hint.text()
        assert dict(reg.values) == snap
        window.save_settings()
        assert dict(reg.values) == snap
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
        assert Settings(window.settings.directory).get("name") == "重开后还在"
    finally:
        window.shutdown()
        window.close()


def test_undo_of_expired_migration_refreshes_without_enabling(reg, win, tmp_path, app, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    window = _legacy_window(reg, tmp_path, command)
    try:
        window.device_name.setText("取消后还在")
        window.startup_migrate.click()
        reg.values[(APPROVED, NAME)] = (DISABLED, reg.REG_BINARY)
        snap = dict(reg.values)
        window.startup.setChecked(False)
        assert window.device_name.text() == "取消后还在"
        assert window.startup.isChecked() is False
        assert window._startup_migrate is False
        window.save_settings()
        assert dict(reg.values) == snap
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
        assert window.startup.isChecked() is False
    finally:
        window.shutdown()
        window.close()


def test_unchanged_reopen_still_migrates_on_save(reg, win, tmp_path, app, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    window = _legacy_window(reg, tmp_path, command)
    try:
        window.startup_migrate.click()
        window.hide()
        window.show_normal()
        window.hide()
        window.show_normal()
        assert window._startup_migrate is True
        assert window.startup.isChecked() is True
        window.save_settings()
        assert _named(reg, NAME) is None
        assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == command
        assert window.startup.isChecked() is True
        assert window.startup_migrate.isHidden() is True
    finally:
        window.shutdown()
        window.close()


def test_incomplete_rollback_is_not_described_as_restored(reg, win, monkeypatch):
    from mouseshare.i18n import set_language
    installed = r"C:\Program Files\MouseShare\MouseShare.exe"
    monkeypatch.setattr(startup, "_proven_portable", lambda executable=None: False)
    monkeypatch.setattr(startup.sys, "executable", installed, raising=False)
    command = _command(installed, "--minimized")
    portable = startup.PORTABLE_RUN_VALUE
    original_delete = reg.DeleteValue
    original_set = reg.SetValueEx

    def scenario():
        reg.values.clear()
        _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((2, 0)))
        _put_named(reg, portable, command, reg.REG_SZ, approved=bytes((2, 0)))

        def delete(key, name):
            if name == portable and key.subkey == APPROVED:
                raise PermissionError("denied")
            return original_delete(key, name)

        def set_value(key, name, reserved, kind, value):
            if name == portable and key.subkey == RUN:
                raise PermissionError("denied restore")
            return original_set(key, name, reserved, kind, value)

        reg.DeleteValue = delete
        reg.SetValueEx = set_value
        with pytest.raises(OSError) as caught:
            startup.apply_checkbox(False, saved=True, explicit=True)
        assert _named(reg, NAME)[0] == command
        assert _marker(reg, NAME)[0] == bytes((2, 0))
        assert _named(reg, portable) is None
        return str(caught.value)

    try:
        set_language("en")
        english = scenario()
        assert "could not restore" in english
        assert "restored the login item" not in english
        set_language("zh_CN")
        chinese = scenario()
        assert "无法恢复" in chinese
        assert "已恢复" not in chinese
    finally:
        set_language("zh_CN")


def test_extended_prefix_of_this_copy_is_not_reported_as_another_copy(reg, win, tmp_path, app, monkeypatch):
    _windows_portable(monkeypatch)
    monkeypatch.setattr(startup, "_launch_target_exists", lambda _path: True)
    extended = "\\\\?\\" + EXE
    command = _command(extended, "--minimized")
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((2, 0)))
    assert startup.registration_status() == "protected"
    checked, hint = startup.checkbox_state(False)
    assert checked is True
    assert "任务管理器" in hint
    assert "另一份" not in hint
    before = dict(reg.values)
    window = _window(tmp_path, False)
    try:
        assert window.startup.isChecked() is True
        assert "任务管理器" in window.startup_hint.text()
        assert "另一份" not in window.startup_hint.text()
        assert window.startup_migrate.isHidden() is True
        window.startup.setChecked(True)
        window.save_settings()
        assert dict(reg.values) == before
        window.startup.setChecked(False)
        window.save_settings()
        assert "任务管理器" in window.notice_label.text()
        assert dict(reg.values) == before
    finally:
        window.shutdown()
        window.close()

    dotted = "\\\\.\\" + EXE
    _put_named(reg, NAME, _command(dotted, "--minimized"), reg.REG_SZ, approved=bytes((2, 0)))
    assert startup.registration_status() == "protected"
    assert startup.checkbox_state(False)[0] is True

    unc = r"\\server\share\MouseShare.exe"
    monkeypatch.setattr(startup.sys, "executable", unc, raising=False)
    _put_named(reg, NAME, _command("\\\\?\\UNC\\server\\share\\MouseShare.exe", "--minimized"), reg.REG_SZ)
    assert startup.registration_status() == "protected"

    monkeypatch.setattr(startup.sys, "executable", EXE, raising=False)
    short = _command("\\\\?\\C:\\PROGRA~1\\MouseShare.exe", "--minimized")
    _put_named(reg, NAME, short, reg.REG_SZ, approved=bytes((2, 0)))
    assert startup.registration_status() == "foreign"
    other = "\\\\?\\" + r"C:\Program Files\MouseShare\MouseShare.exe"
    _put_named(reg, NAME, _command(other, "--minimized"), reg.REG_SZ, approved=bytes((2, 0)))
    assert startup.registration_status() == "foreign"
    assert startup.checkbox_state(False)[0] is False


def test_changed_second_name_is_not_deleted(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    foreign = _command(OLD, "--minimized")
    _put_named(reg, startup.PORTABLE_RUN_VALUE, command, reg.REG_SZ, approved=bytes((2, 0)))
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((2, 0)))
    real_delete = startup._commit_delete
    swapped = {"done": False}

    def swap_then_delete(subkey, before, name=NAME):
        if not swapped["done"] and subkey == RUN and name == startup.PORTABLE_RUN_VALUE:
            swapped["done"] = True
            return real_delete(subkey, before, name)
        if subkey == RUN and name == NAME:
            reg.values[(RUN, NAME)] = (foreign, reg.REG_SZ)
        return real_delete(subkey, before, name)

    monkeypatch.setattr(startup, "_commit_delete", swap_then_delete)
    with pytest.raises(OSError) as caught:
        startup.set_enabled(False)
    assert "恢复" in str(caught.value) or "未关闭" in str(caught.value)
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == command
    assert _named(reg, NAME)[0] == foreign


def _inject_legacy_during_retire(reg, monkeypatch, command, kind=None, approved=None):
    real = startup._retire_legacy
    stored_kind = reg.REG_SZ if kind is None else kind

    def inject(*args, **kwargs):
        _put_named(reg, NAME, command, stored_kind, approved=approved)
        return real(*args, **kwargs)

    monkeypatch.setattr(startup, "_retire_legacy", inject)


def _launching_names():
    return [
        name for name in (NAME, startup.PORTABLE_RUN_VALUE)
        if startup._name_launches(name)
    ]


@pytest.mark.parametrize("prefix", ["\\\\?\\", "\\\\.\\"])
def test_unproven_legacy_appearing_during_portable_enable_rolls_back(
        reg, win, monkeypatch, prefix):
    """External \\\\?\\ / \\\\.\\ of this copy after the new portable value is committed.

    That command still starts this copy, so the new value cannot stay. The
    external write is left unchanged.
    """
    _windows_portable(monkeypatch)
    monkeypatch.setattr(startup, "_launch_target_exists", lambda _path: True)
    injected = _command(prefix + EXE, "--minimized")
    _inject_legacy_during_retire(reg, monkeypatch, injected)
    with pytest.raises(OSError) as caught:
        startup.apply_checkbox(True, saved=False, explicit=True)
    assert "无法去掉旧的登录值名" in str(caught.value)
    assert "已恢复" in str(caught.value)
    assert "无法恢复" not in str(caught.value)
    assert _named(reg, NAME) == (injected, reg.REG_SZ)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    assert (APPROVED, startup.PORTABLE_RUN_VALUE) not in reg.values
    assert _launching_names() == [NAME]


def test_foreign_legacy_appearing_during_portable_enable_rolls_back(
        reg, win, tmp_path, monkeypatch):
    _windows_portable(monkeypatch)
    other = _real_exe(tmp_path, "另一份")
    injected = _command(str(other), "--minimized")
    _inject_legacy_during_retire(reg, monkeypatch, injected)
    with pytest.raises(OSError) as caught:
        startup.apply_checkbox(True, saved=False, explicit=True)
    assert "已恢复" in str(caught.value)
    assert _named(reg, NAME) == (injected, reg.REG_SZ)
    assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
    assert _launching_names() == []


def test_disabled_unproven_legacy_during_enable_is_left_and_does_not_block(
        reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    monkeypatch.setattr(startup, "_launch_target_exists", lambda _path: True)
    injected = _command("\\\\?\\" + EXE, "--minimized")
    _inject_legacy_during_retire(reg, monkeypatch, injected, approved=DISABLED)
    startup.apply_checkbox(True, saved=False, explicit=True)
    assert _named(reg, NAME) == (injected, reg.REG_SZ)
    assert _marker(reg, NAME)[0] == DISABLED
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == _command(EXE, "--minimized")
    assert _launching_names() == [startup.PORTABLE_RUN_VALUE]


def test_normal_plain_legacy_still_migrates_after_unproven_guard(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    command = _command(EXE, "--minimized")
    _put_named(reg, NAME, command, reg.REG_SZ, approved=bytes((2, 0)))
    startup.set_enabled(True)
    assert _named(reg, NAME) is None
    assert _named(reg, startup.PORTABLE_RUN_VALUE)[0] == command
    assert startup.is_enabled() is True


def test_dual_value_unproven_other_is_not_deleted_or_reported_off(reg, win, monkeypatch):
    _windows_portable(monkeypatch)
    monkeypatch.setattr(startup, "_launch_target_exists", lambda _path: True)
    command = _command(EXE, "--minimized")
    extended = _command("\\\\?\\" + EXE, "--minimized")
    _put_named(reg, startup.PORTABLE_RUN_VALUE, command, reg.REG_SZ, approved=bytes((2, 0)))
    _put_named(reg, NAME, extended, reg.REG_SZ, approved=bytes((2, 0)))
    before = dict(reg.values)
    startup.set_enabled(True)
    assert dict(reg.values) == before
    with pytest.raises(OSError) as caught:
        startup.set_enabled(False)
    assert "任务管理器" in str(caught.value)
    assert dict(reg.values) == before
    assert startup.is_enabled() is True


def test_unproven_race_restore_failure_is_not_described_as_restored(reg, win, monkeypatch):
    from mouseshare.i18n import set_language
    _windows_portable(monkeypatch)
    monkeypatch.setattr(startup, "_launch_target_exists", lambda _path: True)
    injected = _command("\\\\?\\" + EXE, "--minimized")
    original_delete = reg.DeleteValue
    _inject_legacy_during_retire(reg, monkeypatch, injected)

    def scenario():
        reg.values.clear()

        def delete(key, name):
            if key.subkey == RUN and name == startup.PORTABLE_RUN_VALUE:
                raise PermissionError("denied restore")
            return original_delete(key, name)

        reg.DeleteValue = delete
        with pytest.raises(OSError) as caught:
            startup.apply_checkbox(True, saved=False, explicit=True)
        assert _named(reg, NAME) == (injected, reg.REG_SZ)
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is not None
        return str(caught.value)

    try:
        set_language("en")
        english = scenario()
        assert "could not restore" in english
        assert "restored the login item" not in english
        set_language("zh_CN")
        chinese = scenario()
        assert "无法恢复" in chinese
        assert "已恢复" not in chinese
    finally:
        set_language("zh_CN")
        reg.DeleteValue = original_delete


def test_unproven_race_save_does_not_keep_the_new_value(
        reg, win, tmp_path, app, monkeypatch):
    _windows_portable(monkeypatch)
    monkeypatch.setattr(startup, "_launch_target_exists", lambda _path: True)
    injected = _command("\\\\?\\" + EXE, "--minimized")
    _inject_legacy_during_retire(reg, monkeypatch, injected)
    window = _window(tmp_path, False)
    try:
        window.startup.setChecked(True)
        window.save_settings()
        assert "设置已保存" not in window.notice_label.text()
        assert "已恢复" in window.notice_label.text()
        assert "无法恢复" not in window.notice_label.text()
        assert _named(reg, NAME) == (injected, reg.REG_SZ)
        assert _named(reg, startup.PORTABLE_RUN_VALUE) is None
        assert window.startup.isChecked() is True
        assert Settings(window.settings.directory).get("startup") is False
    finally:
        window.shutdown()
        window.close()
