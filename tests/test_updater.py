"""Cross-platform tests for GitHub Release updater, S1-S5 hardening, sidecar scripts, and UI."""
import hashlib
import http.client
import http.server
import io
import json
import os
import sys
import threading
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

import pytest
from PySide6.QtWidgets import QApplication

from mouseshare.app import MainWindow, main as app_main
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
    _GitHubRedirectHandler,
    _github_opener,
    backup_dir_removable,
    confirm_portable_unrestored,
    consume_portable_user_notice,
    portable_uncertain_followup,
    read_update_handoff_receipts,
    resolve_portable_outcome,
    stage_portable_zip,
    stage_verified_portable_zip,
    update_process_env,
    write_update_handoff_receipt,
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

    # 2. /releases/latest is 404. The list has drafts and prereleases plus one stable release.
    #    The stable channel selects that release and does not select a prerelease.
    list_payload = [
        release_item("v0.9.0", draft=True, prerelease=False),
        release_item("v0.8.1", draft=False, prerelease=True),
        release_item("v0.8.0", draft=False, prerelease=False),
        release_item("v0.7.4", draft=False, prerelease=True),
    ]
    opener_404_list = _FakeOpener({
        RELEASES_LIST_API: lambda u: _FakeResponse(json.dumps(list_payload).encode("utf-8"), url=u),
    })
    res_list = check_for_update(current_version="0.7.10", install_mode=win_port, opener=opener_404_list)
    assert res_list.status == "update_available"
    assert res_list.release.version == "0.8.0"
    assert res_list.release.prerelease is False
    assert res_list.asset.name == "MouseShare-0.8.0-Windows-x64-portable.zip"

    only_pre = _FakeOpener({
        RELEASES_LIST_API: lambda u: _FakeResponse(
            json.dumps([release_item("v0.8.1", draft=False, prerelease=True)]).encode("utf-8"),
            url=u,
        ),
    })
    res_pre = check_for_update(current_version="0.7.10", install_mode=win_port, opener=only_pre)
    assert res_pre.status == "no_release"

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


def test_api_transport_and_non_json_fall_back_to_real_release_shape(tmp_path):
    """v0.7.10 portable check: API failure must not skip the HTTPS release page."""
    win_port = InstallMode("win32", "x64", "windows_portable", tmp_path, tmp_path / "MouseShare.exe", True)
    digest = "0773db9fddcf1cc0e56aec63352ebab578356cd83d43179e077d90fa773d0539"
    # Same two-space sha256sum line shape as the published v0.7.11 SHA256SUMS.txt.
    sums = f"{digest}  MouseShare-0.7.11-Windows-x64-portable.zip\n".encode()
    sums_url = "https://github.com/413180794/MouseShare/releases/download/v0.7.11/SHA256SUMS.txt"
    web = {
        LATEST_RELEASE_WEB: lambda u: _FakeResponse(
            b"", url="https://github.com/413180794/MouseShare/releases/tag/v0.7.11",
        ),
        sums_url: lambda u: _FakeResponse(sums, url=u),
    }

    def raise_reset(u):
        raise urllib.error.URLError("connection reset")

    transport = _FakeOpener({LATEST_RELEASE_API: raise_reset, **web})
    res = check_for_update(current_version="0.7.10", install_mode=win_port, opener=transport)
    assert res.status == "update_available"
    assert res.release.version == "0.7.11"
    assert res.asset.name == "MouseShare-0.7.11-Windows-x64-portable.zip"
    assert resolve_expected_sha256(res.asset, "") == digest
    assert LATEST_RELEASE_WEB in transport.requested

    blocked = _FakeOpener({
        LATEST_RELEASE_API: lambda u: _FakeResponse(b"<html>blocked</html>", url=u),
        **web,
    })
    res_html = check_for_update(current_version="0.7.10", install_mode=win_port, opener=blocked)
    assert res_html.status == "update_available"
    assert res_html.asset.name.endswith("-portable.zip")

    both = _FakeOpener({
        LATEST_RELEASE_API: raise_reset,
        LATEST_RELEASE_WEB: raise_reset,
    })
    res_err = check_for_update(current_version="0.7.10", install_mode=win_port, opener=both)
    assert res_err.status == "error"
    assert "URLError" in res_err.message


