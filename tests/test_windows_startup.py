"""Windows login-startup rules, executed with a fake registry and isolated settings.

These tests never open the host registry, LaunchAgents, or a real desktop session.
"""
import os
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

import mouseshare.startup as startup
from mouseshare.app import MainWindow
from mouseshare.config import Settings
from mouseshare.security import Identity
from mouseshare.ui import apply_theme

RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
NAME = "MouseShare"
PORTABLE = r"C:\用户\桌面\鼠标 共享\MouseShare.exe"


class FakeWinreg:
    REG_SZ = 1
    REG_EXPAND_SZ = 2
    REG_BINARY = 3
    HKEY_CURRENT_USER = 1
    KEY_SET_VALUE = 2

    def __init__(self):
        self.values = {}
        self.keys = {RUN}
        self.writes = []
        self.fail_writes = False

    def OpenKey(self, root, subkey, *args):
        if subkey not in self.keys:
            raise FileNotFoundError(subkey)
        return _Key(self, subkey)

    def CreateKey(self, root, subkey):
        self.keys.add(subkey)
        return _Key(self, subkey)

    def QueryValueEx(self, key, name):
        try:
            return self.values[(key.subkey, name)]
        except KeyError:
            raise FileNotFoundError(name) from None

    def SetValueEx(self, key, name, reserved, kind, value):
        if self.fail_writes:
            raise PermissionError("access denied")
        self.writes.append((key.subkey, name, kind, value))
        self.values[(key.subkey, name)] = (value, kind)

    def DeleteValue(self, key, name):
        try:
            del self.values[(key.subkey, name)]
        except KeyError:
            raise FileNotFoundError(name) from None


class _Key:
    def __init__(self, reg, subkey):
        self.reg = reg
        self.subkey = subkey

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _put(fake, subkey, value, kind):
    fake.keys.add(subkey)
    fake.values[(subkey, NAME)] = (value, kind)


def _get(fake, subkey):
    return fake.values.get((subkey, NAME))


@pytest.fixture
def reg(monkeypatch, tmp_path):
    """Fake registry and a portable executable. Does not flip sys.platform.

    UI construction on macOS calls Windows-only ctypes when sys.platform is
    win32, so Windows behavior is selected through startup._windows when the
    implementation provides it. Unit tests that run before that hook use `win`.
    """
    fake = FakeWinreg()
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(startup.sys, "frozen", True, raising=False)
    monkeypatch.setattr(startup.sys, "executable", PORTABLE, raising=False)
    monkeypatch.setattr(startup.Path, "home", lambda: tmp_path / "home")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    if hasattr(startup, "_windows"):
        monkeypatch.setattr(startup, "_windows", lambda: True)
    return fake


@pytest.fixture
def win(reg, monkeypatch):
    if not hasattr(startup, "_windows"):
        monkeypatch.setattr(startup.sys, "platform", "win32")
    return reg


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    apply_theme(instance)
    yield instance


def _window(tmp_path, startup_flag):
    directory = tmp_path / "config"
    settings = Settings(directory)
    settings.set(startup=startup_flag, language="zh_CN", name="这台电脑")
    window = MainWindow(settings, Identity(directory), demo=True)
    return window


def test_explicit_enable_quotes_unicode_spaces_and_minimized_tray_command(reg, win):
    assert startup.command() == [PORTABLE, "--minimized"]
    assert startup.is_enabled() is False
    startup.set_enabled(True)
    expected = subprocess.list2cmdline([PORTABLE, "--minimized"])
    assert _get(reg, RUN) == (expected, reg.REG_SZ)
    assert expected.startswith('"') and "--minimized" in expected
    assert startup.is_enabled() is True
    reg.writes.clear()
    startup.set_enabled(True)
    assert reg.writes == []
    startup.set_enabled(False)
    assert _get(reg, RUN) is None
    assert startup.is_enabled() is False


def test_moved_portable_path_stays_until_the_user_enables_this_copy(reg, win):
    old = r"D:\旧位置\MouseShare\MouseShare.exe"
    _put(reg, RUN, old, reg.REG_SZ)
    assert startup.is_enabled() is False
    startup.set_enabled(False)
    assert _get(reg, RUN)[0] == old
    startup.set_enabled(True)
    assert _get(reg, RUN)[0] == subprocess.list2cmdline(startup.command())
    assert startup.is_enabled() is True


def test_existing_other_install_is_not_replaced_or_removed(reg, win, tmp_path):
    installer = tmp_path / "Program Files" / "MouseShare" / "MouseShare.exe"
    installer.parent.mkdir(parents=True)
    installer.write_bytes(b"installed")
    portable = tmp_path / "桌面" / "鼠标 共享" / "MouseShare.exe"
    portable.parent.mkdir(parents=True)
    portable.write_bytes(b"portable")
    startup.sys.executable = str(portable)
    quoted = subprocess.list2cmdline([str(installer), "--minimized"])
    _put(reg, RUN, quoted, reg.REG_SZ)
    assert Path(installer).is_file()
    assert startup.is_enabled() is False
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert _get(reg, RUN)[0] == quoted
    startup.set_enabled(False)
    assert _get(reg, RUN)[0] == quoted


