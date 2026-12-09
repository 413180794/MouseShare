"""Visual keyboard and mouse trigger picker for Windows macro passthrough."""
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QHBoxLayout, QScrollArea, QSizePolicy, QToolTip, QVBoxLayout

from .i18n import language, tr
from .i18n_widgets import QFrame, QLineEdit, QPushButton, QWidget
from .input.keymap import parse_passthrough_triggers
from .ui import INK, INK_3, LINE, LINE_STRONG, SURFACE, text_label


@dataclass(frozen=True)
class KeyCap:
    canonical: str
    x: float
    y: float
    w: float
    h: float
    zh: str
    en: str


def _row(y: float, specs: list[tuple], start_x: float = 0.0) -> list[KeyCap]:
    caps = []
    x = start_x
    for item in specs:
        if isinstance(item, (int, float)):
            x += float(item)
            continue
        canonical = item[0]
        w = float(item[1]) if len(item) > 1 else 1.0
        h = float(item[2]) if len(item) > 2 else 1.0
        zh = item[3] if len(item) > 3 else canonical
        en = item[4] if len(item) > 4 else zh
        caps.append(KeyCap(canonical, x, y, w, h, zh, en))
        x += w
    return caps


NAV_X = 15.45
NUM_X = 18.90
TOTAL_W = 22.90
TOTAL_H = 6.25

KEYBOARD_KEYS: tuple[KeyCap, ...] = tuple([
    # Row 0: Function row + system keys
    *_row(0.0, [
        ('Esc', 1, 1, 'Esc'), 1.0,
        ('F1',), ('F2',), ('F3',), ('F4',), 0.5,
        ('F5',), ('F6',), ('F7',), ('F8',), 0.5,
        ('F9',), ('F10',), ('F11',), ('F12',),
    ]),
    *_row(0.0, [
        ('PrintScreen', 1, 1, 'Prt', 'Prt'),
        ('ScrollLock', 1, 1, 'Scr', 'Scr'),
        ('Pause', 1, 1, 'Pau', 'Pau'),
    ], start_x=NAV_X),

    # Row 1: Number row + Ins/Home/PgUp + Numpad top
    *_row(1.25, [
        ('Grave', 1, 1, '`'),
        ('1',), ('2',), ('3',), ('4',), ('5',), ('6',), ('7',), ('8',), ('9',), ('0',),
        ('Minus', 1, 1, '-'), ('Equal', 1, 1, '='),
        ('Backspace', 2.0, 1, 'Bksp', 'Bksp'),
    ]),
    *_row(1.25, [
        ('Insert', 1, 1, 'Ins', 'Ins'),
        ('Home', 1, 1, 'Home', 'Home'),
        ('PageUp', 1, 1, 'PgUp', 'PgUp'),
    ], start_x=NAV_X),
    *_row(1.25, [
        ('NumLock', 1, 1, 'Num', 'Num'),
        ('NumDiv', 1, 1, '/'),
        ('NumMul', 1, 1, '*'),
        ('NumSub', 1, 1, '-'),
    ], start_x=NUM_X),

    # Row 2: QWERTY + Del/End/PgDn + Numpad 7-9 / +
    *_row(2.25, [
        ('Tab', 1.5, 1, 'Tab'),
        ('Q',), ('W',), ('E',), ('R',), ('T',), ('Y',), ('U',), ('I',), ('O',), ('P',),
        ('LeftBracket', 1, 1, '['), ('RightBracket', 1, 1, ']'),
        ('Backslash', 1.5, 1, '\\'),
    ]),
    *_row(2.25, [
        ('Delete', 1, 1, 'Del', 'Del'),
        ('End', 1, 1, 'End', 'End'),
        ('PageDown', 1, 1, 'PgDn', 'PgDn'),
    ], start_x=NAV_X),
    *_row(2.25, [
        ('Num7', 1, 1, '7'), ('Num8', 1, 1, '8'), ('Num9', 1, 1, '9'),
        ('NumAdd', 1, 2, '+'),
    ], start_x=NUM_X),

    # Row 3: ASDF + Numpad 4-6
    *_row(3.25, [
        ('CapsLock', 1.75, 1, 'Caps', 'Caps'),
        ('A',), ('S',), ('D',), ('F',), ('G',), ('H',), ('J',), ('K',), ('L',),
        ('Semicolon', 1, 1, ';'), ('Quote', 1, 1, "'"),
        ('Enter', 2.25, 1, 'Enter', 'Enter'),
    ]),
    *_row(3.25, [
        ('Num4', 1, 1, '4'), ('Num5', 1, 1, '5'), ('Num6', 1, 1, '6'),
    ], start_x=NUM_X),

    # Row 4: ZXCV + Up arrow + Numpad 1-3 / Ent
    *_row(4.25, [
        ('LShift', 2.25, 1, '左Shift', 'LShift'),
        ('Z',), ('X',), ('C',), ('V',), ('B',), ('N',), ('M',),
        ('Comma', 1, 1, ','), ('Period', 1, 1, '.'), ('Slash', 1, 1, '/'),
        ('RShift', 2.75, 1, '右Shift', 'RShift'),
    ]),
    *_row(4.25, [1.0, ('Up', 1, 1, '↑')], start_x=NAV_X),
    *_row(4.25, [
        ('Num1', 1, 1, '1'), ('Num2', 1, 1, '2'), ('Num3', 1, 1, '3'),
        ('NumEnter', 1, 2, 'Ent', 'Ent'),
    ], start_x=NUM_X),

    # Row 5: Bottom modifiers + Arrows + Numpad 0 / .
    *_row(5.25, [
        ('LCtrl', 1.25, 1, '左Ctrl', 'LCtrl'),
        ('LWin', 1.25, 1, '左Win', 'LWin'),
        ('LAlt', 1.25, 1, '左Alt', 'LAlt'),
        ('Space', 6.25, 1, '空格', 'Space'),
        ('RAlt', 1.25, 1, '右Alt', 'RAlt'),
        ('RWin', 1.25, 1, '右Win', 'RWin'),
        ('Menu', 1.25, 1, 'Menu', 'Menu'),
        ('RCtrl', 1.25, 1, '右Ctrl', 'RCtrl'),
    ]),
    *_row(5.25, [
        ('Left', 1, 1, '←'), ('Down', 1, 1, '↓'), ('Right', 1, 1, '→'),
    ], start_x=NAV_X),
    *_row(5.25, [
        ('Num0', 2.0, 1, '0'), ('NumDot', 1, 1, '.'),
    ], start_x=NUM_X),
])

