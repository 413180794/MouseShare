"""Frozen Windows entry and updater preflight with synthetic files only."""
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from mouseshare import app, updater
from mouseshare.i18n import set_language


MARKER = ".mouseshare_update_unrestored"
NOTICE = ".mouseshare_update_user_notice"
UNKNOWN = b"rollback_incomplete\nU\n"
REPAIRED = b"rollback_incomplete\nN 1\nA extra.dll\n"


@pytest.fixture
def exe(tmp_path):
    path = tmp_path / "real" / "中文 App" / "MouseShare.exe"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"OLD")
    config = path.with_name("config.sentinel")
    config.write_bytes(b"CONFIG")
    yield path
    assert config.read_bytes() == b"CONFIG"


def _mode(path):
    return updater.detect_install_mode(platform_name="win32", machine="AMD64", frozen=True, executable=path)


def _mock_startup(monkeypatch, path, *flags):
    alerts = []
    fake = SimpleNamespace(platform="win32", frozen=True, argv=["MouseShare", *flags], executable=str(path))
    monkeypatch.setattr(sys, "argv", fake.argv)
    monkeypatch.setattr(app, "sys", fake)
    monkeypatch.setattr(app, "set_language", lambda *_: None)
    monkeypatch.setattr(app, "QApplication", SimpleNamespace(instance=lambda: object()))
    monkeypatch.setattr(app, "QMessageBox", SimpleNamespace(critical=lambda *args: alerts.append(args[-1])))
    return alerts


def _entry(monkeypatch, path, *flags):
    class ReachedSettings(BaseException):
        pass

    def stop():
        raise ReachedSettings

    alerts = _mock_startup(monkeypatch, path, *flags)
    monkeypatch.setattr(app, "Settings", stop)
    monkeypatch.setattr(app, "relaunch_as_admin", lambda **kw: pytest.fail("unexpected elevation"))
    try:
        assert app.main() == 1
    except ReachedSettings:
        assert not alerts
        return ""
    assert len(alerts) == 1
    return str(alerts[0])


def _auto_start(monkeypatch, path, *, target=None, before_admin=None):
    """Run through the automatic elevation decision, stopping at the OS boundary."""
    alerts = _mock_startup(monkeypatch, path, "--minimized")
    calls = []

    def settings():
        calls.append("settings")
        if before_admin:
            before_admin()
        return {"run_as_admin": True}

    def elevate(**kwargs):
        calls.append(kwargs["executable"])
        return True

    monkeypatch.setattr(app, "Settings", settings)
    monkeypatch.setattr(app, "is_elevated", lambda: False)
    monkeypatch.setattr(app, "relaunch_as_admin", elevate)
    monkeypatch.setattr(app, "ctypes", SimpleNamespace())
    if target is not None:
        assert app.main() == 0
        assert calls == ["settings", str(target)] and not alerts
        return ""
    assert app.main() == 1
    assert calls == (["settings"] if before_admin else [])
    assert len(alerts) == 1
    return str(alerts[0])


@pytest.fixture(params=["windows_portable", "windows_installer"])
def startup_mode(request, exe):
    if request.param == "windows_installer":
        exe.with_name("unins000.dat").write_bytes(b"INSTALL")
    mode = _mode(exe)
    assert mode.kind == request.param
    return mode


@pytest.mark.parametrize("lang,path_words,restore_words", [
    ("zh_CN", ("无法核实程序路径", "硬链接", "文件身份", "云占位", "旧目录", "配置", "标志", "备份",
               "勿删除或覆盖", "便携版", "本地非同步", "新的空目录", "安装版", "不确定", "联系"),
     ("恢复标志", "还原", "完整旧版", "新的空目录")),
    ("en", ("Could not verify the program path", "hard link", "file identity", "cloud placeholder",
            "old folder", "settings", "marker", "backup", "Do not delete or overwrite", "Portable", "local",
            "new empty folder", "Installed", "Unsure", "contact"),
     ("recovery marker", "restore", "complete previous", "new empty folder")),
])
def test_startup_recovery_guidance(tmp_path, exe, monkeypatch, lang, path_words, restore_words):
    set_language(lang)
    exe.with_name(MARKER).write_bytes(UNKNOWN)
    restore = _entry(monkeypatch, exe)
    # An unverified path takes precedence even when there is a real marker.
    (tmp_path / "second.exe").hardlink_to(exe)
    path = _entry(monkeypatch, exe)
    for word in restore_words:
        assert word in restore
    for word in (*path_words, "SHA-256", "ZIP", "Setup"):
        assert word in path
    assert path_words[0] not in restore and restore_words[1] not in path
    assert "onedrive" not in path.lower() and str(tmp_path) not in path
    assert "回滚" not in path and "rollback" not in path.lower()
    assert exe.with_name(MARKER).read_bytes() == UNKNOWN


