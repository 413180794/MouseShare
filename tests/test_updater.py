"""Cross-platform tests for GitHub Release updater, S1-S5 hardening, sidecar scripts, and UI."""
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
    LATEST_RELEASE_API,
    LATEST_RELEASE_WEB,
    RELEASES_ATOM_FEED,
    RELEASES_LIST_API,
    WINDOWS_SIDECAR_SCRIPT,
    InstallMode,
    ReleaseAsset,
    ReleaseInfo,
    UpdateCancelled,
    UpdateCheckResult,
    UpdateError,
    _ps_quote,
    check_for_update,
    cleanup_after_update,
    detect_install_mode,
    download_and_verify,
    file_sha256,
    is_newer,
    launch_update,
    parse_sha256sums,
    parse_version,
    resolve_expected_sha256,
    select_asset,
    stage_portable_zip,
    stage_verified_portable_zip,
)

ROOT = Path(__file__).resolve().parents[1]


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
    inst_dir = tmp_path / "installed"
    inst_dir.mkdir()
    (inst_dir / "MouseShare.exe").write_bytes(b"exe")
    (inst_dir / "unins000.exe").write_bytes(b"unins")
    win_inst = detect_install_mode(
        platform_name="win32", machine="AMD64", frozen=True, executable=inst_dir / "MouseShare.exe",
    )
    assert win_inst.kind == "windows_installer"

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