# Mouse buttons offered as optional macro triggers (Left click intentionally excluded).
MOUSE_BUTTON_IDS: tuple[str, ...] = ('RightClick', 'Middle', 'X1', 'X2')

DISPLAY_ZH = {
    'Grave': '`', 'Minus': '-', 'Equal': '=', 'LeftBracket': '[', 'RightBracket': ']',
    'Backslash': '\\', 'Semicolon': ';', 'Quote': "'", 'Comma': ',', 'Period': '.', 'Slash': '/',
    'Insert': 'Ins', 'PageUp': 'PgUp', 'Delete': 'Del', 'PageDown': 'PgDn',
    'PrintScreen': 'PrtSc', 'ScrollLock': 'ScrLk', 'Backspace': 'Bksp',
    'Space': '空格', 'Left': '←', 'Right': '→', 'Up': '↑', 'Down': '↓',
    'LCtrl': '左Ctrl', 'RCtrl': '右Ctrl', 'LAlt': '左Alt', 'RAlt': '右Alt',
    'LShift': '左Shift', 'RShift': '右Shift', 'LWin': '左Win', 'RWin': '右Win',
    'RightClick': '右键', 'Middle': '中键', 'X1': '侧键1', 'X2': '侧键2',
}

DISPLAY_EN = {
    'Grave': '`', 'Minus': '-', 'Equal': '=', 'LeftBracket': '[', 'RightBracket': ']',
    'Backslash': '\\', 'Semicolon': ';', 'Quote': "'", 'Comma': ',', 'Period': '.', 'Slash': '/',
    'Insert': 'Ins', 'PageUp': 'PgUp', 'Delete': 'Del', 'PageDown': 'PgDn',
    'PrintScreen': 'PrtSc', 'ScrollLock': 'ScrLk',
    'RightClick': 'RightClick', 'Middle': 'Middle', 'X1': 'X1', 'X2': 'X2',
}