def _metadata(info, **changes):
    fields = {key: getattr(info, key) for key in dir(info) if key.startswith("st_")}
    return SimpleNamespace(**(fields | changes))


@pytest.mark.parametrize("location", ["directory", "exe"])
@pytest.mark.parametrize("change", ["zero_id", "new_id", "tag_zero", "cloud", "cloud_7"])
def test_windows_identity_before_and_after_settings(exe, startup_mode, monkeypatch, location, change):
    point = exe.parent if location == "directory" else exe
    stat = Path.stat
    tags = {"tag_zero": 0, "cloud": 0x9000001A, "cloud_7": 0x9000701A}

    def changed(path, **kwargs):
        # Path.lstat also uses Path.stat(follow_symlinks=False). Keep both views consistent
        # so a zero ID cannot be rejected merely because two snapshots disagree.
        info = stat(path, **kwargs)
        if path != point:
            return info
        if change in tags:
            return _metadata(info, st_file_attributes=0x400, st_reparse_tag=tags[change])
        return _metadata(info, st_ino=0 if change == "zero_id" else info.st_ino + 1)

    warning = _auto_start(monkeypatch, exe, before_admin=lambda: monkeypatch.setattr(Path, "stat", changed))
    assert "无法核实程序路径" in warning
    with pytest.raises(updater.UpdateError, match="无法核实程序路径"):
        updater.check_update_target(startup_mode)
    if change == "new_id":
        # Valid on a fresh launch, but the original target may no longer be reused.
        _auto_start(monkeypatch, exe, target=exe)
    else:
        assert _entry(monkeypatch, exe) == _auto_start(monkeypatch, exe) == warning


def test_hard_link_then_restored_single_link(tmp_path, exe, startup_mode, monkeypatch):
    set_language("en")
    other = tmp_path / "alias.exe"
    _auto_start(monkeypatch, exe, target=exe)
    updater.check_update_target(startup_mode)
    warning = _auto_start(monkeypatch, exe, before_admin=lambda: other.hardlink_to(exe))
    assert "Could not verify" in warning
    assert exe.samefile(other) and exe.stat().st_nlink == 2
    for path in (exe, other):
        assert _entry(monkeypatch, path) == _auto_start(monkeypatch, path) == warning
    with pytest.raises(updater.UpdateError, match="Could not verify"):
        updater.check_update_target(startup_mode)
    other.unlink()
    assert exe.stat().st_nlink == 1 and exe.read_bytes() == b"OLD"
    assert not _entry(monkeypatch, exe)
    _auto_start(monkeypatch, exe, target=exe)
    updater.check_update_target(startup_mode)


