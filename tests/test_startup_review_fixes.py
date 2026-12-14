"""Regression coverage for the Windows portable login-startup settings.

Fake registry, temporary settings, and an offscreen Qt platform only.
These tests do not read the host registry, LaunchAgents, or user settings.
"""
import ntpath
import random
import subprocess
import types

import pytest
from PySide6.QtWidgets import QSystemTrayIcon

import mouseshare.startup as startup
from mouseshare.config import Settings
from test_windows_startup import (
    APPROVED,
    NAME,
    PORTABLE,
    RUN,
    _get,
    _put,
    _window,
)

import test_windows_startup as login

app, reg, win = login.app, login.reg, login.win

ENABLED = bytes((2,) + (0,) * 11)
DISABLED = bytes((3,) + (0,) * 11)
POLICY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"


def _enabled_window(reg, tmp_path):
    startup.set_enabled(True)
    return _window(tmp_path, True)


def _hint_text(window):
    label = getattr(window, "startup_hint", None)
    visible = label.text() if label is not None else ""
    return window.startup.toolTip(), visible


def _close(window):
    window.shutdown()
    window.close()


def test_c1_unrelated_save_does_not_reenable_external_disable(reg, win, tmp_path, app):
    window = _enabled_window(reg, tmp_path)
    try:
        assert window.startup.isChecked() is True
        _put(reg, APPROVED, DISABLED, reg.REG_BINARY)
        window.device_name.setText("只改名称")
        window.save_settings()
        assert _get(reg, APPROVED)[0][0] % 2 == 1
        assert Settings(window.settings.directory).get("name") == "只改名称"
    finally:
        _close(window)


def test_c2_unrelated_save_does_not_rebuild_removed_login_item(reg, win, tmp_path, app):
    window = _enabled_window(reg, tmp_path)
    try:
        del reg.values[(RUN, NAME)]
        window.device_name.setText("只改名称")
        window.save_settings()
        assert _get(reg, RUN) is None
        assert Settings(window.settings.directory).get("name") == "只改名称"
    finally:
        _close(window)


def test_c3_foreign_takeover_does_not_block_unrelated_settings(reg, win, tmp_path, app):
    window = _enabled_window(reg, tmp_path)
    other = tmp_path / "other" / "MouseShare.exe"
    other.parent.mkdir()
    other.write_bytes(b"x")
    try:
        _put(reg, RUN, subprocess.list2cmdline([str(other), "--minimized"]), reg.REG_SZ)
        window.device_name.setText("只改名称")
        window.save_settings()
        assert Settings(window.settings.directory).get("name") == "只改名称"
        assert _get(reg, RUN)[0] == subprocess.list2cmdline([str(other), "--minimized"])
    finally:
        _close(window)


def test_c4_tick_then_close_without_saving_changes_nothing(reg, win, tmp_path, app, monkeypatch):
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    window = _window(tmp_path, False)
    try:
        window.show()
        window.startup.setChecked(True)
        window.close()
        assert not window.isVisible()
        assert _get(reg, RUN) is None
        assert Settings(window.settings.directory).get("startup") is False
        assert window.startup.isChecked() is True
        assert any(button.isEnabled() for button in window.save_buttons)
    finally:
        _close(window)


def test_c5_partial_write_restores_the_previous_run_value(reg, win):
    original = reg.SetValueEx

    def flaky(key, name, reserved, kind, value):
        if key.subkey == APPROVED:
            raise PermissionError("denied")
        return original(key, name, reserved, kind, value)

    reg.SetValueEx = flaky
    with pytest.raises(OSError):
        startup.apply_checkbox(True, saved=False)
    assert _get(reg, RUN) is None


