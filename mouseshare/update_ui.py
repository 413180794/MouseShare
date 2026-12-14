"""Orca-style update dialog: version info, release notes, SHA-256 download, and restart."""
from __future__ import annotations

import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QHBoxLayout, QPlainTextEdit, QProgressBar, QVBoxLayout

from . import __version__
from .i18n import exception_text, tr
from .i18n_widgets import QDialog, QPushButton
from .ui import StatusBadge, card, text_label
from .updater import (
    RELEASES_PAGE,
    UpdateCancelled,
    UpdateCheckResult,
    UpdateError,
    check_for_update,
    check_update_target,
    detect_install_mode,
    download_and_verify,
    fetch_checksums,
    launch_update,
    resolve_expected_sha256,
)


def _format_bytes(count: int) -> str:
    value = float(max(0, count))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{count} B"


def _package_kind_label(kind: str):
    return {
        "windows_installer": tr('Windows 安装版'),
        "windows_portable": tr('Windows 便携版'),
        "macos_dmg": tr('macOS 安装包'),
        "linux_portable": tr('Linux 便携版'),
        "linux_deb": tr('Linux 安装包'),
        "source": tr('源码运行模式'),
    }.get(kind, tr('安装包'))


class _UpdateSignals(QObject):
    checked = Signal(object)
    progress = Signal(int, int)
    stage = Signal(object)
    finished = Signal(bool, object)
    failed = Signal(object)