GREEN_FILL = QColor('#1f9d60')
GREEN_HOVER = QColor('#198952')
GREEN_BORDER = QColor('#136f42')
GREEN_BEVEL = QColor('#0f5b35')
GREEN_DISABLED_FILL = QColor('#93cfaf')
GREEN_DISABLED_BORDER = QColor('#72b894')


def format_trigger_label(canonical: str) -> str:
    table = DISPLAY_EN if language() == 'en' else DISPLAY_ZH
    return table.get(canonical, canonical)


class TriggerKeyboardCanvas(QWidget):
    """Proportionally scaled ANSI-104 clickable keyboard diagram."""

    toggled = Signal(str)

    MIN_UNIT = 25.0
    MAX_UNIT = 33.0
    PAD = 9.0
    GAP = 2.6

    def __init__(self, parent=None):
        super().__init__(parent)
        self._selected: set[str] = set()
        self._hovered: str | None = None
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(int(TOTAL_W * self.MIN_UNIT + self.PAD * 2))
        self.setMinimumHeight(int(TOTAL_H * self.MIN_UNIT + self.PAD * 2))

    def set_selected(self, triggers: set[str]):
        updated = set(triggers)
        if updated != self._selected:
            self._selected = updated
            self.update()

    def _geometry(self) -> tuple[float, float, float]:
        avail_w = max(self.width() - self.PAD * 2, TOTAL_W * self.MIN_UNIT)
        unit = max(self.MIN_UNIT, min(self.MAX_UNIT, avail_w / TOTAL_W))
        board_w = TOTAL_W * unit
        board_h = TOTAL_H * unit
        origin_x = max(self.PAD, (self.width() - board_w) / 2)
        origin_y = max(self.PAD, (self.height() - board_h) / 2)
        return origin_x, origin_y, unit

    def preferred_height_for_width(self, width: int) -> int:
        avail_w = max(width - self.PAD * 2, TOTAL_W * self.MIN_UNIT)
        unit = max(self.MIN_UNIT, min(self.MAX_UNIT, avail_w / TOTAL_W))
        return int(round(TOTAL_H * unit + self.PAD * 2))

    def sizeHint(self) -> QSize:
        unit = 30.0
        return QSize(int(round(TOTAL_W * unit + self.PAD * 2)),
                     int(round(TOTAL_H * unit + self.PAD * 2)))

    def key_rect(self, canonical: str) -> QRectF | None:
        ox, oy, unit = self._geometry()
        for cap in KEYBOARD_KEYS:
            if cap.canonical == canonical:
                return QRectF(
                    ox + cap.x * unit + self.GAP / 2,
                    oy + cap.y * unit + self.GAP / 2,
                    cap.w * unit - self.GAP,
                    cap.h * unit - self.GAP,
                )
        return None

    def _key_at(self, pos: QPointF) -> KeyCap | None:
        ox, oy, unit = self._geometry()
        for cap in KEYBOARD_KEYS:
            rect = QRectF(
                ox + cap.x * unit + self.GAP / 2,
                oy + cap.y * unit + self.GAP / 2,
                cap.w * unit - self.GAP,
                cap.h * unit - self.GAP,
            )
            if rect.contains(pos):
                return cap
        return None

    def mouseMoveEvent(self, event):
        cap = self._key_at(event.position()) if self.isEnabled() else None
        hovered = cap.canonical if cap else None
        if hovered != self._hovered:
            self._hovered = hovered
            self.setCursor(Qt.CursorShape.PointingHandCursor if hovered else Qt.CursorShape.ArrowCursor)
            self.update()
        if cap:
            label = format_trigger_label(cap.canonical)
            tip = f"{label} ({cap.canonical})" if label != cap.canonical else cap.canonical
            QToolTip.showText(event.globalPosition().toPoint(), tip, self)
        else:
            QToolTip.hideText()
        super().mouseMoveEvent(event)

    def leaveEvent(self, event):
        if self._hovered is not None:
            self._hovered = None
            self.setCursor(Qt.CursorShape.ArrowCursor)
            self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if self.isEnabled() and event.button() == Qt.MouseButton.LeftButton:
            cap = self._key_at(event.position())
            if cap:
                self.toggled.emit(cap.canonical)
                event.accept()
                return
        super().mousePressEvent(event)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        ox, oy, unit = self._geometry()
        enabled = self.isEnabled()
        english = language() == 'en'

        # Keyboard chassis
        chassis = QRectF(ox - self.PAD + 2, oy - self.PAD + 2,
                         TOTAL_W * unit + (self.PAD - 2) * 2, TOTAL_H * unit + (self.PAD - 2) * 2)
        p.setPen(QPen(QColor(LINE if enabled else '#e6eaec'), 1))
        p.setBrush(QColor('#edf2f4' if enabled else '#f5f7f8'))
        p.drawRoundedRect(chassis, 10, 10)

        # Subtle Numpad zone label in the empty space above Numpad
        num_header = QRectF(ox + NUM_X * unit, oy + 1, 4.0 * unit, unit - 2)
        header_font = QFont(self.font())
        header_font.setPixelSize(max(9, int(unit * 0.34)))
        header_font.setWeight(QFont.Weight.DemiBold)
        p.setFont(header_font)
        p.setPen(QColor(INK_3 if enabled else '#aeb8bc'))
        p.drawText(num_header, Qt.AlignmentFlag.AlignCenter, 'Numpad' if english else '小键盘')

        # Draw each keycap
        base_font_px = max(9, min(11, int(round(unit * 0.37))))
        for cap in KEYBOARD_KEYS:
            rect = QRectF(
                ox + cap.x * unit + self.GAP / 2,
                oy + cap.y * unit + self.GAP / 2,
                cap.w * unit - self.GAP,
                cap.h * unit - self.GAP,
            )
            selected = cap.canonical in self._selected
            hovered = enabled and self._hovered == cap.canonical

            if selected:
                fill = (GREEN_HOVER if hovered else GREEN_FILL) if enabled else GREEN_DISABLED_FILL
                border = GREEN_BORDER if enabled else GREEN_DISABLED_BORDER
                bevel = GREEN_BEVEL if enabled else GREEN_DISABLED_BORDER
                text_color = QColor('#ffffff')
            else:
                fill = QColor('#eef8f3' if hovered else SURFACE) if enabled else QColor('#f7f9fa')
                border = QColor('#6cbf97' if hovered else LINE_STRONG) if enabled else QColor('#e2e7ea')
                bevel = QColor('#59ae85' if hovered else '#bcc7cc') if enabled else QColor('#dce2e5')
                text_color = QColor(INK if enabled else '#9ca8ad')

            # Subtle keycap bottom edge depth
            shadow = rect.adjusted(0, 1.3, 0, 1.3)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bevel)
            p.drawRoundedRect(shadow, 5, 5)

            p.setPen(QPen(border, 1.15 if selected or hovered else 1.0))
            p.setBrush(fill)
            p.drawRoundedRect(rect, 5, 5)

            label = cap.en if english else cap.zh
            font = QFont(self.font())
            font.setWeight(QFont.Weight.DemiBold if selected else QFont.Weight.Medium)
            px = base_font_px
            font.setPixelSize(px)
            p.setFont(font)
            max_w = max(8.0, rect.width() - 4.0)
            while px > 7 and p.fontMetrics().horizontalAdvance(label) > max_w:
                px -= 1
                font.setPixelSize(px)
                p.setFont(font)
            p.setPen(text_color)
            p.drawText(rect.adjusted(1, 0, -1, 0), Qt.AlignmentFlag.AlignCenter, label)
        p.end()