@pytest.mark.parametrize("state", ["verified", "unreadable", "replaced", "unknown", "cloud_file"])
def test_marker_at_elevation_and_update(tmp_path, exe, startup_mode, monkeypatch, state):
    set_language("en")
    marker = exe.with_name(MARKER)
    evidence = exe.with_name("core.dll")
    evidence.write_bytes(b"ORIGINAL")
    content = f"rollback_incomplete\nN 1\nF {updater.file_sha256(evidence)} core.dll\n".encode()
    if state == "unknown":
        content = UNKNOWN
    read = Path.read_text

    def read_marker(path, **kwargs):
        if path == marker and state == "unreadable":
            raise PermissionError
        result = read(path, **kwargs)
        if path == marker and state == "replaced":
            replacement = tmp_path / "replacement"
            replacement.write_bytes(content)
            replacement.replace(marker)
        return result

    if state == "cloud_file":
        lstat = Path.lstat

        def cloud(path):
            info = lstat(path)
            if path == evidence:
                return _metadata(info, st_file_attributes=0x400, st_reparse_tag=0x9000001A)
            return info

        monkeypatch.setattr(Path, "lstat", cloud)

    monkeypatch.setattr(Path, "read_text", read_marker)
    installed = startup_mode.kind == "windows_installer"
    target = exe if installed or state == "verified" else None
    warning = _auto_start(monkeypatch, exe, target=target, before_admin=lambda: marker.write_bytes(content))
    assert _entry(monkeypatch, exe) == warning
    if not target:
        assert "recovery marker" in warning and _auto_start(monkeypatch, exe) == warning
    if installed:
        updater.check_update_target(startup_mode)
    else:
        with pytest.raises(updater.UpdateError, match="cannot be updated in place"):
            updater.check_update_target(startup_mode)
        backup = exe.with_name(".mouseshare_update_backup_test")
        backup.mkdir()
        updater.cleanup_after_update(tmp_path, install_mode=startup_mode)
        assert backup.is_dir()
    assert marker.read_bytes() == content and exe.read_bytes() == b"OLD"
    assert evidence.read_bytes() == b"ORIGINAL"


@pytest.mark.parametrize("case", ["empty", "U", "repaired", "installer", "installer_U"])
@pytest.mark.parametrize("route", ["root", "ancestor"])
def test_directory_alias_matrix(tmp_path, monkeypatch, exe, case, route):
    alias = tmp_path / "alias"
    target = exe.parent if route == "root" else exe.parent.parent
    alias.symlink_to(target, target_is_directory=True)
    via = alias / exe.relative_to(target)
    installed = case.startswith("installer")
    if installed:
        exe.with_name("unins000.dat").write_bytes(b"SYNTHETIC\n")
    if case in ("U", "installer_U"):
        exe.with_name(MARKER).write_bytes(UNKNOWN)
    if case == "repaired":
        exe.with_name(MARKER).write_bytes(
            f"rollback_incomplete\nN 1\nF {updater.file_sha256(exe)} MouseShare.exe\n".encode())
    for path in (exe, via):
        mode = _mode(path)
        assert mode.kind == ("windows_installer" if installed else "windows_portable")
        assert mode.app_dir == exe.parent and mode.executable == exe
        message = _entry(monkeypatch, path, "--minimized")
        assert ("新的空目录" in message if case == "U" else not message)
        expected = "rollback_incomplete" if case == "U" else ""
        assert updater.confirm_portable_unrestored(path.parent) == expected


def test_exe_alias_checks_real_marker(tmp_path, monkeypatch, exe):
    via = tmp_path / "alias.exe"
    via.symlink_to(exe)
    (tmp_path / "unins000.exe").write_bytes(b"DECOY")
    exe.with_name(MARKER).write_bytes(UNKNOWN)
    assert "新的空目录" in _entry(monkeypatch, exe)
    assert _entry(monkeypatch, via) == _entry(monkeypatch, exe)
    assert _mode(via).kind == "windows_portable"
    assert _mode(via).app_dir == exe.parent
    exe.with_name(NOTICE).write_bytes(b"uncertain")
    via.with_name(NOTICE).write_bytes(b"rollback_incomplete")
    assert updater.consume_portable_user_notice(_mode(via).app_dir) == "uncertain"
    assert via.with_name(NOTICE).read_bytes() == b"rollback_incomplete"
    assert _entry(monkeypatch, via) == _entry(monkeypatch, exe) != ""
    exe.with_name(MARKER).write_bytes(REPAIRED)
    assert not _entry(monkeypatch, via)


@pytest.mark.parametrize("lang,expected", [("zh_CN", "新的空目录"), ("en", "new empty folder")])
def test_repaired_marker_blocks_update_before_quit(tmp_path, exe, lang, expected):
    set_language(lang)
    marker = exe.with_name(MARKER)
    marker.write_bytes(REPAIRED)
    assert not updater.confirm_portable_unrestored(exe.parent)
    package = tmp_path / "MouseShare-0.8.0-Windows-x64-portable.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("MouseShare/MouseShare.exe", b"NEW")
    calls = []
    work = tmp_path / "work"
    try:
        updater.launch_update(package, _mode(exe), work, spawn=lambda *a, **kw: calls.append("spawn"))
    except updater.UpdateError as exc:
        assert expected in str(exc)
    else:
        pytest.fail(f"no recovery warning, spawn calls={calls}")
    assert not calls and not work.exists()
    assert marker.read_bytes() == REPAIRED


