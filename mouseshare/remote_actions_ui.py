"""Local-only editor for receiver bindings. Drafts expire at a change of ownership."""
import os
import sys
from datetime import datetime
from html import escape
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

from PySide6.QtCore import QFileDevice, QIODevice, QSaveFile, QStandardPaths, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QHeaderView, QHBoxLayout, QMessageBox, QTreeWidget, QTreeWidgetItem, QVBoxLayout

from .diagnostics import diagnostics
from .i18n import tr
from .i18n_widgets import QCheckBox, QComboBox, QDialog, QFormLayout, QLineEdit, QPushButton
from .input.keymap import TRIGGER_KEYS
from .remote_actions import MODIFIER_HIDS, MODIFIERS, normalize_rule
from .trigger_picker import format_trigger_label
from .ui import ACCENT_INK, ACCENT_SOFT, BG, INK_2, LINE, WARN_INK, WARN_SOFT, card, text_label

_KEYS = dict(TRIGGER_KEYS.values())


def _export(parent, engine):
    if engine.state != "local":
        return
    epoch = engine.input_epoch
    desktop = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DesktopLocation)
    directory = Path(desktop) if desktop and Path(desktop).is_dir() else Path.home()
    default = directory / datetime.now().strftime("MouseShare-diagnostic-%Y%m%d-%H%M%S.txt")
    title = tr("导出诊断日志")
    path, _ = QFileDialog.getSaveFileName(parent, title, str(default), tr("文本文件 (*.txt)"))
    if not path or engine.state != "local" or engine.input_epoch != epoch:
        return
    data = diagnostics.report(engine).encode("utf-8", errors="replace")
    output = QSaveFile(path)
    owner = QFileDevice.Permission.ReadOwner | QFileDevice.Permission.WriteOwner
    if (not output.open(QIODevice.OpenModeFlag.WriteOnly)
            or (os.name == "posix" and not output.setPermissions(owner))
            or output.write(data) != len(data)
            or not output.commit()):
        QMessageBox.warning(parent, title, tr("无法保存诊断日志，请选择其他位置重试。"))
        return
    box = QMessageBox(parent)
    box.setWindowTitle(title)
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(tr("诊断日志已保存到\n{path}", path=path))
    folder = box.addButton(tr("打开所在文件夹"), QMessageBox.ButtonRole.ActionRole)
    box.addButton(tr("关闭"), QMessageBox.ButtonRole.RejectRole)
    box.exec()
    if box.clickedButton() == folder and engine.state == "local" and engine.input_epoch == epoch:
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))
    box.deleteLater()


def _export_button(parent, engine):
    button = QPushButton(tr("导出诊断日志"))
    button.setAutoDefault(False)
    button.clicked.connect(lambda: _export(parent, engine))
    return button


def _master_warning():
    return tr("总开关已关闭，所有规则都不会执行。请勾选「启用本机远程快捷动作」并保存。")


def _buttons():
    return {3: tr("中键 / 滚轮按下"), 4: tr("侧键 1（后退）"), 5: tr("侧键 2（前进）")}


def _key(code):
    return format_trigger_label(_KEYS.get(code, f"HID {code}"))


def _trigger(trigger):
    if trigger["kind"] == "button":
        return _buttons()[trigger["button"]]
    return " + ".join([m.title() for m in trigger["modifiers"]] + [_key(trigger["hid"])])


def _source(peer, peers):
    if peer == "*":
        return tr("所有已配对设备")
    name = peers[peer]["name"] if peer in peers else tr("已取消配对")
    return f"{name} · {peer[:8]}"


def _footer(dialog, layout, label):
    dialog.error = text_label("", "hint", True)
    layout.addWidget(dialog.error)
    row = QHBoxLayout()
    row.addStretch()
    cancel = QPushButton(tr("取消"))
    cancel.setAutoDefault(False)
    cancel.clicked.connect(dialog.reject)
    row.addWidget(cancel)
    save = QPushButton(label)
    save.setDefault(True)
    save.setObjectName("primary")
    save.clicked.connect(dialog.accept)
    row.addWidget(save)
    layout.addLayout(row)