class _KeyboardScroll(QScrollArea):
    """Horizontal scroll container that scales the keyboard to fit and scrolls when narrow."""

    def __init__(self, canvas: TriggerKeyboardCanvas, parent=None):
        super().__init__(parent)
        self.canvas = canvas
        self.setWidget(canvas)
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self._sync_height()

    def _sync_height(self):
        view_w = self.viewport().width() if self.viewport().width() > 0 else self.canvas.minimumWidth()
        h = self.canvas.preferred_height_for_width(view_w)
        self.canvas.setFixedHeight(h)
        extra = 12 if view_w < self.canvas.minimumWidth() else 2
        self.setFixedHeight(h + extra)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_height()


class TriggerPicker(QWidget):
    """Clickable keyboard + mouse button selector with collapsible manual input fallback."""

    changed = Signal()

    def __init__(self, initial=(), parent=None):
        super().__init__(parent)
        self._syncing = False
        self._selected_order: list[str] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        self.keyboard = TriggerKeyboardCanvas()
        self.keyboard.toggled.connect(self._toggle_trigger)
        self.keyboard_scroll = _KeyboardScroll(self.keyboard)
        root.addWidget(self.keyboard_scroll)

        # Mouse trigger buttons row (Right, Middle, X1, X2; Left click excluded)
        mouse_row = QHBoxLayout()
        mouse_row.setContentsMargins(0, 0, 0, 0)
        mouse_row.setSpacing(8)
        self.mouse_heading = text_label(tr('鼠标键'), 'hint')
        mouse_row.addWidget(self.mouse_heading)
        mouse_specs = (
            ('RightClick', tr('右键')),
            ('Middle', tr('中键 / 滚轮按下')),
            ('X1', tr('侧键 1（后退）')),
            ('X2', tr('侧键 2（前进）')),
        )
        self.mouse_buttons: dict[str, QPushButton] = {}
        for canonical, label in mouse_specs:
            btn = QPushButton(label)
            btn.setObjectName('triggerMouseBtn')
            btn.setCheckable(True)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda checked=False, c=canonical: self._set_mouse_trigger(c, checked))
            self.mouse_buttons[canonical] = btn
            mouse_row.addWidget(btn)
        mouse_row.addStretch()
        root.addLayout(mouse_row)

        # Selected summary + clear action
        summary_row = QHBoxLayout()
        summary_row.setContentsMargins(0, 0, 0, 0)
        summary_row.setSpacing(10)
        self.selected_label = text_label('', 'hint', True)
        summary_row.addWidget(self.selected_label, 1)
        self.clear_button = QPushButton(tr('清空'))
        self.clear_button.setObjectName('link')
        self.clear_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clear_button.clicked.connect(self.clear_selection)
        summary_row.addWidget(self.clear_button, 0, Qt.AlignmentFlag.AlignTop)
        root.addLayout(summary_row)

        # Collapsible advanced manual input fallback
        self.manual_toggle = QPushButton(tr('▸ 高级：手动输入'))
        self.manual_toggle.setObjectName('link')
        self.manual_toggle.setCheckable(True)
        self.manual_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.manual_toggle.toggled.connect(self._toggle_manual)
        toggle_row = QHBoxLayout()
        toggle_row.setContentsMargins(0, 0, 0, 0)
        toggle_row.addWidget(self.manual_toggle)
        toggle_row.addStretch()
        root.addLayout(toggle_row)

        self.manual_box = QWidget()
        manual_layout = QVBoxLayout(self.manual_box)
        manual_layout.setContentsMargins(0, 2, 0, 0)
        manual_layout.setSpacing(6)
        self.manual_input = QLineEdit()
        self.manual_input.setPlaceholderText('`; 1; 2; 3; 4; 5; Ins; Home; PgUp; Del; End; PgDn; RAlt; RCtrl; X1; X2; Middle')
        self.manual_input.textChanged.connect(self._on_manual_text_changed)
        manual_layout.addWidget(self.manual_input)
        self.manual_hint = text_label(
            tr('用英文分号分隔；支持 RAlt / 右Alt、RCtrl / 右Ctrl、LAlt、LCtrl、LShift、RShift、LWin、RWin、X1 / 侧键1、X2 / 侧键2、Middle / 中键、RightClick / 右键、Ins、Home / hm、PgUp / pup、Del、End、PgDn / pdn、F1–F12、A–Z、0–9、Num0–Num9 及符号键（分号键请写 semicolon，逗号键请写 comma）。'),
            'hint', True,
        )
        manual_layout.addWidget(self.manual_hint)
        self.manual_box.hide()
        root.addWidget(self.manual_box)

        self.set_triggers(initial)

    def _toggle_manual(self, expanded: bool):
        self.manual_box.setVisible(expanded)
        self.manual_toggle.setText(tr('▾ 高级：手动输入') if expanded else tr('▸ 高级：手动输入'))

    def set_controls_enabled(self, enabled: bool):
        self.keyboard.setEnabled(enabled)
        for btn in self.mouse_buttons.values():
            btn.setEnabled(enabled)
        self.clear_button.setEnabled(enabled and bool(self._selected_order))
        self.manual_input.setEnabled(enabled)

    def triggers(self) -> list[str]:
        return list(self._selected_order)

    def set_triggers(self, tokens):
        _, _, canonical, _ = parse_passthrough_triggers(tokens)
        self._selected_order = list(canonical)
        self._syncing = True
        try:
            self.manual_input.setText('; '.join(self._selected_order))
            self._refresh_visuals()
        finally:
            self._syncing = False

    def clear_selection(self):
        if not self._selected_order and not self.manual_input.text():
            return
        self._selected_order = []
        self._syncing = True
        try:
            self.manual_input.setText('')
            self._refresh_visuals()
        finally:
            self._syncing = False
        self.changed.emit()

    def _toggle_trigger(self, canonical: str):
        if canonical in self._selected_order:
            self._selected_order.remove(canonical)
        else:
            self._selected_order.append(canonical)
        self._push_selection_to_text()

    def _set_mouse_trigger(self, canonical: str, checked: bool):
        if checked and canonical not in self._selected_order:
            self._selected_order.append(canonical)
        elif not checked and canonical in self._selected_order:
            self._selected_order.remove(canonical)
        self._push_selection_to_text()

    def _push_selection_to_text(self):
        self._syncing = True
        try:
            self.manual_input.setText('; '.join(self._selected_order))
            self._refresh_visuals()
        finally:
            self._syncing = False
        self.changed.emit()

    def _on_manual_text_changed(self, text: str):
        if self._syncing:
            return
        _, _, canonical, _ = parse_passthrough_triggers(text)
        self._selected_order = list(canonical)
        self._refresh_visuals()
        self.changed.emit()

    def _refresh_visuals(self):
        selected_set = set(self._selected_order)
        self.keyboard.set_selected(selected_set)
        for canonical, btn in self.mouse_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(canonical in selected_set)
            btn.blockSignals(False)
        self.clear_button.setVisible(bool(self._selected_order))
        self.clear_button.setEnabled(self.keyboard.isEnabled() and bool(self._selected_order))
        self._refresh_summary()

    def _refresh_summary(self):
        if self._selected_order:
            joined = ' · '.join(format_trigger_label(item) for item in self._selected_order)
            self.selected_label.setText(tr('已选（{p0}）：{p1}', p0=len(self._selected_order), p1=joined))
        else:
            self.selected_label.setText(tr('已选：未选择（点击上方键盘或鼠标键添加）'))

    def retranslate(self):
        self._refresh_summary()
        self.keyboard.update()