def test_s1_check_for_update_formal_releases_list_fallback_and_atom_fallback(tmp_path):
    win_port = InstallMode("win32", "x64", "windows_portable", tmp_path, tmp_path / "MouseShare.exe", True)
    digest = "a" * 64
    def release_item(tag, *, draft=False, prerelease=False):
        return {
            "tag_name": tag,
            "name": f"MouseShare {tag}",
            "body": f"- Notes for {tag}",
            "html_url": f"https://github.com/413180794/MouseShare/releases/tag/{tag}",
            "published_at": "2026-12-10T00:00:00Z",
            "draft": draft,
            "prerelease": prerelease,
            "assets": [
                {
                    "name": f"MouseShare-{tag.lstrip('v')}-Windows-x64-portable.zip",
                    "browser_download_url": f"https://github.com/413180794/MouseShare/releases/download/{tag}/MouseShare-{tag.lstrip('v')}-Windows-x64-portable.zip",
                    "size": 12345,
                    "digest": f"sha256:{digest}",
                },
                {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": f"https://github.com/413180794/MouseShare/releases/download/{tag}/SHA256SUMS.txt",
                    "size": 120,
                },
            ],
        }

    # 1. Formal /releases/latest returns newer version
    opener = _FakeOpener({
        LATEST_RELEASE_API: lambda u: _FakeResponse(
            json.dumps(release_item("v0.8.0")).encode("utf-8"), url=u,
        ),
    })
    res = check_for_update(current_version="0.7.10", install_mode=win_port, opener=opener)
    assert res.status == "update_available" and res.release.version == "0.8.0"

    # Already up to date
    res_same = check_for_update(current_version="0.8.0", install_mode=win_port, opener=opener)
    assert res_same.status == "up_to_date"

    # 2. S1: /releases/latest returns 404 (only pre-releases published) -> falls back to /releases list,
    #    ignores drafts, and picks the newest non-draft release!
    list_payload = [
        release_item("v0.9.0", draft=True, prerelease=False),
        release_item("v0.8.1", draft=False, prerelease=True),
        release_item("v0.7.4", draft=False, prerelease=True),
    ]
    opener_404_list = _FakeOpener({
        RELEASES_LIST_API: lambda u: _FakeResponse(json.dumps(list_payload).encode("utf-8"), url=u),
    })
    res_list = check_for_update(current_version="0.7.10", install_mode=win_port, opener=opener_404_list)
    assert res_list.status == "update_available"
    assert res_list.release.version == "0.8.1"
    assert res_list.asset.name == "MouseShare-0.8.1-Windows-x64-portable.zip"

    # 3. Truly empty /releases list (or only drafts) -> status == "no_release" (not "up_to_date")
    opener_empty = _FakeOpener({
        RELEASES_LIST_API: lambda u: _FakeResponse(
            json.dumps([release_item("v0.9.0", draft=True)]).encode("utf-8"), url=u,
        ),
    })
    res_none = check_for_update(current_version="0.7.10", install_mode=win_port, opener=opener_empty)
    assert res_none.status == "no_release"
    assert "最新" not in res_none.message

    # 4. 403 API rate limit + /releases/latest redirecting only to /releases -> falls back to releases.atom!
    def rate_limited(u):
        raise urllib.error.HTTPError(u, 403, "rate limit exceeded", {}, None)

    atom_xml = (
        '<feed><entry><link href="https://github.com/413180794/MouseShare/releases/tag/v0.8.2"/></entry>'
        '<entry><link href="https://github.com/413180794/MouseShare/releases/tag/v0.7.4"/></entry></feed>'
    ).encode("utf-8")
    sums_body = f"{digest}  MouseShare-0.8.2-Windows-x64-portable.zip\n".encode("utf-8")
    fallback_opener = _FakeOpener({
        LATEST_RELEASE_API: rate_limited,
        LATEST_RELEASE_WEB: lambda u: _FakeResponse(
            b"<html></html>", url="https://github.com/413180794/MouseShare/releases",
        ),
        RELEASES_ATOM_FEED: lambda u: _FakeResponse(atom_xml, url=u),
        "https://github.com/413180794/MouseShare/releases/download/v0.8.2/SHA256SUMS.txt":
            lambda u: _FakeResponse(sums_body, url=u),
    })
    res_fb = check_for_update(current_version="0.7.10", install_mode=win_port, opener=fallback_opener)
    assert res_fb.status == "update_available" and res_fb.release.version == "0.8.2"
    assert resolve_expected_sha256(res_fb.asset, "") == digest

    # 5. N1 & N2: build.yml never auto-promotes unverified tags to --latest (creates --draft),
    #    while verify_release.py promotes only after live verification in pre-release state.
    build_yml = (ROOT / ".github/workflows/build.yml").read_text(encoding="utf-8")
    assert "--draft" in build_yml and "--latest" not in build_yml
    verify_py = (ROOT / "scripts/verify_release.py").read_text(encoding="utf-8")
    assert "'--prerelease=true'" in verify_py and "'--prerelease=false', '--latest'" in verify_py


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

    bad_api_asset = ReleaseAsset(asset.name, asset.url, asset.size, f"sha256:{bad_hash}")
    with pytest.raises(UpdateError):
        resolve_expected_sha256(bad_api_asset, sums_text)

    no_hash_asset = ReleaseAsset(asset.name, asset.url, asset.size, "")
    with pytest.raises(UpdateError):
        resolve_expected_sha256(no_hash_asset, "")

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

    with pytest.raises(UpdateError):
        download_and_verify(asset, tmp_path / "bad", bad_hash, opener=opener)
    assert not list((tmp_path / "bad").iterdir())

    http_asset = ReleaseAsset(asset.name, "http://example.invalid/file.zip", 10)
    with pytest.raises(UpdateError):
        download_and_verify(http_asset, tmp_path / "http", good_hash, opener=opener)

    cancel = threading.Event()
    cancel.set()
    with pytest.raises(UpdateCancelled):
        download_and_verify(asset, tmp_path / "cancel", good_hash, cancel_event=cancel, opener=opener)
    assert not list((tmp_path / "cancel").iterdir())


