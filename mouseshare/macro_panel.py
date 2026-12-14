"""Cross-screen macro controls in the existing application window."""
from PySide6.QtWidgets import QApplication, QHBoxLayout

from .i18n import tr
from .i18n_widgets import QComboBox, QPushButton
from .macro_engine import FEATURE, display, valid_plan
from .ui import card, text_label


class MacroPanel:
    def __init__(self, window):
        self.window = window
        self.request = self.plan = ""
        page, _ = window.make_page(tr("跨屏宏"), tr("两端打开本页。每次执行都需接收端确认并选择目标窗口。"))
        self.editor, body = card(tr("发送步骤"), tr("最多 16 步，间隔至少 0.6 秒。仅发送到已配对的设备。"))
        page.addWidget(self.editor)
        self.target = QComboBox()
        self.target.setPlaceholderText(tr("等待支持跨屏宏的设备连接"))
        body.addWidget(self.target)
        self.compatibility = text_label(tr("部分设备不支持跨屏宏，请更新对方的 MouseShare。常规共享仍可使用。"), "hint", True)
        body.addWidget(self.compatibility)
        self.target.currentIndexChanged.connect(self.update_send)
        self.preview = text_label(tr("点击下方按钮添加步骤"), "section", True)
        body.addWidget(self.preview)
        row = QHBoxLayout()
        for op, title in (("L", tr("向左 ←")), ("R", tr("向右 →")), (".", tr("等待")), ("", tr("撤销"))):
            button = QPushButton(title)
            button.clicked.connect(lambda checked=False, step=op: self.edit(step))
            row.addWidget(button)
        self.send = QPushButton(tr("请求执行"))
        self.send.setObjectName("primary")
        self.send.clicked.connect(self.offer)
        row.addWidget(self.send)
        body.addLayout(row)

        box, body = card(tr("执行确认"), tr("收到请求后 30 秒内允许并单击目标窗口，方向键将作用于该窗口。按 Esc 可停止副机执行。"))
        page.addWidget(box)
        self.status = text_label(tr("暂无请求"), "section", True)
        body.addWidget(self.status)
        row = QHBoxLayout()
        self.approve = QPushButton(tr("仅允许这一次，去选窗口"))
        self.approve.clicked.connect(self.allow_once)
        self.stop = QPushButton(tr("拒绝 / 停止"))
        self.stop.clicked.connect(lambda: window.engine.command("macro_stop", request=self.request))
        row.addWidget(self.approve)
        row.addWidget(self.stop)
        body.addLayout(row)
        self.approve.hide()
        self.stop.setEnabled(False)
        page.addStretch()
        self.refresh_peers()

    def refresh_peers(self):
        choices = []
        unsupported = False
        for peer in self.window.settings.get("peers"):
            session = self.window.network.peer_session(peer)
            if not session or not session.connected:
                continue
            if FEATURE not in session.peer_features:
                unsupported = True
            else:
                choices.append((f"{session.peer_name} · {peer[:8]}", session))
        if choices != [(self.target.itemText(i), self.target.itemData(i)) for i in range(self.target.count())]:
            old = self.target.currentData()
            self.target.clear()
            for label, session in choices:
                self.target.addItem(label, session)
            self.target.setCurrentIndex(next((i for i, (_, s) in enumerate(choices) if s is old), -1))
        self.target.setPlaceholderText(tr("选择目标设备") if choices else tr("等待支持跨屏宏的设备连接"))
        self.compatibility.setVisible(unsupported)
        self.update_send()

    def update_send(self):
        self.send.setEnabled(self.target.currentData() is not None and valid_plan(self.plan))

    def edit(self, op):
        self.plan = (self.plan + op)[:16] if op else self.plan[:-1]
        self.preview.setText(display(self.plan) or tr("点击下方按钮添加步骤"))
        self.refresh_peers()

    def offer(self):
        session = self.target.currentData()
        if session is None:
            self.status.setText(tr("请先选择目标设备"))
            return
        self.window.engine.command("macro_offer", session=session, plan=self.plan)

    def allow_once(self):
        self.approve.setEnabled(False)
        # On X11 the focus token is a window ID, without a process ID.
        own_windows = frozenset(int(w.winId()) for w in QApplication.topLevelWindows() if w.isVisible())
        self.window.engine.command("macro_approve", request=self.request, own_windows=own_windows)
        self.window.showMinimized()

    def update(self, event):
        self.request = event["request"]
        self.status.setText(event["text"])
        self.editor.setEnabled(not self.request)
        self.approve.setVisible(event["approve"])
        self.approve.setEnabled(event["approve"])
        self.stop.setEnabled(bool(self.request))
