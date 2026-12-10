"""Cross-platform tests for GitHub Release updater, SHA-256 verification, sidecar scripts, and UI."""
import hashlib
import io
import json
import os
import threading
import urllib.error
import zipfile
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtWidgets import QApplication

from mouseshare.app import MainWindow
from mouseshare.config import Settings
from mouseshare.i18n import set_language
from mouseshare.security import Identity
from mouseshare.ui import apply_theme
from mouseshare.update_ui import UpdateDialog
from mouseshare.updater import (
    InstallMode,
    ReleaseAsset,
    ReleaseInfo,
    UpdateCancelled,
    UpdateCheckResult,
    UpdateError,
    build_windows_installer_script,
    build_windows_portable_script,
    check_for_update,
    detect_install_mode,
    download_and_verify,
    is_newer,
    launch_update,
    parse_sha256sums,
    parse_version,
    resolve_expected_sha256,
    select_asset,
    stage_portable_zip,
)


class _FakeResponse(io.BytesIO):
    def __init__(self, data: bytes, *, url: str = "", headers: dict | None = None):
        super().__init__(data)
        self._url = url
        self.headers = headers or {"Content-Length": str(len(data))}

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


class _FakeOpener:
    def __init__(self, routes):
        self.routes = routes
        self.requested = []

    def open(self, req, timeout=12.0):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        self.requested.append(url)
        handler = self.routes.get(url)
        if handler is None:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        if callable(handler):
            return handler(url)
        return handler


def test_version_parsing_and_comparison():
    assert parse_version("v0.7.10") == parse_version("0.7.10")
    assert is_newer("v0.7.10", "0.7.4")
    assert is_newer("0.8.0", "0.7.10")
    assert is_newer("0.8.0", "0.8.0-rc.1")
    assert not is_newer("0.7.10", "0.7.10")
    assert not is_newer("0.7.4", "0.7.10")
    with pytest.raises(ValueError):
        parse_version("not-a-version")


def test_detect_install_mode_and_asset_selection(tmp_path):
    # Windows installed (unins000.exe exists) -> Setup.exe
    inst_dir = tmp_path / "installed"
    inst_dir.mkdir()
    (inst_dir / "MouseShare.exe").write_bytes(b"exe")
    (inst_dir / "unins000.exe").write_bytes(b"unins")
    win_inst = detect_install_mode(
        platform_name="win32", machine="AMD64", frozen=True, executable=inst_dir / "MouseShare.exe",
    )
    assert win_inst.kind == "windows_installer"

    # Windows portable (no unins000.exe) -> portable.zip
    port_dir = tmp_path / "portable"
    port_dir.mkdir()
    (port_dir / "MouseShare.exe").write_bytes(b"exe")
    win_port = detect_install_mode(
        platform_name="win32", machine="AMD64", frozen=True, executable=port_dir / "MouseShare.exe",
    )
    assert win_port.kind == "windows_portable"

    assets = [
        ReleaseAsset("MouseShare-0.8.0-Windows-x64-Setup.exe", "https://example.invalid/setup.exe", 100),
        ReleaseAsset("MouseShare-0.8.0-Windows-x64-portable.zip", "https://example.invalid/portable.zip", 100),
        ReleaseAsset("MouseShare-0.8.0-macOS-arm64.dmg", "https://example.invalid/mac-arm64.dmg", 100),
        ReleaseAsset("MouseShare-0.8.0-macOS-x86_64.dmg", "https://example.invalid/mac-x64.dmg", 100),
        ReleaseAsset("MouseShare-0.8.0-Linux-x64.tar.gz", "https://example.invalid/linux-x64.tar.gz", 100),
        ReleaseAsset("MouseShare-0.8.0-Linux-x64.deb", "https://example.invalid/linux-x64.deb", 100),
    ]
    assert select_asset(assets, "0.8.0", win_inst).name == "MouseShare-0.8.0-Windows-x64-Setup.exe"
    assert select_asset(assets, "0.8.0", win_port).name == "MouseShare-0.8.0-Windows-x64-portable.zip"

    mac_arm = detect_install_mode(
        platform_name="darwin", machine="arm64", frozen=True,
        executable=Path("/Applications/MouseShare.app/Contents/MacOS/MouseShare"),
    )
    assert select_asset(assets, "0.8.0", mac_arm).name == "MouseShare-0.8.0-macOS-arm64.dmg"

    linux_port = detect_install_mode(
        platform_name="linux", machine="x86_64", frozen=True, executable=tmp_path / "MouseShare",
    )
    assert select_asset(assets, "0.8.0", linux_port).name == "MouseShare-0.8.0-Linux-x64.tar.gz"