@pytest.mark.parametrize("lang,warning", [("zh_CN", "无法核实程序路径"), ("en", "Could not verify")])
def test_root_link_and_unknown_identity(tmp_path, exe, monkeypatch, lang, warning):
    set_language(lang)
    root = tmp_path / "linked"
    root.symlink_to(exe.parent, target_is_directory=True)
    assert not _entry(monkeypatch, root / exe.name)
    with pytest.raises(updater.UpdateError):
        updater.check_update_target(_mode(root / exe.name))
    assert warning in _entry(monkeypatch, tmp_path / "missing.exe")
    exe.with_name(MARKER).write_bytes(UNKNOWN)
    assert _entry(monkeypatch, root / exe.name) == _entry(monkeypatch, exe) != ""
    uninstaller = exe.with_name("unins000.exe")
    uninstaller.symlink_to(exe)
    assert warning in _entry(monkeypatch, exe, "--elevated-attempt")
    uninstaller.unlink()
    uninstaller.mkdir()
    assert warning in _entry(monkeypatch, exe)
    assert exe.with_name(MARKER).read_bytes() == UNKNOWN


def test_move_and_replace_directory(tmp_path, monkeypatch):
    root = tmp_path / "before"
    root.mkdir()
    exe = root / "MouseShare.exe"
    exe.write_bytes(b"OLD")
    mode = _mode(exe)
    moved = root.rename(tmp_path / "after")
    assert not _entry(monkeypatch, moved / exe.name)
    (moved / MARKER).write_bytes(UNKNOWN)
    assert "恢复标志" in _entry(monkeypatch, moved / exe.name)
    root.mkdir()
    exe.write_bytes(b"OLD")
    backup = root / ".mouseshare_update_backup_1"
    backup.mkdir()
    with pytest.raises(updater.UpdateError):
        updater.check_update_target(mode)
    updater.cleanup_after_update(tmp_path, install_mode=mode)
    assert backup.is_dir()


def test_simulated_reparse_boundaries(exe, monkeypatch):
    lstat = Path.lstat
    marker, notice = exe.with_name(MARKER), exe.with_name(NOTICE)
    child = exe.with_name("nested")
    child.mkdir()
    point = exe.parent.parent

    def fake(path):
        info = lstat(path)
        if path == point:
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400)
        return info

    monkeypatch.setattr(Path, "lstat", fake)
    assert not _entry(monkeypatch, exe)
    with pytest.raises(updater.UpdateError):
        updater.check_update_target(_mode(exe))
    marker.write_bytes(b"rollback_incomplete\nN 1\nA nested/extra.dll\n")
    assert not _entry(monkeypatch, exe)
    for point in (exe, exe.parent):
        assert "无法核实" in _entry(monkeypatch, exe)
    for point in (marker, child):
        assert "恢复标志" in _entry(monkeypatch, exe)
    point = notice
    notice.write_bytes(b"uncertain")
    assert not updater.consume_portable_user_notice(exe.parent)
    assert notice.read_bytes() == b"uncertain"


@pytest.mark.parametrize("route", ["root", "ancestor"])
def test_junction_tag_requires_matching_physical_root(tmp_path, exe, monkeypatch, route):
    import stat

    root = tmp_path / "junction"
    target = exe.parent if route == "root" else exe.parent.parent
    root.symlink_to(target, target_is_directory=True)
    via = root / exe.relative_to(target)
    original = Path.lstat

    def junction(path):
        if path == root:
            return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=0x410, st_reparse_tag=0xA0000003)
        return original(path)

    monkeypatch.setattr(Path, "lstat", junction)
    assert not _entry(monkeypatch, via)
    _auto_start(monkeypatch, via, target=exe)
    mode = _mode(via)
    if route == "ancestor":
        updater.check_update_target(mode)
        return
    assert mode.linked_entry
    with pytest.raises(updater.UpdateError, match="实际程序目录"):
        updater.check_update_target(mode)
    exe.with_name(MARKER).write_bytes(UNKNOWN)
    assert "恢复标志" in _entry(monkeypatch, via)
    original_stat = Path.stat
    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", lambda p, **kw: original_stat(tmp_path if p == root else p, **kw))
        assert "无法核实" in _entry(monkeypatch, via)
    resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda p, **kw: tmp_path if p == root else resolve(p, **kw))
    assert "无法核实" in _entry(monkeypatch, via)


