"""An optional click-through colored ring identifies remotely controlled input."""
from .pointer_trace import trace
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtGui import QColor, QCursor, QPainter, QPen
from PySide6.QtWidgets import QWidget


class RemotePointer(QWidget):
    def __init__(self, window):
        super().__init__(None, Qt.WindowType.Tool | Qt.WindowType.FramelessWindowHint |
                         Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.WindowDoesNotAcceptFocus |
                         Qt.WindowType.WindowTransparentForInput)
        self.window = window
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        # The receiver normally types into another app. Keep this non-key
        # tool panel onscreen when that app becomes active on macOS.
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.resize(40, 40)
        self.color = QColor('#16a38c')
        self.paint_count = 0
        self.timer = QTimer(self)
        self.timer.setInterval(20)
        self.timer.timeout.connect(self.refresh)
        self.timer.start()

    def refresh(self):
        visible = (not self.window.demo and self.window.engine.state == 'receiving'
                   and self.window.settings.get('remote_pointer', True) and self.window.engine.available)
        if visible:
            origin = QCursor.pos() - QPoint(self.width()//2, self.height()//2)
            if self.pos() != origin:
                self.move(origin)
                trace.record('ring_move', left=origin.x(), top=origin.y())
            color = QColor(self.window.settings.get('pointer_color', '#16a38c'))
            if not color.isValid():
                color = QColor('#16a38c')
            if self.color != color:
                self.color = color
                self.update()
        if self.isVisible() != visible:
            self.setVisible(visible)
            trace.record('ring_visible', visible=visible)

    def paintEvent(self, event):
        self.paint_count += 1
        trace.record('ring_paint', count=self.paint_count)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor('#ffffff'), 5))
        painter.drawEllipse(5, 5, 30, 30)
        painter.setPen(QPen(self.color, 2.5))
        painter.drawEllipse(5, 5, 30, 30)

    def closeEvent(self, event):
        self.timer.stop()
        super().closeEvent(event)