def test_check_for_update_states_and_rate_limit_fallback(tmp_path):
    win_port = InstallMode("win32", "x64", "windows_portable", tmp_path, tmp_path / "MouseShare.exe", True)
    digest = "a" * 64
    payload = {
        "tag_name": "v0.8.0",
        "name": "MouseShare v0.8.0",
        "body": "- 修复游戏内 Alt+E / Alt+F 组合键\n- 新增检查更新",
        "html_url": "https://github.com/413180794/MouseShare/releases/tag/v0.8.0",
        "published_at": "2026-12-10T00:00:00Z",
        "draft": False,
        "prerelease": False,
        "assets": [
            {
                "name": "MouseShare-0.8.0-Windows-x64-portable.zip",
                "browser_download_url": "https://github.com/413180794/MouseShare/releases/download/v0.8.0/MouseShare-0.8.0-Windows-x64-portable.zip",
                "size": 12345,
                "digest": f"sha256:{digest}",
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": "https://github.com/413180794/MouseShare/releases/download/v0.8.0/SHA256SUMS.txt",
                "size": 120,
            },
        ],
    }
    opener = _FakeOpener({
        "https://api.github.com/repos/413180794/MouseShare/releases/latest":
            lambda u: _FakeResponse(json.dumps(payload).encode("utf-8"), url=u),
    })

    # Newer version found
    res = check_for_update(current_version="0.7.10", install_mode=win_port, opener=opener)
    assert res.status == "update_available"
    assert res.release.version == "0.8.0"
    assert "Alt+E" in res.release.notes
    assert res.asset.name == "MouseShare-0.8.0-Windows-x64-portable.zip"

    # Already up to date
    res_same = check_for_update(current_version="0.8.0", install_mode=win_port, opener=opener)
    assert res_same.status == "up_to_date"

    # 404 (only pre-releases exist) -> no_release
    res_404 = check_for_update(current_version="0.7.10", install_mode=win_port, opener=_FakeOpener({}))
    assert res_404.status == "no_release"

    # 403 API rate limit -> automatic web redirect + SHA256SUMS.txt fallback!
    def rate_limited(u):
        raise urllib.error.HTTPError(u, 403, "rate limit exceeded", {}, None)

    sums_body = f"{digest}  MouseShare-0.8.0-Windows-x64-portable.zip\n".encode("utf-8")
    fallback_opener = _FakeOpener({
        "https://api.github.com/repos/413180794/MouseShare/releases/latest": rate_limited,
        "https://github.com/413180794/MouseShare/releases/latest": lambda u: _FakeResponse(
            b"<html></html>", url="https://github.com/413180794/MouseShare/releases/tag/v0.8.0",
        ),
        "https://github.com/413180794/MouseShare/releases/download/v0.8.0/SHA256SUMS.txt":
            lambda u: _FakeResponse(sums_body, url=u),
    })
    res_fb = check_for_update(current_version="0.7.10", install_mode=win_port, opener=fallback_opener)
    assert res_fb.status == "update_available"
    assert res_fb.release.version == "0.8.0"
    assert res_fb.asset.name == "MouseShare-0.8.0-Windows-x64-portable.zip"
    assert resolve_expected_sha256(res_fb.asset, "") == digest


