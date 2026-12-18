"""UI reorganizations must preserve saved pairing and all sharing controls."""
import json
import ntpath
import re
import os
import time
from types import SimpleNamespace
from pathlib import Path
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from mouseshare import remote_actions_ui
from mouseshare.app import MainWindow
from mouseshare.config import Settings
from mouseshare.remote_actions_ui import ActionsDialog, RuleEditor
from mouseshare.security import Identity
from mouseshare.ui import apply_theme


@pytest.fixture(scope="module")
def app():
    instance = QApplication.instance() or QApplication([])
    apply_theme(instance)
    yield instance


@pytest.fixture
def window(app, tmp_path):
    settings = Settings(tmp_path)
    settings.set(language='zh_CN', peers={"a" * 64: {"name": "Paired PC", "host": "192.168.1.20", "port": 24872}})
    window = MainWindow(settings, Identity(tmp_path), demo=True)
    yield window
    window.shutdown()
    window.close()


@pytest.mark.parametrize("language", ["zh_CN", "en"])
def test_remote_actions_preferences_and_editor(window, app, language):
    window.language_choice.setCurrentIndex(window.language_choice.findData(language))
    panel = window.remote_actions_panel
    assert panel.manage.text() == ("管理远程快捷动作" if language == "zh_CN" else "Manage Remote Actions")
    dialog = ActionsDialog(window, window.engine)
    assert not dialog.enabled.isChecked() and not dialog.remove.isEnabled()
    peer = "a" * 64
    editor = RuleEditor(dialog)
    assert editor.peer.currentData() is None
    assert editor.peer.findData("*") > 0 and editor.peer.findData(peer) > 0
    assert editor.key.findData(-1) == editor.key.findData(-2) == -1
    for button in (3, 4, 5):
        editor.key.setCurrentIndex(editor.key.findData(-button))
        assert editor.key.currentData() == -button
        assert not any(check.isEnabled() for check in editor.modifiers.values())
    editor.action.setCurrentIndex(1)
    assert not editor.browse.isHidden()
    editor.action.setCurrentIndex(0)
    editor.target.setText("https://example.org")
    editor.accept()
    assert editor.error.text() and not editor.result()
    editor.peer.setCurrentIndex(editor.peer.findData("*"))
    editor.target.setText("javascript:alert(1)")
    editor.accept()
    assert "https://" in editor.error.text() and not editor.result()
    editor.reject()

    def add():
        draft = dialog.editor
        draft.peer.setCurrentIndex(draft.peer.findData(peer))
        draft.key.setCurrentIndex(draft.key.findData(66))
        draft.modifiers["ctrl"].setChecked(True)
        draft.target.setText("https://example.org/path")
        draft.accept()

    QTimer.singleShot(0, add)
    dialog.edit(new=True)
    assert not dialog.warning.isHidden()
    dialog.enabled.setChecked(True)
    assert dialog.warning.isHidden()
    dialog.enabled.setChecked(False)
    assert dialog.change.isEnabled()
    item = dialog.table.topLevelItem(0)
    assert item.text(1) == "example.org" and item.text(2) == "Ctrl + F9"
    assert "Paired PC" in item.text(4) and item.text(5) == "https://example.org/path"
    assert item.text(3) == ("打开网址" if language == "zh_CN" else "Open URL")
    rid = dialog.rules[0]["id"]

    def edit():
        draft = dialog.editor
        draft.name.setText("Docs")
        draft.enabled.setChecked(False)
        draft.key.setCurrentIndex(draft.key.findData(-4))
        draft.accept()

    QTimer.singleShot(0, edit)
    dialog.change.click()
    dialog.enabled.setChecked(True)
    dialog.accept()
    window.save_settings()
    saved = Settings(window.settings.directory)
    assert saved.get("remote_actions_enabled")
    assert saved.get("remote_actions") == [dict(
        name="Docs", enabled=False, id=rid, trigger=dict(kind="button", button=4),
        peer_id=peer, action_type="open_url", target="https://example.org/path")]
    dialog = ActionsDialog(window, window.engine)
    dialog.table.setCurrentItem(dialog.table.topLevelItem(0))
    dialog.remove.click()
    dialog.accept()
    assert Settings(window.settings.directory).get("remote_actions") == []


