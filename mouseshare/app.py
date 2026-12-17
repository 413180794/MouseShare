"""Qt desktop control panel. All data-plane input handling runs off the GUI thread."""
import argparse
import ctypes
import json
import os
import platform
import socket
import sys
import threading
import time

from PySide6.QtCore import QObject, QSignalBlocker, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QHBoxLayout,
    QMenu,
    QMessageBox,
    QScrollArea,
    QStackedWidget,
    QVBoxLayout,
)

from .pointer_trace import trace
from .macro_log import macro_log
from . import __version__
from .branding import app_icon, line_icon, tray_icon
from .clipboard import ClipboardSync
from .config import Settings
from .drop_overlay import EdgePortal
from .elevation import is_elevated, relaunch_as_admin, wait_for_pid_exit
from .macro_engine import MacroEngine
from .macro_panel import MacroPanel
from .remote_actions_ui import RemoteActionsPanel
from .file_clipboard import FileClipboard
from .games import GAMES, add_defaults
from .i18n import exception_text, language, set_language, tr
from .i18n_widgets import (
    QAction,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QSystemTrayIcon,
    QWidget,
    retranslate_widgets,
)
from .input import create_backend
from .input.keymap import parse_passthrough_triggers, split_trigger_text
from .layout_ui import LayoutEditor
from .network import Discovery, Network
from .permissions import PermissionGuide
from .pointer_ui import RemotePointer
from .security import Identity
from .share_ui import SharePanel
from .sharing import SharingService
from .trigger_picker import TriggerPicker
from .update_ui import UpdateDialog
from .updater import (
    UpdateCheckResult,
    UpdateError,
    check_for_update,
    cleanup_after_update,
    confirm_portable_unrestored,
    consume_portable_user_notice,
    detect_install_mode,
    verify_windows_location,
    windows_path_warning,
    write_update_handoff_receipt,
)
from .ui import (
    ACCENT,
    INK_2,
    WARN_INK,
    PeerCard,
    ScreenMap,
    StatusBadge,
    apply_theme,
    card,
    keycaps,
    text_label,
)

OS_NAMES = {'Darwin': 'macOS', 'Windows': 'Windows', 'Linux': 'Linux'}


def shortcut(action):
    if sys.platform.startswith('linux'):
        return 'Ctrl+Alt+Shift+' + ('Esc' if action == 'panic' else 'G')
    modifiers = 'Control+Option+' if sys.platform == 'darwin' else 'Ctrl+Alt+'
    return modifiers + ('Esc' if action == 'panic' else 'F12')


class Bridge(QObject):
    pair = Signal(object)
    peer = Signal(dict)
    # QVariant dict/str signals coerce Message subclasses to plain strings.
    # Python object signals preserve sources/parameters across queued delivery.
    status = Signal(object)
    error = Signal(object)
    sharing = Signal(object)
    auxiliary = Signal(object)
    update_result = Signal(object, bool)


def _recovery_warning(code):
    if code == "unverified_path":
        return windows_path_warning()
    return tr('无法根据恢复标志确认文件已全部还原。请检查文件占用和权限，保留标志和备份。如仍无法启动，请将已核验的完整旧版包解压到新的空目录，从那里启动。')


def _relaunch_as_admin(mode):
    if mode is None:
        return relaunch_as_admin(wait_pid=os.getpid())
    verify_windows_location(mode)
    if mode.kind == "windows_portable":
        code = confirm_portable_unrestored(mode.app_dir)
        if code:
            raise UpdateError(_recovery_warning(code))
    return relaunch_as_admin(wait_pid=os.getpid(), executable=str(mode.executable))