def test_sha256_parsing_cross_check_download_and_failure_modes(tmp_path):
    content = b"MouseShare-verified-payload" * 100
    good_hash = hashlib.sha256(content).hexdigest()
    bad_hash = "0" * 64
    sums_text = f"{good_hash}  MouseShare-0.8.0-Windows-x64-portable.zip\n{bad_hash} *other.bin\n"
    parsed = parse_sha256sums(sums_text)
    assert parsed["MouseShare-0.8.0-Windows-x64-portable.zip"] == good_hash
    assert parsed["other.bin"] == bad_hash

    asset = ReleaseAsset(
        "MouseShare-0.8.0-Windows-x64-portable.zip",
        "https://github.com/413180794/MouseShare/releases/download/v0.8.0/MouseShare-0.8.0-Windows-x64-portable.zip",
        len(content),
        f"sha256:{good_hash}",
    )
    assert resolve_expected_sha256(asset, sums_text) == good_hash

    # Mismatched API digest vs SHA256SUMS.txt fails closed
    bad_api_asset = ReleaseAsset(asset.name, asset.url, asset.size, f"sha256:{bad_hash}")
    with pytest.raises(UpdateError):
        resolve_expected_sha256(bad_api_asset, sums_text)

    # Missing SHA-256 fails closed
    no_hash_asset = ReleaseAsset(asset.name, asset.url, asset.size, "")
    with pytest.raises(UpdateError):
        resolve_expected_sha256(no_hash_asset, "")

    # Successful verified download with progress
    progress_calls = []
    opener = _FakeOpener({asset.url: lambda u: _FakeResponse(content, url=u)})
    out = download_and_verify(
        asset, tmp_path / "dl", good_hash,
        progress=lambda d, t: progress_calls.append((d, t)),
        opener=opener,
    )
    assert out.read_bytes() == content
    assert progress_calls and progress_calls[-1] == (len(content), len(content))
    assert not (tmp_path / "dl" / f"{asset.name}.part").exists()

    # Corrupted payload fails closed and deletes .part
    with pytest.raises(UpdateError):
        download_and_verify(asset, tmp_path / "bad", bad_hash, opener=opener)
    assert not list((tmp_path / "bad").iterdir())

    # Non-HTTPS URL rejected
    http_asset = ReleaseAsset(asset.name, "http://example.invalid/file.zip", 10)
    with pytest.raises(UpdateError):
        download_and_verify(http_asset, tmp_path / "http", good_hash, opener=opener)

    # Cancel event aborts and removes .part
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(UpdateCancelled):
        download_and_verify(asset, tmp_path / "cancel", good_hash, cancel_event=cancel, opener=opener)
    assert not list((tmp_path / "cancel").iterdir())


def test_portable_zip_staging_zip_slip_and_windows_sidecar_launch(tmp_path):
    # Valid portable zip
    good_zip = tmp_path / "MouseShare-0.8.0-Windows-x64-portable.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("MouseShare/MouseShare.exe", b"new-exe")
        zf.writestr("MouseShare/_internal/core.dll", b"new-dll")
    payload = stage_portable_zip(good_zip, tmp_path / "stage_ok")
    assert (payload / "MouseShare.exe").read_bytes() == b"new-exe"

    # Zip-slip traversal rejected
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", b"boom")
    with pytest.raises(UpdateError):
        stage_portable_zip(evil_zip, tmp_path / "stage_evil")

    # Missing MouseShare.exe rejected
    empty_zip = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty_zip, "w") as zf:
        zf.writestr("MouseShare/readme.txt", b"hello")
    with pytest.raises(UpdateError):
        stage_portable_zip(empty_zip, tmp_path / "stage_empty")

    # Launch sidecar for Windows portable (mocked Popen)
    spawned = []
    app_dir = tmp_path / "app_portable"
    app_dir.mkdir()
    port_mode = InstallMode("win32", "x64", "windows_portable", app_dir, app_dir / "MouseShare.exe", True)
    should_quit, msg = launch_update(
        good_zip, port_mode, tmp_path / "work_port", parent_pid=4321,
        spawn=lambda cmd, **kw: spawned.append((cmd, kw)),
    )
    assert should_quit is True
    assert spawned and spawned[0][0][0] == "powershell.exe"
    script_text = (tmp_path / "work_port" / "apply_update.ps1").read_text(encoding="utf-8-sig")
    assert "$parentPid = 4321" in script_text
    assert ".mouseshare_update_backup_" in script_text
    assert "Move-Item" in script_text and "Start-Process" in script_text

    # Launch sidecar for Windows installer (Inno Setup)
    setup_exe = tmp_path / "MouseShare-0.8.0-Windows-x64-Setup.exe"
    setup_exe.write_bytes(b"setup")
    inst_mode = InstallMode("win32", "x64", "windows_installer", app_dir, app_dir / "MouseShare.exe", True)
    spawned.clear()
    should_quit, _ = launch_update(
        setup_exe, inst_mode, tmp_path / "work_inst", parent_pid=9876,
        spawn=lambda cmd, **kw: spawned.append((cmd, kw)),
    )
    assert should_quit is True
    inst_script = (tmp_path / "work_inst" / "apply_update.ps1").read_text(encoding="utf-8-sig")
    assert "$parentPid = 9876" in inst_script
    assert "/SILENT" in inst_script and "/CLOSEAPPLICATIONS" in inst_script

    # Source mode never overwrites files
    src_mode = InstallMode("win32", "x64", "source", app_dir, app_dir / "python.exe", False)
    should_quit, _ = launch_update(good_zip, src_mode, tmp_path / "work_src")
    assert should_quit is False

    # Direct script builders escape single quotes in paths safely
    p_payload, p_app = Path("C:/User's/p"), Path("C:/App's/a")
    quoted = build_windows_portable_script(
        parent_pid=1, payload_dir=p_payload, app_dir=p_app, stage_root=Path("C:/Stage"),
    )
    assert f"'{str(p_payload).replace(chr(39), chr(39)*2)}'" in quoted
    assert f"'{str(p_app).replace(chr(39), chr(39)*2)}'" in quoted
    p_setup = Path("C:/User's/Setup.exe")
    inst_q = build_windows_installer_script(
        parent_pid=2, installer_exe=p_setup, app_dir=p_app,
    )
    assert f"'{str(p_setup).replace(chr(39), chr(39)*2)}'" in inst_q