class RuleEditor(QDialog):
    def __init__(self, parent, existing=None):
        super().__init__(parent)
        self.setWindowTitle(tr("编辑规则") if existing else tr("新增规则"))
        self.setMinimumWidth(540)
        rule = existing or {}
        self.rule_id = rule.get("id", uuid4().hex)
        layout = QVBoxLayout(self)
        box, body = card()
        layout.addWidget(box)
        form = QFormLayout()
        form.setSpacing(12)
        body.addLayout(form)
        self.enabled = QCheckBox(tr("启用此规则"))
        self.enabled.setChecked(rule.get("enabled", True))
        form.addRow(self.enabled)
        self.name = QLineEdit(rule.get("name", ""))
        self.name.setPlaceholderText(tr("留空时使用网站或程序名称"))
        form.addRow(tr("名称"), self.name)
        self.peer = QComboBox()
        self.peer.addItem(tr("选择来源设备"))
        peers = parent.engine.settings.get("peers")
        for peer in [*peers, "*"]:
            self.peer.addItem(_source(peer, peers), peer)
        if rule.get("peer_id") in (*peers, "*"):
            self.peer.setCurrentIndex(self.peer.findData(rule["peer_id"]))
        form.addRow(tr("来源设备"), self.peer)
        trigger = rule.get("trigger", {"hid": 66})
        self.key = QComboBox()
        for code, label in _buttons().items():
            self.key.addItem(label, -code)
        for code in sorted(_KEYS.keys() | {trigger.get("hid", 66)}):
            self.key.addItem(_key(code), code)
        self.key.setCurrentIndex(self.key.findData(trigger.get("hid", -trigger.get("button", 0))))
        form.addRow(tr("触发键"), self.key)
        self.modifiers = {}
        row = QHBoxLayout()
        for mod in MODIFIERS:
            check = QCheckBox(mod.title())
            check.setChecked(mod in trigger.get("modifiers", []))
            self.modifiers[mod] = check
            row.addWidget(check)
        form.addRow(tr("修饰键"), row)
        self.action = QComboBox()
        self.action.addItem(tr("打开网址"), "open_url")
        self.action.addItem(tr("启动程序"), "launch_app")
        self.action.setCurrentIndex(self.action.findData(rule.get("action_type", "open_url")))
        form.addRow(tr("动作"), self.action)
        row = QHBoxLayout()
        self.target = QLineEdit(rule.get("target", ""))
        row.addWidget(self.target, 1)
        self.browse = QPushButton(tr("选择程序"))
        self.browse.setAutoDefault(False)
        self.browse.clicked.connect(self.choose_file)
        row.addWidget(self.browse)
        form.addRow(tr("目标"), row)
        body.addWidget(text_label(tr("鼠标仅支持中键和两个侧键。组合键按本机交换设置后的修饰键精确匹配。"), "hint", True))
        self.key.currentIndexChanged.connect(self.refresh)
        self.action.currentIndexChanged.connect(self.refresh)
        self.refresh()
        _footer(self, layout, tr("确定"))

    def refresh(self):
        key = self.key.currentData()
        for mod, check in self.modifiers.items():
            if MODIFIER_HIDS.get(key) == mod:
                check.setChecked(False)
            check.setEnabled(key > 0 and MODIFIER_HIDS.get(key) != mod)
        app = self.action.currentData() == "launch_app"
        self.browse.setVisible(app)
        self.target.setPlaceholderText(tr("本机程序绝对路径，不含参数") if app else "https://example.com")

    def choose_file(self):
        pattern = tr("程序和快捷方式 (*.exe *.lnk)") if sys.platform == "win32" else ""
        # Keep the selected shortcut intact for local LinkInfo validation.
        options = QFileDialog.Option.DontResolveSymlinks if sys.platform == "win32" else QFileDialog.Option(0)
        path, _ = QFileDialog.getOpenFileName(self, tr("选择程序"), "", pattern, options=options)
        if path:
            self.target.setText(os.path.normpath(path))

    def accept(self):
        peer = self.peer.currentData()
        if not peer or (peer != "*" and peer not in self.parent().engine.settings.get("peers")):
            self.error.setText(tr("请选择已配对的来源设备。"))
            return
        key = self.key.currentData()
        mods = [m for m, check in self.modifiers.items() if check.isChecked()]
        trigger = dict(kind="button", button=-key) if key < 0 else dict(kind="key", hid=key, modifiers=mods)
        action = self.action.currentData()
        target = self.target.text()
        if action == "open_url":
            target = target.strip()
        self.rule = normalize_rule(dict(id=self.rule_id, enabled=self.enabled.isChecked(), name=self.name.text(),
                                        peer_id=peer, trigger=trigger, action_type=action, target=target))
        if not self.rule:
            self.error.setText(tr("请输入完整的 http:// 或 https:// 网址。") if action == "open_url"
                               else tr("请选择有效的本机程序，不支持脚本、命令解释器、网络路径或参数。"))
            return
        super().accept()