def test_windows_relaunch_is_not_a_pyinstaller_worker(tmp_path, monkeypatch):
    env = update_process_env({
        "PATH": "C:\\Windows\\System32",
        "LOCALAPPDATA": "C:\\Users\\me\\AppData\\Local",
        "_PYI_ARCHIVE_FILE": "C:\\Portable\\MouseShare\\MouseShare.exe",
        "_PYI_PARENT_PROCESS_LEVEL": "1",
    })
    assert env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert env["PATH"] == "C:\\Windows\\System32"
    assert env["LOCALAPPDATA"] == "C:\\Users\\me\\AppData\\Local"
    assert not any(key.startswith("_PYI_") for key in env)
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", "parent-value")
    copied = update_process_env()
    assert os.environ["_PYI_ARCHIVE_FILE"] == "parent-value"
    assert "_PYI_ARCHIVE_FILE" not in copied
    assert copied is not os.environ

    start = WINDOWS_SIDECAR_SCRIPT.index("function Start-MouseShareProcess")
    body = WINDOWS_SIDECAR_SCRIPT[start:WINDOWS_SIDECAR_SCRIPT.index("function Confirm-NewProcessHealthy")]
    assert body.index("PYINSTALLER_RESET_ENVIRONMENT") < body.index("Start-Process")
    assert "_PYI_ARCHIVE_FILE" in body
    assert "Restore-BackupItems" in WINDOWS_SIDECAR_SCRIPT

    good_zip = tmp_path / "MouseShare-0.7.11-Windows-x64-portable.zip"
    with zipfile.ZipFile(good_zip, "w") as zf:
        zf.writestr("MouseShare/MouseShare.exe", b"new-exe")
        zf.writestr("MouseShare/_internal/python.dll", b"dll")
    spawned = []
    app_dir = tmp_path / "MouseShare"
    app_dir.mkdir()
    (app_dir / "MouseShare.exe").write_bytes(b"OLD")
    mode = InstallMode("win32", "x64", "windows_portable", app_dir, app_dir / "MouseShare.exe", True)
    launch_update(
        good_zip, mode, tmp_path / "work",
        expected_sha256=file_sha256(good_zip), parent_pid=100,
        spawn=lambda cmd, **kw: spawned.append(kw),
    )
    assert spawned[0]["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"
    assert "_PYI_ARCHIVE_FILE" not in spawned[0]["env"]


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
    with pytest.raises(UpdateError):
        parse_sha256sums(f"{good_hash}  name.zip\n{bad_hash}  name.zip\n")
    assert parse_sha256sums(f"{good_hash}  name.zip\n{good_hash}  name.zip\n")["name.zip"] == good_hash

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
    (app_dir / "MouseShare.exe").write_bytes(b"OLD")
    port_mode = InstallMode("win32", "x64", "windows_portable", app_dir, app_dir / "MouseShare.exe", True)
    work = tmp_path / "O'Brien 张  三" / "updates" / "0.8.0"
    should_quit, _ = launch_update(
        good_zip, port_mode, work,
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
    assert len(params["round_id"]) == 32 and all(c in "0123456789abcdef" for c in params["round_id"])
    assert params["target_version"] == ""
    # The generated Windows path ends in a literal leaf, never a backslash
    # that could escape the closing quote when PS 5.1 joins ArgumentList.
    assert params["receipt_dir"] == str(work / "handoff")
    assert (work / "handoff").is_dir()
    assert params["file_hashes"] == {
        "MouseShare.exe": hashlib.sha256(b"new-exe").hexdigest(),
        "_internal/core.dll": hashlib.sha256(b"new-dll").hexdigest(),
    }
    # Static script contains ZERO interpolated paths from app_dir!
    script_text = (work / "apply_update.ps1").read_text(encoding="utf-8-sig")
    assert "O’Brien" not in script_text
    assert script_text.replace("\r\n", "\n") == WINDOWS_SIDECAR_SCRIPT
    start = script_text.split("function Start-MouseShareProcess(", 1)[1].split("\n}", 1)[0]
    assert """@('--update-receipt-dir', ('"' + $ReceiptDir + '"'))""" in start
    assert "-ArgumentList $argList" in start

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
    (app_dir / "unins000.exe").write_bytes(b"INSTALL")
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
    assert "receipt_dir" not in inst_params and "round_id" not in inst_params
    assert "$setupArgs" in WINDOWS_SIDECAR_SCRIPT and "$args =" not in WINDOWS_SIDECAR_SCRIPT
    assert "1223" in WINDOWS_SIDECAR_SCRIPT and "--update-notice" in WINDOWS_SIDECAR_SCRIPT
    assert "Confirm-NewProcessHealthy" in WINDOWS_SIDECAR_SCRIPT
    health_fn = WINDOWS_SIDECAR_SCRIPT.split("function Confirm-NewProcessHealthy", 1)[1].split("# Early-exit", 1)[0]
    assert "ExitCode" not in health_fn
    assert "HasExited" in health_fn
    assert "takeover kept and backup retained" in WINDOWS_SIDECAR_SCRIPT
    assert "rolling back to backup" in WINDOWS_SIDECAR_SCRIPT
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
        window.show_update_notice("uncertain")
        assert "备份已保留" in window.notice_label.text()
        window.show_update_notice("rollback_incomplete")
        assert "没有全部完成" in window.notice_label.text()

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
        mode.executable.write_bytes(b"OLD")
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


def _wait_until(app, predicate, ticks=80):
    for _ in range(ticks):
        app.processEvents()
        if predicate():
            return True
        threading.Event().wait(0.02)
    return False


def test_update_check_one_fallback_stable_channel_and_package_split(tmp_path):
    port = InstallMode("win32", "x64", "windows_portable", tmp_path, tmp_path / "MouseShare.exe", True)
    inst = InstallMode("win32", "x64", "windows_installer", tmp_path, tmp_path / "MouseShare.exe", True)
    digest = "a" * 64
    sums = (
        f"{digest}  MouseShare-0.7.13-Windows-x64-portable.zip\n"
        f"{'b' * 64}  MouseShare-0.7.13-Windows-x64-Setup.exe\n"
    ).encode()
    sums_url = "https://github.com/413180794/MouseShare/releases/download/v0.7.13/SHA256SUMS.txt"
    good_final = "https://github.com/413180794/MouseShare/releases/tag/v0.7.13"

    def web(final):
        return {
            LATEST_RELEASE_WEB: lambda u: _FakeResponse(b"", url=final),
            sums_url: lambda u: _FakeResponse(sums, url=u),
        }

    def boom(exc):
        def handler(u):
            raise exc
        return handler

    def http_error(code):
        return boom(urllib.error.HTTPError("https://api.github.com/", code, "x", {}, None))

    denied = _FakeOpener({LATEST_RELEASE_API: http_error(403), LATEST_RELEASE_WEB: boom(TimeoutError("t"))})
    denied_result = check_for_update(current_version="0.7.11", install_mode=port, opener=denied, timeout=1)
    assert denied_result.status == "error"
    assert denied.requested.count(LATEST_RELEASE_WEB) == 1
    assert "HTTPError" in denied_result.message
    assert "TimeoutError" in denied_result.message
    assert "均失败" in denied_result.message

    limited = _FakeOpener({LATEST_RELEASE_API: http_error(429), LATEST_RELEASE_WEB: boom(TimeoutError("t"))})
    check_for_update(current_version="0.7.11", install_mode=port, opener=limited, timeout=1)
    assert limited.requested.count(LATEST_RELEASE_WEB) == 1

    listed = _FakeOpener({
        LATEST_RELEASE_API: http_error(404),
        RELEASES_LIST_API: http_error(403),
        LATEST_RELEASE_WEB: boom(TimeoutError("t")),
    })
    check_for_update(current_version="0.7.11", install_mode=port, opener=listed, timeout=1)
    assert listed.requested.count(LATEST_RELEASE_WEB) == 1
    assert len(listed.requested) == 3

    recovered = _FakeOpener({LATEST_RELEASE_API: boom(http.client.IncompleteRead(b"ab")), **web(good_final)})
    recovered_result = check_for_update(current_version="0.7.11", install_mode=port, opener=recovered, timeout=1)
    assert recovered_result.status == "update_available"
    assert recovered_result.release.version == "0.7.13"
    assert recovered_result.asset.name.endswith("-portable.zip")

    broken = _FakeOpener({
        LATEST_RELEASE_API: boom(http.client.BadStatusLine("x")),
        LATEST_RELEASE_WEB: boom(TimeoutError("t")),
    })
    broken_result = check_for_update(current_version="0.7.11", install_mode=port, opener=broken, timeout=1)
    assert broken_result.status == "error"
    assert "BadStatusLine" in broken_result.message and "TimeoutError" in broken_result.message

    for final in (
        "https://evil.example/413180794/MouseShare/releases/tag/v0.7.13",
        "http://github.com/413180794/MouseShare/releases/tag/v0.7.13",
    ):
        foreign = _FakeOpener({LATEST_RELEASE_API: boom(TimeoutError("t")), **web(final)})
        foreign_result = check_for_update(current_version="0.7.11", install_mode=port, opener=foreign, timeout=1)
        assert foreign_result.status == "error"
        assert sums_url not in foreign.requested

    current = _FakeOpener({LATEST_RELEASE_API: boom(TimeoutError("t")), **web(good_final)})
    current_result = check_for_update(current_version="0.7.11", install_mode=port, opener=current, timeout=1)
    assert current_result.status == "update_available"

    older = _FakeOpener({LATEST_RELEASE_API: boom(TimeoutError("t")), **web(good_final)})
    older_result = check_for_update(current_version="0.8.0", install_mode=port, opener=older, timeout=1)
    assert older_result.status == "up_to_date"

    beta_sums = "https://github.com/413180794/MouseShare/releases/download/v0.9.0-beta.1/SHA256SUMS.txt"
    atom = (
        b'<a href="https://github.com/413180794/MouseShare/releases/tag/v0.9.0-beta.1"/>'
        b'<a href="https://github.com/413180794/MouseShare/releases/tag/v0.7.13"/>'
    )
    atom_opener = _FakeOpener({
        LATEST_RELEASE_API: boom(TimeoutError("t")),
        LATEST_RELEASE_WEB: lambda u: _FakeResponse(b"", url="https://github.com/413180794/MouseShare/releases"),
        RELEASES_ATOM_FEED: lambda u: _FakeResponse(atom, url=u),
        beta_sums: lambda u: _FakeResponse(sums, url=u),
        sums_url: lambda u: _FakeResponse(sums, url=u),
    })
    atom_result = check_for_update(current_version="0.7.11", install_mode=port, opener=atom_opener, timeout=1)
    assert atom_result.status == "update_available"
    assert atom_result.release.version == "0.7.13"
    assert beta_sums not in atom_opener.requested

    pre_only = {
        "tag_name": "v0.9.0-beta.1",
        "prerelease": True,
        "html_url": "https://github.com/413180794/MouseShare/releases/tag/v0.9.0-beta.1",
        "assets": [],
    }
    pre_opener = _FakeOpener({
        LATEST_RELEASE_API: lambda u: _FakeResponse(json.dumps(pre_only).encode(), url=u),
    })
    assert check_for_update(current_version="0.7.11", install_mode=port, opener=pre_opener).status == "no_release"

    zip_only = [ReleaseAsset("MouseShare-0.7.13-Windows-x64-portable.zip", "https://github.com/d/p.zip")]
    setup_only = [ReleaseAsset("MouseShare-0.7.13-Windows-x64-Setup.exe", "https://github.com/d/s.exe")]
    arm_only = [ReleaseAsset("MouseShare-0.7.13-Windows-arm64-Setup.exe", "https://github.com/d/a.exe")]
    assert select_asset(zip_only, "0.7.13", inst) is None
    assert select_asset(setup_only, "0.7.13", port) is None
    assert select_asset(arm_only, "0.7.13", inst) is None
    assert select_asset(zip_only + setup_only, "0.7.13", inst).name.endswith("Setup.exe")
    assert select_asset(zip_only + setup_only, "0.7.13", port).name.endswith("portable.zip")

    handler = _GitHubRedirectHandler()
    request = urllib.request.Request("https://github.com/413180794/MouseShare/releases/download/v0.7.13/app.zip")
    allowed = handler.redirect_request(
        request, None, 302, "Found", {},
        "https://release-assets.githubusercontent.com/github-production-release-asset/app.zip",
    )
    assert allowed.full_url.startswith("https://release-assets.githubusercontent.com/")
    for target in (
        "http://github.com/413180794/MouseShare/releases/tag/v0.7.13",
        "https://evil.example/app.zip",
        "https://github.com:444/413180794/MouseShare/a.zip",
    ):
        with pytest.raises(UpdateError):
            handler.redirect_request(request, None, 302, "Found", {}, target)

    hits = []

    class RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1/not-github")
            self.end_headers()

        def log_message(self, fmt, *args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(UpdateError):
            _github_opener().open(f"http://127.0.0.1:{server.server_address[1]}/start", timeout=2)
        assert hits == ["/start"]
    finally:
        server.shutdown()
        server.server_close()


def test_sidecar_start_restores_dll_directory_and_rejects_cross_package(tmp_path, monkeypatch):
    import ctypes
    import sys

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    (app_dir / "MouseShare.exe").write_bytes(b"OLD")
    package = tmp_path / "MouseShare-0.7.13-Windows-x64-portable.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("MouseShare/MouseShare.exe", b"new")
    digest = file_sha256(package)
    setup = tmp_path / "MouseShare-0.7.13-Windows-x64-Setup.exe"
    setup.write_bytes(b"MZ-not-run")
    port = InstallMode("win32", "x64", "windows_portable", app_dir, app_dir / "MouseShare.exe", True)
    inst = InstallMode("win32", "x64", "windows_installer", app_dir, app_dir / "MouseShare.exe", True)
    state = {"dir": r"C:\app\_internal"}
    calls = []

    class Kernel:
        def GetDllDirectoryW(self, n, buf):
            if not state["dir"]:
                return 0
            buf.value = state["dir"]
            return len(state["dir"])

        def GetLastError(self):
            return 0

        def SetDllDirectoryW(self, value):
            calls.append(value)
            state["dir"] = value or ""
            return 1

    class Windll:
        kernel32 = Kernel()

    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "windll", Windll, raising=False)
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", "parent-keeps-this")
    seen = {}

    def fail_spawn(cmd, **kwargs):
        seen["during"] = state["dir"]
        seen["env"] = kwargs["env"]
        raise FileNotFoundError("powershell.exe")

    with pytest.raises(FileNotFoundError):
        launch_update(
            package, port, tmp_path / "fail",
            expected_sha256=digest, parent_pid=9, spawn=fail_spawn,
        )
    assert calls[0] is None
    assert calls[-1] == r"C:\app\_internal"
    assert seen["during"] == ""
    assert state["dir"] == r"C:\app\_internal"
    assert os.environ["_PYI_ARCHIVE_FILE"] == "parent-keeps-this"
    assert "_PYI_ARCHIVE_FILE" not in seen["env"]
    assert seen["env"]["PYINSTALLER_RESET_ENVIRONMENT"] == "1"

    calls.clear()
    state["dir"] = r"C:\app\_internal"

    def ok_spawn(cmd, **kwargs):
        seen["ok_during"] = state["dir"]

    launch_update(
        package, port, tmp_path / "ok",
        expected_sha256=digest, parent_pid=9, spawn=ok_spawn,
    )
    assert seen["ok_during"] == ""
    assert state["dir"] == r"C:\app\_internal"

    class Unreadable:
        def GetDllDirectoryW(self, n, buf):
            raise OSError("unreadable")

        def SetDllDirectoryW(self, value):
            calls.append(value)

    Windll.kernel32 = Unreadable()
    calls.clear()
    launch_update(
        package, port, tmp_path / "unread",
        expected_sha256=digest, parent_pid=9, spawn=lambda *args, **kwargs: None,
    )
    assert calls == []

    spawned = []
    (app_dir / "unins000.dat").write_bytes(b"INSTALL")
    with pytest.raises(UpdateError):
        launch_update(
            package, inst, tmp_path / "cross-zip",
            expected_sha256=digest, parent_pid=9, spawn=lambda *args, **kwargs: spawned.append(1),
        )
    (app_dir / "unins000.dat").unlink()
    with pytest.raises(UpdateError):
        launch_update(
            setup, port, tmp_path / "cross-setup",
            expected_sha256=file_sha256(setup), parent_pid=9,
            spawn=lambda *args, **kwargs: spawned.append(1),
        )
    arm_setup = tmp_path / "MouseShare-0.7.13-Windows-arm64-Setup.exe"
    (app_dir / "unins000.dat").write_bytes(b"INSTALL")
    arm_setup.write_bytes(b"MZ-arm")
    with pytest.raises(UpdateError):
        launch_update(
            arm_setup, inst, tmp_path / "cross-arch",
            expected_sha256=file_sha256(arm_setup), parent_pid=9,
            spawn=lambda *args, **kwargs: spawned.append(1),
        )
    assert spawned == []


def test_manual_and_silent_update_checks_finish_and_can_retry(tmp_path):
    app = QApplication.instance() or QApplication([])
    set_language("zh_CN")
    calls = {"n": 0}

    def checker(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise http.client.IncompleteRead(b"x")
        return UpdateCheckResult(status="up_to_date", current_version="0.7.11", message="当前已是最新版本")

    dialog = UpdateDialog(tmp_path, lambda: None, None, checker=checker)
    try:
        dialog.start_check()
        assert _wait_until(app, lambda: not dialog._busy)
        assert dialog.recheck_button.isEnabled()
        assert "失败" in dialog.heading_label.text()
        assert "IncompleteRead" in dialog.status_label.text()
        dialog.start_check()
        assert _wait_until(app, lambda: calls["n"] >= 2 and not dialog._busy)
        assert "最新" in dialog.heading_label.text()
    finally:
        dialog.close()

    settings = Settings(tmp_path / "silent")
    window = MainWindow(settings, Identity(tmp_path / "silent"), demo=True)
    try:
        window._update_checker = lambda **kwargs: (_ for _ in ()).throw(http.client.BadStatusLine("x"))
        window.check_for_updates(silent=True)
        assert _wait_until(app, lambda: not window._checking_update)
        assert window.latest_update.status == "error"
        assert "BadStatusLine" in window.latest_update.message
        window._update_checker = lambda **kwargs: UpdateCheckResult(
            status="up_to_date", current_version="0.7.11", message="当前已是最新版本",
        )
        window.check_for_updates(silent=True)
        assert _wait_until(app, lambda: window.latest_update is not None and window.latest_update.status == "up_to_date")
        assert window._checking_update is False
    finally:
        set_language("zh_CN")
        window.shutdown()
        window.close()
        app.processEvents()


_ROUND = "ab" * 16
_EXE = "C:/O'Brien 中文/MouseShare.exe"
_OTHER = "D:/Unrelated/MouseShare.exe"


def _outcome(spawn_state, exit_code, rows, receipts, *, version="0.8.0", spawn_pid=10, round_id=_ROUND, exe=_EXE):
    return resolve_portable_outcome(
        spawn_state=spawn_state,
        exit_code=exit_code,
        spawn_pid=spawn_pid,
        round_id=round_id,
        expected_exe=exe,
        expected_version=version,
        receipts=receipts,
        process_rows=rows,
    )


def _primary(pid, *, version="0.8.0", exe=_EXE, round_id=_ROUND, state="primary"):
    return {"round_id": round_id, "state": state, "version": version, "exe": exe, "pid": pid}


def test_exit_code_zero_is_not_health_or_failure():
    """A fast 0 exit is uncertain unless the same round, path, and exact version are live."""
    assert "Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue" not in WINDOWS_SIDECAR_SCRIPT
    health_fn = WINDOWS_SIDECAR_SCRIPT.split("function Confirm-NewProcessHealthy", 1)[1].split("# --- FUNCTION LIBRARY END ---", 1)[0]
    assert "ExitCode" not in health_fn
    assert "HasExited" in health_fn
    no_rows = []
    assert _outcome("alive", 0, no_rows, []) == "alive"
    assert _outcome("exited", 0, no_rows, []) == "uncertain"
    assert _outcome("exited", 0, [{"pid": 40, "path": _OTHER}], [_primary(40, exe=_OTHER)]) == "uncertain"
    assert _outcome("exited", 0, [{"pid": 41, "path": ""}], []) == "uncertain"
    assert _outcome("exited", 0, None, []) == "uncertain"
    assert _outcome("unknown", 0, no_rows, []) == "uncertain"
    assert _outcome("exited", None, no_rows, []) == "uncertain"
    handed = _outcome(
        "exited", 0,
        [{"pid": 10, "path": _EXE}, {"pid": 77, "path": _EXE}],
        [_primary(10), _primary(77)],
    )
    assert handed == "handed_off"
    assert _outcome("exited", 0, [{"pid": 77, "path": _EXE}], [_primary(77, version="0.7.11")]) == "uncertain"
    assert _outcome("exited", 0, [{"pid": 77, "path": _EXE}], [_primary(77, round_id="cd" * 16)]) == "uncertain"
    assert _outcome("exited", 0, [{"pid": 77, "path": _OTHER}], [_primary(77)]) == "uncertain"
    assert _outcome("exited", 0, [{"pid": 77, "path": _EXE}], [_primary(77, state="yielded_to_instance")]) == "uncertain"
    assert _outcome("exited", 0, [{"pid": 77, "path": _EXE}], [_primary(77, state="elevated_handoff")]) == "uncertain"
    assert _outcome("exited", 1, no_rows, []) == "failed"
    assert _outcome("absent", None, no_rows, []) == "failed"
    assert _outcome("exited", 1, [{"pid": 77, "path": _EXE}], []) == "uncertain"
    assert _outcome("exited", 1, None, []) == "uncertain"
    assert _outcome("absent", None, [{"pid": 3, "path": _EXE}], []) == "uncertain"
    follow = WINDOWS_SIDECAR_SCRIPT.split("Takeover uncertain", 1)[1].split("elseif ($null -eq $child)", 1)[0]
    assert "Start-MouseShareProcess" not in follow
    assert "Write-PortableUserNotice $appDir 'uncertain'" in follow
    assert "--elevated-attempt" not in follow
    query = WINDOWS_SIDECAR_SCRIPT.split("function Get-ImageProcessRows", 1)[1].split("function Write-PortableUserNotice", 1)[0]
    assert "SELECT ProcessId, Name, ExecutablePath FROM Win32_Process" in query
    assert "ConvertTo-ImageProcessRows $found $PID" in query
    assert "CommandLine" not in query
    assert "@(" not in WINDOWS_SIDECAR_SCRIPT.split("function Get-TargetPresence", 1)[1].split("function Read-HandoffReceipts", 1)[0]


def test_unrelated_blank_paths_still_roll_back_and_unreadable_targets_do_not():
    """Idle and other nameless images must not hide a crash. A same-name blank path must."""
    idle = [
        {"pid": 0, "name": "System Idle Process", "path": ""},
        {"pid": 4, "name": "System", "path": ""},
        {"pid": 200, "name": "RuntimeBroker.exe", "path": ""},
        {"pid": 41, "path": ""},
    ]
    assert _outcome("exited", 1, idle, []) == "failed"
    assert _outcome("absent", None, idle, []) == "failed"
    assert _outcome("exited", 1, [{"pid": 0, "path": ""}, {"pid": 4, "path": ""}], []) == "failed"
    assert _outcome("absent", None, [{"pid": 0, "path": ""}, {"pid": 4, "path": ""}], []) == "failed"
    hidden = idle + [{"pid": 200, "name": "MouseShare.exe", "path": ""}]
    assert _outcome("exited", 1, hidden, []) == "uncertain"
    assert _outcome("absent", None, hidden, []) == "uncertain"
    other = [{"pid": 80, "name": "MouseShare.exe", "path": _OTHER}]
    assert _outcome("exited", 1, other, []) == "failed"
    assert _outcome("exited", 0, other, [_primary(80)]) == "uncertain"
    live = idle + [{"pid": 77, "name": "MouseShare.exe", "path": _EXE}]
    assert _outcome("exited", 0, live, [_primary(77)]) == "handed_off"
    assert _outcome("exited", 1, live, []) == "uncertain"
    assert _outcome("exited", 1, None, []) == "uncertain"
    assert _outcome("absent", None, None, []) == "uncertain"
    assert _outcome(
        "exited", 0, live, [_primary(True)],
    ) == "uncertain"
    assert _outcome(
        "exited", 0, [{"pid": 77, "name": "MouseShare.exe", "path": _EXE}], [_primary("77")],
    ) == "uncertain"
    assert _outcome(
        "exited", 0, live, [_primary(77, version="0.8.0-Beta")], version="0.8.0-beta",
    ) == "uncertain"
    assert _outcome(
        "exited", 0, live, [_primary(77, round_id=_ROUND.upper())],
    ) == "uncertain"
    assert portable_uncertain_followup("unknown") == "notice"
    assert portable_uncertain_followup("yes") == "notice"
    assert portable_uncertain_followup("no") == "notice"
    assert portable_uncertain_followup("NO") == "notice"
    assert portable_uncertain_followup(None) == "notice"


def test_uncertain_exit_zero_does_not_relaunch_or_elevate():
    """Exit 0 with no live handoff keeps the backup notice, even when nothing is running."""
    assert _outcome("exited", 0, [], []) == "uncertain"
    assert portable_uncertain_followup("no") == "notice"
    follow = WINDOWS_SIDECAR_SCRIPT.split("Takeover uncertain", 1)[1].split("elseif ($null -eq $child)", 1)[0]
    assert "Start-MouseShareProcess" not in follow
    assert "Write-PortableUserNotice $appDir 'uncertain'" in follow
    failed = WINDOWS_SIDECAR_SCRIPT.split("rolling back to backup", 1)[1].split("Takeover uncertain", 1)[0]
    assert "Start-MouseShareProcess $relaunchExe 'rolled_back'" in failed
    handed = WINDOWS_SIDECAR_SCRIPT.split("handed off for this round", 1)[1].split("elseif ($outcome -eq 'failed')", 1)[0]
    assert "Start-MouseShareProcess" not in handed
    assert "Restore-BackupItems" not in follow
    assert "backup preserved" in follow


def test_crash_while_target_running_is_isolated_from_the_handoff_directory():
    """A live path without a valid receipt stays uncertain. A shared handoff directory does not."""
    live = [{"pid": 77, "name": "MouseShare.exe", "path": _EXE}]
    valid = [_primary(77)]
    assert _outcome("exited", 0, live, valid) == "handed_off"
    assert _outcome("exited", 1, live, valid) == "handed_off"
    assert _outcome("exited", 1, live, []) == "uncertain"
    assert _outcome("exited", 1, live, [_primary(77, round_id="cd" * 16)]) == "uncertain"
    assert _outcome("exited", 1, live, [_primary(99)]) == "uncertain"
    assert _outcome("exited", 1, live, [_primary(77, state="elevated_handoff")]) == "uncertain"
    reused = [
        {"pid": 77, "name": "MouseShare.exe", "path": _OTHER},
        {"pid": 88, "name": "MouseShare.exe", "path": _EXE},
    ]
    assert _outcome("exited", 1, reused, valid) == "uncertain"
    assert portable_uncertain_followup("yes") == "notice"
    fixture = (ROOT / "tests" / "fixtures" / "windows_portable_update" / "Invoke-UpdateSafety.ps1").read_text(encoding="utf-8")
    crash = next(line for line in fixture.splitlines() if '"crash-while-target-running"' in line)
    shared = next(line for line in fixture.splitlines() if '"shared-dir-exit1-still-handoff"' in line)
    assert "$handDir" not in crash
    assert "$crashDir" in crash and "$crashRound" in crash and '"uncertain"' in crash
    assert "$handDir" in shared and '"handed_off"' in shared


_ROLLBACK_NOTICE_ZH = (
    "回滚没有全部完成，残留备份可能不完整。请不要启动混合目录，也不要删除仍在的备份。"
    "请将已核验的完整旧版包解压到新的空目录，只从新目录启动。"
)
_ROLLBACK_NOTICE_EN = (
    "Rollback did not fully finish. The remaining backup may be incomplete. Do not start a "
    "mixed folder and do not delete a backup that is still present. Extract a verified "
    "complete old package into a new empty folder and start only from there."
)


def _sidecar_between(start: str, end: str) -> str:
    script = WINDOWS_SIDECAR_SCRIPT
    head, _, tail = script.partition(start)
    assert tail, start
    body, _, _rest = tail.partition(end)
    assert body != tail or end in script[len(head) + len(start):], end
    return body


def test_incomplete_rollback_does_not_start_mixed_or_unknown_files(tmp_path):
    """Locked exe or DLL, and a partial copy, must not start. A full restore still does."""
    health = _sidecar_between(
        "failed during health wait; rolling back to backup",
        "Takeover uncertain",
    )
    rolled, _, incomplete = health.partition("Rollback incomplete; backup preserved")
    assert "Start-MouseShareProcess $relaunchExe 'rolled_back'" in rolled
    assert "Start-MouseShareProcess" not in incomplete
    assert "if ($null -eq $prompt)" not in incomplete
    assert "Write-PortableUserNotice $appDir 'rollback_incomplete'" in incomplete
    assert "Set-BackupMarker $backupDir $appDir '.preserve'" in incomplete
    assert "--elevated-attempt" not in incomplete
    assert "-Verb" not in incomplete
    assert "RunAs" not in incomplete
    assert "Remove-Item" not in incomplete
    assert "Copy-Item" not in incomplete

    uncertain = _sidecar_between("Takeover uncertain", "elseif ($null -eq $child)")
    assert "Start-MouseShareProcess" not in uncertain
    assert "Write-PortableUserNotice $appDir 'uncertain'" in uncertain
    assert "Restore-BackupItems" not in uncertain

    handed = _sidecar_between("handed off for this round", "elseif ($outcome -eq 'failed')")
    assert "Start-MouseShareProcess" not in handed
    assert "Restore-BackupItems" not in handed

    final = _sidecar_between("if ($status -eq 'rollback_incomplete')", "if ($statusFile)")
    guarded, _, restart = final.partition("} elseif (-not $restartBlocked) {")
    assert "Start-MouseShareProcess" not in guarded
    assert "Write-PortableUserNotice $appDir 'rollback_incomplete'" in guarded
    assert "Set-BackupMarker $backupDir $appDir '.preserve'" in guarded
    assert "--elevated-attempt" not in guarded
    assert "Start-MouseShareProcess $relaunchExe $status" in restart
    assert "Start-MouseShareProcess $FallbackExe $status" in restart

    assert "Write-UnrestoredMarker $appDir $backupDir $originalManifest" in guarded
    assert "Write-UnrestoredMarker" not in uncertain
    assert "Write-UnrestoredMarker" not in handed
    replace = _sidecar_between("if (-not $mutationStarted) {", "if ($stageRoot)")
    prep, _, rollback = replace.partition("} else {")
    assert "$status = 'failed'" in prep
    assert "Restore-BackupItems" not in prep and "Write-UnrestoredMarker" not in prep
    outer = _sidecar_between("Sidecar unexpected error:", "} finally {")
    assert "if ($mutationStarted -and -not $restoreFinished)" in outer
    for branch in (rollback, outer):
        assert branch.index("$status = 'rollback_incomplete'") < branch.index("$restoreFinished = $true")
        assert branch.index("$restoreFinished = $true") < branch.index("$restored = Restore-BackupItems")
        assert "if ($restored -eq 'restored') { $status = 'rolled_back' }" in branch
        assert "$status = 'failed'" not in branch

    skip = _sidecar_between("Rollback skipped existing locked target", "Rollback retry exhausted")
    assert "MouseShare.exe" not in skip
    assert "$dst" in skip

    kept = _sidecar_between(
        "Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction Stop",
        "return 'restored'\n  } catch {",
    )
    assert "return 'preserved'" not in kept
    assert kept.count("return 'restored'") == 2
    assert kept.count(".preserve") == 2
    assert "could not remove the backup directory:" in kept

    notice = _sidecar_between("function Write-PortableUserNotice", "function Wait-PortableOutcome")
    assert _ROLLBACK_NOTICE_ZH in notice
    assert _ROLLBACK_NOTICE_EN in notice
    assert "+ $" not in notice
    assert "$dst" not in notice
    assert "Exception" not in notice
    assert "\\" not in _ROLLBACK_NOTICE_ZH and "\\" not in _ROLLBACK_NOTICE_EN
    assert "/" not in _ROLLBACK_NOTICE_ZH and "/" not in _ROLLBACK_NOTICE_EN
    assert ":" not in _ROLLBACK_NOTICE_ZH and ":" not in _ROLLBACK_NOTICE_EN

    app_text = (ROOT / "mouseshare" / "app.py").read_text(encoding="utf-8")
    assert f"tr('{_ROLLBACK_NOTICE_ZH}')" in app_text
    catalog = json.loads((ROOT / "mouseshare" / "locales" / "en.json").read_text(encoding="utf-8"))
    assert catalog[_ROLLBACK_NOTICE_ZH] == _ROLLBACK_NOTICE_EN

    _app = QApplication.instance() or QApplication([])
    settings = Settings(tmp_path)
    settings.set(language="zh_CN")
    window = MainWindow(settings, Identity(tmp_path), demo=True)
    try:
        window.show_update_notice("rollback_incomplete")
        shown = window.notice_label.text()
        assert "不要启动" in shown and "不完整" in shown and "完整旧版" in shown
        assert "\\" not in shown and ":\\" not in shown
    finally:
        window.close()

    notice_dir = tmp_path / "O'Brien 中文"
    notice_dir.mkdir()
    notice_path = notice_dir / ".mouseshare_update_user_notice"
    notice_path.write_text(
        "rollback_incomplete\r\n" + _ROLLBACK_NOTICE_ZH + "\r\n" + _ROLLBACK_NOTICE_EN,
        encoding="utf-8-sig",
    )
    assert consume_portable_user_notice(notice_dir) == "rollback_incomplete"
    assert not notice_path.exists()

    notice_path.write_text("rollback_incomplete", encoding="utf-8")
    assert consume_portable_user_notice(notice_dir) == "rollback_incomplete"
    assert not notice_path.exists()

    leaked = notice_dir / ".mouseshare_update_user_notice"
    leaked.write_text("rollback_incomplete\r\nC:\\Users\\secret\\backup\r\n", encoding="utf-8")
    assert consume_portable_user_notice(notice_dir) == ""
    assert leaked.read_text(encoding="utf-8").startswith("rollback_incomplete")

    plain = notice_dir / ".mouseshare_update_user_notice"
    plain.write_text("uncertain", encoding="utf-8")
    assert consume_portable_user_notice(notice_dir) == "uncertain"
    plain.write_text("uncertain\r\n" + _ROLLBACK_NOTICE_ZH, encoding="utf-8")
    assert consume_portable_user_notice(notice_dir) == ""
    assert plain.exists()


def test_unverified_restore_keeps_the_only_copy_and_blocks_elevation(tmp_path):
    """A manifest mismatch, a second entry, or a failed notice must not start or unlock."""
    import inspect

    restore = _sidecar_between("function Restore-BackupItems", "function Start-MouseShareProcess")
    assert "Get-OriginalManifestEntries $BackupDir" in restore
    assert "Get-Sha256Hex $bak" in restore
    assert "Get-Sha256Hex $dst" in restore
    assert "$bakHash -ne [string]$entry.Hash" in restore
    assert "$actual -ne [string]$entry.Hash" in restore
    assert ".original-manifest" in _sidecar_between(
        "function Get-OriginalManifestEntries", "function Restore-BackupItems",
    )
    assert "beforeLen" not in WINDOWS_SIDECAR_SCRIPT
    missing = restore.split("if (-not (Test-Path -LiteralPath $bak))", 1)[1].split("Get-Sha256Hex", 1)[0]
    assert "Remove-Path" not in missing
    assert "Remove-Item" not in missing

    health = _sidecar_between(
        "failed during health wait; rolling back to backup",
        "Takeover uncertain",
    )
    rolled, _, incomplete = health.partition("Rollback incomplete; backup preserved")
    assert rolled.count("Start-MouseShareProcess") == 1
    start_at = rolled.rfind("Start-MouseShareProcess $relaunchExe 'rolled_back'")
    prefix = rolled[:start_at]
    assert prefix.rfind("if ($restored -eq 'restored')") > prefix.rfind("if ($restored -ne 'restored')")
    assert "Start-MouseShareProcess" not in incomplete
    assert "Write-UnrestoredMarker $appDir $backupDir" in incomplete
    assert "the status file is the visible fallback" in incomplete

    replace = _sidecar_between("Original manifest was not written", "Portable replace failed, rolling back:")
    copy_at = replace.find("Copy-Item")
    assert copy_at > 0
    assert "$copied += $rel" in replace[:copy_at]
    assert "Get-ChildItem -LiteralPath $payloadDir -Force" not in WINDOWS_SIDECAR_SCRIPT
    assert "$restoreFinished = $true" in _sidecar_between(
        "Portable replace failed, rolling back:", "if ($stageRoot)",
    )
    stage = _sidecar_between("if ($stageRoot)", "Sidecar unexpected error:")
    assert "Restore-BackupItems" not in stage
    assert "Stage cleanup failed and was ignored" in stage
    outer = _sidecar_between("Sidecar unexpected error:", "} finally {")
    assert "-not $restoreFinished" in outer
    assert "New-RoundExclusiveDir" in WINDOWS_SIDECAR_SCRIPT

    calls = [
        at for at in range(len(WINDOWS_SIDECAR_SCRIPT))
        if WINDOWS_SIDECAR_SCRIPT.startswith("$restored = Restore-BackupItems", at)
    ]
    assert len(calls) == 3
    for at in calls:
        assert "$restoreFinished = $true" in WINDOWS_SIDECAR_SCRIPT[at - 180:at]

    main_text = inspect.getsource(app_main)
    assert main_text.index("confirm_portable_unrestored") < main_text.index("relaunch_as_admin")
    assert "and not unrestored_code" in main_text
    assert main_text.index("unrestored_code") < main_text.index("consume_portable_user_notice")

    package = tmp_path / "pkg.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("MouseShare/MouseShare.exe", b"new-exe")
        archive.writestr("MouseShare/_internal/core.dll", b"new-dll")
        archive.writestr("MouseShare/extra/", b"")
    _root, hashes = stage_verified_portable_zip(package, tmp_path / "stage", file_sha256(package))
    assert "extra" not in hashes
    assert set(hashes) == {"MouseShare.exe", "_internal/core.dll"}

    app = tmp_path / "O'Brien 中文"
    other = tmp_path / "other-install"
    app.mkdir()
    other.mkdir()
    old = b"OLD"
    same_len = b"NEW"
    assert len(old) == len(same_len)
    nested = app / "_internal" / "core.dll"
    nested.parent.mkdir(parents=True)
    nested.write_bytes(old)
    (app / "user-config.sentinel").write_bytes(b"SENTINEL-CONFIG-v1")
    (app / "extra").mkdir()
    digest = hashlib.sha256(old).hexdigest()
    marker = app / ".mouseshare_update_unrestored"
    notice = app / ".mouseshare_update_user_notice"
    notice.write_text("uncertain", encoding="utf-8")
    assert confirm_portable_unrestored(app) == ""
    assert notice.is_file()
    marker.write_text(
        "rollback_incomplete\nF " + digest + " _internal/core.dll\nA extra-new.dll\n",
        encoding="utf-8",
    )
    nested.write_bytes(same_len)
    (app / "extra-new.dll").write_bytes(b"PARTIAL")
    assert confirm_portable_unrestored(app) == "rollback_incomplete"
    assert marker.is_file()
    assert consume_portable_user_notice(app) == "uncertain"
    assert marker.is_file()
    assert confirm_portable_unrestored(other) == ""
    (other / ".mouseshare_update_user_notice").write_text(
        "rollback_incomplete\n" + _ROLLBACK_NOTICE_ZH + "\n" + _ROLLBACK_NOTICE_EN,
        encoding="utf-8-sig",
    )
    assert consume_portable_user_notice(other) == "rollback_incomplete"
    assert confirm_portable_unrestored(other) == ""
    nested.write_bytes(old)
    (app / "extra-new.dll").unlink()
    assert confirm_portable_unrestored(app) == ""
    assert marker.is_file()
    assert (app / "user-config.sentinel").read_bytes() == b"SENTINEL-CONFIG-v1"
    (app / "extra").rmdir()
    blocked = app / "blocked-marker"
    marker.write_text("rollback_incomplete\nU\n", encoding="utf-8")
    assert confirm_portable_unrestored(app) == "rollback_incomplete"
    assert marker.is_file()
    marker.unlink()
    marker.symlink_to(blocked)
    blocked.write_text("rollback_incomplete\nU\n", encoding="utf-8")
    assert confirm_portable_unrestored(app) == "rollback_incomplete"
    assert marker.is_symlink()
    marker.unlink()
    notice_dir = app / ".mouseshare_update_user_notice"
    notice_dir.mkdir()
    assert consume_portable_user_notice(app) == ""
    assert notice_dir.is_dir()


def test_receipt_reader_rejects_coerced_fields_without_raising(tmp_path):
    """Arrays, booleans, and differently cased keys are not receipts, and they do not raise."""
    from mouseshare.updater import _receipt_from_obj

    receipt_dir = tmp_path / "receipts"
    receipt_dir.mkdir()
    good = {"round_id": _ROUND, "state": "primary", "version": "0.8.0", "exe": _EXE, "pid": 77}
    (receipt_dir / "77-primary.json").write_text(json.dumps(good), encoding="utf-8")
    coerced = {
        "state-list.json": {**good, "state": ["primary"]},
        "version-list.json": {**good, "version": ["0.8.0"]},
        "round-list.json": {**good, "round_id": [_ROUND]},
        "exe-list.json": {**good, "exe": [_EXE]},
        "pid-list.json": {**good, "pid": [77]},
        "state-bool.json": {**good, "state": True},
        "version-bool.json": {**good, "version": True},
        "round-bool.json": {**good, "round_id": True},
        "exe-bool.json": {**good, "exe": True},
        "pid-bool.json": {**good, "pid": True},
        "version-number.json": {**good, "version": 8},
        "upper.json": {"ROUND_ID": _ROUND, "STATE": "primary", "VERSION": "0.8.0", "EXE": _EXE, "PID": 77},
    }
    for name, payload in coerced.items():
        (receipt_dir / name).write_text(json.dumps(payload), encoding="utf-8")
    (receipt_dir / "array.json").write_text("[]", encoding="utf-8")
    (receipt_dir / "true.json").write_text("true", encoding="utf-8")
    (receipt_dir / "text.json").write_text('"primary"', encoding="utf-8")
    assert read_update_handoff_receipts(receipt_dir) == [good]
    assert _receipt_from_obj({**good, "state": ["primary"]}) is None
    assert _receipt_from_obj({**good, "pid": True}) is None
    assert _receipt_from_obj(["primary"]) is None
    reader = WINDOWS_SIDECAR_SCRIPT.split("function Test-ExactJsonString", 1)[1].split("function Test-ValidPrimaryHandoff", 1)[0]
    body = WINDOWS_SIDECAR_SCRIPT.split("function Read-HandoffReceipts", 1)[1].split("function Test-ValidPrimaryHandoff", 1)[0]
    assert "[string]$obj." not in body
    assert "StringComparison]::Ordinal" in reader
    assert "-is [string]" in reader


def test_incomplete_process_query_does_not_roll_back_or_drop_idle():
    """A partial process query is unknown. Idle and System do not hide a real crash."""
    from mouseshare.updater import complete_image_process_rows

    idle = {"pid": 0, "name": "System Idle Process", "path": ""}
    system = {"pid": 4, "name": "System", "path": ""}
    self_row = {
        "pid": 4242,
        "name": "powershell.exe",
        "path": r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    }
    rows = complete_image_process_rows([idle, system, self_row], 4242)
    assert rows is not None and [item["pid"] for item in rows] == [0, 4, 4242]
    assert _outcome("exited", 1, rows, []) == "failed"
    assert _outcome("absent", None, rows, []) == "failed"
    assert _outcome("exited", 0, rows, []) == "uncertain"
    assert portable_uncertain_followup("no") == "notice"
    live = rows + [{"pid": 77, "name": "MouseShare.exe", "path": _EXE}]
    assert complete_image_process_rows(
        [idle, system, self_row, {"pid": 77, "name": "MouseShare.exe", "path": _EXE}],
        4242,
    ) == live
    assert _outcome("exited", 0, live, [_primary(77)]) == "handed_off"
    hidden = complete_image_process_rows(
        [idle, system, self_row, {"pid": 9, "name": "MouseShare.exe", "path": ""}],
        4242,
    )
    assert _outcome("exited", 1, hidden, []) == "uncertain"
    nameless = complete_image_process_rows(
        [idle, system, self_row, {"pid": 41, "name": "", "path": ""}],
        4242,
    )
    assert _outcome("exited", 1, nameless, []) == "failed"
    assert complete_image_process_rows([idle, system], 4242) is None
    assert complete_image_process_rows([], 4242) is None
    assert complete_image_process_rows(None, 4242) is None
    assert complete_image_process_rows([idle, system, self_row], 0) is None
    assert complete_image_process_rows([idle, system, self_row], True) is None
    dropped = [idle, system, self_row, {"pid": "12", "name": "MouseShare.exe", "path": _EXE}]
    assert complete_image_process_rows(dropped, 4242) is None
    assert complete_image_process_rows(
        [idle, system, self_row, {"pid": True, "name": "System", "path": ""}],
        4242,
    ) is None
    assert complete_image_process_rows(
        [idle, system, self_row, {"name": "MouseShare.exe", "path": _EXE}],
        4242,
    ) is None
    assert _outcome("exited", 1, None, []) == "uncertain"
    assert "ConvertTo-ImageProcessRows $found $PID" in WINDOWS_SIDECAR_SCRIPT


def test_handoff_receipts_round_trip_and_refuse_links(tmp_path):
    receipt_dir = tmp_path / "O'Brien 中文" / "receipts"
    exe = "C:/O'Brien 中文/MouseShare.exe"
    written = write_update_handoff_receipt(
        receipt_dir, round_id=_ROUND, state="primary", version="0.8.0", exe=exe, pid=77,
    )
    assert written.name == "77-primary.json"
    found = read_update_handoff_receipts(receipt_dir)
    assert found == [{"round_id": _ROUND, "state": "primary", "version": "0.8.0", "exe": exe, "pid": 77}]
    good = found[0]
    rejected = {
        "bool.json": {**good, "pid": True},
        "string.json": {**good, "pid": "77"},
        "upper.json": {**good, "round_id": _ROUND.upper()},
        "newline.json": {**good, "version": "0.8.0\n"},
        "zero.json": {**good, "pid": 0},
        "state.json": {**good, "state": "Primary"},
        "broken.json": None,
    }
    for name, payload in rejected.items():
        text = "{" if payload is None else json.dumps(payload)
        (receipt_dir / name).write_text(text, encoding="utf-8")
    assert read_update_handoff_receipts(receipt_dir) == found
    beta_dir = tmp_path / "beta-receipts"
    beta_dir.mkdir()
    beta = {**good, "version": "0.8.0-Beta"}
    (beta_dir / "77-primary.json").write_text(json.dumps(beta), encoding="utf-8")
    beta_found = read_update_handoff_receipts(beta_dir)
    assert beta_found == [beta]
    assert _outcome(
        "exited", 0,
        [{"pid": 77, "name": "MouseShare.exe", "path": exe}],
        beta_found,
        version="0.8.0-beta",
        exe=exe,
    ) == "uncertain"
    with pytest.raises(ValueError):
        write_update_handoff_receipt(receipt_dir, round_id=_ROUND, state="primary", version="0.8.0", exe=exe, pid=True)
    with pytest.raises(ValueError):
        write_update_handoff_receipt(
            receipt_dir, round_id=_ROUND.upper(), state="primary", version="0.8.0", exe=exe, pid=77,
        )
    (receipt_dir / "note.txt").write_text("leave me", encoding="utf-8")
    (receipt_dir / "bad.json").write_text("{", encoding="utf-8")
    assert read_update_handoff_receipts(receipt_dir) == found

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret", encoding="utf-8")
    link = tmp_path / "linked-receipts"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError):
        write_update_handoff_receipt(link, round_id=_ROUND, state="primary", version="0.8.0", exe=exe, pid=8)
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret"
    assert read_update_handoff_receipts(link) == []

    nested = receipt_dir / "escape.json"
    nested.symlink_to(outside / "secret.txt")
    assert read_update_handoff_receipts(receipt_dir) == found
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret"

    notice_dir = tmp_path / "notice"
    notice_dir.mkdir()
    notice = notice_dir / ".mouseshare_update_user_notice"
    notice.write_text("uncertain", encoding="utf-8")
    assert consume_portable_user_notice(notice_dir) == "uncertain"
    assert not notice.exists()
    notice.symlink_to(outside / "secret.txt")
    assert consume_portable_user_notice(notice_dir) == ""
    assert (outside / "secret.txt").read_text(encoding="utf-8") == "secret"


def test_cleanup_keeps_unproven_backups_and_does_not_follow_links(tmp_path):
    app_dir = tmp_path / "O'Brien 中文 App"
    data_dir = tmp_path / "data"
    kept = app_dir / ".mouseshare_update_backup_7"
    kept.mkdir(parents=True)
    (app_dir / "MouseShare.exe").write_bytes(b"OLD")
    (kept / "MouseShare.exe").write_bytes(b"old-only")
    proven = app_dir / ".mouseshare_update_backup_8"
    proven.mkdir()
    (proven / "MouseShare.exe").write_bytes(b"old-proven")
    (proven / ".cleanup_ok").write_text("", encoding="utf-8")
    held = app_dir / ".mouseshare_update_backup_9"
    held.mkdir()
    (held / "MouseShare.exe").write_bytes(b"old-held")
    (held / ".cleanup_ok").write_text("", encoding="utf-8")
    (held / ".preserve").write_text("", encoding="utf-8")
    stale = app_dir / ".mouseshare_update_stale_7"
    stale.mkdir()
    (stale / "locked.dll").write_bytes(b"only-copy")
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"do-not-touch")
    linked = app_dir / ".mouseshare_update_backup_link"
    linked.symlink_to(tmp_path, target_is_directory=True)

    mode = InstallMode("win32", "x64", "windows_portable", app_dir, app_dir / "MouseShare.exe", True)
    cleanup_after_update(data_dir, current_version="0.7.11", install_mode=mode)

    assert (kept / "MouseShare.exe").read_bytes() == b"old-only"
    assert not proven.exists()
    assert (held / "MouseShare.exe").read_bytes() == b"old-held"
    assert (stale / "locked.dll").read_bytes() == b"only-copy"
    assert outside.read_bytes() == b"do-not-touch"
    assert linked.is_symlink()
    assert backup_dir_removable(kept, app_dir) is False
    assert backup_dir_removable(held, app_dir) is False


def test_fast_exit_zero_writes_handoff_receipts_without_claiming_takeover(tmp_path):
    """The two real early returns still exit 0, and a yield is not a takeover."""
    probe = tmp_path / "probe_after.py"
    probe.write_text(
        "\n".join([
            "import json, os, sys, time",
            "from pathlib import Path",
            "os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')",
            "from PySide6.QtNetwork import QLocalServer",
            "import mouseshare.i18n as i18n",
            "from mouseshare import app as appmod",
            "from mouseshare.config import Settings",
            "from mouseshare.updater import read_update_handoff_receipts",
            "home = Path(os.environ['HOME'])",
            "support = home / 'settings'",
            "appmod.Settings = lambda: Settings(support)",
            "support.mkdir(parents=True, exist_ok=True)",
            "(support / 'settings.json').write_text(json.dumps({'run_as_admin': True}), encoding='utf-8')",
            "assert appmod.Settings().get('run_as_admin') is True",
            "i18n.system_ui_language = lambda: 'zh_CN'",
            "appmod.sys.platform = 'win32'",
            "appmod.relaunch_as_admin = lambda **kwargs: True",
            "appmod.is_elevated = lambda: False",
            "receipt = Path(sys.argv[1])",
            "round_id = sys.argv[2]",
            "sys.argv = ['MouseShare', '--update-round', round_id, '--update-receipt-dir', str(receipt)]",
            "started = time.perf_counter()",
            "code = appmod.main()",
            "admin_s = round(time.perf_counter() - started, 4)",
            "admin = read_update_handoff_receipts(receipt)",
            "appmod.sys.platform = 'darwin'",
            "user = os.environ['USER']",
            "name = 'MouseShare-' + user",
            "QLocalServer.removeServer(name)",
            "server = QLocalServer()",
            "assert server.listen(name), server.errorString()",
            "started = time.perf_counter()",
            "try:",
            "    code2 = appmod.main()",
            "finally:",
            "    server.close()",
            "    QLocalServer.removeServer(name)",
            "yield_s = round(time.perf_counter() - started, 4)",
            "print(json.dumps({'admin_code': code, 'admin_s': admin_s, 'admin': admin,",
            " 'yield_code': code2, 'yield_s': yield_s, 'yielded': read_update_handoff_receipts(receipt)}, ensure_ascii=False))",
        ]),
        encoding="utf-8",
    )
    home = tmp_path / "home"
    home.mkdir()
    receipt = tmp_path / "O'Brien 中文" / "receipts"
    user = f"ms-test-{os.getpid()}"
    env = {
        **{k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "TEMP", "TMP") if k in os.environ},
        "HOME": str(home),
        "USERPROFILE": str(home),
        "LOCALAPPDATA": str(home),
        "PYTHONIOENCODING": "utf-8",
        "USER": user,
        "USERNAME": user,
        "QT_QPA_PLATFORM": "offscreen",
        "PYTHONPATH": str(ROOT),
        "PATH": os.environ.get("PATH", ""),
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        "LANG": "C",
    }
    import subprocess
    result = subprocess.run(
        [sys.executable, str(probe), str(receipt), _ROUND],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["admin_code"] == 0 and payload["admin_s"] < 3
    assert payload["yield_code"] == 0 and payload["yield_s"] < 3
    states = [item["state"] for item in payload["yielded"]]
    assert states == ["elevated_handoff", "yielded_to_instance"]
    admin = payload["admin"][0]
    assert admin["version"] == "0.7.13"
    assert admin["exe"]
    assert _outcome(
        "exited", 0, [], payload["admin"], version=admin["version"], spawn_pid=admin["pid"], exe=admin["exe"],
    ) == "uncertain"
    successor = admin["pid"] + 1
    assert _outcome(
        "exited", 0,
        [{"pid": successor, "path": admin["exe"]}],
        payload["yielded"] + [_primary(successor, version=admin["version"], exe=admin["exe"])],
        version=admin["version"],
        spawn_pid=admin["pid"],
        exe=admin["exe"],
    ) == "handed_off"


def test_windows_powershell_fixture_is_prepared_for_product_functions(tmp_path):
    """Exercise Windows file locking, reparse points and process paths on Windows."""
    import shutil
    import subprocess
    script = tmp_path / "apply_update.ps1"
    script.write_bytes(WINDOWS_SIDECAR_SCRIPT.replace("\n", "\r\n").encode("utf-8-sig"))
    root = tmp_path / "mouseshare-update-fixture"
    root.mkdir()
    fixture = ROOT / "tests" / "fixtures" / "windows_portable_update" / "Invoke-UpdateSafety.ps1"
    assert fixture.is_file()
    if sys.platform != "win32":
        pytest.skip("Windows PowerShell and native Windows filesystem semantics required")
    exe = shutil.which("pwsh") or shutil.which("powershell")
    evidence = {
        "executed": False,
        "reason": "PowerShell is unavailable",
    }
    if not exe:
        (tmp_path / "fixture-evidence.json").write_text(json.dumps(evidence), encoding="utf-8")
        pytest.skip(evidence["reason"])
    completed = subprocess.run(
        [exe, "-NoProfile", "-NonInteractive", "-File", str(fixture),
         "-ScriptPath", str(script), "-Root", str(root)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "FIXTURE_OK" in completed.stdout


def test_portable_mutation_boundary_and_manifest_proof():
    """Check ordering in the actual PowerShell consumed by the Windows replay."""
    script = WINDOWS_SIDECAR_SCRIPT
    assert script.count("$mutationStarted = $false") == 1
    assert script.count("$mutationStarted = $true") == 2
    section = _sidecar_between("$mutationStarted = $false", "if ($stageRoot)")
    prep, move, copy = section.split("$mutationStarted = $true")
    assert prep.index("$restartBlocked = $true") < prep.index("Test-ReparsePoint $markerPath")
    assert prep.index("Get-ManifestTarget $appDir $prop.Name") < prep.rindex("$restartBlocked = $false")
    assert "New-Item -ItemType Directory -Path $backupDir -ErrorAction Stop" in prep
    assert "Write-OriginalManifest $appDir $backupDir $fileHashes ([ref]$originalManifest)" in prep
    assert "Move-Item" not in prep and "Copy-Item" not in prep
    assert move.index("Move-Item -LiteralPath $dest") < move.index("$moved += $rel")
    assert "Copy-Item" not in move and "New-Item -ItemType Directory -Path $parent" not in move
    assert copy.index("New-Item -ItemType Directory -Path $parent") < copy.index("$copied += $rel")
    assert copy.index("$copied += $rel") < copy.index("Copy-Item -LiteralPath $src")
    assert "if (-not $mutationStarted) {" in copy
    assert script.count("$copied $moved $logPath $originalManifest") == 3
    assert "$raw.Equals($ExpectedManifest, [StringComparison]::Ordinal)" in script
    target = _sidecar_between("function Get-ManifestTarget", "function New-RoundExclusiveDir")
    assert "Test-ReparsePoint $Root" in target
    assert target.index("foreach ($part") < target.index("Test-ReparsePoint $target")
    rounds = _sidecar_between("function New-RoundExclusiveDir", "function Test-SameOrUnder")
    occupied = rounds.split("if (Test-Path -LiteralPath $path) {", 1)[1].split("return $path")[0]
    assert "continue" in occupied and "return $path" not in occupied
    marker = _sidecar_between("function Write-UnrestoredMarker", "function Write-PortableUserNotice")
    assert "($lines.Count - 1)" in marker and "$lines.Insert(1," in marker
    assert "[IO.FileMode]::CreateNew" in marker
    assert "Remove-Item" not in marker and "WriteAllText" not in marker

    manifest = _sidecar_between("function Write-OriginalManifest", "function Restore-BackupItems")
    old, absent = manifest.split("if (Test-Path -LiteralPath $dest) {", 1)[1].split("} else {", 1)
    assert old.index("Get-Sha256Hex $dest") < old.index("('F ' + $hash + ' ' + $posix)")
    assert "('A ' + $posix)" in absent and "Get-OriginalManifestEntries $BackupDir $text" in absent
    restore = _sidecar_between("function Restore-BackupItems", "function Start-MouseShareProcess")
    first, final = restore.split("$linked = $false")
    for check in (first, final):
        assert "if ($actual -ne [string]$entry.Hash)" in check
    cleanup = first.split("if ($entry.Kind -eq 'A') {")[1].split("if (-not (Test-Path -LiteralPath $bak))")[0]
    assert cleanup.lstrip().startswith("if (-not (Test-Path -LiteralPath $dst)) { continue }")
    assert "Remove-PathWithRetry $dst" in cleanup and "Remove-PathInPlace $dst" in cleanup
    residue = final.split("if ($entry.Kind -eq 'A') {")[1].split("continue")[0]
    assert "if (Test-Path -LiteralPath $dst)" in residue and "return 'preserved'" in residue


def test_portable_marker_checks_each_condition_independently(tmp_path, monkeypatch):
    marker = tmp_path / ".mouseshare_update_unrestored"
    target = tmp_path / "core.dll"
    target.write_bytes(b"OLD")
    original = "rollback_incomplete\nF " + file_sha256(target) + " core.dll\nA extra.dll\n"
    marker.write_text(original, encoding="utf-8")
    assert confirm_portable_unrestored(tmp_path) == ""
    target.write_bytes(b"NEW")
    assert confirm_portable_unrestored(tmp_path) == "rollback_incomplete"
    target.write_bytes(b"OLD")
    extra = tmp_path / "extra.dll"
    extra.write_bytes(b"partial")
    assert confirm_portable_unrestored(tmp_path) == "rollback_incomplete"
    extra.unlink()
    assert confirm_portable_unrestored(tmp_path) == ""
    assert marker.read_text(encoding="utf-8") == original
    for data in (
        b"", b"\xff", b"rollback_incom", b"rollback_incomplete\nU\n",
        b"rollback_incomplete\nA missing", b"rollback_incomplete\nN 2\nA missing\n",
        b"rollback_incomplete\nA first\nA FIRST\n", b"rollback_incomplete\nA ../outside\n",
    ):
        marker.write_bytes(data)
        assert confirm_portable_unrestored(tmp_path) == "rollback_incomplete"
        assert marker.read_bytes() == data
    marker.unlink()
    marker.mkdir()
    assert confirm_portable_unrestored(tmp_path) == "rollback_incomplete"
    marker.rmdir()
    target.unlink()
    target.mkdir()
    link = tmp_path / "nested"
    link.symlink_to(target, target_is_directory=True)
    marker.write_text("rollback_incomplete\nA nested/absent.dll\n", encoding="utf-8")
    assert confirm_portable_unrestored(tmp_path) == "rollback_incomplete"
    marker.write_text("rollback_incomplete\nA extra.dll\n", encoding="utf-8")
    lstat = Path.lstat
    for inaccessible in (marker, extra):
        def denied(path):
            if path == inaccessible:
                raise PermissionError
            return lstat(path)

        monkeypatch.setattr(Path, "lstat", denied)
        assert confirm_portable_unrestored(tmp_path) == "rollback_incomplete"


@pytest.mark.parametrize("gate_error", [False, True])
def test_portable_unrestored_stops_before_elevation_or_normal_start(tmp_path, monkeypatch, gate_error):
    from types import SimpleNamespace

    from mouseshare import app as appmod

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected elevation, settings or normal startup")

    checked = []

    def gate(root):
        checked.append(root)
        if gate_error:
            raise OSError("unreadable")
        return "rollback_incomplete"

    alerts = []
    (tmp_path / "MouseShare.exe").write_bytes(b"OLD")
    fake = SimpleNamespace(platform="win32", frozen=True, argv=["MouseShare", "--minimized"],
                           executable=str(tmp_path / "MouseShare.exe"))
    monkeypatch.setattr(sys, "argv", fake.argv)
    monkeypatch.setattr(appmod, "sys", fake)
    monkeypatch.setattr(appmod, "set_language", lambda *_: None)
    monkeypatch.setattr(appmod, "confirm_portable_unrestored", gate)
    monkeypatch.setattr(appmod, "Settings", forbidden)
    monkeypatch.setattr(appmod, "relaunch_as_admin", forbidden)
    monkeypatch.setattr(appmod, "MainWindow", forbidden)
    monkeypatch.setattr(appmod, "QApplication", SimpleNamespace(instance=lambda: object()))
    monkeypatch.setattr(appmod, "QMessageBox", SimpleNamespace(critical=lambda *args: alerts.append(args)))
    assert app_main() == 1
    assert checked == [tmp_path.resolve()]
    assert len(alerts) == 1
    assert ("无法核实程序路径" if gate_error else "恢复标志") in alerts[0][-1]


@pytest.mark.parametrize("encoding,ending", [("utf-8", "\n"), ("utf-8-sig", "\r\n")])
def test_portable_gate_locked_marker_recheck_and_repair(tmp_path, monkeypatch, encoding, ending):
    marker = tmp_path / ".mouseshare_update_unrestored"
    notice = tmp_path / ".mouseshare_update_user_notice"
    nested = tmp_path / "_internal" / "中文 模块" / "core file.dll"
    nested.parent.mkdir(parents=True)
    exe = tmp_path / "MouseShare.exe"
    exe.write_bytes(b"OLD-EXE")
    before = file_sha256(exe)
    notice.write_text("rollback_incomplete\n", encoding="utf-8-sig")
    assert confirm_portable_unrestored(tmp_path) == ""
    marker.mkdir()
    assert confirm_portable_unrestored(tmp_path) == "rollback_incomplete"
    assert marker.is_dir() and notice.is_file()
    marker.rmdir()
    lines = ["rollback_incomplete", "N 3", f"F {before} MouseShare.exe",
             f"F {hashlib.sha256(b'OLD-DLL').hexdigest()} _internal/中文 模块/core file.dll", "A extra.dll", ""]
    data = ending.join(lines).encode(encoding)
    marker.write_bytes(data)
    read = Path.read_text

    def locked(path, *args, **kwargs):
        if path == marker:
            raise PermissionError(13, "simulated sharing violation")
        return read(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", locked)
        assert confirm_portable_unrestored(tmp_path) == "rollback_incomplete"
    assert consume_portable_user_notice(tmp_path) == "rollback_incomplete"
    assert not notice.exists()
    assert confirm_portable_unrestored(tmp_path) == "rollback_incomplete"
    nested.write_bytes(b"OLD-DLL")
    assert confirm_portable_unrestored(tmp_path) == ""
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", locked)
        assert confirm_portable_unrestored(tmp_path) == "rollback_incomplete"
    assert confirm_portable_unrestored(tmp_path) == ""
    assert marker.read_bytes() == data and file_sha256(exe) == before
    marker.write_bytes(ending.join(lines[:4] + [""]).encode(encoding))
    assert confirm_portable_unrestored(tmp_path) == "rollback_incomplete"
    marker.write_bytes(ending.join(lines[:1] + lines[2:]).encode(encoding))
    assert confirm_portable_unrestored(tmp_path) == ""  # legacy, no count


def test_portable_gate_ordinary_and_maintenance_paths(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from mouseshare import app as appmod

    class StopProbe(BaseException):
        pass

    def settings_probe():
        raise StopProbe("settings")

    def init_probe(*args):
        raise StopProbe("maintenance")

    fake = SimpleNamespace(platform="win32", frozen=True, argv=["MouseShare"],
                           executable=str(tmp_path / "MouseShare.exe"))
    monkeypatch.setattr(sys, "argv", fake.argv)
    monkeypatch.setattr(appmod, "sys", fake)
    monkeypatch.setattr(appmod, "set_language", lambda *_: None)
    monkeypatch.setattr(appmod, "Settings", settings_probe)
    monkeypatch.setattr(appmod, "QApplication", init_probe)
    monkeypatch.setattr(appmod, "relaunch_as_admin", lambda **kw: pytest.fail("elevation"))
    monkeypatch.setattr(appmod, "ctypes", SimpleNamespace())
    marker = tmp_path / ".mouseshare_update_unrestored"
    (tmp_path / "MouseShare.exe").write_bytes(b"OLD")
    with pytest.raises(StopProbe, match="settings"):
        app_main()  # including untouched preparation failure
    marker.write_text("rollback_incomplete\nN 1\nA extra.dll\n", encoding="utf-8")
    with pytest.raises(StopProbe, match="settings"):
        app_main()
    marker.write_text("rollback_incomplete\nU\n", encoding="utf-8")
    installer = tmp_path / "unins000.exe"
    installer.write_bytes(b"INSTALLER-SENTINEL")
    with pytest.raises(StopProbe, match="settings"):
        app_main()
    installer.unlink()
    for flags in (["--smoke-test"], ["--demo"], ["--preview-drop"], ["--drop-smoke-test"], ["--paste-to", "."]):
        fake.argv[1:] = flags
        with pytest.raises(StopProbe, match="maintenance"):
            app_main()
    assert marker.read_text(encoding="utf-8") == "rollback_incomplete\nU\n"


def test_startup_tray_and_recovery_share_the_public_checker(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from mouseshare import __version__, app as gui
    from mouseshare.updater import check_for_update

    app = QApplication.instance() or QApplication([])
    settings = Settings(tmp_path)
    window = MainWindow(settings, Identity(tmp_path), demo=True)
    try:
        assert window._update_checker is check_for_update
        assert window.auto_check_updates.isChecked() and not window.auto_check_updates.isHidden()
        assert LATEST_RELEASE_API == "https://api.github.com/repos/413180794/MouseShare/releases/latest"
        assert LATEST_RELEASE_WEB == "https://github.com/413180794/MouseShare/releases/latest"
        assert RELEASES_ATOM_FEED == "https://github.com/413180794/MouseShare/releases.atom"
        calls = []
        timers = {}

        def check(**kwargs):
            calls.append(kwargs["current_version"])
            return UpdateCheckResult(status="up_to_date", current_version=__version__)

        window._update_checker = check
        monkeypatch.setattr(gui, "QTimer", SimpleNamespace(singleShot=timers.__setitem__))
        window._schedule_updates()
        assert timers[8000] == window._schedule_update_cleanup
        timers[4000]()
        assert _wait_until(app, lambda: not window._checking_update)
        assert calls == [__version__]
        window.tray_update_action.trigger()
        assert _wait_until(app, lambda: len(calls) == 2 and not window.update_dialog._busy)
        assert window.update_dialog.isVisible()
        window.update_dialog.hide()
        window._tray_message_target = "update"
        window.latest_update = None
        window._on_tray_message_clicked()
        assert _wait_until(app, lambda: len(calls) == 3 and not window.update_dialog._busy)
        assert window.update_dialog.isVisible()
    finally:
        window.shutdown()
        window.close()