@pytest.mark.parametrize("state", ["denied", "directory", "link"])
def test_unknown_marker_never_allows_update(exe, state, monkeypatch):
    marker = exe.with_name(MARKER)
    if state == "denied":
        marker.write_bytes(REPAIRED)
        original = Path.lstat

        def locked(path):
            if path == marker:
                raise PermissionError
            return original(path)

        monkeypatch.setattr(Path, "lstat", locked)
    elif state == "directory":
        marker.mkdir()
    else:
        marker.symlink_to(exe)
    assert "恢复标志" in _entry(monkeypatch, exe)
    with pytest.raises(updater.UpdateError, match="新的空目录"):
        updater.check_update_target(_mode(exe))
    assert marker.exists() and exe.read_bytes() == b"OLD"


@pytest.mark.parametrize("relative", [".MouseShare_Update_fake", "bad./child", "bad /child", "x\x00"])
def test_protected_records(exe, relative):
    marker = exe.with_name(MARKER)
    marker.write_text(f"rollback_incomplete\nN 1\nA {relative}\n", encoding="utf-8")
    assert updater.confirm_portable_unrestored(exe.parent) == "rollback_incomplete"


def test_exe_alias_elevation_rechecks_the_physical_target(tmp_path, exe, monkeypatch):
    via = tmp_path / "alias.exe"
    via.symlink_to(exe)
    mode = _mode(via)
    calls = []
    monkeypatch.setattr(app, "relaunch_as_admin", lambda **kw: calls.append(kw["executable"]))
    via.unlink()
    via.write_bytes(b"DECOY")
    app._relaunch_as_admin(mode)
    assert calls == [str(exe)]
    exe.with_name(MARKER).write_bytes(UNKNOWN)
    with pytest.raises(updater.UpdateError):
        app._relaunch_as_admin(mode)
    assert len(calls) == 1


@pytest.mark.parametrize("lang,hint", [("zh_CN", "新的空目录"), ("en", "new empty folder")])
def test_dialog_warns_before_download_even_after_notice_read(tmp_path, exe, lang, hint):
    set_language(lang)
    qt = QApplication.instance() or QApplication([])
    asset = updater.ReleaseAsset("package.zip", "https://example.invalid/")
    release = updater.ReleaseInfo("v1", "1.0.0", "test", "", "", "", (asset,))
    calls = []
    dialog = app.UpdateDialog(tmp_path, lambda: calls.append("quit"),
                              downloader=lambda *a, **kw: calls.append("download"))
    try:
        dialog.apply_result(updater.UpdateCheckResult("update_available", "0.1.0", release, asset, _mode(exe)))
        marker = exe.with_name(MARKER)
        marker.write_bytes(REPAIRED)
        exe.with_name(NOTICE).write_bytes(b"rollback_incomplete\n")
        assert updater.consume_portable_user_notice(exe.parent) == "rollback_incomplete"
        assert not updater.consume_portable_user_notice(exe.parent)
        dialog.install_button.click()
        assert hint in dialog.status_label.text() and not dialog._downloading
        assert not calls and marker.read_bytes() == REPAIRED
    finally:
        dialog.close()
        qt.processEvents()


def test_marker_appears_after_staging(tmp_path, exe, monkeypatch):
    marker = exe.with_name(MARKER)
    package = tmp_path / "MouseShare-0.8.0-Windows-x64-portable.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("MouseShare/MouseShare.exe", b"NEW")
    write = updater.write_windows_sidecar

    def late_marker(**kwargs):
        result = write(**kwargs)
        marker.write_bytes(UNKNOWN)
        return result

    monkeypatch.setattr(updater, "write_windows_sidecar", late_marker)
    with pytest.raises(updater.UpdateError, match="新的空目录"):
        updater.launch_update(package, _mode(exe), tmp_path / "work",
                              spawn=lambda *a, **kw: pytest.fail("spawn"))
    assert marker.read_bytes() == UNKNOWN and exe.read_bytes() == b"OLD"