def test_user_disabled_entry_is_not_enabled_and_is_left_unchanged(reg, win):
    current = subprocess.list2cmdline(startup.command())
    _put(reg, RUN, current, reg.REG_SZ)
    _put(reg, APPROVED, bytes((3, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0)), reg.REG_BINARY)
    assert startup.is_enabled() is False
    startup.set_enabled(False)
    assert _get(reg, RUN)[0] == current
    assert _get(reg, APPROVED)[0][0] == 3
    startup.set_enabled(True)
    assert startup.is_enabled() is True
    assert _get(reg, APPROVED)[0][0] % 2 == 0


def test_write_failure_does_not_publish_a_startup_value(reg, win):
    reg.fail_writes = True
    with pytest.raises(OSError):
        startup.set_enabled(True)
    assert _get(reg, RUN) is None
    assert startup.is_enabled() is False


def test_opening_settings_reads_the_registry_instead_of_the_saved_checkbox(reg, tmp_path, app):
    _put(reg, RUN, r"D:\旧位置\MouseShare.exe", reg.REG_SZ)
    window = _window(tmp_path, True)
    try:
        assert window.startup.isChecked() is False
        assert "不存在" in window.startup.toolTip()
        assert not any(button.isEnabled() for button in window.save_buttons)
        before = _get(reg, RUN)[0]
        window.device_name.setText("新的名称")
        window.save_settings()
        assert _get(reg, RUN)[0] == before
        assert Settings(window.settings.directory).get("startup") is False
        window.startup.setChecked(True)
        window.save_settings()
        assert _get(reg, RUN)[0] == subprocess.list2cmdline(startup.command())
        assert startup.is_enabled() is True
    finally:
        window.shutdown()
        window.close()


def test_save_does_not_rebuild_user_disabled_or_foreign_registration(reg, tmp_path, app):
    current = subprocess.list2cmdline([PORTABLE, "--minimized"])
    _put(reg, RUN, current, reg.REG_SZ)
    _put(reg, APPROVED, bytes((3, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0)), reg.REG_BINARY)
    window = _window(tmp_path, True)
    try:
        assert window.startup.isChecked() is False
        assert "禁用" in window.startup.toolTip()
        window.device_name.setText("只改名称")
        window.save_settings()
        assert _get(reg, RUN)[0] == current
        assert _get(reg, APPROVED)[0][0] == 3
    finally:
        window.shutdown()
        window.close()

    installer = tmp_path / "other" / "MouseShare.exe"
    installer.parent.mkdir()
    installer.write_bytes(b"other")
    quoted = subprocess.list2cmdline([str(installer), "--minimized"])
    reg.values.pop((APPROVED, NAME), None)
    _put(reg, RUN, quoted, reg.REG_SZ)
    window = _window(tmp_path, False)
    try:
        assert window.startup.isChecked() is False
        assert "不会覆盖" in window.startup.toolTip()
        window.startup.setChecked(True)
        window.device_name.setText("想开启这份")
        window.save_settings()
        assert _get(reg, RUN)[0] == quoted
        assert Settings(window.settings.directory).get("startup") is False
        assert "占用" in window.notice_label.text() or "覆盖" in window.notice_label.text()
    finally:
        window.shutdown()
        window.close()


def test_unchecked_save_removes_only_the_current_registration(reg, win, tmp_path, app):
    startup.set_enabled(True)
    window = _window(tmp_path, False)
    try:
        assert window.startup.isChecked() is True
        window.startup.setChecked(False)
        window.save_settings()
        assert _get(reg, RUN) is None
        assert startup.is_enabled() is False
        assert Settings(window.settings.directory).get("startup") is False
    finally:
        window.shutdown()
        window.close()


def test_non_windows_save_still_changes_startup_only_when_the_checkbox_changes(monkeypatch, tmp_path):
    monkeypatch.setattr(startup.sys, "platform", "linux")
    if hasattr(startup, "_windows"):
        monkeypatch.setattr(startup, "_windows", lambda: False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = tmp_path / "autostart" / "mouseshare.desktop"
    path.parent.mkdir(parents=True)
    path.write_text("keep\n", encoding="utf-8")
    startup.apply_checkbox(False, saved=False)
    assert path.read_text(encoding="utf-8") == "keep\n"
    startup.apply_checkbox(True, saved=False)
    assert path.exists() and "--minimized" in path.read_text(encoding="utf-8")
    startup.apply_checkbox(True, saved=True)
    text = path.read_text(encoding="utf-8")
    path.write_text("edited\n", encoding="utf-8")
    startup.apply_checkbox(True, saved=True)
    assert path.read_text(encoding="utf-8") == "edited\n"
    assert "--minimized" in text


def test_tray_launch_stays_hidden_until_the_user_opens_it(reg, tmp_path, app):
    window = _window(tmp_path, False)
    try:
        assert window.tray is not None
        assert not window.isVisible()
        window.show_normal()
        assert window.isVisible()
    finally:
        window.shutdown()
        window.close()
    source = Path(startup.__file__).resolve().parent.joinpath("app.py").read_text(encoding="utf-8")
    assert '--minimized' in source and "if not args.minimized:" in source