class UpdateDialog(QDialog):
    def __init__(
        self,
        data_dir: Path,
        on_restart_requested,
        parent=None,
        *,
        checker=check_for_update,
        downloader=download_and_verify,
        checksums_fetcher=fetch_checksums,
        launcher=launch_update,
        mode_detector=detect_install_mode,
    ):
        super().__init__(parent)
        self.data_dir = Path(data_dir)
        self.on_restart_requested = on_restart_requested
        self._checker = checker
        self._downloader = downloader
        self._checksums_fetcher = checksums_fetcher
        self._launcher = launcher
        self._mode_detector = mode_detector
        self.result: UpdateCheckResult | None = None
        self._busy = False
        self._downloading = False
        self._cancel = threading.Event()
        self._signals = _UpdateSignals(self)
        self._signals.checked.connect(self._on_checked)
        self._signals.progress.connect(self._on_progress)
        self._signals.stage.connect(self._on_stage)
        self._signals.finished.connect(self._on_download_finished)
        self._signals.failed.connect(self._on_download_failed)

        self.setWindowTitle(tr('MouseShare · 检查更新'))
        self.resize(560, 480)
        self.setMinimumSize(480, 400)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(26, 22, 26, 20)
        layout.setSpacing(12)

        header = QHBoxLayout()
        header.setSpacing(12)
        titles = QVBoxLayout()
        titles.setSpacing(4)
        self.heading_label = text_label(tr('检查更新'), "title")
        self.version_label = text_label(tr('当前版本：v{p0}', p0=__version__), "subtitle", True)
        titles.addWidget(self.heading_label)
        titles.addWidget(self.version_label)
        header.addLayout(titles, 1)
        self.badge = StatusBadge(tr('等待检查'))
        header.addWidget(self.badge, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(header)

        box, body = card(tr('更新说明'))
        body.setContentsMargins(18, 16, 18, 16)
        body.setSpacing(10)
        self.notes_view = QPlainTextEdit()
        self.notes_view.setReadOnly(True)
        self.notes_view.setMinimumHeight(165)
        self.notes_view.setPlaceholderText(tr('暂无更新说明。'))
        body.addWidget(self.notes_view, 1)
        layout.addWidget(box, 1)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.hide()
        layout.addWidget(self.progress_bar)

        self.status_label = text_label(tr('点击「重新检查」获取最新正式版本信息。'), "hint", True)
        layout.addWidget(self.status_label)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.release_page_button = QPushButton(tr('查看发布页'))
        self.release_page_button.setObjectName("link")
        self.release_page_button.clicked.connect(self.open_release_page)
        actions.addWidget(self.release_page_button)
        actions.addStretch()
        self.recheck_button = QPushButton(tr('重新检查'))
        self.recheck_button.clicked.connect(self.start_check)
        actions.addWidget(self.recheck_button)
        self.close_button = QPushButton(tr('关闭'))
        self.close_button.clicked.connect(self._handle_close_click)
        actions.addWidget(self.close_button)
        self.install_button = QPushButton(tr('下载并重启更新'))
        self.install_button.setObjectName("primary")
        self.install_button.setEnabled(False)
        self.install_button.clicked.connect(self.start_download)
        actions.addWidget(self.install_button)
        layout.addLayout(actions)

    def apply_result(self, result: UpdateCheckResult):
        self.result = result
        self._busy = False
        self._downloading = False
        self.progress_bar.hide()
        self.recheck_button.setEnabled(True)
        self.close_button.setText(tr('稍后') if result.status == "update_available" else tr('关闭'))
        if result.status == "update_available" and result.release:
            mode = result.install_mode or self._mode_detector()
            rel = result.release
            self.heading_label.setText(tr('发现新版本 v{p0}', p0=rel.version))
            self.badge.set_status(tr('有新版本'), "active")
            self.version_label.setText(
                tr('当前 v{p0} → 最新 v{p1} · {p2}',
                   p0=result.current_version, p1=rel.version, p2=_package_kind_label(mode.kind))
            )
            self.notes_view.setPlainText(rel.notes or rel.title)
            if result.asset:
                size_hint = f" ({_format_bytes(result.asset.size)})" if result.asset.size else ""
                self.status_label.setText(
                    tr('安装包：{p0}{p1} · 下载后将自动校验 SHA-256。', p0=result.asset.name, p1=size_hint)
                )
                self.install_button.setEnabled(True)
            else:
                self.status_label.setText(tr('当前平台未找到对应安装包，请前往发布页手动下载。'))
                self.install_button.setEnabled(False)
        elif result.status == "up_to_date":
            self.heading_label.setText(tr('已是最新版本'))
            self.badge.set_status(tr('已是最新'), "paired")
            self.version_label.setText(tr('当前版本：v{p0}', p0=result.current_version))
            self.notes_view.setPlainText(
                result.release.notes if result.release and result.release.notes
                else tr('当前已经是最新版本，无需更新。')
            )
            self.status_label.setText(result.message or tr('当前已是最新版本（v{p0}）', p0=result.current_version))
            self.install_button.setEnabled(False)
        elif result.status == "no_release":
            self.heading_label.setText(tr('暂未找到可用版本'))
            self.badge.set_status(tr('暂无版本'), "idle")
            self.version_label.setText(tr('当前版本：v{p0}', p0=result.current_version))
            self.notes_view.setPlainText(tr('仓库暂未找到可下载的发布版本，请稍后再试或前往发布页查看。'))
            self.status_label.setText(result.message or tr('暂未找到可用的发布版本'))
            self.install_button.setEnabled(False)
        else:
            self.heading_label.setText(tr('检查更新失败'))
            self.badge.set_status(tr('检查失败'), "warning")
            self.version_label.setText(tr('当前版本：v{p0}', p0=result.current_version))
            self.status_label.setText(result.message or tr('无法连接更新服务器，请稍后重试。'))
            self.install_button.setEnabled(False)

    def start_check(self):
        if self._busy or self._downloading:
            return
        self._busy = True
        self.recheck_button.setEnabled(False)
        self.install_button.setEnabled(False)
        self.badge.set_status(tr('检查中'), "idle")
        self.status_label.setText(tr('正在检查 GitHub 正式版 Release…'))

        def worker():
            try:
                res = self._checker(current_version=__version__, install_mode=self._mode_detector())
            except Exception as exc:
                res = UpdateCheckResult(
                    status="error",
                    current_version=__version__,
                    message=tr('检查更新失败：{p0}', p0=type(exc).__name__),
                )
            self._signals.checked.emit(res)

        threading.Thread(target=worker, daemon=True, name="update-check").start()

    def _on_checked(self, result: UpdateCheckResult):
        self.apply_result(result)

    def start_download(self):
        if self._downloading or not self.result or not self.result.release or not self.result.asset:
            return
        release = self.result.release
        asset = self.result.asset
        try:
            mode = self.result.install_mode or self._mode_detector()
            check_update_target(mode)
        except UpdateError as exc:
            self._on_download_failed(exception_text(exc))
            return
        self._downloading = True
        self._cancel.clear()
        self.install_button.setEnabled(False)
        self.recheck_button.setEnabled(False)
        self.close_button.setText(tr('取消'))
        self.badge.set_status(tr('下载中'), "active")
        self.progress_bar.setRange(0, 100 if asset.size else 0)
        self.progress_bar.setValue(0)
        self.progress_bar.show()
        self.status_label.setText(tr('正在获取 SHA-256 校验信息…'))

        def worker():
            try:
                sums_text = self._checksums_fetcher(release.checksums_url) if release.checksums_url else ""
                expected = resolve_expected_sha256(asset, sums_text)
                if self._cancel.is_set():
                    raise UpdateCancelled()
                self._signals.stage.emit(tr('正在下载 {p0}…', p0=asset.name))
                work_dir = self.data_dir / "updates" / release.version
                verified = self._downloader(
                    asset,
                    work_dir,
                    expected,
                    progress=lambda done, total: self._signals.progress.emit(done, total),
                    cancel_event=self._cancel,
                )
                self._signals.stage.emit(tr('SHA-256 校验通过，正在准备安装并重启…'))
                if self._launcher is launch_update:
                    should_quit, message = self._launcher(
                        verified, mode, work_dir, expected_sha256=expected,
                        target_version=release.version,
                    )
                else:
                    should_quit, message = self._launcher(verified, mode, work_dir)
                self._signals.finished.emit(should_quit, message)
            except UpdateCancelled:
                self._signals.failed.emit(tr('已取消下载。'))
            except Exception as exc:
                self._signals.failed.emit(exception_text(exc))

        threading.Thread(target=worker, daemon=True, name="update-download").start()

    def _on_progress(self, done: int, total: int):
        if total > 0:
            self.progress_bar.setRange(0, 100)
            pct = min(100, int(done * 100 / total))
            self.progress_bar.setValue(pct)
            self.status_label.setText(
                tr('正在下载… {p0} / {p1}（{p2}%）',
                   p0=_format_bytes(done), p1=_format_bytes(total), p2=pct)
            )
        else:
            self.progress_bar.setRange(0, 0)
            self.status_label.setText(tr('正在下载… {p0}', p0=_format_bytes(done)))

    def _on_stage(self, message):
        self.status_label.setText(message)

    def _on_download_finished(self, should_quit: bool, message):
        self._downloading = False
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(100)
        self.badge.set_status(tr('已就绪'), "active")
        self.status_label.setText(message)
        self.close_button.setText(tr('关闭'))
        self.recheck_button.setEnabled(True)
        if should_quit and self.on_restart_requested:
            self.on_restart_requested()

    def _on_download_failed(self, message):
        self._downloading = False
        self.progress_bar.hide()
        self.badge.set_status(tr('未完成'), "warning")
        self.status_label.setText(message)
        self.close_button.setText(tr('关闭'))
        self.recheck_button.setEnabled(True)
        self.install_button.setEnabled(bool(self.result and self.result.asset))

    def open_release_page(self):
        url = self.result.release.html_url if self.result and self.result.release else RELEASES_PAGE
        QDesktopServices.openUrl(QUrl(url))

    def _handle_close_click(self):
        if self._downloading:
            self._cancel.set()
            self.status_label.setText(tr('正在取消下载…'))
            return
        self.reject()

    def closeEvent(self, event):
        if self._downloading:
            self._cancel.set()
        super().closeEvent(event)