def test_s2_s3_s4_s5_sidecar_json_params_rehash_quotes_and_rollback(tmp_path):
    # S4: _ps_quote escapes ASCII and all four Unicode PowerShell single quotes
    tricky = "C:/O'Brien/‘a’/‚b‛/$env:TEMP"
    quoted = _ps_quote(tricky)
    assert "O''Brien" in quoted
    assert "\u2018\u2018a\u2019\u2019" in quoted
    assert "\u201a\u201ab\u201b\u201b" in quoted

    # Valid portable zip with tricky Unicode / curly-quote app directory (S4: zero string interpolation)
    good_zip = tmp_path / "MouseShare-0.8.0-Windows-x64-portable.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("MouseShare/MouseShare.exe", b"new-exe")
        zf.writestr("MouseShare/_internal/core.dll", b"new-dll")
    zip_sha = file_sha256(good_zip)
    payload = stage_portable_zip(good_zip, tmp_path / "stage_ok")
    assert (payload / "MouseShare.exe").read_bytes() == b"new-exe"

    # Zip-slip traversal & missing MouseShare.exe rejected
    evil_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(evil_zip, "w") as zf:
        zf.writestr("../escape.txt", b"boom")
    with pytest.raises(UpdateError):
        stage_portable_zip(evil_zip, tmp_path / "stage_evil")

    empty_zip = tmp_path / "empty.zip"
    with zipfile.ZipFile(empty_zip, "w") as zf:
        zf.writestr("MouseShare/readme.txt", b"hello")
    with pytest.raises(UpdateError):
        stage_portable_zip(empty_zip, tmp_path / "stage_empty")

    # S4 + S5: Portable sidecar uses JSON params + CLI -ParamsSha256 + -ExpectedSha256 + per-file manifest
    spawned = []
    app_dir = tmp_path / "O’Brien's $中文 App"
    app_dir.mkdir()
    port_mode = InstallMode("win32", "x64", "windows_portable", app_dir, app_dir / "MouseShare.exe", True)
    should_quit, _ = launch_update(
        good_zip, port_mode, tmp_path / "work_port",
        expected_sha256=zip_sha, parent_pid=4321,
        spawn=lambda cmd, **kw: spawned.append((cmd, kw)),
    )
    assert should_quit is True
    cmd, _ = spawned[0]
    assert cmd[0].lower().endswith("powershell.exe")
    assert "-ParamsFile" in cmd and "-ParamsSha256" in cmd and "-ExpectedSha256" in cmd
    assert "-FallbackExe" in cmd and "-ParentPid" in cmd
    assert cmd[cmd.index("-FallbackExe") + 1] == str(port_mode.executable)
    assert cmd[cmd.index("-ParentPid") + 1] == "4321"
    params_path = Path(cmd[cmd.index("-ParamsFile") + 1])
    params_sha = cmd[cmd.index("-ParamsSha256") + 1]
    expected_arg = cmd[cmd.index("-ExpectedSha256") + 1]
    assert expected_arg == zip_sha
    assert file_sha256(params_path) == params_sha
    params = json.loads(params_path.read_text(encoding="utf-8"))
    assert params["parent_pid"] == 4321
    assert params["mode"] == "windows_portable"
    assert params["app_dir"] == str(app_dir)
    assert params["health_wait_ms"] == 3000
    assert params["file_hashes"] == {
        "MouseShare.exe": hashlib.sha256(b"new-exe").hexdigest(),
        "_internal/core.dll": hashlib.sha256(b"new-dll").hexdigest(),
    }
    # Static script contains ZERO interpolated paths from app_dir!
    script_text = (tmp_path / "work_port" / "apply_update.ps1").read_text(encoding="utf-8-sig")
    assert "O’Brien" not in script_text
    assert script_text.replace("\r\n", "\n") == WINDOWS_SIDECAR_SCRIPT

    # N4: stage_verified_portable_zip hashes directly from verified ZIP bytes and rejects bad zip hash
    p_root, p_hashes = stage_verified_portable_zip(good_zip, tmp_path / "stage_verified", zip_sha)
    assert (p_root / "MouseShare.exe").is_file()
    assert p_hashes == {
        "MouseShare.exe": hashlib.sha256(b"new-exe").hexdigest(),
        "_internal/core.dll": hashlib.sha256(b"new-dll").hexdigest(),
    }
    with pytest.raises(UpdateError):
        stage_verified_portable_zip(good_zip, tmp_path / "stage_bad", "0" * 64)

    # S5: launch_update rejects tampered file on secondary SHA-256 check
    with pytest.raises(UpdateError):
        launch_update(
            good_zip, port_mode, tmp_path / "work_bad_hash",
            expected_sha256="0" * 64, parent_pid=4321,
            spawn=lambda cmd, **kw: None,
        )

    # S2 & N3: Installer sidecar handles UAC cancel (1223), early-exit fallback relaunch,
    #          and crash-on-startup rollback with no-nesting guard
    setup_exe = tmp_path / "MouseShare-0.8.0-Windows-x64-Setup.exe"
    setup_exe.write_bytes(b"setup-binary")
    setup_sha = file_sha256(setup_exe)
    inst_mode = InstallMode("win32", "x64", "windows_installer", app_dir, app_dir / "MouseShare.exe", True)
    spawned.clear()
    should_quit, _ = launch_update(
        setup_exe, inst_mode, tmp_path / "work_inst",
        expected_sha256=setup_sha, parent_pid=9876,
        spawn=lambda cmd, **kw: spawned.append((cmd, kw)),
    )
    assert should_quit is True
    inst_params = json.loads((tmp_path / "work_inst" / "update_params.json").read_text(encoding="utf-8"))
    assert inst_params["mode"] == "windows_installer" and inst_params["parent_pid"] == 9876
    assert "$setupArgs" in WINDOWS_SIDECAR_SCRIPT and "$args =" not in WINDOWS_SIDECAR_SCRIPT
    assert "1223" in WINDOWS_SIDECAR_SCRIPT and "--update-notice" in WINDOWS_SIDECAR_SCRIPT
    assert "Confirm-NewProcessHealthy" in WINDOWS_SIDECAR_SCRIPT
    assert "Start-MouseShareProcess $FallbackExe" in WINDOWS_SIDECAR_SCRIPT
    assert "Rollback skipped existing locked target to avoid nesting" in WINDOWS_SIDECAR_SCRIPT

    # Source mode never overwrites files
    src_mode = InstallMode("win32", "x64", "source", app_dir, app_dir / "python.exe", False)
    should_quit, _ = launch_update(good_zip, src_mode, tmp_path / "work_src")
    assert should_quit is False