class ActionsDialog(QDialog):
    def __init__(self, parent, engine):
        super().__init__(parent)
        self.engine = engine
        self.epoch = engine.input_epoch
        self.rules = engine.settings.get("remote_actions")
        self.editor = None
        self.setWindowTitle(tr("远程快捷动作"))
        self.resize(820, 400)
        layout = QVBoxLayout(self)
        box, body = card()
        layout.addWidget(box)
        self.enabled = QCheckBox(tr("启用本机远程快捷动作（默认关闭）"))
        self.enabled.setChecked(engine.settings.get("remote_actions_enabled"))
        body.addWidget(self.enabled)
        self.warning = text_label(_master_warning(), "hint", True)
        self.warning.setStyleSheet(f"color: {WARN_INK}; background: {WARN_SOFT}; padding: 8px; font-weight: 600;")
        body.addWidget(self.warning)
        self.enabled.toggled.connect(self.refresh_warning)
        body.addWidget(text_label(tr("仅授权可信目标。指定设备的规则优先，同一来源下首条匹配的启用规则生效。"), "hint", True))
        self.table = QTreeWidget()
        self.table.setStyleSheet(f"""
            QTreeWidget {{ border: 1px solid {LINE}; border-radius: 8px; }}
            QTreeWidget::item {{ padding: 7px 4px; }}
            QTreeWidget::item:selected {{ background: {ACCENT_SOFT}; color: {ACCENT_INK}; }}
            QHeaderView::section {{ background: {BG}; color: {INK_2}; border: 0; padding: 7px 5px; }}
        """)
        self.table.setRootIsDecorated(False)
        self.table.setHeaderLabels([tr("状态"), tr("名称"), tr("触发键"), tr("动作"), tr("来源设备"), tr("目标")])
        header = self.table.header()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.table.itemSelectionChanged.connect(self.select)
        self.table.itemDoubleClicked.connect(lambda *_: self.edit())
        body.addWidget(self.table, 1)
        row = QHBoxLayout()
        add = QPushButton(tr("新增"))
        add.clicked.connect(lambda: self.edit(new=True))
        self.change = QPushButton(tr("编辑"))
        self.change.clicked.connect(self.edit)
        self.remove = QPushButton(tr("删除"))
        self.remove.clicked.connect(self.delete)
        for button in (add, self.change, self.remove):
            row.addWidget(button)
        row.addStretch()
        self.export = _export_button(self, engine)
        row.addWidget(self.export)
        body.addLayout(row)
        self.refresh()
        _footer(self, layout, tr("保存并应用"))

    def refresh_warning(self):
        self.warning.setVisible(not self.enabled.isChecked() and any(r["enabled"] for r in self.rules))

    def select(self):
        for button in (self.change, self.remove):
            button.setEnabled(bool(self.table.selectedItems()))

    def refresh(self):
        self.refresh_warning()
        self.table.clear()
        peers = self.engine.settings.get("peers")
        for rule in self.rules:
            url = rule["action_type"] == "open_url"
            target = rule["target"]
            name = rule["name"] or (urlparse(target).hostname if url else Path(target).name)
            values = [tr("已启用") if rule["enabled"] else tr("已停用"), name, _trigger(rule["trigger"]),
                      tr("打开网址") if url else tr("启动程序"), _source(rule["peer_id"], peers), target]
            item = QTreeWidgetItem(self.table, values)
            for column, value in enumerate(values):
                item.setToolTip(column, f"<qt>{escape(value)}</qt>")
        for column in range(5):
            self.table.resizeColumnToContents(column)
            self.table.setColumnWidth(column, min(160, self.table.columnWidth(column) + 12))
        self.select()

    def edit(self, new=False):
        index = len(self.rules) if new else self.table.currentIndex().row()
        if index < 0:
            return
        self.editor = RuleEditor(self, None if new else self.rules[index])
        if self.editor.exec():
            self.rules[index:index + 1] = [self.editor.rule]
            self.refresh()
            self.table.setCurrentItem(self.table.topLevelItem(index))
        self.editor.deleteLater()
        self.editor = None

    def delete(self):
        index = self.table.currentIndex().row()
        if index >= 0:
            self.rules.pop(index)
            self.refresh()

    def lock(self):
        self.setEnabled(False)
        if self.editor:
            self.editor.reject()
        self.reject()

    def accept(self):
        try:
            with self.engine.settings.lock:
                if not self.engine.settings.actions_editable() or self.epoch != self.engine.input_epoch:
                    self.lock()
                    return
                changes = dict(remote_actions_enabled=self.enabled.isChecked())
                if self.rules != self.engine.settings.get("remote_actions"):
                    changes["remote_actions"] = self.rules
                self.engine.settings.set(**changes)
        except (ValueError, OSError):
            self.error.setText(tr("保存失败，请检查程序路径和设置文件权限。"))
            return
        super().accept()