def test_update_dialog_and_main_window_auto_check_toggle(tmp_path):
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    settings = Settings(tmp_path)
    settings.set(language="zh_CN")
    window = MainWindow(settings, Identity(tmp_path), demo=True)
    try:
        # Default auto_check_updates is True; user can turn it off in Settings and save.
        assert window.auto_check_updates.isChecked() is True
        window.auto_check_updates.setChecked(False)
        window.save_settings()
        assert Settings(tmp_path).get("auto_check_updates") is False

        # Silent check discovering a new version updates sidebar button, tray action, and status label.
        payload_bytes = b"verified-zip"
        digest = hashlib.sha256(payload_bytes).hexdigest()
        asset = ReleaseAsset(
            "MouseShare-0.8.0-Windows-x64-portable.zip",
            "https://github.com/413180794/MouseShare/releases/download/v0.8.0/MouseShare-0.8.0-Windows-x64-portable.zip",
            len(payload_bytes),
            f"sha256:{digest}",
        )
        release = ReleaseInfo(
            tag="v0.8.0", version="0.8.0", title="MouseShare v0.8.0",
            notes="- 修复游戏组合键\n- 新增检查更新",
            html_url="https://github.com/413180794/MouseShare/releases/tag/v0.8.0",
            published_at="2026-12-10T00:00:00Z",
            assets=(asset,),
        )
        mode = InstallMode("win32", "x64", "windows_portable", tmp_path, tmp_path / "MouseShare.exe", True)
        update_res = UpdateCheckResult(
            status="update_available", current_version="0.7.10",
            release=release, asset=asset, install_mode=mode,
        )
        window._handle_update_result(update_res, silent=True)
        assert "0.8.0" in window.update_button.text()
        assert "0.8.0" in window.tray_update_action.text()
        assert "0.8.0" in window.update_status_label.text()

        # Dialog renders version, notes, and executes mocked download + restart callback.
        restarted = []
        dialog = UpdateDialog(
            tmp_path,
            lambda: restarted.append(True),
            window,
            checker=lambda **kw: update_res,
            downloader=lambda a, d, h, **kw: (d.mkdir(parents=True, exist_ok=True) or (d / a.name).write_bytes(payload_bytes) or (d / a.name)),
            checksums_fetcher=lambda u: "",
            launcher=lambda f, m, w: (True, "OK"),
            mode_detector=lambda: mode,
        )
        try:
            dialog.apply_result(update_res)
            assert "0.8.0" in dialog.heading_label.text()
            assert "修复游戏组合键" in dialog.notes_view.toPlainText()
            assert dialog.install_button.isEnabled()

            dialog.start_download()
            for _ in range(50):
                app.processEvents()
                if restarted:
                    break
                threading.Event().wait(0.02)
            assert restarted == [True]

            # Verify English translation has no Han characters in UpdateDialog UI chrome.
            set_language("en")
            dialog_en = UpdateDialog(tmp_path, lambda: None, window, mode_detector=lambda: mode)
            try:
                en_res = UpdateCheckResult(
                    status="up_to_date", current_version="0.7.10", install_mode=mode,
                )
                dialog_en.apply_result(en_res)
                assert dialog_en.heading_label.text() == "You are up to date"
                assert dialog_en.install_button.text() == "Download & restart"
            finally:
                dialog_en.close()
        finally:
            dialog.close()
    finally:
        set_language("zh_CN")
        window.shutdown()
        window.close()
        app.processEvents()
