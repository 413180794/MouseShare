"""Keep legacy assertions deterministic; locale-specific tests select their own locale."""
import ctypes
import importlib.util
from pathlib import Path
from unittest.mock import Mock

import pytest

from mouseshare.i18n import set_language


@pytest.fixture(autouse=True)
def app_message_locale():
    set_language('zh_CN')
    yield
    set_language('zh_CN')


@pytest.fixture(autouse=True)
def dispose_demo_windows():
    """Avoid restyling closed windows and running their timers in later UI tests."""
    yield
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication
    if isinstance(QApplication.instance(), QApplication):
        for window in QApplication.topLevelWidgets():
            if getattr(window, "demo", False) and getattr(window, "closed", False):
                window.deleteLater()
                QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)


@pytest.fixture
def windows_hooks(monkeypatch):
    # Load an isolated copy with no native calls, including on non-Windows CI.
    spec = importlib.util.spec_from_file_location("mouseshare.input._action_test",
                                                 Path(__file__).resolve().parents[1] / "mouseshare/input/windows.py")
    native = importlib.util.module_from_spec(spec)
    with monkeypatch.context() as mock:
        mock.setattr(ctypes, "WinDLL", Mock(), raising=False)
        mock.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
        spec.loader.exec_module(native)
    native.WindowsCursorShield = Mock()
    native._is_process_elevated = lambda: False
    native.U.CallNextHookEx.return_value = 0
    return native