def test_c6_same_program_different_arguments_is_not_described_as_missing(reg, win, tmp_path, app):
    _put(reg, RUN, subprocess.list2cmdline([PORTABLE]), reg.REG_SZ)
    checked, hint = startup.checkbox_state(True)
    assert checked is False
    assert "不存在" not in hint
    assert "参数" in hint
    window = _window(tmp_path, True)
    try:
        tooltip, visible = _hint_text(window)
        assert "不存在" not in tooltip and "参数" in tooltip
        window.show()
        window.stack.setCurrentIndex(1)
        app.processEvents()
        assert window.startup_hint.isVisible() and "参数" in visible
    finally:
        _close(window)


def test_c7_expand_sz_other_install_is_foreign_not_stale(reg, win, tmp_path, monkeypatch):
    other = tmp_path / "pf" / "MouseShare.exe"
    other.parent.mkdir()
    other.write_bytes(b"x")
    monkeypatch.setenv("TEST_PF", str(other.parent))
    _put(reg, RUN, '"%TEST_PF%/MouseShare.exe" --minimized', reg.REG_EXPAND_SZ)
    assert startup.registration_status() == "foreign"


def test_expand_sz_chinese_space_path_is_protected(reg, win, tmp_path, monkeypatch):
    other = tmp_path / "程序 文件" / "MouseShare.exe"
    other.parent.mkdir()
    other.write_bytes(b"x")
    monkeypatch.setenv("TEST_DIR", str(other.parent))
    command = '"%TEST_DIR%/MouseShare.exe" --minimized'
    _put(reg, RUN, command, reg.REG_EXPAND_SZ)
    assert startup.registration_status() == "foreign"
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert _get(reg, RUN) == (command, reg.REG_EXPAND_SZ)


def test_unexpanded_environment_variable_is_not_treated_as_missing(reg, win):
    command = r'"%TEST_MISSING%\鼠标 共享\MouseShare.exe" --minimized'
    _put(reg, RUN, command, reg.REG_EXPAND_SZ)
    assert startup.registration_status() == "unresolved"
    startup.set_enabled(False)
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert _get(reg, RUN) == (command, reg.REG_EXPAND_SZ)


def test_c8_split_roundtrip_fuzz_covers_chinese_spaces():
    rnd = random.Random(7)
    alphabet = list('ab \\"\t中文')
    for _ in range(4000):
        args = []
        for _ in range(rnd.randint(1, 3)):
            length = rnd.randint(1, 7)
            args.append("".join(rnd.choice(alphabet) for _ in range(length)))
        assert startup.split_command_line(subprocess.list2cmdline(args)) == args, args


def test_c9_windows_path_semantics_case_and_slashes(reg, win, monkeypatch):
    monkeypatch.setattr(startup, "os", types.SimpleNamespace(path=ntpath, environ={}))
    _put(reg, RUN, '"c:/用户/桌面/鼠标 共享/mouseshare.EXE" --minimized', reg.REG_SZ)
    assert startup.registration_status() == "current"