class RemoteActionsPanel:
    def __init__(self, window):
        self.window = window
        self.dialog = None
        self.box, body = card(tr("远程快捷动作"), tr("已配对电脑控制本机时，绑定的触发键会在本机执行动作，前台窗口不会收到该键。"))
        self.manage = QPushButton(tr("管理远程快捷动作"))
        self.manage.clicked.connect(self.open)
        row = QHBoxLayout()
        row.addWidget(self.manage)
        self.summary = text_label("", "hint", True)
        row.addWidget(self.summary, 1)
        self.export = _export_button(window, window.engine)
        row.addWidget(self.export)
        body.addLayout(row)
        self.refresh_summary()
        self.notice = text_label(tr("请在本地操作本电脑时修改远程快捷动作"), "hint", True)
        body.addWidget(self.notice)
        self.update(window.engine.state)

    def refresh_summary(self):
        settings = self.window.settings
        state = tr("已启用") if settings.get("remote_actions_enabled") else tr("已停用")
        count = sum(rule["enabled"] for rule in settings.get("remote_actions"))
        off = count and not settings.get("remote_actions_enabled")
        self.summary.setStyleSheet(f"color: {WARN_INK}; font-weight: 600;" if off else "")
        self.summary.setText(_master_warning() if off else tr("{state} · 已启用规则数 {count}", state=state, count=count))

    def update(self, state):
        local = state == "local"
        self.manage.setEnabled(local)
        self.export.setEnabled(local)
        self.notice.setVisible(not local)
        if not local and self.dialog:
            self.dialog.lock()

    def open(self):
        if not self.window.settings.actions_editable():
            return
        self.dialog = ActionsDialog(self.window, self.window.engine)
        if self.dialog.exec():
            self.refresh_summary()
        self.dialog.deleteLater()
        self.dialog = None