class MainWindow(QMainWindow):
    def __init__(self, settings, identity, demo=False, *, startup_mode=None):
        super().__init__()
        self._startup_mode = startup_mode
        self.settings, self.identity, self.demo = settings, identity, demo
        set_language(settings.get('language', 'system'))
        self.peers, self.dialogs = {}, {}
        self.closed = False
        self.permission_guide = None
        self.update_dialog = None
        self.latest_update = None
        self._checking_update = False
        self._tray_message_target = "sharing"
        self._update_checker = check_for_update
        self.bridge = Bridge()
        self.bridge.peer.connect(self.found_peer)
        self.bridge.pair.connect(self.pair_dialog)
        self.bridge.status.connect(self.show_status)
        self.bridge.error.connect(self.notice)
        self.bridge.update_result.connect(self._handle_update_result)
        self.engine = MacroEngine(settings, self.bridge.status.emit, local_id=identity.id,
                             auxiliary=self.bridge.auxiliary.emit)
        self.bridge.auxiliary.connect(self.engine_event)
        self.backend = create_backend(self.engine.enqueue)
        self.engine.backend = self.backend
        self.engine.sync_backend_settings()
        if sys.platform == 'darwin' and not demo:
            self.backend.is_receiving = lambda: self.engine.state == 'receiving'
        self.network = Network(identity, settings, self.bridge.pair.emit,
                               lambda s: self.engine.enqueue({"type": "connected", "session": s}),
                               lambda s, m: self.engine.enqueue({"type": "network", "session": s, "message": m}),
                               self.disconnected, self.bridge.error.emit)
        self.network.screen_provider = self.backend.screen_info
        self.discovery = Discovery(identity, settings, self.bridge.peer.emit, self.bridge.error.emit)
        self.sharing = SharingService(self.network, settings, self.sharing_allowed, self.bridge.sharing.emit)
        self.bridge.sharing.connect(self.sharing_event)
        self.setWindowTitle(f"MouseShare · {__version__}")
        self.setWindowIcon(app_icon())
        self.resize(1060, 820)
        self.setMinimumSize(940, 720)
        self.build_ui()
        self.bind_settings_feedback()
        self.build_tray()
        self.clipboard_sync = None if demo else ClipboardSync(
            self.sharing, settings, self.share_panel.status.setText, self)
        self.file_clipboard = None if demo else FileClipboard(self)
        self.remote_pointer = RemotePointer(self)
        self.edge_portal = EdgePortal(self)
        self.refresh_layout_devices()
        self.linux_session = None
        if sys.platform.startswith('linux') and not demo:
            from .linux_session import LinuxSession
            self.linux_session = LinuxSession(self.backend, self)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_peers)
        self.timer.timeout.connect(self.save_diagnostics)
        self.timer.start(2000)
        if not demo:
            self.backend.start()
            self.engine.start()
            try:
                self.network.start()
                self.discovery.start()
            except OSError:
                self.notice(tr('共享端口 24872 被占用。请检查是否运行了另一份 MouseShare。'))
            self._schedule_updates()
        else:
            self.show_status({"state": "local", "game": False, "manual_game": False, "auto_reason": "",
                              "paused": False, "connected": False, "peer_available": False,
                              "peer_name": "", "ready": False, "error": tr('演示界面 · 输入共享未启动')})

    def _schedule_updates(self):
        QTimer.singleShot(8000, self._schedule_update_cleanup)
        if self.settings.get('auto_check_updates', True):
            QTimer.singleShot(4000, lambda: self.check_for_updates(silent=True))

    def build_ui(self):
        shell = QWidget()
        shell.setObjectName("shell")
        outer = QHBoxLayout(shell)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.setCentralWidget(shell)
        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setFixedWidth(220)
        rail = QVBoxLayout(sidebar)
        rail.setContentsMargins(14, 26, 14, 18)
        rail.setSpacing(4)
        brand = QHBoxLayout()
        brand.setContentsMargins(6, 0, 0, 0)
        logo = QLabel()
        logo.setPixmap(app_icon().pixmap(36, 36))
        brand.addWidget(logo)
        brand.addWidget(text_label("MouseShare", "brand"), 1)
        brand.setSpacing(6)
        rail.addLayout(brand)
        rail.addSpacing(26)
        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self.stack = QStackedWidget()
        self.stack.setObjectName("pages")
        for index, (label, icon) in enumerate([(tr('设备连接'), "devices"), (tr('共享设置'), "settings"),
                                                (tr('游戏模式'), "game"), (tr('文件与剪贴板'), "devices"), (tr('屏幕布局'), "devices"),
                                                (tr('跨屏宏'), "devices")]):
            button = QPushButton(label)
            button.setObjectName("nav")
            button.setIcon(line_icon(icon, INK_2, checked=ACCENT))
            button.setIconSize(QSize(19, 19))
            button.setCheckable(True)
            button.clicked.connect(lambda checked=False, i=index: self.stack.setCurrentIndex(i))
            self.nav_group.addButton(button, index)
            rail.addWidget(button)
        self.nav_group.button(0).setChecked(True)
        rail.addStretch()
        self.permission_button = QPushButton(tr('系统权限'))
        self.permission_button.setObjectName("quiet")
        self.permission_button.setIcon(line_icon("shield", INK_2, 17))
        self.permission_button.clicked.connect(self.check_permissions)
        rail.addWidget(self.permission_button)
        self.update_button = QPushButton(tr('检查更新'))
        self.update_button.setObjectName("quiet")
        self.update_button.setIcon(line_icon("update", INK_2, 17))
        self.update_button.clicked.connect(lambda: self.check_for_updates(silent=False))
        rail.addWidget(self.update_button)
        help_button = QPushButton(tr('使用说明'))
        help_button.setObjectName("quiet")
        help_button.setIcon(line_icon("help", INK_2, 17))
        help_button.clicked.connect(lambda: QDesktopServices.openUrl(
            QUrl("https://github.com/413180794/MouseShare/blob/main/" +
                 ('README.en.md' if language() == 'en' else 'README.md'))))
        rail.addWidget(help_button)
        rail.addSpacing(14)
        footer = QVBoxLayout()
        footer.setContentsMargins(6, 0, 0, 0)
        footer.setSpacing(4)
        footer.addWidget(text_label(f"VERSION {__version__}", "eyebrow"))
        footer.addWidget(text_label(tr('让桌面上的电脑连在一起。'), "hint", True))
        rail.addLayout(footer)
        outer.addWidget(sidebar)
        outer.addWidget(self.stack, 1)
        self.build_home()
        self.build_settings()
        self.build_game_page()
        layout, _ = self.make_page(tr('文件与剪贴板'), tr('复制、拖放，把内容送到另一台电脑。'))
        self.share_panel = SharePanel(self)
        layout.addWidget(self.share_panel)
        layout.addStretch()
        layout, _ = self.make_page(tr('屏幕布局'), tr('拖动屏幕，排列你的整张桌面。最多连接 8 台电脑。'))
        self.layout_editor = LayoutEditor(self.settings, self.identity.id,
                                          lambda value: self.engine.command("layout", layout=value))
        layout.addWidget(self.layout_editor)
        layout.addStretch()
        self.macros = MacroPanel(self)
        self.stack.currentChanged.connect(lambda i: self.nav_group.button(i).setChecked(True))

    def engine_event(self, event):
        if self.closed:
            return
        if event['type'] == 'macro_status':
            self.macros.update(event)
            return
        if event['type'] == 'layout_applied':
            self.layout_editor.applied(event['layout'])
        if getattr(self, 'file_clipboard', None):
            self.file_clipboard.handle_event(event)
        if event['type'] == 'peer_connected':
            self.refresh_peers()
        elif event['type'] == 'screens_changed':
            self.refresh_layout_devices()

    def refresh_layout_devices(self):
        if not hasattr(self, 'layout_editor'):
            return
        metadata = {self.identity.id: dict(name=self.settings.get('name'), connected=True,
                                          screen=self.backend.screen_info())}
        for key, peer in self.settings.get('peers').items():
            session = self.network.peer_session(key)
            metadata[key] = dict(name=peer.get('name', key[:8]), connected=bool(session),
                                 screen=getattr(session, 'peer_screen', {}))
        self.layout_editor.update_devices(metadata)
        if hasattr(self, 'share_panel'):
            self.share_panel.update_recipients()

    def sharing_allowed(self, kind):
        session = self.network.session
        return bool(session and session.connected and "sharing-v1" in getattr(session, "peer_features", [])
                    and not self.engine.game and not self.engine.paused and not self.engine.system_blocked)

    def sharing_event(self, event):
        if self.closed:
            return
        if event['type'] == 'transfer':
            self.share_panel.transfer(event)
            if getattr(self, 'file_clipboard', None):
                self.file_clipboard.transfer(event)
        elif event['type'] == 'clipboard' and self.clipboard_sync:
            if event.get('control') is self.network.session:
                self.clipboard_sync.apply(event['payload'])
        elif event['type'] == 'clipboard_status':
            self.share_panel.status.setText(event['text'])

    def show_sharing(self):
        self.stack.setCurrentIndex(3)
        self.show_normal()

    def make_page(self, title, subtitle):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        root = QWidget()
        root.setObjectName("page")
        scroll.setWidget(root)
        layout = QVBoxLayout(root)
        layout.setContentsMargins(32, 28, 32, 22)
        layout.setSpacing(16)
        heading = QHBoxLayout()
        heading.setContentsMargins(0, 0, 0, 4)
        labels = QVBoxLayout()
        labels.setSpacing(4)
        labels.addWidget(text_label(title, "title"))
        labels.addWidget(text_label(subtitle, "subtitle", True))
        heading.addLayout(labels, 1)
        layout.addLayout(heading)
        wrapper = QWidget()
        wrapper.setObjectName("page")
        page_layout = QVBoxLayout(wrapper)
        page_layout.setContentsMargins(0, 0, 0, 0)
        page_layout.setSpacing(0)
        page_layout.addWidget(scroll, 1)
        self.page_layouts = getattr(self, "page_layouts", {})
        self.page_layouts[layout] = page_layout
        self.stack.addWidget(wrapper)
        return layout, heading

    def build_home(self):
        layout, heading = self.make_page(tr('设备连接'), tr('一套键鼠，在多台电脑间自由切换。'))
        self.status_badge = StatusBadge(tr('正在启动'))
        heading.addWidget(self.status_badge, 0, Qt.AlignmentFlag.AlignTop)
        box, body = card()
        box.setObjectName("canvas")
        body.setContentsMargins(24, 22, 24, 18)
        body.setSpacing(4)
        self.state_label = text_label(tr('正在启动…'), "state")
        self.detail = text_label(tr('准备连接你的另一台电脑。'), "hint", True)
        body.addWidget(self.state_label)
        body.addWidget(self.detail)
        self.screen_map = ScreenMap()
        body.addWidget(self.screen_map)
        self.edge_hint = text_label("", "chip")
        edge_row = QHBoxLayout()
        edge_row.addStretch()
        edge_row.addWidget(self.edge_hint)
        self.permission_cta = QPushButton(tr('设置键鼠权限'))
        self.permission_cta.setObjectName("primary")
        self.permission_cta.clicked.connect(self.check_permissions)
        edge_row.addWidget(self.permission_cta)
        edge_row.addStretch()
        body.addLayout(edge_row)
        layout.addWidget(box)
        row = QHBoxLayout()
        row.setSpacing(10)
        self.game_button = QPushButton(tr('游戏模式'))
        self.game_button.setObjectName("game")
        self.game_button.setIcon(line_icon("game", INK_2, checked=WARN_INK))
        self.game_button.setIconSize(QSize(19, 19))
        self.game_button.setCheckable(True)
        self.game_button.setToolTip(tr('把键鼠留在本机，防止游戏中意外跨屏。') + shortcut('game'))
        self.game_button.clicked.connect(lambda: self.engine.command("game"))
        row.addWidget(self.game_button, 1)
        self.pause_button = QPushButton(tr('暂停共享'))
        self.pause_button.setIcon(line_icon("pause", INK_2, 16))
        self.pause_button.clicked.connect(lambda: self.engine.command("pause"))
        row.addWidget(self.pause_button, 1)
        take_back = QPushButton(tr('收回控制'))
        take_back.setIcon(line_icon("return", INK_2, 16))
        take_back.setToolTip(tr('立即释放远端按键并恢复本机控制。') + shortcut('panic'))
        take_back.clicked.connect(lambda: self.engine.command("panic"))
        row.addWidget(take_back, 1)
        layout.addLayout(row)
        box, body = card()
        body.setContentsMargins(20, 18, 20, 16)
        body.setSpacing(8)
        top = QHBoxLayout()
        top.addWidget(text_label(tr('附近的设备'), "section"))
        top.addStretch()
        self.discovery_label = text_label(tr('自动发现已开启'), "hint")
        top.addWidget(self.discovery_label)
        body.addLayout(top)
        body.addSpacing(4)
        self.peer_buttons = {}
        self.peer_group = QButtonGroup(self)
        self.peer_group.setExclusive(True)
        self.peer_group.buttonClicked.connect(self.update_actions)
        self.peer_list = QVBoxLayout()
        self.peer_list.setSpacing(8)
        body.addLayout(self.peer_list)
        self.empty_label = text_label(tr('在另一台电脑上打开 MouseShare，设备会自动出现在这里。'), "hint", True)
        self.empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_label.setContentsMargins(4, 22, 4, 22)
        body.addWidget(self.empty_label)
        body.addSpacing(4)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.connect_button = QPushButton(tr('配对并连接'))
        self.connect_button.setObjectName("primary")
        self.connect_button.clicked.connect(self.connect_selected)
        self.control_button = QPushButton(tr('切换控制到此电脑'))
        self.control_button.setToolTip(tr('无需移动触控板；Ctrl+Alt+空格切换，再按一次收回。'))
        self.control_button.clicked.connect(lambda: self.engine.command('switch_peer', peer=self.selected_id()))
        row.addWidget(self.control_button)
        row.addWidget(self.connect_button)
        self.forget_button = QPushButton(tr('取消配对'))
        self.forget_button.clicked.connect(self.forget_selected)
        row.addWidget(self.forget_button)
        row.addStretch()
        manual = QPushButton(tr('通过 IP 连接'))
        manual.setObjectName("link")
        manual.setCheckable(True)
        row.addWidget(manual)
        body.addLayout(row)
        self.manual_row = QWidget()
        ip_row = QHBoxLayout(self.manual_row)
        ip_row.setContentsMargins(0, 6, 0, 0)
        self.manual_ip = QLineEdit()
        self.manual_ip.setPlaceholderText(tr('对方的 IPv4 地址，例如 192.168.1.20'))
        self.manual_ip.returnPressed.connect(self.connect_ip)
        ip_row.addWidget(self.manual_ip)
        connect_ip = QPushButton(tr('连接'))
        connect_ip.clicked.connect(self.connect_ip)
        ip_row.addWidget(connect_ip)
        body.addWidget(self.manual_row)
        self.manual_row.hide()
        manual.toggled.connect(self.manual_row.setVisible)
        layout.addWidget(box)
        self.notice_label = text_label(tr('自动发现同一局域网内的设备，配对后加密连接。'), "hint", True)
        layout.addWidget(self.notice_label)
        layout.addStretch()
        self.update_map()
        self.update_actions()

    def build_settings(self):
        layout, _ = self.make_page(tr('共享设置'), tr('让跨屏方式适合你的桌面摆放和使用习惯。'))
        box, body = card(tr('屏幕位置'), tr('在屏幕布局中拖动电脑，可设置错位、多方向与多台设备。'))
        arrange = QPushButton(tr('打开可拖动的屏幕布局'))
        arrange.setObjectName("primary")
        arrange.clicked.connect(lambda: self.stack.setCurrentIndex(4))
        body.addWidget(arrange)
        form = QFormLayout()
        form.setSpacing(18)
        self.side = QComboBox()
        for label, value in [(tr('右侧 →'), "right"), (tr('左侧 ←'), "left"), (tr('上方 ↑'), "top"), (tr('下方 ↓'), "bottom")]:
            self.side.addItem(label, value)
        self.side.setCurrentIndex(self.side.findData(self.settings.get("side")))
        form.addRow(tr('简单双机方向（布局关闭时）'), self.side)
        form.addRow(tr('跨屏方式'), text_label(tr('碰到相接边缘立即切换'), 'hint', True))
        row = QHBoxLayout()
        self.speed = QDoubleSpinBox()
        self.speed.setRange(0.25, 4)
        self.speed.setSingleStep(0.25)
        self.speed.setSuffix(" ×")
        self.speed.setValue(self.settings.get("sensitivity"))
        row.addWidget(self.speed)
        row.addWidget(text_label(tr('调整本机接收的鼠标速度'), "hint"), 1)
        form.addRow(tr('鼠标速度'), row)
        body.addLayout(form)
        layout.addWidget(box)
        box, body = card(tr('本机偏好'))
        form = QFormLayout()
        form.setSpacing(16)
        self.language_choice = QComboBox()
        self.language_choice.setObjectName('languageChoice')
        self.language_choice.setAccessibleName(tr('界面语言'))
        self.language_choice.addItem(tr('跟随系统 / System default'), 'system')
        self.language_choice.addItem('简体中文', 'zh_CN')
        self.language_choice.addItem('English', 'en')
        self.language_choice.setCurrentIndex(max(0, self.language_choice.findData(self.settings.get('language', 'system'))))
        self.language_choice.currentIndexChanged.connect(self.change_language)
        form.addRow(tr('界面语言'), self.language_choice)
        self.device_name = QLineEdit(self.settings.get("name"))
        self.device_name.setMaxLength(80)
        form.addRow(tr('设备名称'), self.device_name)
        self.swap = QCheckBox(tr('交换 Ctrl 与 ⌘ / Win'))
        self.swap.setChecked(self.settings.get("swap_ctrl_meta", False))
        self.swap.setToolTip(tr('接收远端输入时，沿用另一台电脑的复制粘贴修饰键习惯。'))
        form.addRow(tr('接收时的修饰键'), self.swap)
        self.startup = QCheckBox(tr('登录后自动启动'))
        from .startup import checkbox_state
        startup_checked, startup_hint = checkbox_state(bool(self.settings.get("startup")))
        # Programmatic fill is not a user choice. Only a later toggle may write login items.
        self._startup_shown = bool(startup_checked)
        self._startup_migrate = False
        self._startup_migrate_snapshot = None
        self.startup.setChecked(bool(startup_checked))
        self.startup_hint = text_label("", "hint", True)
        self._apply_startup_hint(startup_hint)
        self.startup.toggled.connect(self._on_startup_toggled)
        self.startup_migrate = QPushButton(tr('迁到独立登录值名'))
        self.startup_migrate.clicked.connect(self._request_login_migration)
        startup_field = QFrame()
        startup_column = QVBoxLayout(startup_field)
        startup_column.setContentsMargins(0, 0, 0, 0)
        startup_column.setSpacing(4)
        startup_column.addWidget(self.startup)
        startup_column.addWidget(self.startup_hint)
        startup_column.addWidget(self.startup_migrate)
        form.addRow(tr('开机启动'), startup_field)
        self._sync_migrate_button()
        self.pointer_highlight = QCheckBox(tr('远端控制时显示彩色光圈'))
        self.pointer_highlight.setChecked(self.settings.get('remote_pointer', True))
        form.addRow(tr('光标识别'), self.pointer_highlight)
        self.pointer_color = QComboBox()
        for label, color in [(tr('青绿'), '#16a38c'), (tr('蓝色'), '#3978df'), (tr('紫色'), '#945ce6'), (tr('橙色'), '#e48632')]:
            self.pointer_color.addItem(label, color)
        self.pointer_color.setCurrentIndex(max(0, self.pointer_color.findData(self.settings.get('pointer_color', '#16a38c'))))
        form.addRow(tr('光圈颜色'), self.pointer_color)
        body.addLayout(form)
        self.device_info = text_label(tr('设备指纹  {p0}', p0=self.identity.id[:16]), "hint")
        body.addWidget(self.device_info)
        layout.addWidget(box)
        self.remote_actions_panel = RemoteActionsPanel(self)
        layout.addWidget(self.remote_actions_panel.box)
        box, body = card(tr('软件更新'), tr('检查 GitHub 正式版 Release，下载后自动校验 SHA-256 并替换重启。'))
        update_row = QHBoxLayout()
        update_row.setSpacing(12)
        self.update_status_label = text_label(tr('当前版本：v{p0}', p0=__version__), "hint", True)
        update_row.addWidget(self.update_status_label, 1)
        self.check_update_button = QPushButton(tr('检查更新'))
        self.check_update_button.clicked.connect(lambda: self.check_for_updates(silent=False))
        update_row.addWidget(self.check_update_button)
        body.addLayout(update_row)
        self.auto_check_updates = QCheckBox(tr('启动时自动静默检查更新'))
        self.auto_check_updates.setChecked(self.settings.get('auto_check_updates', True))
        body.addWidget(self.auto_check_updates)
        layout.addWidget(box)
        box, body = card(tr('高权限游戏与组合键 · Windows'), tr('若 A 机或 B 机上的游戏以管理员身份运行，提升 MouseShare 权限可避免组合键被 Windows UIPI 拦截。'))
        self.run_as_admin = QCheckBox(tr('启动时以管理员身份运行（兼容高权限游戏）'))
        self.run_as_admin.setChecked(self.settings.get('run_as_admin', False))
        self.run_as_admin.setEnabled(sys.platform == 'win32')
        body.addWidget(self.run_as_admin)
        elev_row = QHBoxLayout()
        elev_row.setSpacing(12)
        elevated_now = bool(self.backend.is_elevated())
        self.elevate_now_button = QPushButton(tr('当前已以管理员身份运行') if elevated_now else tr('以管理员身份重启'))
        self.elevate_now_button.setEnabled(sys.platform == 'win32' and not elevated_now)
        self.elevate_now_button.clicked.connect(self.restart_as_admin)
        elev_row.addWidget(self.elevate_now_button, 0, Qt.AlignmentFlag.AlignLeft)
        elev_row.addWidget(text_label(
            tr('开启后将在下次启动时通过 UAC 请求管理员权限（与开机自启同开时每次登录会弹 UAC）；管理员模式下文件拖放受 UIPI 限制。'), 'hint', True), 1)
        body.addLayout(elev_row)
        if sys.platform != 'win32':
            body.addWidget(text_label(tr('此项仅适用于 Windows 端的高权限游戏窗口。'), 'hint', True))
        layout.addWidget(box)
        box, body = card(tr('宏软件兼容 · Windows'), tr('控制另一台电脑时，将本机宏软件模拟出的键鼠输入转发给对方。'))
        self.forward_injected = QCheckBox(tr('转发本机宏软件模拟输入'))
        self.forward_injected.setChecked(self.settings.get('forward_injected', False))
        self.forward_injected.setEnabled(sys.platform == 'win32')
        body.addWidget(self.forward_injected)
        body.addWidget(text_label(tr('仅在控制另一台电脑时生效；关闭或回到本机后仍忽略软件注入，不会引发回环。'), 'hint', True))
        body.addSpacing(4)
        body.addWidget(text_label(tr('放行给本机宏软件的触发键'), 'section'))
        body.addWidget(text_label(tr('点击下方键盘或鼠标键选择（绿色为已选）；控制对方时这些键会交给本机宏软件触发。'), 'hint', True))
        self.trigger_picker = TriggerPicker(self.settings.get('passthrough_triggers', []))
        self.passthrough_triggers = self.trigger_picker.manual_input
        self.trigger_picker.set_controls_enabled(sys.platform == 'win32' and self.forward_injected.isChecked())
        self.forward_injected.toggled.connect(
            lambda checked: self.trigger_picker.set_controls_enabled(sys.platform == 'win32' and checked))
        body.addWidget(self.trigger_picker)
        body.addSpacing(4)
        diag_row = QHBoxLayout()
        diag_row.setContentsMargins(0, 0, 0, 0)
        diag_row.setSpacing(10)
        self.macro_diagnostics = QCheckBox(tr('诊断日志（记录触发键与修饰键时序）'))
        self.macro_diagnostics.setChecked(self.settings.get('macro_diagnostics', False))
        self.macro_diagnostics.setEnabled(sys.platform == 'win32')
        diag_row.addWidget(self.macro_diagnostics)
        self.open_macro_log_button = QPushButton(tr('打开日志文件夹'))
        self.open_macro_log_button.setObjectName('link')
        self.open_macro_log_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_macro_log_button.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.settings.directory))))
        diag_row.addWidget(self.open_macro_log_button)
        diag_row.addStretch()
        body.addLayout(diag_row)
        body.addWidget(text_label(tr('默认关闭；开启后仅在控制另一台电脑且已转发宏输入时，把触发键、修饰键的 vk/scan/flags、鼠标按键和注入标志写入 macro-diagnostics.log。字符键和宏输入的文字只记为“其他”，不记录键值或内容。'), 'hint', True))
        body.addWidget(text_label(tr('提示：适用于走系统模拟（SendInput／keybd_event）的普通模式宏；若对方目标窗口以管理员运行，对方电脑的 MouseShare 也需右键「以管理员身份运行」。'), 'hint', True))
        if sys.platform != 'win32':
            body.addWidget(text_label(tr('这台 {p0} 不使用 Windows 钩子；此项在 Windows 端设置。', p0=OS_NAMES.get(platform.system(), tr('电脑'))), 'hint', True))
        layout.addWidget(box)
        box, body = card(tr('随时收回控制'))
        body.setSpacing(10)
        modifiers = ["Control", "Option"] if sys.platform == "darwin" else ["Ctrl", "Alt"]
        if sys.platform.startswith('linux'):
            modifiers.append('Shift')
        body.addWidget(keycaps([*modifiers, "Esc"], tr('立即收回键鼠')))
        body.addWidget(keycaps([*modifiers, 'G' if sys.platform.startswith('linux') else "F12"], tr('切换游戏模式')))
        if sys.platform == "darwin":
            body.addWidget(text_label(tr('部分 Mac 键盘需要同时按 Fn。'), "hint"))
        layout.addWidget(box)
        self.add_save_row(layout)
        layout.addStretch()

    def change_language(self, *args):
        preference = self.language_choice.currentData()
        self.settings.set(language=preference)
        set_language(preference)
        retranslate_widgets()
        # Repaint model-backed surfaces in place. Input hooks, sessions, transfer jobs,
        # layout drafts and all unsaved preference fields retain their identities.
        self.update_map()
        self.update_actions()
        self.refresh_peers()
        self.trigger_picker.retranslate()
        self.settings_changed()
        self.layout_editor.scene.update()
        if self.permission_guide:
            self.permission_guide.refresh()
        self.edge_portal.surface.visual.update()

    def build_game_page(self):
        layout, _ = self.make_page(tr('游戏模式'), tr('专注当前屏幕，让键鼠留在本机。'))
        box, body = card()
        row = QHBoxLayout()
        row.setSpacing(24)
        text = QVBoxLayout()
        text.setSpacing(6)
        text.addWidget(text_label(tr('手动锁定'), "section"))
        text.addWidget(text_label(tr('开启后暂停双向共享。退出游戏后，可随时恢复跨屏。'), "hint", True))
        self.game_detail = text_label(tr('全局快捷键：Ctrl + Alt + F12'), "hint", True)
        text.addWidget(self.game_detail)
        row.addLayout(text, 1)
        self.game_page_button = QPushButton(tr('开启游戏模式'))
        self.game_page_button.setObjectName("game")
        self.game_page_button.setIcon(line_icon("game", INK_2, checked=WARN_INK))
        self.game_page_button.setIconSize(QSize(19, 19))
        self.game_page_button.setMinimumWidth(156)
        self.game_page_button.setCheckable(True)
        self.game_page_button.clicked.connect(lambda: self.engine.command("game"))
        row.addWidget(self.game_page_button, 0, Qt.AlignmentFlag.AlignVCenter)
        body.addLayout(row)
        layout.addWidget(box)
        box, body = card(tr('自动保护 · Windows'), tr('前台出现全屏窗口或指定游戏进程时，自动锁定键鼠。'))
        self.fullscreen = QCheckBox(tr('全屏时自动开启游戏模式'))
        self.fullscreen.setChecked(self.settings.get("auto_fullscreen"))
        self.fullscreen.setEnabled(sys.platform == "win32")
        body.addWidget(self.fullscreen)
        body.addWidget(text_label(tr('全屏视频也会触发，可关闭此项并保留游戏进程检测。'), "hint", True))
        body.addSpacing(6)
        body.addWidget(text_label(tr('游戏进程'), "section"))
        self.games = QLineEdit("; ".join(self.settings.get("game_processes")))
        self.games.setPlaceholderText("League of Legends.exe; cs2.exe")
        self.games.setEnabled(sys.platform == "win32")
        body.addWidget(self.games)
        defaults = QPushButton(tr('补齐热门游戏名单'))
        defaults.setEnabled(sys.platform == 'win32')
        defaults.clicked.connect(lambda: self.games.setText('; '.join(add_defaults(
            [name.strip() for name in self.games.text().split(';') if name.strip()]))))
        body.addWidget(defaults, 0, Qt.AlignmentFlag.AlignLeft)
        body.addWidget(text_label(tr('默认覆盖 {p0} 组常见游戏，包括三角洲行动、英雄联盟、无畏契约、CS2、PUBG。补齐名单会保留自定义项目，点击保存后生效。', p0=len(GAMES)), 'hint', True))
        body.addWidget(text_label(tr('填写 .exe 文件名，多个进程用英文分号分隔。'), "hint", True))
        if sys.platform != "win32":
            body.addWidget(text_label(tr('这台 {p0} 可使用手动游戏模式；自动保护在 Windows 端设置。', p0=OS_NAMES.get(platform.system(), tr('电脑'))), "hint", True))
        layout.addWidget(box)
        self.add_save_row(layout)
        layout.addStretch()

    def add_save_row(self, layout):
        row = QHBoxLayout()
        row.setSpacing(12)
        save = QPushButton(tr('保存设置'))
        save.setObjectName("primary")
        save.setMinimumWidth(108)
        save.clicked.connect(self.save_settings)
        self.save_buttons = getattr(self, "save_buttons", [])
        self.save_buttons.append(save)
        row.addWidget(save)
        self.saved_labels = getattr(self, "saved_labels", [])
        hint = text_label(tr('更改后保存生效'), "hint", True)
        self.saved_labels.append(hint)
        row.addWidget(hint, 1)
        footer = QFrame()
        footer.setObjectName("footer")
        row.setContentsMargins(32, 12, 32, 14)
        footer.setLayout(row)
        self.page_layouts[layout].addWidget(footer)

    def form_values(self):
        return dict(name=self.device_name.text().strip(), side=self.side.currentData(),
                    sensitivity=self.speed.value(),
                    auto_fullscreen=self.fullscreen.isChecked(),
                    game_processes=[s.strip() for s in self.games.text().split(";") if s.strip()],
                    forward_injected=self.forward_injected.isChecked(),
                    passthrough_triggers=split_trigger_text(self.passthrough_triggers.text()),
                    macro_diagnostics=self.macro_diagnostics.isChecked(),
                    run_as_admin=self.run_as_admin.isChecked(),
                    auto_check_updates=self.auto_check_updates.isChecked(),
                    startup=self.startup.isChecked(), swap_ctrl_meta=self.swap.isChecked(),
                    remote_pointer=self.pointer_highlight.isChecked(), pointer_color=self.pointer_color.currentData())

    def bind_settings_feedback(self):
        self.saved_form = self.form_values()
        self.form_saved_once = False
        for signal in (self.device_name.textChanged, self.side.currentIndexChanged,
                       self.speed.valueChanged, self.fullscreen.toggled, self.games.textChanged,
                       self.forward_injected.toggled, self.passthrough_triggers.textChanged,
                       self.macro_diagnostics.toggled,
                       self.run_as_admin.toggled, self.auto_check_updates.toggled,
                       self.startup.toggled, self.swap.toggled, self.pointer_highlight.toggled, self.pointer_color.currentIndexChanged):
            signal.connect(self.settings_changed)
        self.settings_changed()

    def save_feedback(self, text, warning=False):
        for label in self.saved_labels:
            label.setText(text)
            label.setProperty("tone", "warning" if warning else "")
            label.style().unpolish(label)
            label.style().polish(label)

    def settings_changed(self, *args):
        dirty = self.form_values() != self.saved_form or bool(getattr(self, "_startup_migrate", False))
        for button in self.save_buttons:
            button.setEnabled(dirty)
        self.save_feedback(tr('有未保存的更改') if dirty else
                           tr('所有更改已保存') if self.form_saved_once else tr('更改后点击保存生效'), dirty)

    def update_actions(self):
        if not hasattr(self, "connect_button"):
            return
        selected = self.selected_id()
        session = self.network.peer_session(selected) if selected else None
        self.connect_button.setEnabled(bool(selected))
        self.control_button.setEnabled(bool(session and session.connected))
        self.connect_button.setText(tr('选择内容共享目标') if session and session.connected else tr('连接中…') if session else tr('配对并连接'))
        self.forget_button.setEnabled(selected in self.settings.get("peers"))

    def update_map(self):
        state = getattr(self, "ui_state", {})
        peer_name = state.get("peer_name") or tr('等待另一台电脑')
        peer_os = ""
        if state.get("peer_name"):
            peer = next((v for v in self.peers.values() if v.get("name") == peer_name), {})
            peer_os = OS_NAMES.get(peer.get("os"), "")
        self.screen_map.configure(side=self.settings.get("side"), local_name=self.settings.get("name"),
                                  local_os=OS_NAMES.get(platform.system(), platform.system()),
                                  peer_name=peer_name, peer_os=peer_os, connected=bool(state.get("connected")),
                                  blocked=bool(state.get("game") or state.get("paused") or state.get("system_blocked")
                                               or not state.get("ready")
                                               or state.get("connected") and not state.get("peer_available")),
                                  game=bool(state.get("game")), owner=state.get("state", "local"))
        direction = {"left": tr('左侧'), "right": tr('右侧'), "top": tr('上方'), "bottom": tr('下方')}[self.settings.get("side")]
        if not state.get("ready"):
            hint = tr('完成权限设置与输入检查后即可跨屏')
        elif state.get("game"):
            hint = tr('游戏保护中，键鼠留在本机')
        elif state.get("system_blocked"):
            hint = tr('系统恢复桌面后可继续共享')
        elif state.get("paused"):
            hint = tr('共享已暂停，点击「恢复共享」继续')
        elif not state.get("connected"):
            hint = tr('连接另一台电脑后即可跨屏')
        elif not state.get("peer_available"):
            hint = tr('对方暂不可用，请在对方电脑检查共享状态')
        elif state.get("state") == "sending":
            hint = tr('从对方屏幕原路返回即可收回')
        elif state.get("state") == "receiving":
            hint = tr('按 {p0} 收回控制', p0=shortcut('panic'))
        elif self.engine.layout():
            hint = tr('按屏幕布局，从相接的边缘跨屏；离线设备处会停止')
        else:
            hint = tr('移到{p0}边缘立即跨屏', p0=direction)
        self.edge_hint.setText(hint)
        self.permission_cta.setVisible(not state.get("ready"))

    def build_tray(self):
        self.tray = QSystemTrayIcon(tray_icon(sys.platform == "darwin"), self)
        self.tray.setToolTip("MouseShare")
        menu = QMenu()
        show = QAction(tr('打开 MouseShare'), self)
        show.triggered.connect(self.show_normal)
        menu.addAction(show)
        game = QAction(tr('切换游戏模式 · ') + shortcut('game'), self)
        game.triggered.connect(lambda: self.engine.command("game"))
        menu.addAction(game)
        release = QAction(tr('立即收回键鼠 · ') + shortcut('panic'), self)
        release.triggered.connect(lambda: self.engine.command("panic"))
        menu.addAction(release)
        share = QAction(tr('文件与剪贴板'), self)
        share.triggered.connect(self.show_sharing)
        menu.addAction(share)
        self.tray_update_action = QAction(tr('检查更新…'), self)
        self.tray_update_action.triggered.connect(lambda: self.check_for_updates(silent=False))
        menu.addAction(self.tray_update_action)
        self.tray.messageClicked.connect(self._on_tray_message_clicked)
        menu.addSeparator()
        quit_action = QAction(tr('退出'), self)
        quit_action.triggered.connect(QApplication.instance().quit)
        menu.addAction(quit_action)
        self.tray.setContextMenu(menu)
        self.tray.activated.connect(lambda why: self.show_normal()
                                   if why == QSystemTrayIcon.ActivationReason.Trigger else None)
        self.tray.show()

    def show_normal(self):
        self._refresh_login_startup_on_show()
        self.show()
        self.raise_()
        self.activateWindow()

    def _startup_user_changed(self):
        if not hasattr(self, "_startup_shown"):
            return False
        return bool(self.startup.isChecked()) != bool(self._startup_shown)

    def _apply_startup_hint(self, hint):
        text = hint or ""
        self.startup.setToolTip(text)
        self.startup_hint.setText(text)
        self.startup_hint.setVisible(bool(str(text)))

    def _apply_startup_hint_from_system(self):
        from .startup import checkbox_state
        checked, hint = checkbox_state(bool(self.settings.get("startup")))
        if self._startup_user_changed() or bool(self.startup.isChecked()) != bool(checked):
            return
        self._apply_startup_hint(hint)

    def _on_startup_toggled(self, _checked):
        if not self.startup.isChecked():
            expired = False
            if getattr(self, "_startup_migrate", False):
                expired = self._startup_migration_bound() != "ok"
            self._startup_migrate = False
            self._startup_migrate_snapshot = None
            if expired:
                self._load_startup_checkbox()
                return
        self._sync_migrate_button()
        if self._startup_user_changed():
            self._apply_startup_hint(tr(
                "登录启动的勾选还没保存。请点击「保存设置」后才会写入或删除登录项。"))
            return
        if self._startup_migrate:
            self._apply_startup_hint(tr(
                "已选择迁到独立登录值名。请点击「保存设置」后才会迁移；只保存其他设置不会迁移。"))
            return
        self._apply_startup_hint_from_system()

    def _sync_migrate_button(self):
        from .startup import migration_available
        pending_off = self._startup_user_changed() and not self.startup.isChecked()
        self.startup_migrate.setVisible(bool(migration_available()) and not pending_off)

    def _startup_migration_bound(self):
        from .startup import migration_still_bound
        return migration_still_bound(getattr(self, "_startup_migrate_snapshot", None))

    def _request_login_migration(self):
        from .startup import migration_available, migration_binding
        if not migration_available():
            return
        if self._startup_user_changed() and not self.startup.isChecked():
            return
        binding = migration_binding()
        if binding is None:
            text = tr("无法读取登录启动项，未更改登录项。")
            self.notice(text)
            self.save_feedback(text, warning=True)
            return
        self._startup_migrate = True
        self._startup_migrate_snapshot = binding
        self._apply_startup_hint(tr(
            "已选择迁到独立登录值名。请点击「保存设置」后才会迁移；只保存其他设置不会迁移。"))
        self.settings_changed()

    def _load_startup_checkbox(self):
        from .startup import checkbox_state
        checked, hint = checkbox_state(bool(self.settings.get("startup")))
        blocker = QSignalBlocker(self.startup)
        self.startup.setChecked(bool(checked))
        del blocker
        self._startup_shown = bool(checked)
        self._startup_migrate = False
        self._startup_migrate_snapshot = None
        if hasattr(self, "saved_form"):
            self.saved_form = {**self.saved_form, "startup": bool(checked)}
        self._apply_startup_hint(hint)
        if hasattr(self, "startup_migrate"):
            self._sync_migrate_button()
        if hasattr(self, "save_buttons"):
            self.settings_changed()

    def _refresh_login_startup_on_show(self):
        if not hasattr(self, "startup"):
            return
        if getattr(self, "_startup_migrate", False) and not self._startup_user_changed():
            if self._startup_migration_bound() == "ok":
                self._apply_startup_hint(tr(
                    "已选择迁到独立登录值名。请点击「保存设置」后才会迁移；只保存其他设置不会迁移。"))
            else:
                self._load_startup_checkbox()
        elif self._startup_user_changed():
            self._apply_startup_hint(tr(
                "登录启动的勾选还没保存。请点击「保存设置」后才会写入或删除登录项。"))
        else:
            self._load_startup_checkbox()
        if hasattr(self, "saved_form") and self.form_values() != self.saved_form:
            message = tr("还有未保存的更改。关闭窗口不会保存，请点击「保存设置」。")
            self.notice(message)
            self.save_feedback(message, warning=True)

    def notice(self, text):
        self.notice_label.setText(text)

    def _text_notice_suppressed(self, state):
        if state.get('error') or not state.get('ready') or state.get('system_blocked'):
            return True
        return bool(state.get('elevated_foreground') and not state.get('elevated'))

    def show_status(self, state):
        if state.get('active_peer'):
            self.network.select(state['active_peer'])
        previous_state = getattr(self, 'ui_state', {})
        self.ui_state = state
        self.remote_actions_panel.update(state["state"])
        need_permission = (not state["ready"] and sys.platform == "darwin" and
                           (self.demo or not all(self.backend.permission_status().values())))
        self.game_button.setChecked(state["manual_game"])
        self.game_button.setText(tr('游戏保护中') if state["game"] else tr('游戏模式'))
        self.game_page_button.setChecked(state["manual_game"])
        self.game_page_button.setText(tr('关闭游戏模式') if state["manual_game"] else tr('开启游戏模式'))
        self.game_detail.setText(state["auto_reason"] or (tr('手动保护已开启，键鼠留在本机。') if state["manual_game"]
                                  else tr('全局快捷键：Control + Option + F12') if sys.platform == "darwin"
                                  else tr('全局快捷键：') + shortcut('game')))
        self.pause_button.setText(tr('恢复共享') if state["paused"] else tr('暂停共享'))
        self.pause_button.setIcon(line_icon("play" if state["paused"] else "pause", INK_2, 16))
        peer = state["peer_name"]
        if not state["ready"]:
            title = tr('需要开启键鼠权限') if need_permission else tr('输入服务未就绪')
            detail = (tr('点击下方按钮，按步骤开启辅助功能与输入监控。') if need_permission else
                      state["error"] or tr('点击下方按钮检查输入服务。'))
        elif state["game"]:
            title, detail = tr('游戏模式 · 键鼠锁定本机'), state["auto_reason"] or tr('手动游戏模式已开启；再次按快捷键即可关闭。')
        elif state.get("system_blocked"):
            title, detail = tr('共享已安全暂停'), tr('系统处于锁屏或其他非交互桌面；恢复桌面后可继续使用。')
        elif state["paused"]:
            title, detail = tr('共享已暂停'), state["error"] or tr('点击恢复共享继续。')
        elif state["state"] == "sending":
            title, detail = tr('正在控制另一台电脑'), tr('键鼠输出到 {p0}。从对方屏幕原路返回即可收回。', p0=peer)
        elif state["state"] == "receiving":
            title = tr('正在接收远端键鼠')
            detail = tr('由 {p0} 控制。移动本机鼠标或按 {p1} 收回。', p0=peer, p1=shortcut('panic'))
        elif state["state"] == "standby":
            title, detail = tr('控制已交接到下一台电脑'), tr('本机光标已隐藏。操作实体键鼠或按收回快捷键可恢复。')
        elif state["connected"]:
            title = tr('已连接 · 本机控制中')
            detail = tr('已连接 {p0}。', p0=peer) + (tr('把鼠标移到相接边缘即可立即跨屏。') if state["peer_available"]
                                         else tr('对方已暂停共享、开启游戏模式或等待授权。'))
        else:
            title, detail = tr('等待连接'), tr('启动另一台电脑上的 MouseShare，然后在下方选择电脑进行配对。')
        self.state_label.setText(title)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setText(detail)
        badge = (tr('需要授权') if need_permission else tr('需要检查'), "warning") if not state["ready"] else (
            (tr('游戏模式'), "warning") if state["game"] else (tr('已暂停'), "idle")
            if state["paused"] or state.get("system_blocked") else (tr('已连接'), "active")
            if state["connected"] else (tr('等待连接'), "idle"))
        self.status_badge.set_status(*badge)
        self.permission_button.setText(tr('系统权限 · 已就绪') if state["ready"] else
                                       tr('系统权限 · 待授权') if need_permission else tr('输入服务 · 待检查'))
        self.permission_cta.setText(tr('设置键鼠权限') if need_permission else tr('检查输入服务'))
        if self.permission_button.property("tone") != ("" if state["ready"] else "warning"):
            self.permission_button.setProperty("tone", "" if state["ready"] else "warning")
            self.permission_button.setIcon(line_icon("shield", INK_2 if state["ready"] else WARN_INK, 17))
            self.permission_button.style().unpolish(self.permission_button)
            self.permission_button.style().polish(self.permission_button)
        self.permission_button.setToolTip(state["error"] or tr('检查辅助功能和输入监控权限'))
        self.update_map()
        self.update_actions()
        self.share_panel.update_recipients()
        self.tray.setToolTip(tr('MouseShare · {title}', title=title))
        if state.get('elevated_foreground') and not state.get('elevated'):
            if previous_state.get('elevated_foreground') != state.get('elevated_foreground'):
                self.notice(tr(
                    '检测到高权限窗口（{p0}），普通权限下无法捕获其组合键；请在「共享设置」点击「以管理员身份重启」。',
                    p0=state['elevated_foreground'],
                ))
        text_notice = state.get('text_notice') or ''
        previous_notice = previous_state.get('text_notice') or ''
        # Permission, elevation and system-pause notices outrank a text-cancel line.
        if text_notice and text_notice != previous_notice and not self._text_notice_suppressed(state):
            self.notice(text_notice)
        elif previous_notice and not text_notice and self.notice_label.text() == str(previous_notice):
            self.notice(tr('自动发现同一局域网内的设备，配对后加密连接。'))
        if state.get('game') or state.get('paused') or state.get('system_blocked') or not state['connected']:
            self.sharing.pause()
        if hasattr(self, 'share_panel'):
            self.share_panel.drop.setEnabled(self.sharing_allowed('files') and self.settings.get('file_sharing', True))
            session = self.network.session
            if not state['connected']:
                self.share_panel.status.setText(tr('连接另一台电脑后即可共享文件与剪贴板'))
            elif session and 'sharing-v1' not in getattr(session, 'peer_features', []):
                self.share_panel.status.setText(tr('文件与剪贴板需要两端均升级至 v0.3.0 或更新版本'))
            elif state.get('game') or state.get('paused') or state.get('system_blocked'):
                self.share_panel.status.setText(tr('内容共享已暂停；退出游戏保护或恢复共享后重新复制／发送'))
            elif not previous_state.get('connected'):
                self.share_panel.status.setText(tr('内容共享已就绪，重新复制要同步的内容'))
                if getattr(self, 'clipboard_sync', None):
                    self.clipboard_sync.poll()

    def found_peer(self, peer):
        if len(self.peers) < 64 or peer["id"] in self.peers:
            peer["seen"] = time.monotonic()
            self.peers[peer["id"]] = peer
        # Deterministic dialer prevents simultaneous automatic connection attempts.
        if (peer["id"] in self.settings.get("peers") and self.identity.id < peer["id"]
                and not self.network.peer_session(peer["id"]) and not self.demo):
            self.network.connect(peer["host"], peer["port"], peer["id"])
        self.refresh_peers()

    def refresh_peers(self):
        self.macros.refresh_peers()
        selected = self.selected_id()
        trusted = self.settings.get("peers")
        rows = {key: dict(value, id=key, os="", seen=0) for key, value in trusted.items()}
        rows.update({key: peer for key, peer in self.peers.items()
                     if time.monotonic() - peer["seen"] < 8})
        # Native buttons avoid Qt's Cocoa table selected-children bridge crash.
        # Keep them stable through periodic discovery updates and retain selection.
        for peer_id in list(self.peer_buttons):
            if peer_id not in rows:
                button = self.peer_buttons.pop(peer_id)
                self.peer_group.removeButton(button)
                self.peer_list.removeWidget(button)
                button.hide()
                button.deleteLater()
        for peer_id, peer in rows.items():
            button = self.peer_buttons.get(peer_id)
            if button is None:
                button = PeerCard()
                self.peer_buttons[peer_id] = button
                self.peer_group.addButton(button)
                self.peer_list.addWidget(button)
            status, tone = (tr('已配对'), "paired") if peer_id in trusted else (tr('待配对'), "idle")
            session = self.network.peer_session(peer_id)
            if session:
                status, tone = (tr('已连接'), "active") if session.connected else (tr('连接中'), "warning")
            elif not peer.get("seen"):
                status, tone = tr('离线 · 已配对'), "idle"
            os_name = OS_NAMES.get(peer.get("os"), tr('电脑'))
            name = peer.get("name", tr('电脑'))
            button.show_peer(name, os_name, peer.get("host", ""), status, tone)
            full_label = f"{name}，{os_name}，{peer.get('host', '')}，{status}"
            button.setAccessibleName(full_label)
            button.setToolTip(full_label)
            if peer_id == selected:
                button.setChecked(True)
        self.refresh_layout_devices()
        self.empty_label.setVisible(not rows)
        if rows and not self.peer_group.checkedButton():
            next(iter(self.peer_buttons.values())).setChecked(True)
        self.discovery_label.setText(tr('{p0} 台设备 · 自动发现', p0=len(rows)) if rows else tr('正在自动发现…'))
        self.update_map()
        self.update_actions()
        for key in list(self.dialogs):
            if self.dialogs[key][1].stopped.is_set():
                self.dialogs[key][0].reject()

    def selected_id(self):
        return next((peer_id for peer_id, button in getattr(self, "peer_buttons", {}).items()
                     if button.isChecked()), None)

    def save_diagnostics(self):
        trace.flush()
        macro_log.flush()
        # Opt-in local health snapshot, without keys, pointer paths or peer IDs.
        if self.demo or not (getattr(self, 'diagnostics_requested', False) or self.settings.get("diagnostics", False)):
            return
        report = {"version": __version__, "state": self.engine.state,
                  "pointer_ring_paints": self.remote_pointer.paint_count,
                  "captured": self.backend.captured, "ready": self.backend.ready(),
                  "error": self.backend.error,
                  "captured_moves": getattr(self.backend, "captured_moves", 0),
                  "cursor_shield": bool(getattr(getattr(self.backend, "_cursor_shield", None), "panels", [])),
                  "cursor_shield_error": getattr(getattr(self.backend, "_cursor_shield", None), "detail", "")}
        import time
        report.update(self.engine.health(), sampled_at=time.time(), recent_states=list(self.engine.health_transitions))
        path = self.settings.directory / "input-health.json"
        try:
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(report), encoding="utf-8")
            os.replace(temp, path)
        except OSError:
            pass

    def connect_selected(self):
        peer_id = self.selected_id()
        if not peer_id:
            self.notice(tr('请先在列表中选择一台电脑。'))
            return
        peer = self.peers.get(peer_id) or self.settings.get("peers").get(peer_id)
        if self.network.peer_session(peer_id):
            self.engine.command("select_peer", peer=peer_id)
            self.network.select(peer_id)
            self.notice(tr('已选择此电脑作为内容共享目标。屏幕布局决定键鼠切换方向。'))
            return
        self.notice(tr('正在连接；首次连接请在两台电脑上核对配对码。'))
        if not self.demo:
            self.network.connect(peer["host"], peer.get("port", 24872), peer_id)

    def connect_ip(self):
        host = self.manual_ip.text().strip()
        try:
            socket.inet_pton(socket.AF_INET, host)
        except OSError:
            self.notice(tr('请输入有效的 IPv4 地址，例如 192.168.1.20。'))
            return
        if not self.demo:
            self.network.connect(host)

    def forget_selected(self):
        peer_id = self.selected_id()
        if not peer_id:
            return
        self.settings.forget(peer_id)
        session = self.network.peer_session(peer_id)
        if session:
            session.stop()
        self.refresh_peers()
        self.notice(tr('配对已取消。下次连接将重新核对配对码。'))

    def pair_dialog(self, session):
        dialog = QDialog(self)
        dialog.setWindowTitle(tr('核对两台电脑的配对码'))
        dialog.setMinimumWidth(460)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(30, 28, 30, 26)
        layout.setSpacing(6)
        logo = QLabel()
        logo.setPixmap(app_icon().pixmap(52, 52))
        layout.addWidget(logo, 0, Qt.AlignmentFlag.AlignHCenter)
        layout.addSpacing(6)
        title = text_label(tr('核对配对码'), "section")
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        name = text_label(tr('请求连接：{p0}', p0=session.peer_name), "hint", True)
        name.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(name)
        layout.addSpacing(16)
        code = QWidget()
        code.setAccessibleName(tr('配对码 {p0}', p0=session.code))
        digits = QHBoxLayout(code)
        digits.setContentsMargins(0, 0, 0, 0)
        digits.setSpacing(8)
        digits.addStretch()
        for index, digit in enumerate(session.code):
            if index == 3:
                digits.addSpacing(14)
            tile = text_label(digit, "digit")
            tile.setAlignment(Qt.AlignmentFlag.AlignCenter)
            digits.addWidget(tile)
        digits.addStretch()
        layout.addWidget(code)
        layout.addSpacing(16)
        label = text_label(tr('请确认两台电脑显示相同的六位数字，再在两端点击确认。\n配对成功后，对方可以在共享开启时控制本机键鼠。'),
                           "hint", True)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(label)
        layout.addSpacing(18)
        row = QHBoxLayout()
        row.setSpacing(10)
        reject = QPushButton(tr('拒绝'))
        accept = QPushButton(tr('两端数字相同，确认配对'))
        accept.setObjectName("primary")
        row.addWidget(reject, 1)
        row.addWidget(accept, 2)
        layout.addLayout(row)
        accept.clicked.connect(dialog.accept)
        reject.clicked.connect(dialog.reject)
        key = id(session)
        self.dialogs[key] = dialog, session

        def finished(result):
            session.approve(result == QDialog.DialogCode.Accepted)
            self.dialogs.pop(key, None)
            dialog.deleteLater()
        dialog.finished.connect(finished)
        dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
        self.show_normal()
        dialog.open()

    def disconnected(self, session, message):
        self.engine.enqueue({"type": "disconnected", "session": session})
        self.bridge.error.emit(message)

    def save_settings(self):
        name = self.device_name.text().strip()
        if not name or any(ord(c) < 32 for c in name):
            self.notice(tr('请填写有效的本机名称。'))
            self.save_feedback(tr('请填写有效的本机名称。'), warning=True)
            return
        _, _, canonical_triggers, invalid_triggers = parse_passthrough_triggers(self.passthrough_triggers.text())
        if invalid_triggers:
            message = tr('无法识别的触发键：{p0}', p0=', '.join(invalid_triggers))
            self.notice(message)
            self.save_feedback(message, warning=True)
            return
        try:
            from .startup import apply_checkbox
            dropped = None
            if getattr(self, "_startup_migrate", False) and self.startup.isChecked():
                dropped = self._startup_migration_bound()
                if dropped != "ok":
                    # The click is no longer the registry in front of the user.
                    # Reload that registry and do not take the ordinary enable path.
                    self._load_startup_checkbox()
                else:
                    dropped = None
            migrate = bool(getattr(self, "_startup_migrate", False)) and self.startup.isChecked()
            if dropped is None and (migrate or self._startup_user_changed()):
                # Run stores the launch path. Re-resolve that path too, since a
                # link can change even while the original target still exists.
                if self._startup_mode is not None:
                    current = detect_install_mode(
                        platform_name="win32", machine=self._startup_mode.arch,
                        frozen=True, executable=sys.executable,
                    )
                    if current != self._startup_mode:
                        raise UpdateError(windows_path_warning())
                apply_checkbox(
                    True if migrate and not self._startup_user_changed() else self.startup.isChecked(),
                    saved=bool(self.settings.get("startup")),
                    explicit=True,
                )
            self.trigger_picker.set_triggers(canonical_triggers)
            self.settings.set(**self.form_values())
            self.engine.sync_backend_settings()
            self.engine.command("changed")
            self.device_info.setText(tr('设备指纹  {p0}', p0=self.identity.id[:16]))
            self.update_map()
            self._startup_migrate = False
            self._startup_migrate_snapshot = None
            self._startup_shown = bool(self.startup.isChecked())
            self.saved_form = self.form_values()
            self.form_saved_once = True
            self._sync_migrate_button()
            self._apply_startup_hint_from_system()
            self.settings_changed()
            if dropped == "unreadable":
                text = tr("无法读取登录启动项，未更改登录项。")
                self.notice(text)
                self.save_feedback(text, warning=True)
            elif dropped == "changed":
                text = tr("登录项刚刚被其他程序修改，未覆盖。")
                self.notice(text)
                self.save_feedback(text, warning=True)
            else:
                self.notice(tr('设置已保存。请在两台电脑上分别设置对方所在方向。'))
        except OSError as exc:
            text = exception_text(exc)
            if hasattr(self, "startup"):
                self._load_startup_checkbox()
            self.notice(text)
            self.save_feedback(text, warning=True)

    def check_permissions(self):
        if self.permission_guide is None:
            provider = (lambda: {"accessibility": False, "input_monitoring": False}) if self.demo else None
            self.permission_guide = PermissionGuide(
                self.backend, lambda: self.engine.command("permissions"), self,
                status_provider=provider, demo=self.demo, on_elevate=self.restart_as_admin)
        self.permission_guide.show()
        self.permission_guide.raise_()
        self.permission_guide.activateWindow()

    def restart_as_admin(self):
        if self.demo:
            self.notice(tr('演示模式不会重启进程。'))
            return
        if sys.platform != 'win32':
            self.notice(tr('此项仅适用于 Windows 端的高权限游戏窗口。'))
            return
        if self.backend.is_elevated():
            self.notice(tr('当前已以管理员身份运行。'))
            return
        try:
            accepted = _relaunch_as_admin(self._startup_mode)
        except UpdateError as exc:
            self.notice(exception_text(exc))
            return
        if accepted:
            self.shutdown()
            QApplication.instance().quit()
        else:
            self.notice(tr('未获得管理员授权，将继续以普通权限运行。'))

    def _on_tray_message_clicked(self):
        if self._tray_message_target == "update":
            self.open_update_dialog(start_check=self.latest_update is None)
        else:
            self.show_sharing()

    def _quit_for_update(self):
        self.shutdown()
        QApplication.instance().quit()

    def _schedule_update_cleanup(self):
        if self.closed:
            return
        threading.Thread(
            target=cleanup_after_update,
            args=(self.settings.directory,),
            kwargs={"current_version": __version__, "install_mode": self._startup_mode},
            daemon=True,
            name="update-cleanup",
        ).start()

    def open_update_dialog(self, *, start_check=False):
        if self.update_dialog is None:
            self.update_dialog = UpdateDialog(
                self.settings.directory,
                self._quit_for_update,
                self,
                checker=self._update_checker,
                mode_detector=lambda: self._startup_mode or detect_install_mode(),
            )
        if self.latest_update is not None and not start_check:
            self.update_dialog.apply_result(self.latest_update)
        self.update_dialog.show()
        self.update_dialog.raise_()
        self.update_dialog.activateWindow()
        if start_check:
            self.update_dialog.start_check()

    def check_for_updates(self, *, silent=False):
        if not silent:
            has_update = bool(self.latest_update and self.latest_update.status == "update_available")
            self.open_update_dialog(start_check=not has_update)
            return
        if self._checking_update or self.closed:
            return
        self._checking_update = True

        def worker():
            try:
                res = self._update_checker(current_version=__version__,
                                           install_mode=self._startup_mode or detect_install_mode())
            except Exception as exc:
                res = UpdateCheckResult(
                    status="error",
                    current_version=__version__,
                    message=tr('检查更新失败：{p0}', p0=type(exc).__name__),
                )
            if not self.closed:
                self.bridge.update_result.emit(res, True)

        threading.Thread(target=worker, daemon=True, name="startup-update-check").start()

    def _handle_update_result(self, result, silent):
        self._checking_update = False
        if self.closed:
            return
        self.latest_update = result
        if result.status == "update_available" and result.release:
            ver = result.release.version
            self.update_status_label.setText(tr('发现新版本 v{p0}，点击「检查更新」查看说明并升级。', p0=ver))
            self.update_button.setText(tr('发现新版本 v{p0}', p0=ver))
            self.update_button.setProperty("tone", "warning")
            self.update_button.setIcon(line_icon("update", WARN_INK, 17))
            self.update_button.style().unpolish(self.update_button)
            self.update_button.style().polish(self.update_button)
            self.tray_update_action.setText(tr('发现新版本 v{p0} · 立即更新', p0=ver))
            if silent and QSystemTrayIcon.isSystemTrayAvailable():
                self._tray_message_target = "update"
                self.tray.showMessage(
                    tr('MouseShare 发现新版本 v{p0}', p0=ver),
                    tr('点击查看更新说明并一键下载安装。'),
                )
        elif result.status == "up_to_date":
            self.update_status_label.setText(result.message or tr('当前已是最新版本（v{p0}）', p0=__version__))
            self.update_button.setText(tr('检查更新'))
            self.update_button.setProperty("tone", "")
            self.update_button.setIcon(line_icon("update", INK_2, 17))
            self.update_button.style().unpolish(self.update_button)
            self.update_button.style().polish(self.update_button)
            self.tray_update_action.setText(tr('检查更新…'))
        elif result.status == "no_release":
            if not silent:
                self.update_status_label.setText(result.message or tr('暂未找到可用的发布版本'))
        elif not silent:
            self.update_status_label.setText(result.message or tr('检查更新失败，请稍后重试。'))
        if self.update_dialog is not None and self.update_dialog.isVisible():
            self.update_dialog.apply_result(result)

    def show_update_notice(self, code: str):
        messages = {
            "cancelled": tr('更新已取消，已恢复运行当前版本。'),
            "rolled_back": tr('更新未能完成，已自动回滚并恢复到原版本。'),
            "hash_mismatch": tr('更新文件二次 SHA-256 校验未通过，已中止更新并恢复原版本。'),
            "failed": tr('更新未能完成，已恢复运行当前版本；可稍后重试或前往发布页手动下载。'),
            "uncertain": tr('未能确认新版本已经接管。旧版备份已保留，请先确认正在运行的程序；不要删除该备份，也不要覆盖正在运行的文件。'),
            "rollback_incomplete": tr('回滚没有全部完成，残留备份可能不完整。请不要启动混合目录，也不要删除仍在的备份。请将已核验的完整旧版包解压到新的空目录，只从新目录启动。'),
        }
        text = messages.get(code)
        if not text:
            return
        self.notice(text)
        self.update_status_label.setText(text)
        self.show_normal()
        if QSystemTrayIcon.isSystemTrayAvailable():
            self._tray_message_target = "update"
            self.tray.showMessage(tr('MouseShare · 更新提示'), text)

    def closeEvent(self, event):
        if QSystemTrayIcon.isSystemTrayAvailable() and not self.closed:
            self._tray_message_target = "sharing"
            self.hide()
            self.tray.showMessage(tr('MouseShare 正在后台运行'), tr('从托盘菜单退出；') + shortcut('panic') + tr(' 随时收回键鼠。'))
            event.ignore()
        else:
            event.accept()

    def shutdown(self):
        if self.closed:
            return
        self.closed = True
        self.timer.stop()
        if self.file_clipboard:
            self.file_clipboard.stop()
        self.remote_pointer.close()
        self.sharing.stop()
        if self.clipboard_sync:
            self.clipboard_sync.stop()
        self.edge_portal.close()
        if self.linux_session:
            self.linux_session.stop()
        if self.permission_guide:
            self.permission_guide.close()
        if self.update_dialog:
            self.update_dialog.close()
        for dialog, session in list(self.dialogs.values()):
            session.approve(False)
            dialog.reject()
        if not self.demo:
            self.engine.stop()
            self.discovery.stop()
            self.network.stop()
        trace.flush()
        macro_log.flush()
        self.tray.hide()