@pytest.mark.parametrize("language", ["zh_CN", "en"])
def test_export_diagnostics_from_both_buttons(window, language, monkeypatch, tmp_path):
    window.language_choice.setCurrentIndex(window.language_choice.findData(language))
    dialog = ActionsDialog(window, window.engine)
    expected = "导出诊断日志" if language == "zh_CN" else "Export Diagnostic Log"
    destination = tmp_path / "诊断 report.txt"
    save = Mock(return_value=(str(destination), ""))
    reveal = Mock(return_value=True)
    monkeypatch.setattr(remote_actions_ui.QFileDialog, "getSaveFileName", save)
    monkeypatch.setattr(remote_actions_ui.QDesktopServices, "openUrl", reveal)

    def result(box):
        assert str(destination) in box.text()
        label = "打开所在文件夹" if language == "zh_CN" else "Show in folder"
        next(button for button in box.buttons() if button.text() == label).click()

    monkeypatch.setattr(remote_actions_ui.QMessageBox, "exec", result)
    for button in [window.remote_actions_panel.export, dialog.export]:
        assert button.text() == expected
        button.click()
        assert re.fullmatch(r"MouseShare-diagnostic-\d{8}-\d{6}\.txt", Path(save.call_args.args[2]).name)
        assert json.loads(destination.read_text(encoding="utf-8"))["snapshot"]["device_id"] == window.identity.id
        if os.name == "posix":
            assert destination.stat().st_mode & 0o777 == 0o600
        assert Path(reveal.call_args.args[0].toLocalFile()) == tmp_path
        destination.unlink()
    assert reveal.call_count == save.call_count == 2
    dialog.close()


def test_export_cancellation_failure_and_ownership_change(window, monkeypatch, tmp_path):
    panel, engine = window.remote_actions_panel, window.engine
    save = Mock(return_value=("", ""))
    warning = Mock()
    monkeypatch.setattr(remote_actions_ui.QFileDialog, "getSaveFileName", save)
    monkeypatch.setattr(remote_actions_ui.QMessageBox, "warning", warning)
    panel.export.click()
    warning.assert_not_called()
    save.return_value = (str(tmp_path / "missing" / "report.txt"), "")
    panel.export.click()
    warning.assert_called_once()

    def changed(*args):
        engine.input_epoch += 1
        return str(tmp_path / "report.txt"), ""

    save.side_effect = changed
    panel.export.click()
    assert not (tmp_path / "report.txt").exists()
    panel.update("receiving")
    assert not panel.export.isEnabled()


def test_remote_actions_lock_and_discard_stale_drafts(window, app):
    panel = window.remote_actions_panel
    engine = window.engine
    panel.dialog = ActionsDialog(window, engine)
    panel.dialog.enabled.setChecked(True)
    draft = panel.dialog.editor = RuleEditor(panel.dialog)
    panel.dialog.show()
    draft.show()
    engine.state = "receiving"
    engine.input_epoch += 1
    engine.status()
    app.processEvents()
    assert not panel.manage.isEnabled() and not panel.notice.isHidden()
    assert not panel.dialog.isVisible() and not draft.isVisible()
    assert not panel.dialog.enabled.isEnabled()
    panel.open()
    engine.state = "local"
    engine.status()
    app.processEvents()
    assert panel.manage.isEnabled() and panel.notice.isHidden()
    panel.dialog.accept()
    assert not window.settings.get("remote_actions_enabled")
    panel.dialog = None


def test_remote_actions_enter_saves_padded_url_and_disables_own_modifiers(window, app, monkeypatch):
    dialog = ActionsDialog(window, window.engine)
    editor = RuleEditor(dialog)
    editor.peer.setCurrentIndex(editor.peer.findData("*"))
    for key, family in ((224, "ctrl"), (229, "shift"), (226, "alt"), (231, "meta")):
        check = editor.modifiers[family]
        check.setChecked(True)
        editor.key.setCurrentIndex(editor.key.findData(key))
        assert not check.isChecked() and not check.isEnabled()
        assert sum(box.isEnabled() for box in editor.modifiers.values()) == 3
    browse = Mock(return_value=("", ""))
    monkeypatch.setattr(remote_actions_ui.QFileDialog, "getOpenFileName", browse)
    editor.show()
    editor.target.setFocus()
    app.processEvents()
    assert not editor.browse.autoDefault()
    buttons = editor.findChildren(QPushButton)
    assert [b.text() for b in buttons if b.isDefault()] == ["确定"]
    assert not next(b for b in buttons if b.text() == "取消").autoDefault()
    editor.action.setCurrentIndex(1)
    QTest.keyClick(editor.target, Qt.Key.Key_Return)
    assert not editor.result() and editor.error.text()
    editor.action.setCurrentIndex(0)
    editor.target.setText("  https://example.com/#a=1&b=2  ")
    QTest.keyClick(editor.target, Qt.Key.Key_Return)
    assert editor.result() and editor.rule["target"] == "https://example.com/#a=1&b=2"
    browse.assert_not_called()


