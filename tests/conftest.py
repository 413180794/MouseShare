"""Keep legacy assertions deterministic; locale-specific tests select their own locale."""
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