def _record_update_handoff(args, state: str) -> None:
    """Record an early exit or the primary instance for this update round.

    Failures are ignored. A missing or rejected receipt makes the sidecar treat
    the result as uncertain instead of deleting the backup.
    """
    receipt_dir = getattr(args, "update_receipt_dir", "") or ""
    round_id = getattr(args, "update_round", "") or ""
    if not receipt_dir or not round_id:
        return
    try:
        from pathlib import Path
        write_update_handoff_receipt(
            Path(receipt_dir),
            round_id=round_id,
            state=state,
            version=__version__,
            exe=sys.executable,
            pid=os.getpid(),
        )
    except (OSError, ValueError):
        return


def main():
    from .startup import RELEASE_OWNED_LOGIN_ARG, release_owned_login_startup
    if RELEASE_OWNED_LOGIN_ARG in sys.argv[1:]:
        release_owned_login_startup()
        return 0
    parser = argparse.ArgumentParser(description="MouseShare")
    parser.add_argument("--minimized", action="store_true")
    parser.add_argument("--demo", action="store_true", help="Show UI without hooks or network")
    parser.add_argument("--smoke-test", action="store_true", help="Validate packaged dependencies then exit")
    parser.add_argument('--preview-drop', action='store_true', help='Preview the drop overlay for 12 seconds, without input hooks')
    parser.add_argument('--drop-smoke-test', action='store_true', help='Validate native blur and clean up without hooks or network')
    parser.add_argument('--paste-to', help='Receive offered files into this existing local folder')
    parser.add_argument('--diagnostics', action='store_true', help='Write local input health counts without key values')
    parser.add_argument('--pointer-trace', action='store_true',
                        help='Log bounded local cursor coordinates, ownership and key timing during diagnosis')
    parser.add_argument('--wait-pid', type=int, default=0,
                        help='Wait for a previous MouseShare process to exit before starting')
    parser.add_argument('--elevated-attempt', action='store_true',
                        help='Internal guard to prevent repeated UAC prompts')
    parser.add_argument('--update-notice',
                        choices=('cancelled', 'rolled_back', 'hash_mismatch', 'failed', 'uncertain', 'rollback_incomplete'),
                        default='', help='Internal status banner shown after an aborted, uncertain, or rolled-back update')
    parser.add_argument('--update-round', default='', help=argparse.SUPPRESS)
    parser.add_argument('--update-receipt-dir', default='', help=argparse.SUPPRESS)
    args = parser.parse_args()
    set_language('system')
    if args.wait_pid:
        wait_for_pid_exit(args.wait_pid, timeout=5.0)
    startup_mode = None
    unrestored_code = ""
    if (sys.platform == "win32" and getattr(sys, "frozen", False)
            and not args.demo and not args.smoke_test and not args.drop_smoke_test
            and not args.preview_drop and not args.paste_to):
        try:
            startup_mode = detect_install_mode(platform_name="win32", frozen=True, executable=sys.executable)
            if startup_mode.kind == "windows_portable":
                unrestored_code = confirm_portable_unrestored(startup_mode.app_dir)
        except Exception:
            unrestored_code = "unverified_path"
        if unrestored_code:
            # Stop before elevation, single-instance IPC, settings or input hooks.
            app = QApplication.instance() or QApplication(sys.argv[:1])
            QMessageBox.critical(None, "MouseShare", _recovery_warning(unrestored_code))
            return 1
    if (sys.platform == "win32" and not args.demo and not args.smoke_test
            and not args.drop_smoke_test and not args.preview_drop
            and not args.paste_to and not args.elevated_attempt
            and not unrestored_code):
        try:
            if Settings().get("run_as_admin", False) and not is_elevated():
                if _relaunch_as_admin(startup_mode):
                    _record_update_handoff(args, "elevated_handoff")
                    return 0
        except UpdateError as exc:
            app = QApplication.instance() or QApplication(sys.argv[:1])
            QMessageBox.critical(None, "MouseShare", exception_text(exc))
            return 1
        except Exception:
            pass
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except (AttributeError, OSError):
            pass
    app = QApplication(sys.argv[:1])
    app.setApplicationName("MouseShare")
    app.setOrganizationName("makeSail")
    app.setApplicationVersion(__version__)
    app.setWindowIcon(app_icon())
    app.setQuitOnLastWindowClosed(False)
    apply_theme(app)
    if args.smoke_test:
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as directory:
            identity = Identity(Path(directory))
            assert identity.context(server=True)
            backend = create_backend(lambda event: True)
            assert backend.bounds()[2] > 0
            assert isinstance(backend.permissions(), bool)
            if sys.platform == 'darwin':
                print(json.dumps(backend.permission_status()), flush=True)
        # Fail packaging if the translation catalog was omitted or is unreadable.
        settings_language = language()
        for preference, expected in [('en', 'Preferences'), ('zh_CN', '共享设置')]:
            set_language(preference)
            assert tr('共享设置') == expected
        set_language(settings_language)
        print(f"MouseShare {__version__} smoke test OK ({platform.system()} {platform.machine()})")
        return 0
    if args.preview_drop or args.drop_smoke_test:
        from .drop_overlay import run_preview
        return run_preview(app, smoke=args.drop_smoke_test)
    # A fixed per-user local server prevents a second instance from installing duplicate hooks.
    name = f"MouseShare-{os.environ.get('USERNAME', os.environ.get('USER', 'desktop'))}"
    existing = QLocalSocket()
    existing.connectToServer(name)
    if existing.waitForConnected(400):
        from .context_menu import request, diagnostics_request
        existing.write(diagnostics_request(True, pointer=True) if args.pointer_trace else
                       diagnostics_request(True) if args.diagnostics else request(args.paste_to))
        existing.waitForBytesWritten(300)
        _record_update_handoff(args, "yielded_to_instance")
        return 0
    QLocalServer.removeServer(name)
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    if not server.listen(name):
        QMessageBox.critical(None, "MouseShare", tr('无法启动本机控制服务，请重启应用。'))
        return 1
    _record_update_handoff(args, "primary")
    try:
        settings = Settings()
        if args.pointer_trace and not args.demo:
            trace.enable(settings.directory)
        window = MainWindow(settings, Identity(settings.directory), args.demo, startup_mode=startup_mode)
        window.diagnostics_requested = args.diagnostics or args.pointer_trace
    except Exception as exc:
        QMessageBox.critical(None, "MouseShare", tr('启动失败：{p0}。请检查本机配置文件。', p0=type(exc).__name__))
        return 1

    def activate():
        pending = server.nextPendingConnection()
        if not pending:
            return
        data = bytearray()
        def read():
            data.extend(bytes(pending.readAll()))
            if len(data) > 8192:
                pending.abort()
                return
            if b'\n' not in data and data != b'show':
                return
            try:
                from .context_menu import parse_request
                destination = parse_request(bytes(data))
                if isinstance(destination, dict):
                    if destination.get('pointer') and not window.demo and trace.path is None:
                        trace.enable(window.settings.directory)
                    window.diagnostics_requested = destination['diagnostics']
                    window.save_diagnostics()
                elif destination and window.file_clipboard:
                    window.file_clipboard.action('paste', destination)
                else:
                    window.show_normal()
            except (ValueError, OSError):
                window.notice(tr('无法接收文件，请确认目标文件夹仍然存在'))
            pending.disconnectFromServer()
        pending.readyRead.connect(read)
        pending.disconnected.connect(pending.deleteLater)
        QTimer.singleShot(3000, pending.abort)
        read()
    server.newConnection.connect(activate)
    app.aboutToQuit.connect(window.shutdown)
    if args.paste_to and window.file_clipboard:
        def initial_paste():
            try:
                from .context_menu import parse_request, request
                window.file_clipboard.action('paste', parse_request(request(args.paste_to)))
            except (ValueError, OSError):
                window.notice(tr('无法接收文件，请确认目标文件夹仍然存在'))
        QTimer.singleShot(0, initial_paste)
    if not args.minimized:
        window.show()
        if sys.platform == "darwin" and not args.demo and not window.backend.permissions():
            QTimer.singleShot(0, window.check_permissions)
    notice_code = args.update_notice
    if not notice_code and startup_mode and startup_mode.kind == "windows_portable":
        try:
            verify_windows_location(startup_mode)
            notice_code = consume_portable_user_notice(startup_mode.app_dir)
        except UpdateError:
            pass  # Never consume a notice from a replacement directory.
    elif not notice_code and sys.platform != "win32" and getattr(sys, "frozen", False):
        from pathlib import Path
        notice_code = consume_portable_user_notice(Path(sys.executable).resolve().parent)
    if notice_code:
        QTimer.singleShot(0, lambda code=notice_code: window.show_update_notice(code))
    return app.exec()