def test_n2_verify_release_two_stage_publish_and_rollback_on_bad_public_asset(tmp_path, monkeypatch):
    import importlib.util
    import sys

    spec = importlib.util.spec_from_file_location("verify_release_mod", ROOT / "scripts/verify_release.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    pkg_dir = tmp_path / "pkgs"
    pkg_dir.mkdir()
    pkg = pkg_dir / "MouseShare-0.8.0-Windows-x64-portable.zip"
    pkg.write_bytes(b"pkg-bytes")
    pkg_hash = hashlib.sha256(b"pkg-bytes").hexdigest()
    sums = pkg_dir / "SHA256SUMS.txt"
    sums.write_text(f"{pkg_hash}  {pkg.name}\n", encoding="utf-8")
    sums_hash = hashlib.sha256(sums.read_bytes()).hexdigest()

    source_sha = "1" * 40
    state = {"draft": True, "prerelease": True, "corrupt_after_stage1": False}
    gh_calls = []

    def make_release_obj():
        bad_digest = "0" * 64 if state["corrupt_after_stage1"] and not state["draft"] else pkg_hash
        return {
            "id": 99,
            "tag_name": "v0.8.0",
            "draft": state["draft"],
            "prerelease": state["prerelease"],
            "target_commitish": source_sha,
            "assets": [
                {"name": pkg.name, "state": "uploaded", "digest": f"sha256:{bad_digest}"},
                {"name": "SHA256SUMS.txt", "state": "uploaded", "digest": f"sha256:{sums_hash}"},
            ],
        }

    def fake_api(path):
        if "/actions/runs/" in path:
            return {"status": "completed", "conclusion": "success", "head_sha": source_sha}
        if path.endswith("/releases?per_page=100"):
            return [{"id": 99, "tag_name": "v0.8.0"}]
        if path.endswith("/releases/99"):
            return make_release_obj()
        raise AssertionError(f"Unexpected api call: {path}")

    def fake_run(cmd, check=True):
        gh_calls.append(cmd)
        if "--draft=false" in cmd:
            state["draft"] = False
        if "--draft=true" in cmd:
            state["draft"] = True
        if "--prerelease=true" in cmd:
            state["prerelease"] = True
        if "--prerelease=false" in cmd:
            state["prerelease"] = False

    monkeypatch.setattr(mod, "api", fake_api)
    monkeypatch.setattr(mod.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sys, "argv",
        ["verify_release.py", "v0.8.0", str(pkg_dir), "--source", source_sha,
         "--run-id", "42", "--package-count", "1", "--publish"],
    )

    # Happy path: Stage 1 publishes as prerelease -> verifies -> Stage 2 promotes to --latest formal release.
    mod.main()
    assert len(gh_calls) == 2
    assert "--draft=false" in gh_calls[0] and "--prerelease=true" in gh_calls[0]
    assert "--latest" not in gh_calls[0]
    assert "--prerelease=false" in gh_calls[1] and "--latest" in gh_calls[1]
    assert state["draft"] is False and state["prerelease"] is False

    # Failure during Stage 1 public verification -> reverts to draft and NEVER calls --latest!
    state.update(draft=True, prerelease=True, corrupt_after_stage1=True)
    gh_calls.clear()
    with pytest.raises(ValueError, match="Server checksum"):
        mod.main()
    assert len(gh_calls) == 2
    assert "--prerelease=true" in gh_calls[0] and "--latest" not in gh_calls[0]
    assert "--draft=true" in gh_calls[1]
    assert not any("--latest" in c for c in gh_calls)
    assert state["draft"] is True


def test_cleanup_after_update_prunes_backups_and_old_downloads(tmp_path):
    app_dir = tmp_path / "app"
    data_dir = tmp_path / "data"
    (app_dir / ".mouseshare_update_backup_111").mkdir(parents=True)
    (app_dir / ".mouseshare_update_stale_111").mkdir(parents=True)
    (app_dir / "MouseShare.exe").write_bytes(b"exe")
    (data_dir / "updates" / "0.7.9").mkdir(parents=True)
    (data_dir / "updates" / "0.7.10").mkdir(parents=True)
    (data_dir / "updates" / "0.8.0").mkdir(parents=True)

    mode = InstallMode("win32", "x64", "windows_portable", app_dir, app_dir / "MouseShare.exe", True)
    cleanup_after_update(data_dir, current_version="0.7.10", install_mode=mode)

    assert not (app_dir / ".mouseshare_update_backup_111").exists()
    assert not (app_dir / ".mouseshare_update_stale_111").exists()
    assert not (data_dir / "updates" / "0.7.9").exists()
    assert not (data_dir / "updates" / "0.7.10").exists()
    assert (data_dir / "updates" / "0.8.0").exists()


def test_update_dialog_notices_and_main_window_integration(tmp_path):
    app = QApplication.instance() or QApplication([])
    apply_theme(app)
    settings = Settings(tmp_path)
    settings.set(language="zh_CN")
    window = MainWindow(settings, Identity(tmp_path), demo=True)
    try:
        assert window.auto_check_updates.isChecked() is True
        window.auto_check_updates.setChecked(False)
        window.save_settings()
        assert Settings(tmp_path).get("auto_check_updates") is False

        # S2: show_update_notice("cancelled") displays clear cancellation message
        window.show_update_notice("cancelled")
        assert "更新已取消" in window.notice_label.text()
        assert "更新已取消" in window.update_status_label.text()

        # S3: show_update_notice("rolled_back") displays rollback message
        window.show_update_notice("rolled_back")
        assert "回滚" in window.notice_label.text()

        # S5: show_update_notice("hash_mismatch") displays verification failure message
        window.show_update_notice("hash_mismatch")
        assert "SHA-256" in window.notice_label.text()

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
            # S1: no_release must NOT claim "已是最新版本"
            no_rel = UpdateCheckResult(status="no_release", current_version="0.7.10", install_mode=mode)
            dialog.apply_result(no_rel)
            assert "最新" not in dialog.heading_label.text()
            assert not dialog.install_button.isEnabled()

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