def test_c14_non_windows_matrix(monkeypatch, tmp_path):
    monkeypatch.setattr(startup, "_windows", lambda: False)
    monkeypatch.setattr(startup.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = tmp_path / "autostart" / "mouseshare.desktop"
    startup.apply_checkbox(False, saved=False)
    assert not path.exists()
    startup.apply_checkbox(True, saved=False)
    assert path.exists()
    startup.apply_checkbox(True, saved=True)
    assert path.exists()
    startup.apply_checkbox(False, saved=True)
    assert not path.exists()
    assert startup.checkbox_state(True) == (True, "")
    assert startup.checkbox_state(False) == (False, "")
    assert startup.is_enabled() is None


def test_c14b_macos_unapplications_frozen_still_refused(monkeypatch, tmp_path):
    monkeypatch.setattr(startup, "_windows", lambda: False)
    monkeypatch.setattr(startup.sys, "platform", "darwin")
    monkeypatch.setattr(startup.sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        startup.sys, "executable", str(tmp_path / "Downloads/MouseShare.app/Contents/MacOS/MouseShare"))
    monkeypatch.setattr(startup.Path, "home", lambda: tmp_path)
    with pytest.raises(OSError):
        startup.apply_checkbox(True, saved=False)
    assert not (tmp_path / "Library").exists()


def test_linux_ui_save_changes_startup_only_after_an_explicit_toggle(monkeypatch, tmp_path, app):
    monkeypatch.setattr(startup, "_windows", lambda: False)
    monkeypatch.setattr(startup.sys, "platform", "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    window = _window(tmp_path, False)
    path = tmp_path / "xdg" / "autostart" / "mouseshare.desktop"
    try:
        window.device_name.setText("只改名称")
        window.save_settings()
        assert not path.exists()
        assert Settings(window.settings.directory).get("name") == "只改名称"
        window.startup.setChecked(True)
        window.save_settings()
        assert path.exists() and "--minimized" in path.read_text(encoding="utf-8")
        window.device_name.setText("再改名称")
        window.save_settings()
        text = path.read_text(encoding="utf-8")
        path.write_text("edited\n", encoding="utf-8")
        window.save_settings()
        assert path.read_text(encoding="utf-8") == "edited\n"
        assert "--minimized" in text
        window.startup.setChecked(False)
        window.save_settings()
        assert not path.exists()
    finally:
        _close(window)


@pytest.mark.parametrize(
    "first,disabled",
    [(0, False), (1, True), (2, False), (3, True), (5, True), (6, False), (7, True)],
)
def test_d1_approved_parity(reg, win, first, disabled):
    _put(reg, RUN, subprocess.list2cmdline(startup.command()), reg.REG_SZ)
    _put(reg, APPROVED, bytes((first,) + (0,) * 11), reg.REG_BINARY)
    assert startup.is_enabled() is (not disabled)


def test_d2_same_exe_extra_arguments_is_not_current(reg, win):
    _put(reg, RUN, subprocess.list2cmdline([PORTABLE, "--minimized", "--demo"]), reg.REG_SZ)
    assert startup.registration_status() == "mismatch"
    assert startup.is_enabled() is False


def test_d3_explicit_tick_save_reenables_a_user_disabled_item(reg, win, tmp_path, app):
    _put(reg, RUN, subprocess.list2cmdline(startup.command()), reg.REG_SZ)
    _put(reg, APPROVED, bytes((3,) + (0,) * 11), reg.REG_BINARY)
    window = _window(tmp_path, True)
    try:
        assert window.startup.isChecked() is False
        window.startup.setChecked(True)
        window.save_settings()
        assert _get(reg, APPROVED)[0][0] % 2 == 0
        assert startup.is_enabled() is True
        assert Settings(window.settings.directory).get("startup") is True
    finally:
        _close(window)


def test_d4_registry_read_errors_only_block_explicit_changes(reg, win, monkeypatch):
    def boom():
        raise PermissionError("denied")

    monkeypatch.setattr(startup, "registration_status", boom)
    assert startup.checkbox_state(True) == (True, "")
    startup.apply_checkbox(True, saved=True)
    startup.apply_checkbox(False, saved=False)
    with pytest.raises(OSError):
        startup.apply_checkbox(True, saved=False)
    with pytest.raises(OSError):
        startup.apply_checkbox(False, saved=True)


def test_stale_registration_hint_is_visible_without_hover(reg, win, tmp_path, app):
    _put(reg, RUN, r"D:\旧位置\MouseShare.exe", reg.REG_SZ)
    window = _window(tmp_path, True)
    try:
        assert window.startup.isChecked() is False
        tooltip, visible = _hint_text(window)
        assert "不存在" in tooltip and "不存在" in visible
        window.show()
        window.stack.setCurrentIndex(1)
        app.processEvents()
        assert window.startup_hint.isVisible()
    finally:
        _close(window)


def test_toggle_cancel_and_reopen_keeps_the_unsaved_choice(reg, win, tmp_path, app, monkeypatch):
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    window = _window(tmp_path, False)
    try:
        window.show()
        window.startup.setChecked(True)
        window.device_name.setText("草稿 名称")
        window.close()
        assert _get(reg, RUN) is None
        window.show_normal()
        assert window.startup.isChecked() is True
        assert window.device_name.text() == "草稿 名称"
        assert _get(reg, RUN) is None
        tooltip, visible = _hint_text(window)
        assert "保存" in visible or "保存" in tooltip
        assert "保存" in window.notice_label.text()
        window.startup.setChecked(False)
        window.show_normal()
        assert window.startup.isChecked() is False
        assert window.device_name.text() == "草稿 名称"
        assert _get(reg, RUN) is None
        window.save_settings()
        assert Settings(window.settings.directory).get("name") == "草稿 名称"
        assert Settings(window.settings.directory).get("startup") is False
        assert _get(reg, RUN) is None
    finally:
        _close(window)


def test_reopen_refreshes_external_disable_and_keeps_other_edits(reg, win, tmp_path, app, monkeypatch):
    monkeypatch.setattr(QSystemTrayIcon, "isSystemTrayAvailable", staticmethod(lambda: True))
    window = _enabled_window(reg, tmp_path)
    try:
        window.show()
        window.device_name.setText("草稿 名称")
        window.close()
        _put(reg, APPROVED, DISABLED, reg.REG_BINARY)
        window.show_normal()
        assert window.device_name.text() == "草稿 名称"
        assert window.startup.isChecked() is False
        assert "保存" in window.notice_label.text()
        window.save_settings()
        assert _get(reg, APPROVED)[0][0] % 2 == 1
        assert Settings(window.settings.directory).get("name") == "草稿 名称"
        assert startup.is_enabled() is False
    finally:
        _close(window)


def test_explicit_enable_rechecks_a_foreign_install(reg, win, tmp_path, app):
    window = _window(tmp_path, False)
    other = tmp_path / "并存" / "MouseShare.exe"
    other.parent.mkdir()
    other.write_bytes(b"x")
    quoted = subprocess.list2cmdline([str(other), "--minimized"])
    try:
        window.startup.setChecked(True)
        _put(reg, RUN, quoted, reg.REG_SZ)
        window.device_name.setText("想开启这份")
        window.save_settings()
        assert _get(reg, RUN) == (quoted, reg.REG_SZ)
        assert Settings(window.settings.directory).get("startup") is False
        assert Settings(window.settings.directory).get("name") == "这台电脑"
        notice = window.notice_label.text()
        assert "占用" in notice or "覆盖" in notice
        assert "设置已保存" not in notice
    finally:
        _close(window)


def test_policy_blocks_explicit_enable_and_does_not_block_other_settings(reg, win, tmp_path, app):
    reg.keys.add(POLICY)
    reg.values[(POLICY, "DisableCurrentUserRun")] = (1, 4)
    window = _window(tmp_path, False)
    try:
        window.device_name.setText("只改名称")
        window.save_settings()
        assert Settings(window.settings.directory).get("name") == "只改名称"
        assert _get(reg, RUN) is None
        window.startup.setChecked(True)
        window.save_settings()
        assert _get(reg, RUN) is None
        assert Settings(window.settings.directory).get("startup") is False
        assert "策略" in window.notice_label.text()
        assert "设置已保存" not in window.notice_label.text()
    finally:
        _close(window)


def test_policy_does_not_allow_clearing_a_user_disable(reg, win, tmp_path, app):
    current = subprocess.list2cmdline(startup.command())
    _put(reg, RUN, current, reg.REG_SZ)
    _put(reg, APPROVED, DISABLED, reg.REG_BINARY)
    reg.keys.add(POLICY)
    reg.values[(POLICY, "DisableCurrentUserRun")] = (1, 4)
    window = _window(tmp_path, False)
    try:
        window.startup.setChecked(True)
        window.save_settings()
        assert _get(reg, RUN)[0] == current
        assert _get(reg, APPROVED)[0] == DISABLED
        assert "策略" in window.notice_label.text()
        assert startup.is_enabled() is False
    finally:
        _close(window)


def test_partial_write_restores_expand_sz_type(reg, win):
    original = r"D:\旧位置\MouseShare.exe"
    approved = bytes((6,) + (1,) * 11)
    _put(reg, RUN, original, reg.REG_EXPAND_SZ)
    _put(reg, APPROVED, approved, reg.REG_BINARY)
    original_set = reg.SetValueEx

    def flaky(key, name, reserved, kind, value):
        if key.subkey == APPROVED:
            raise PermissionError("denied")
        return original_set(key, name, reserved, kind, value)

    reg.SetValueEx = flaky
    with pytest.raises(OSError) as caught:
        startup.set_enabled(True)
    assert "已恢复" in str(caught.value)
    assert _get(reg, RUN) == (original, reg.REG_EXPAND_SZ)
    assert _get(reg, APPROVED) == (approved, reg.REG_BINARY)


def test_readback_failure_rolls_back_and_is_not_reported_as_success(reg, win, monkeypatch):
    real = startup.registration_status
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] >= 2:
            raise OSError("readback")
        return real()

    monkeypatch.setattr(startup, "registration_status", flaky)
    with pytest.raises(OSError) as caught:
        startup.set_enabled(True)
    assert "读回" in str(caught.value)
    assert _get(reg, RUN) is None
    assert _get(reg, APPROVED) is None


def test_verification_mismatch_rolls_back(reg, win, monkeypatch):
    real = startup.registration_status
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] >= 2:
            return "disabled"
        return real()

    monkeypatch.setattr(startup, "registration_status", flaky)
    with pytest.raises(OSError) as caught:
        startup.apply_checkbox(True, saved=False)
    assert "验证" in str(caught.value)
    assert _get(reg, RUN) is None