def test_remote_actions_windows_picker_filter_and_normalization(window, monkeypatch):
    dialog = ActionsDialog(window, window.engine)
    editor = RuleEditor(dialog)
    editor.action.setCurrentIndex(1)
    choose = Mock(return_value=("C:/Apps/Tool.lnk", ""))
    monkeypatch.setattr(remote_actions_ui, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(remote_actions_ui, "os", SimpleNamespace(path=ntpath))
    monkeypatch.setattr(remote_actions_ui.QFileDialog, "getOpenFileName", choose)
    editor.browse.click()
    assert "*.exe *.lnk" in choose.call_args.args[3]
    assert choose.call_args.kwargs["options"] & remote_actions_ui.QFileDialog.Option.DontResolveSymlinks
    assert editor.target.text() == r"C:\Apps\Tool.lnk"


def test_remote_actions_admin_can_save_without_warnings_in_both_languages(window, monkeypatch):
    panel = window.remote_actions_panel
    assert panel.summary.text() == "已停用 · 已启用规则数 0"
    monkeypatch.setattr(window.backend, "is_elevated", lambda: True)
    notices = []

    def save():
        dialog = panel.dialog
        notices.extend(label.text() for label in dialog.findChildren(QLabel) if label.property("tone") == "warning")
        dialog.enabled.setChecked(True)
        dialog.rules = [dict(id=str(i), enabled=bool(i), peer_id="*", trigger=dict(kind="key", hid=4+i),
                             action_type="open_url", target="https://example.com") for i in range(2)]
        dialog.accept()

    QTimer.singleShot(0, save)
    panel.open()
    assert not notices
    assert panel.summary.text() == "已启用 · 已启用规则数 1"
    window.language_choice.setCurrentIndex(window.language_choice.findData("en"))
    assert panel.summary.text() == "Enabled · Enabled rules 1"
    dialog = ActionsDialog(window, window.engine)
    assert not any("administrator mode" in label.text() for label in dialog.findChildren(QLabel))
    editor = RuleEditor(dialog)
    editor.key.setCurrentIndex(editor.key.findData(230))
    assert editor.key.currentText() == "RAlt"
    assert not editor.modifiers["alt"].isEnabled()
    assert not any(box.isChecked() for box in editor.modifiers.values())


def test_settings_save_keeps_pairing_and_all_options(window, app):
    paired = window.settings.get("peers").copy()
    window.stack.setCurrentIndex(1)
    window.device_name.setText("My desktop")
    window.side.setCurrentIndex(window.side.findData("top"))
    window.speed.setValue(1.5)
    window.swap.setChecked(True)
    window.games.setText("game.exe; another.exe")
    window.save_settings()
    saved = Settings(window.settings.directory)
    assert saved.get("name") == "My desktop"
    assert saved.get("side") == "top" and not hasattr(window, 'dwell')
    assert saved.get("sensitivity") == 1.5 and saved.get("swap_ctrl_meta")
    assert saved.get("game_processes") == ["game.exe", "another.exe"]
    assert saved.get("peers") == paired
    # Validation feedback remains visible on settings/game pages.
    window.device_name.setText("")
    window.save_settings()
    assert all("有效" in label.text() for label in window.saved_labels)


def test_game_and_recovery_controls_keep_engine_commands(window, app):
    state = dict(state="local", ready=True, connected=True, peer_name="Paired PC", peer_available=True,
                 game=True, manual_game=True, auto_reason="", paused=False, error="")
    window.show_status(state)
    assert window.game_button.isChecked() and window.game_page_button.isChecked()
    window.game_page_button.clicked.emit()
    window.pause_button.clicked.emit()
    assert [event["action"] for event in window.engine.events] == ["game", "pause"]
    window.show_status({**state, "game": False, "manual_game": False, "paused": True})
    assert not window.game_button.isChecked() and not window.game_page_button.isChecked()
    assert window.pause_button.text() == "恢复共享"
    window.resize(940, 720)
    window.stack.setCurrentIndex(1)
    window.show()
    app.processEvents()
    footer = window.saved_labels[0].parentWidget()
    assert footer.isVisible() and footer.geometry().bottom() < window.stack.height()


def test_discovery_updates_preserve_selected_accessible_device(window, app):
    peer_id = "a" * 64
    window.refresh_peers()
    button = window.peer_buttons[peer_id]
    window.found_peer(dict(id=peer_id, name="Renamed PC", host="192.168.1.30", port=24872,
                           os="Windows", seen=time.monotonic()))
    for _ in range(3):
        window.refresh_peers()
        app.processEvents()
        assert window.peer_buttons[peer_id] is button
        assert window.selected_id() == peer_id
    assert "Renamed PC" in button.text() and "192.168.1.30" in button.text()
    assert "Renamed PC" in button.accessibleName()
    other = "b" * 64
    window.found_peer(dict(id=other, name="Temporary PC", host="192.168.1.40", port=24872,
                           os="Windows", seen=time.monotonic()))
    window.peers[other]["seen"] -= 10
    window.refresh_peers()
    assert len(window.peer_buttons) == 1 and window.selected_id() == peer_id
    assert window.peer_buttons[peer_id] is button


def test_unsaved_changes_return_after_successful_save_and_survive_network_notice(window, app):
    assert not any(button.isEnabled() for button in window.save_buttons)
    window.device_name.setText("Saved name")
    assert all(button.isEnabled() for button in window.save_buttons)
    window.save_settings()
    assert all(label.text() == "所有更改已保存" for label in window.saved_labels)
    assert not any(button.isEnabled() for button in window.save_buttons)
    window.device_name.setText("Unsaved name")
    window.notice("对方已断开连接")
    assert window.settings.get("name") == "Saved name"
    assert all(label.text() == "有未保存的更改" for label in window.saved_labels)
    assert all(button.isEnabled() for button in window.save_buttons)
    # Returning the form to its saved values clears the pending state.
    window.device_name.setText("Saved name")
    assert not any(button.isEnabled() for button in window.save_buttons)
    window.games.setText("another-game.exe")
    assert all(label.text() == "有未保存的更改" for label in window.saved_labels)


@pytest.mark.parametrize("changes,expected", [
    ({"ready": False}, "权限设置"),
    ({"game": True}, "游戏保护中"),
    ({"paused": True}, "共享已暂停"),
    ({"connected": False}, "连接另一台电脑"),
    ({"peer_available": False}, "对方暂不可用"),
    ({"system_blocked": True}, "恢复桌面"),
])
def test_blocked_home_prompts_next_action_instead_of_crossing_edge(window, changes, expected):
    state = dict(state="local", ready=True, connected=True, peer_name="Paired PC", peer_available=True,
                 game=False, manual_game=False, auto_reason="", paused=False, error="")
    window.show_status({**state, **changes})
    assert expected in window.edge_hint.text()
    assert "180 ms" not in window.edge_hint.text()
    assert window.permission_cta.isHidden() == changes.get("ready", True)


def test_permission_entry_opens_reusable_guide_without_native_prompt(window, app):
    window.check_permissions()
    guide = window.permission_guide
    assert guide.isVisible()
    window.check_permissions()
    assert window.permission_guide is guide
    guide.close()
    assert not guide.timer.isActive()


def test_sharing_preferences_apply_without_touching_pairing_and_form(window, app):
    panel = window.share_panel
    saved = window.settings.get('peers')
    panel.clipboard_enabled.setChecked(False)
    panel.auto_receive.setChecked(True)
    assert window.settings.get('clipboard_sync') is False
    assert window.settings.get('auto_receive_files') is True
    assert window.settings.get('peers') == saved
    assert window.form_values() == window.saved_form
    window.stack.setCurrentIndex(3)
    window.resize(940, 720)
    window.show()
    app.processEvents()
    assert panel.isVisible() and panel.directory.isReadOnly()


def test_transfer_history_keeps_completed_metadata_and_clear_preserves_files(window, app, tmp_path):
    path = tmp_path / 'received.txt'
    path.write_text('keep me')
    panel = window.share_panel
    event = dict(type='transfer', job='example', direction='receive', title=path.name,
                 status='complete', detail='校验通过', total=7, done=7, paths=[str(path)], clipboard=False)
    panel.transfer(event)
    assert panel.history_path.exists()
    assert path.exists() and 'example' in panel.rows
    panel.clear_history()
    assert path.read_text() == 'keep me' and not panel.rows


def test_progress_updates_keep_cancel_target_and_fit_minimum_window(window, app):
    panel = window.share_panel
    window.stack.setCurrentIndex(3)
    window.resize(940, 720)
    event = dict(type='transfer', job='busy', direction='send', title='long-name-' * 20,
                 status='transferring', detail='传输中', total=1000, done=1, paths=[], clipboard=False)
    panel.transfer(event)
    window.show()
    app.processEvents()
    row = panel.rows['busy']
    cancel = row[4].itemAt(0).widget()
    for amount in range(100, 900, 100):
        panel.transfer({**event, 'done': amount})
        app.processEvents()
        assert row[4].itemAt(0).widget() is cancel
    assert panel.width() <= window.stack.width()
    assert panel.files_enabled.height() >= panel.files_enabled.minimumSizeHint().height()


def test_drag_layout_snaps_rejects_overlap_and_keeps_unsaved_remote_draft(window, app):
    from PySide6.QtCore import QPointF
    from mouseshare.topology import Rect
    editor = window.layout_editor
    local, remote = window.identity.id, 'a'*64
    editor.nodes = {local: Rect(0, 0, 320, 180).data(), remote: Rect(320, 0, 320, 180).data()}
    editor.rebuild()
    item = editor.items[remote]
    item.setPos(327, 65)
    editor.finish_drag(item, QPointF(320, 0))
    assert editor.nodes[remote]['x'] == 320 and editor.nodes[remote]['y'] == 65
    item.setPos(100, 0)
    editor.finish_drag(item, QPointF(320, 65))
    assert item.pos() == QPointF(320, 65) and editor.nodes[remote]['x'] == 320
    editor.save_layout()
    queued = window.engine.events[-1]
    assert queued['action'] == 'layout' and queued['layout']['nodes'][remote]['y'] == 65
    editor.applied(dict(queued['layout'], author=remote, revision=8))
    assert editor.dirty and '草稿保留' in editor.feedback.text()
    editor.applied(queued['layout'])
    assert not editor.dirty
    assert window.nav_group.button(4).text() == '屏幕布局'


def test_remote_pointer_is_stable_while_typing_and_updates_on_changes(window, monkeypatch):
    from PySide6.QtCore import QPoint, Qt
    from mouseshare.pointer_ui import QCursor

    ring = window.remote_pointer
    ring.timer.stop()
    window.demo = False
    window.engine.state = 'receiving'
    window.backend.running = True
    pos = QPoint(135, 150)
    monkeypatch.setattr(QCursor, 'pos', lambda: pos)
    ring.refresh()
    assert ring.isVisible()
    assert ring.pos() == QPoint(115, 130)
    calls = []
    for method in ('move', 'update', 'setVisible'):
        original = getattr(ring, method)
        def record(*args, method=method, original=original):
            calls.append(method)
            return original(*args)
        monkeypatch.setattr(ring, method, record)
    for down in (True, True, False):
        window.backend.local_keyboard_reclaims = False
        window.engine.physical(dict(type='key', key=4, down=down))
        ring.refresh()
    assert calls == []
    assert ring.testAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
    pos.setX(-100)
    ring.refresh()
    assert ring.pos() == QPoint(-120, 130) and calls == ['move']
    window.settings.set(pointer_color='#995511')
    ring.refresh()
    assert calls == ['move', 'update']
    ring.refresh()
    assert calls == ['move', 'update']
    window.settings.set(remote_pointer=False)
    ring.refresh()
    assert not ring.isVisible()
    window.settings.set(remote_pointer=True)
    ring.refresh()
    assert ring.isVisible()
    window.engine.state = 'local'
    ring.refresh()
    assert not ring.isVisible()
    window.demo = True


def test_macro_panel_older_and_compatible_peers(window, app, monkeypatch):
    from types import SimpleNamespace
    from mouseshare.macro_engine import FEATURE

    panel = window.macros
    window.stack.setCurrentIndex(5)
    window.show()
    app.processEvents()
    assert window.nav_group.button(5).text() == "跨屏宏"
    assert panel.editor.isVisible() and not panel.approve.isVisible()
    session = SimpleNamespace(connected=True, peer_name="Peer", peer_features=["sharing-v1"])
    monkeypatch.setattr(window.network, "peer_session", lambda peer: session)
    panel.edit("L")
    assert panel.compatibility.isVisible() and not panel.send.isEnabled()
    assert panel.target.count() == 0
    session.peer_features.append(FEATURE)
    panel.refresh_peers()
    assert not panel.compatibility.isVisible() and panel.target.currentIndex() == -1
    panel.target.setCurrentIndex(0)
    assert panel.send.isEnabled()
    for _ in range(20):
        panel.edit(".")
    assert len(panel.plan) == 16
    panel.send.click()
    event = window.engine.events.pop()
    assert event["action"] == "macro_offer" and event["session"] is session
    assert event["plan"] == "L" + "." * 15
    window.engine_event(dict(type="macro_status", text="←", request="one", approve=True))
    assert panel.approve.isVisible() and panel.approve.text() == "仅允许这一次，去选窗口"
    assert not panel.editor.isEnabled() and panel.stop.isEnabled()
    panel.approve.click()
    event = window.engine.events.pop()
    assert event["action"] == "macro_approve" and event["request"] == "one"
    assert not panel.approve.isEnabled()
    panel.stop.click()
    assert window.engine.events.pop()["action"] == "macro_stop"