def test_rollback_failure_is_explicit_and_not_a_false_success(reg, win, tmp_path, app):
    original_set = reg.SetValueEx

    def flaky_set(key, name, reserved, kind, value):
        if key.subkey == APPROVED:
            raise PermissionError("denied")
        return original_set(key, name, reserved, kind, value)

    def flaky_delete(key, name):
        raise PermissionError("rollback denied")

    reg.SetValueEx = flaky_set
    reg.DeleteValue = flaky_delete
    window = _window(tmp_path, False)
    try:
        window.startup.setChecked(True)
        window.device_name.setText("不应保存")
        window.save_settings()
        notice = window.notice_label.text()
        assert "无法恢复" in notice
        assert "设置已保存" not in notice
        assert Settings(window.settings.directory).get("name") == "这台电脑"
        assert Settings(window.settings.directory).get("startup") is False
        assert _get(reg, RUN) is not None
    finally:
        _close(window)


def test_concurrent_third_party_change_is_not_overwritten(reg, win, tmp_path):
    other = tmp_path / "第三方" / "MouseShare.exe"
    other.parent.mkdir()
    other.write_bytes(b"x")
    quoted = subprocess.list2cmdline([str(other), "--minimized"])
    real = startup._read_named_value
    seen = {"run": 0}

    def wrapped(subkey, name=NAME):
        found = real(subkey, name)
        if subkey == RUN and name == NAME:
            seen["run"] += 1
            if seen["run"] == 2:
                _put(reg, RUN, quoted, reg.REG_SZ)
        return found

    startup._read_named_value = wrapped
    try:
        with pytest.raises(OSError) as caught:
            startup.set_enabled(True)
        assert "未覆盖" in str(caught.value) or "其他程序" in str(caught.value)
        assert _get(reg, RUN) == (quoted, reg.REG_SZ)
        assert _get(reg, APPROVED) is None
    finally:
        startup._read_named_value = real
