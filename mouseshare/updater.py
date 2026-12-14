"""GitHub Release update checker, SHA-256 verifier, and sidecar updater.

The Windows sidecar clears this process's DLL search path only while it starts,
then puts the previous path back, including when startup fails. The relaunch
environment is a copy handed to the child. A portable process that is still
running at the end of the health window is a takeover. Exit code 0 inside that
window is not success or failure by itself: only a receipt for the same round,
the same executable path, and the target version counts as a handoff. Anything
unproven keeps the backup, writes a notice, and does not start that build again.
A rollback
deletes that round's backup only after every moved item is back and checked.
Settings stay outside the app directory.

The stable channel does not select a prerelease. A portable install accepts
only its portable archive, and an installer install accepts only its setup
package. Update URLs and every redirect must be HTTPS on GitHub release hosts.
A missing or conflicting SHA-256 digest aborts the update.
"""
from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import hmac
import http.client
import io
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tarfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

from . import __version__
from .i18n import tr

REPO = "413180794/MouseShare"
LATEST_RELEASE_API = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_LIST_API = f"https://api.github.com/repos/{REPO}/releases?per_page=20"
LATEST_RELEASE_WEB = f"https://github.com/{REPO}/releases/latest"
RELEASES_ATOM_FEED = f"https://github.com/{REPO}/releases.atom"
RELEASES_PAGE = f"https://github.com/{REPO}/releases"
CHECKSUM_ASSET = "SHA256SUMS.txt"
# Release pages stay on github.com. Downloaded bytes may move to GitHub's
# release CDNs. User-content hosts are intentionally absent.
_GITHUB_PAGE_HOSTS = frozenset({"github.com", "www.github.com"})
_GITHUB_ASSET_HOSTS = _GITHUB_PAGE_HOSTS | frozenset({
    "api.github.com",
    "codeload.github.com",
    "objects.githubusercontent.com",
    "release-assets.githubusercontent.com",
    "github-releases.githubusercontent.com",
})
_DLL_UNREADABLE = object()

_SEMVER_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
# PowerShell treats ASCII single quote and four Unicode curly/low single quotes as quote delimiters.
_PS_SINGLE_QUOTES = ("'", "\u2018", "\u2019", "\u201a", "\u201b")


class UpdateError(OSError):
    """Raised when update metadata, checksum verification, or staging fails."""


class UpdateCancelled(Exception):
    """Raised when the user cancels an active update download."""


@dataclasses.dataclass(frozen=True)
class ReleaseAsset:
    name: str
    url: str
    size: int = 0
    digest: str = ""  # Optional "sha256:<64-hex>" from GitHub API


@dataclasses.dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    version: str
    title: str
    notes: str
    html_url: str
    published_at: str
    assets: tuple[ReleaseAsset, ...]
    checksums_url: str = ""
    prerelease: bool = False


@dataclasses.dataclass(frozen=True)
class InstallMode:
    platform_name: str
    arch: str
    kind: str  # windows_installer | windows_portable | macos_dmg | linux_portable | linux_deb | source
    app_dir: Path
    executable: Path
    frozen: bool
    windows_identity: tuple[int, int, int, int] | None = None
    linked_entry: bool = False


@dataclasses.dataclass(frozen=True)
class UpdateCheckResult:
    status: str  # update_available | up_to_date | no_release | error
    current_version: str
    release: ReleaseInfo | None = None
    asset: ReleaseAsset | None = None
    install_mode: InstallMode | None = None
    message: str = ""


def normalize_version(value: str) -> str:
    text = str(value or "").strip()
    return text[1:] if text.startswith(("v", "V")) else text


def parse_version(value: str) -> tuple[int, int, int, int, tuple[tuple[int, int | str], ...]]:
    """Parse semantic version string into a strictly comparable tuple."""
    match = _SEMVER_RE.match(str(value or "").strip())
    if not match:
        raise ValueError(f"Invalid version: {value!r}")
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    pre = match.group(4)
    if not pre:
        return (major, minor, patch, 1, ())
    parts: list[tuple[int, int | str]] = []
    for item in pre.split("."):
        if item.isdigit():
            parts.append((0, int(item)))
        else:
            parts.append((1, item.casefold()))
    return (major, minor, patch, 0, tuple(parts))


def is_newer(remote: str, current: str = __version__) -> bool:
    return parse_version(remote) > parse_version(current)


def normalize_arch(machine: str | None = None) -> str:
    raw = (machine or platform.machine() or "").strip().lower()
    if raw in {"amd64", "x86_64", "x64"}:
        return "x64"
    if raw in {"arm64", "aarch64"}:
        return "arm64"
    return raw or "x64"


def detect_install_mode(
    *,
    platform_name: str | None = None,
    machine: str | None = None,
    frozen: bool | None = None,
    executable: Path | str | None = None,
) -> InstallMode:
    plat = platform_name or sys.platform
    arch = normalize_arch(machine)
    is_frozen = getattr(sys, "frozen", False) if frozen is None else bool(frozen)
    path = Path(executable or sys.executable)
    if is_frozen and plat == "win32":
        return _windows_install_mode(path, arch)
    exe = path.resolve()
    app_dir = exe.parent
    if not is_frozen:
        return InstallMode(plat, arch, "source", app_dir, exe, False)
    if plat == "darwin":
        bundle = app_dir
        for parent in [app_dir, *app_dir.parents]:
            if parent.name.endswith(".app"):
                bundle = parent
                break
        return InstallMode(plat, arch, "macos_dmg", bundle, exe, True)
    if plat.startswith("linux"):
        kind = "linux_deb" if str(app_dir).startswith("/opt/mouseshare") else "linux_portable"
        return InstallMode(plat, arch, kind, app_dir, exe, True)
    return InstallMode(plat, arch, "source", app_dir, exe, is_frozen)


def expected_asset_names(version: str, mode: InstallMode) -> list[str]:
    """Return preferred Release asset filenames for the given install mode."""
    ver = normalize_version(version)
    if mode.platform_name == "win32":
        if mode.kind == "windows_installer":
            return [f"MouseShare-{ver}-Windows-{mode.arch}-Setup.exe"]
        if mode.kind == "windows_portable":
            return [f"MouseShare-{ver}-Windows-{mode.arch}-portable.zip"]
        # Source checkouts still list both Windows packages. launch_update does not replace files there.
        setup = f"MouseShare-{ver}-Windows-x64-Setup.exe"
        portable = f"MouseShare-{ver}-Windows-x64-portable.zip"
        return [portable, setup]
    if mode.platform_name == "darwin":
        mac_arch = "arm64" if mode.arch == "arm64" else "x86_64"
        return [f"MouseShare-{ver}-macOS-{mac_arch}.dmg"]
    if mode.platform_name.startswith("linux"):
        deb = f"MouseShare-{ver}-Linux-{mode.arch}.deb"
        tar = f"MouseShare-{ver}-Linux-{mode.arch}.tar.gz"
        return [deb, tar] if mode.kind == "linux_deb" else [tar, deb]
    return []


def select_asset(
    assets: tuple[ReleaseAsset, ...] | list[ReleaseAsset], version: str, mode: InstallMode,
) -> ReleaseAsset | None:
    by_name = {asset.name: asset for asset in assets}
    for candidate in expected_asset_names(version, mode):
        if candidate in by_name:
            return by_name[candidate]
    if mode.platform_name == "win32" and mode.kind in {"windows_installer", "windows_portable"}:
        suffix = "-setup.exe" if mode.kind == "windows_installer" else "-portable.zip"
        token = f"-windows-{mode.arch.lower()}-"
        for asset in assets:
            lower = asset.name.lower()
            if token in lower and lower.endswith(suffix):
                return asset
        return None
    if mode.platform_name == "win32":
        suffix = "-Setup.exe" if mode.kind == "windows_installer" else "-portable.zip"
        for asset in assets:
            if "Windows" in asset.name and asset.name.endswith(suffix):
                return asset
    elif mode.platform_name == "darwin":
        token = "arm64" if mode.arch == "arm64" else "x86_64"
        for asset in assets:
            if "macOS" in asset.name and token in asset.name and asset.name.endswith(".dmg"):
                return asset
    elif mode.platform_name.startswith("linux"):
        suffix = ".deb" if mode.kind == "linux_deb" else ".tar.gz"
        for asset in assets:
            if "Linux" in asset.name and mode.arch in asset.name and asset.name.endswith(suffix):
                return asset
    return None


def parse_sha256sums(text: str) -> dict[str, str]:
    """Parse standard `sha256sum` output (`<hex>  <filename>`) into {name: hex}."""
    result: dict[str, str] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest, name = parts[0].strip().lower(), parts[1].strip()
        if name.startswith("*"):
            name = name[1:]
        if name.startswith("./"):
            name = name[2:]
        if _SHA256_RE.match(digest) and name:
            previous = result.get(name)
            if previous and not hmac.compare_digest(previous, digest):
                raise UpdateError(tr('校验和不一致，已中止更新'))
            result[name] = digest
    return result


def parse_api_digest(digest: str) -> str:
    text = str(digest or "").strip().lower()
    if text.startswith("sha256:"):
        text = text[7:]
    return text if _SHA256_RE.match(text) else ""


def resolve_expected_sha256(asset: ReleaseAsset, sums_text: str = "") -> str:
    """Resolve and cross-check SHA-256 from SHA256SUMS.txt and GitHub asset digest."""
    from_file = parse_sha256sums(sums_text).get(asset.name, "")
    from_api = parse_api_digest(asset.digest)
    if from_file and from_api and not hmac.compare_digest(from_file, from_api):
        raise UpdateError(tr('校验和不一致，已中止更新'))
    expected = from_file or from_api
    if not expected:
        raise UpdateError(tr('该版本缺少 SHA-256 校验信息，已中止更新'))
    return expected


def file_sha256(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def directory_file_hashes(root: Path) -> dict[str, str]:
    """Return {posix_relative_path: sha256_hex} for every file under `root`."""
    hashes: dict[str, str] = {}
    base = root.resolve()
    for item in sorted(base.rglob("*")):
        if item.is_file():
            rel = item.relative_to(base).as_posix()
            hashes[rel] = file_sha256(item)
    return hashes


def _require_github_url(url: str, *, hosts: frozenset[str]) -> str:
    """Accept only HTTPS URLs on a known GitHub release host, with no userinfo or odd port."""
    parsed = urllib.parse.urlsplit(str(url or "").strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or host not in hosts
    ):
        raise UpdateError(tr('更新下载地址不安全，已中止更新'))
    return url


def _require_https(url: str) -> str:
    return _require_github_url(url, hosts=_GITHUB_ASSET_HOSTS)


class _GitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse a redirect hop that leaves HTTPS GitHub release hosts."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _require_github_url(newurl, hosts=_GITHUB_ASSET_HOSTS)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _github_opener():
    return urllib.request.build_opener(_GitHubRedirectHandler)


def _headers(accept: str = "application/vnd.github+json") -> dict[str, str]:
    return {
        "User-Agent": f"MouseShare/{__version__}",
        "Accept": accept,
    }


def _release_from_api_payload(payload: dict, *, allow_prerelease: bool = False) -> ReleaseInfo | None:
    if not isinstance(payload, dict):
        raise UpdateError(tr('无法解析更新信息'))
    if payload.get("draft"):
        return None
    is_pre = bool(payload.get("prerelease"))
    if is_pre and not allow_prerelease:
        return None
    tag = str(payload.get("tag_name") or "").strip()
    if not tag:
        raise UpdateError(tr('无法解析更新版本号'))
    version = normalize_version(tag)
    parse_version(version)
    assets: list[ReleaseAsset] = []
    checksums_url = ""
    for item in payload.get("assets") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("browser_download_url") or "").strip()
        if not name or not url:
            continue
        _require_https(url)
        if name == CHECKSUM_ASSET:
            checksums_url = url
        assets.append(ReleaseAsset(
            name=name,
            url=url,
            size=int(item.get("size") or 0),
            digest=str(item.get("digest") or ""),
        ))
    html_url = str(payload.get("html_url") or RELEASES_PAGE).strip()
    _require_github_url(html_url, hosts=_GITHUB_PAGE_HOSTS)
    return ReleaseInfo(
        tag=tag,
        version=version,
        title=str(payload.get("name") or f"MouseShare {tag}").strip(),
        notes=str(payload.get("body") or "").strip(),
        html_url=html_url,
        published_at=str(payload.get("published_at") or "").strip(),
        assets=tuple(assets),
        checksums_url=checksums_url,
        prerelease=is_pre,
    )


def _select_latest_from_list(items: list) -> ReleaseInfo | None:
    """Pick the newest stable release. Drafts and prereleases are not offered."""
    formal: list[ReleaseInfo] = []
    for item in items:
        try:
            rel = _release_from_api_payload(item, allow_prerelease=False)
        except (UpdateError, ValueError):
            continue
        if rel is None or rel.prerelease:
            continue
        formal.append(rel)
    if not formal:
        return None
    return max(formal, key=lambda r: parse_version(r.version))


def _is_stable_version(version: str) -> bool:
    try:
        return parse_version(normalize_version(version))[3] == 1
    except ValueError:
        return False


def _stable_tag_from_release_url(final_url: str) -> str | None:
    """Return this repo's stable tag from a GitHub release redirect, or None.

    A non-HTTPS URL or a host outside GitHub's release pages raises UpdateError.
    An index page, another repository, or a prerelease tag returns None so the
    caller can keep reading a source it requested itself.
    """
    parsed = urllib.parse.urlsplit(str(final_url or "").strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in (None, 443)
        or host not in _GITHUB_PAGE_HOSTS
    ):
        raise UpdateError(tr('更新下载地址不安全，已中止更新'))
    parts = [part for part in parsed.path.split("/") if part]
    owner, repo = REPO.split("/", 1)
    if len(parts) != 5 or parts[0] != owner or parts[1] != repo or parts[2:4] != ["releases", "tag"]:
        return None
    tag = urllib.parse.unquote(parts[4])
    if not tag or tag in {".", ".."} or any(ch in tag for ch in "/\\?#"):
        return None
    if not _is_stable_version(tag):
        return None
    return tag


def _fetch_release_from_list_api(opener, timeout: float) -> ReleaseInfo | None:
    req = urllib.request.Request(RELEASES_LIST_API, headers=_headers())
    with opener.open(req, timeout=timeout) as resp:
        payload = json.loads(resp.read(2097152).decode("utf-8"))
    if not isinstance(payload, list):
        raise UpdateError(tr('无法解析更新信息'))
    return _select_latest_from_list(payload)


def _build_release_from_tag_and_sums(opener, tag: str, timeout: float) -> ReleaseInfo:
    """Build a release from SHA256SUMS.txt only.

    This path runs when api.github.com is unavailable, so there is no second
    digest to cross-check. A missing file, two different digests for one name,
    or a download that does not match the file still aborts.
    """
    version = normalize_version(tag)
    parse_version(version)
    base_dl = f"https://github.com/{REPO}/releases/download/{urllib.parse.quote(tag, safe='')}"
    sums_url = f"{base_dl}/{CHECKSUM_ASSET}"
    sums_req = urllib.request.Request(sums_url, headers=_headers("text/plain"))
    with opener.open(sums_req, timeout=timeout) as resp:
        sums_text = resp.read(262144).decode("utf-8", errors="replace")
    sums = parse_sha256sums(sums_text)
    assets = tuple(
        ReleaseAsset(name=name, url=f"{base_dl}/{urllib.parse.quote(name, safe='')}", digest=f"sha256:{digest}")
        for name, digest in sums.items()
    )
    return ReleaseInfo(
        tag=tag,
        version=version,
        title=f"MouseShare {tag}",
        notes="",
        html_url=f"https://github.com/{REPO}/releases/tag/{urllib.parse.quote(tag, safe='')}",
        published_at="",
        assets=assets,
        checksums_url=sums_url,
    )


def _fetch_release_via_web_fallback(opener, timeout: float) -> ReleaseInfo | None:
    """Follow /releases/latest, otherwise the newest stable tag in releases.atom.

    Each redirect must stay on HTTPS GitHub hosts. The final tag page must be
    this repository, and a prerelease tag is ignored. Callers try this once.
    """
    req = urllib.request.Request(LATEST_RELEASE_WEB, headers=_headers("text/html"))
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl()
    tag = _stable_tag_from_release_url(final_url)
    if tag:
        return _build_release_from_tag_and_sums(opener, tag, timeout)
    atom_req = urllib.request.Request(RELEASES_ATOM_FEED, headers=_headers("application/atom+xml"))
    atom_re = re.compile(
        r"https://github\.com/" + re.escape(REPO) + r"/releases/tag/([^/?#\"'<>\s]+)"
    )
    with opener.open(atom_req, timeout=timeout) as resp:
        atom_final = resp.geturl()
        atom_text = resp.read(524288).decode("utf-8", errors="replace")
    _require_github_url(atom_final, hosts=_GITHUB_PAGE_HOSTS)
    candidates: list[str] = []
    for raw_tag in atom_re.findall(atom_text):
        found = urllib.parse.unquote(raw_tag)
        if not found or found in {".", ".."} or any(ch in found for ch in "/\\?#"):
            continue
        if not _is_stable_version(found):
            continue
        if found not in candidates:
            candidates.append(found)
    if not candidates:
        return None
    best_tag = max(candidates, key=lambda item: parse_version(normalize_version(item)))
    return _build_release_from_tag_and_sums(opener, best_tag, timeout)


_CHECK_ERRORS = (
    urllib.error.URLError,
    TimeoutError,
    OSError,
    ValueError,
    http.client.HTTPException,
)


def _check_error_message(api_error, fallback_error, *, tried_web: bool):
    """Explain an API failure, a fallback failure, or both, so the check can be retried."""
    api_name = type(api_error).__name__ if api_error is not None else ""
    fallback_name = type(fallback_error).__name__ if fallback_error is not None else ""
    if api_error is not None and fallback_error is not None:
        return tr(
            '检查更新失败：GitHub API（{p0}）与发布页回退（{p1}）均失败，可稍后重试',
            p0=api_name,
            p1=fallback_name,
        )
    if api_error is not None and tried_web:
        return tr(
            '检查更新失败：GitHub API（{p0}）；发布页没有可用的正式版，可稍后重试',
            p0=api_name,
        )
    return tr('检查更新失败：{p0}', p0=api_name or fallback_name or "OSError")


def check_for_update(
    *,
    current_version: str = __version__,
    install_mode: InstallMode | None = None,
    timeout: float = 12.0,
    opener=None,
) -> UpdateCheckResult:
    """Check GitHub Releases for a newer version of MouseShare.

    Queries `/releases/latest` first. A 404 falls back to `/releases` and selects
    the newest stable release, never a draft or prerelease. Rate limits (403/429),
    other API failures, and transport or parse errors, including IncompleteRead and
    BadStatusLine, try the HTTPS release page once. An older remote version is not
    offered. If both the API and the page fail, the result says so and can be retried.
    """
    mode = install_mode or detect_install_mode()
    url_opener = opener or _github_opener()
    release: ReleaseInfo | None = None
    api_error: BaseException | None = None
    fallback_error: BaseException | None = None
    tried_web = False

    def try_web() -> None:
        nonlocal release, fallback_error, tried_web
        if tried_web:
            return
        tried_web = True
        try:
            release = _fetch_release_via_web_fallback(url_opener, timeout)
        except _CHECK_ERRORS as exc:
            fallback_error = exc
            release = None

    try:
        req = urllib.request.Request(LATEST_RELEASE_API, headers=_headers())
        try:
            with url_opener.open(req, timeout=timeout) as resp:
                payload = json.loads(resp.read(1048576).decode("utf-8"))
            release = _release_from_api_payload(payload)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                try:
                    release = _fetch_release_from_list_api(url_opener, timeout)
                except urllib.error.HTTPError as list_exc:
                    if list_exc.code in {403, 429}:
                        api_error = list_exc
                        try_web()
                    elif list_exc.code == 404:
                        release = None
                    else:
                        raise
            elif exc.code in {403, 429}:
                api_error = exc
                try_web()
            else:
                raise
    except _CHECK_ERRORS as exc:
        # api.github.com can reset, time out, or return a non-JSON page while
        # the HTTPS release page is still reachable. TLS stays on. The page
        # fallback runs once, including after a 403/429 fallback already failed.
        if api_error is None:
            api_error = exc
        try_web()
    if release is None and (api_error is not None or fallback_error is not None):
        return UpdateCheckResult(
            status="error",
            current_version=current_version,
            install_mode=mode,
            message=_check_error_message(api_error, fallback_error, tried_web=tried_web),
        )

    if release is None:
        return UpdateCheckResult(
            status="no_release",
            current_version=current_version,
            install_mode=mode,
            message=tr('暂未找到可用的发布版本'),
        )

    asset = select_asset(release.assets, release.version, mode)
    if is_newer(release.version, current_version):
        return UpdateCheckResult(
            status="update_available",
            current_version=current_version,
            release=release,
            asset=asset,
            install_mode=mode,
            message=tr('发现新版本 v{p0}', p0=release.version),
        )
    return UpdateCheckResult(
        status="up_to_date",
        current_version=current_version,
        release=release,
        asset=asset,
        install_mode=mode,
        message=tr('当前已是最新版本（v{p0}）', p0=current_version),
    )


def fetch_checksums(url: str, *, timeout: float = 12.0, opener=None) -> str:
    if not url:
        return ""
    _require_https(url)
    url_opener = opener or _github_opener()
    req = urllib.request.Request(url, headers=_headers("text/plain"))
    with url_opener.open(req, timeout=timeout) as resp:
        return resp.read(262144).decode("utf-8", errors="replace")


def download_and_verify(
    asset: ReleaseAsset,
    dest_dir: Path,
    expected_sha256: str,
    *,
    progress=None,
    cancel_event=None,
    timeout: float = 30.0,
    opener=None,
) -> Path:
    """Download an asset over HTTPS, stream-hash SHA-256, and fail closed on mismatch."""
    _require_https(asset.url)
    expected = expected_sha256.strip().lower()
    if not _SHA256_RE.match(expected):
        raise UpdateError(tr('该版本缺少有效的 SHA-256 校验信息，已中止更新'))
    dest_dir.mkdir(parents=True, exist_ok=True)
    safe_name = Path(asset.name).name
    if not safe_name or safe_name in {".", ".."}:
        raise UpdateError(tr('更新文件名无效'))
    target = dest_dir / safe_name
    part = dest_dir / f"{safe_name}.part"
    url_opener = opener or _github_opener()
    hasher = hashlib.sha256()
    downloaded = 0
    total = asset.size
    try:
        req = urllib.request.Request(asset.url, headers=_headers("application/octet-stream"))
        with url_opener.open(req, timeout=timeout) as resp:
            header_len = resp.headers.get("Content-Length") if resp.headers else None
            if header_len and header_len.isdigit():
                total = int(header_len)
            with part.open("wb") as stream:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise UpdateCancelled()
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    stream.write(chunk)
                    hasher.update(chunk)
                    downloaded += len(chunk)
                    if progress:
                        progress(downloaded, total)
        digest = hasher.hexdigest()
        if not hmac.compare_digest(digest, expected):
            raise UpdateError(tr('下载文件 SHA-256 校验失败，已自动删除'))
        os.replace(part, target)
        return target
    except Exception:
        part.unlink(missing_ok=True)
        raise


def _safe_extract_zip_bytes(zip_bytes: bytes, dest_dir: Path) -> dict[Path, str]:
    """Safely extract in-memory verified ZIP bytes and compute per-file SHA-256 directly from those bytes."""
    root = dest_dir.resolve()
    extracted_hashes: dict[Path, str] = {}
    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as archive:
        for info in archive.infolist():
            member = info.filename.replace("\\", "/")
            if not member or member.startswith("/") or ".." in Path(member).parts:
                raise UpdateError(tr('更新压缩包路径异常，已中止更新'))
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise UpdateError(tr('更新压缩包包含不支持的符号链接，已中止更新'))
            target = (root / member).resolve()
            if root != target and root not in target.parents:
                raise UpdateError(tr('更新压缩包路径异常，已中止更新'))
        for info in archive.infolist():
            member = info.filename.replace("\\", "/")
            target = (root / member).resolve()
            if info.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            data = archive.read(info)
            extracted_hashes[target] = hashlib.sha256(data).hexdigest()
            target.write_bytes(data)
    return extracted_hashes


def _find_portable_payload_root(stage_dir: Path) -> Path:
    if (stage_dir / "MouseShare.exe").is_file():
        return stage_dir
    nested = stage_dir / "MouseShare"
    if (nested / "MouseShare.exe").is_file():
        return nested
    for candidate in stage_dir.iterdir():
        if candidate.is_dir() and (candidate / "MouseShare.exe").is_file():
            return candidate
    raise UpdateError(tr('更新包中未找到 MouseShare.exe，已中止更新'))


def stage_portable_zip(zip_path: Path, stage_dir: Path) -> Path:
    """Extract a Windows portable ZIP and return the folder containing MouseShare.exe."""
    if stage_dir.exists():
        shutil.rmtree(stage_dir, ignore_errors=True)
    stage_dir.mkdir(parents=True, exist_ok=True)
    _safe_extract_zip_bytes(zip_path.read_bytes(), stage_dir)
    return _find_portable_payload_root(stage_dir)


def stage_verified_portable_zip(
    zip_path: Path, stage_dir: Path, expected_sha256: str,
) -> tuple[Path, dict[str, str]]:
    """Verify ZIP SHA-256 in memory, extract from those exact bytes, and bind manifest hashes to them."""
    expected = expected_sha256.strip().lower()
    if not _SHA256_RE.match(expected):
        raise UpdateError(tr('下载文件 SHA-256 二次校验失败，已中止更新'))
    zip_bytes = zip_path.read_bytes()
    actual = hashlib.sha256(zip_bytes).hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise UpdateError(tr('下载文件 SHA-256 二次校验失败，已中止更新'))
    if stage_dir.exists():
        shutil.rmtree(stage_dir, ignore_errors=True)
    stage_dir.mkdir(parents=True, exist_ok=True)
    extracted_hashes = _safe_extract_zip_bytes(zip_bytes, stage_dir)
    payload_root = _find_portable_payload_root(stage_dir).resolve()
    file_hashes: dict[str, str] = {}
    for file_path, digest in sorted(extracted_hashes.items()):
        if payload_root in file_path.parents:
            file_hashes[file_path.relative_to(payload_root).as_posix()] = digest
    return payload_root, file_hashes


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    root = dest_dir.resolve()
    with tarfile.open(tar_path, "r:*") as archive:
        for member in archive.getmembers():
            if member.issym() or member.islnk() or member.name.startswith("/") or ".." in Path(member.name).parts:
                raise UpdateError(tr('更新压缩包路径异常，已中止更新'))
            target = (root / member.name).resolve()
            if root != target and root not in target.parents:
                raise UpdateError(tr('更新压缩包路径异常，已中止更新'))
        archive.extractall(root)


def stage_linux_tarball(tar_path: Path, stage_dir: Path) -> Path:
    if stage_dir.exists():
        shutil.rmtree(stage_dir, ignore_errors=True)
    stage_dir.mkdir(parents=True, exist_ok=True)
    _safe_extract_tar(tar_path, stage_dir)
    if (stage_dir / "MouseShare").is_file():
        return stage_dir
    nested = stage_dir / "MouseShare"
    if (nested / "MouseShare").is_file():
        return nested
    raise UpdateError(tr('更新包中未找到 MouseShare 可执行文件，已中止更新'))


def _ps_quote(value: str | Path) -> str:
    """Escape ASCII and Unicode single-quote delimiters recognized by PowerShell."""
    text = str(value)
    for quote in _PS_SINGLE_QUOTES:
        text = text.replace(quote, quote + quote)
    return "'" + text + "'"


_ROUND_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_HANDOFF_STATES = frozenset({"elevated_handoff", "yielded_to_instance", "primary"})
_BACKUP_MARKER_NAMES = frozenset({".cleanup_ok", ".preserve"})
_PORTABLE_NOTICE_CODES = frozenset({"uncertain", "rollback_incomplete"})


def exe_identity(path: str) -> str:
    """Compare executable paths without treating separators or ASCII case as different."""
    text = str(path or "").strip().replace("/", "\\")
    while text.endswith("\\"):
        text = text[:-1]
    return text.casefold()


def _path_is_linked(path: Path) -> bool:
    try:
        _portable_entry(path)
    except OSError:
        return True
    return False


def _ancestor_is_linked(path: Path) -> bool:
    current = path
    while True:
        if _path_is_linked(current):
            return True
        parent = current.parent
        if parent == current:
            return False
        if not parent.exists():
            current = parent
            continue
        current = parent


def write_update_handoff_receipt(
    receipt_dir: Path,
    *,
    round_id: str,
    state: str,
    version: str,
    exe: str,
    pid: int,
) -> Path:
    """Write one process receipt inside `receipt_dir`. Refuse links and a bad round id.

    The sidecar accepts a handoff only when a later `primary` receipt repeats this
    round, the executable path, and the target version, and that pid is still the
    process at that path.
    """
    if not isinstance(round_id, str) or not _ROUND_ID_RE.match(round_id):
        raise ValueError("round")
    if state not in _HANDOFF_STATES:
        raise ValueError("state")
    if not isinstance(version, str) or not version or len(version) > 64 or any(c in version for c in "\r\n\x00"):
        raise ValueError("version")
    if not isinstance(exe, str) or not exe.strip() or len(exe) > 32768:
        raise ValueError("exe")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise ValueError("pid")
    root = Path(receipt_dir)
    if _ancestor_is_linked(root if root.exists() else root.parent):
        raise ValueError("symlink")
    root.mkdir(parents=True, exist_ok=True)
    if _path_is_linked(root) or not root.is_dir():
        raise ValueError("symlink")
    name = f"{int(pid)}-{state}.json"
    target = root / name
    if _path_is_linked(target):
        raise ValueError("symlink")
    payload = {
        "round_id": round_id,
        "state": state,
        "version": version,
        "exe": exe,
        "pid": int(pid),
    }
    temporary = root / f".{name}.tmp"
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, target)
    return target


def _exact_text(obj: dict, key: str) -> str | None:
    """Return obj[key] only when that exact key holds a str. Lists and bools are not text."""
    if key not in obj:
        return None
    value = obj[key]
    if type(value) is not str:
        return None
    return value


def _receipt_from_obj(obj: object) -> dict | None:
    if type(obj) is not dict:
        return None
    try:
        round_id = _exact_text(obj, "round_id")
        state = _exact_text(obj, "state")
        version = _exact_text(obj, "version")
        exe = _exact_text(obj, "exe")
        pid = obj["pid"] if "pid" in obj else None
    except (TypeError, ValueError, AttributeError):
        return None
    if round_id is None or not _ROUND_ID_RE.match(round_id):
        return None
    if state is None or state not in _HANDOFF_STATES:
        return None
    if version is None or not version or len(version) > 64 or any(c in version for c in "\r\n\x00"):
        return None
    if exe is None or not exe.strip() or len(exe) > 32768:
        return None
    if type(pid) is not int or pid <= 0:
        return None
    return {
        "round_id": round_id,
        "state": state,
        "version": version,
        "exe": exe,
        "pid": pid,
    }


def read_update_handoff_receipts(receipt_dir: Path) -> list[dict]:
    """Read receipt files in one directory. Skip links, subdirectories, and malformed JSON."""
    root = Path(receipt_dir)
    if _path_is_linked(root) or not root.is_dir():
        return []
    found: list[dict] = []
    try:
        children = sorted(root.iterdir(), key=lambda item: item.name)
    except OSError:
        return []
    for path in children:
        if _path_is_linked(path) or not path.is_file() or path.suffix.lower() != ".json":
            continue
        try:
            obj = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        try:
            item = _receipt_from_obj(obj)
        except (TypeError, ValueError):
            continue
        if item is not None:
            found.append(item)
    return found


def _image_file_name(path: str) -> str:
    """File name used to recognize a target whose executable path cannot be read."""
    text = str(path or "").strip().replace("/", "\\")
    while text.endswith("\\"):
        text = text[:-1]
    if "\\" in text:
        text = text.rsplit("\\", 1)[-1]
    return text.casefold()


def _real_pid(value: object) -> int | None:
    """A process id is a positive int. Booleans and numeric strings are not pids."""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _process_table_pid(value: object) -> int | None:
    """A process-table id includes 0 (Idle). Booleans and strings are not pids."""
    if type(value) is not int:
        return None
    if value < 0 or value > 2_147_483_647:
        return None
    return value


def complete_image_process_rows(raw_rows, self_pid: int) -> list[dict] | None:
    """Return rows only when every pid parsed and this process is in the list.

    ``None`` means the query failed or is incomplete. Callers must not roll
    back from ``None``. Pid 0 and pid 4 stay in a complete result. They are
    not this process, and a blank path with their names is not the target.
    """
    self_id = _process_table_pid(self_pid)
    if self_id is None or self_id <= 0 or raw_rows is None:
        return None
    kept: list[dict] = []
    try:
        for row in raw_rows:
            if type(row) is not dict:
                return None
            pid = _process_table_pid(row["pid"] if "pid" in row else None)
            if pid is None:
                return None
            name = row["name"] if "name" in row and row["name"] is not None else ""
            path = row["path"] if "path" in row and row["path"] is not None else ""
            if type(name) is not str or type(path) is not str:
                return None
            kept.append({"pid": pid, "name": name, "path": path})
    except (TypeError, ValueError, AttributeError):
        return None
    if all(item["pid"] != self_id for item in kept):
        return None
    return kept


def _target_presence(process_rows: list[dict] | None, expected_exe: str) -> str:
    """Return yes, no, or unknown for a process at the target executable.

    ``None`` means the process query failed. An empty path is ignored unless
    that row's name is the target file name. Idle, System, and other images
    with no path do not block rollback. A same-name image with no readable
    path stays unknown, because the target itself cannot be excluded.
    """
    if process_rows is None:
        return "unknown"
    want = exe_identity(expected_exe)
    image = _image_file_name(expected_exe)
    if not want or not image:
        return "unknown"
    unreadable_target = False
    for row in process_rows:
        if not isinstance(row, dict):
            return "unknown"
        raw = str(row.get("path") or "")
        if raw.strip():
            if exe_identity(raw) == want:
                return "yes"
            continue
        if str(row.get("name") or "").strip().casefold() == image:
            unreadable_target = True
    return "unknown" if unreadable_target else "no"


def _valid_primary_handoff(
    receipts: list[dict],
    *,
    round_id: str,
    expected_exe: str,
    expected_version: str,
    spawn_pid: int | None,
    process_rows: list[dict] | None,
) -> bool:
    if not isinstance(round_id, str) or not isinstance(expected_version, str):
        return False
    if not round_id or not expected_version or process_rows is None:
        return False
    want = exe_identity(expected_exe)
    if not want:
        return False
    live: dict[int, str] = {}
    for row in process_rows:
        if not isinstance(row, dict):
            continue
        pid = _real_pid(row.get("pid"))
        raw = str(row.get("path") or "")
        if pid is None or not raw.strip():
            continue
        live[pid] = exe_identity(raw)
    spawn = _real_pid(spawn_pid)
    for item in receipts:
        if not isinstance(item, dict) or item.get("state") != "primary":
            continue
        if item.get("round_id") != round_id:
            continue
        if item.get("version") != expected_version:
            continue
        if exe_identity(str(item.get("exe") or "")) != want:
            continue
        pid = _real_pid(item.get("pid"))
        if pid is None:
            continue
        if spawn is not None and pid == spawn:
            continue
        if live.get(pid) != want:
            continue
        return True
    return False


def resolve_portable_outcome(
    *,
    spawn_state: str,
    exit_code: int | None,
    spawn_pid: int | None,
    round_id: str,
    expected_exe: str,
    expected_version: str,
    receipts: list[dict],
    process_rows: list[dict] | None,
) -> str:
    """Classify a portable relaunch as alive, handed_off, failed, or uncertain.

    `process_rows is None` means the image-path query failed. An empty list means
    the query succeeded and saw no processes. Exit code 0 is neither takeover nor
    failure. `handed_off` requires a live primary receipt for this round, the same
    path, and the exact target version. `failed` requires a non-zero exit, or a
    process that never started, and a query that shows the target path is not
    running. Unrelated rows with an empty path do not prevent that result. A
    same-name row with an empty path stays `uncertain`.
    """
    if spawn_state == "alive":
        return "alive"
    if spawn_state == "unknown":
        return "uncertain"
    if _valid_primary_handoff(
        receipts,
        round_id=round_id,
        expected_exe=expected_exe,
        expected_version=expected_version,
        spawn_pid=spawn_pid,
        process_rows=process_rows,
    ):
        return "handed_off"
    if _target_presence(process_rows, expected_exe) != "no":
        return "uncertain"
    if spawn_state == "absent":
        return "failed"
    if spawn_state != "exited":
        return "uncertain"
    if exit_code is None or isinstance(exit_code, bool) or int(exit_code) == 0:
        return "uncertain"
    return "failed"


def portable_uncertain_followup(presence: str) -> str:
    """Return ``notice`` after an uncertain portable outcome.

    The backup stays. The unconfirmed build is not started, and elevation is
    not requested again. This includes exit code 0 with no valid handoff, even
    when ``presence`` is ``no`` and no target process is running. A confirmed
    crash still rolls back through ``failed``, and a live handoff stays in place.
    """
    if not isinstance(presence, str):
        return "notice"
    return "notice"


# Fixed recovery text. It names no path, user, or exception, so the notice file
# can be read without starting the mixed folder.
_ROLLBACK_INCOMPLETE_ZH = (
    "回滚没有全部完成，残留备份可能不完整。请不要启动混合目录，也不要删除仍在的备份。"
    "请将已核验的完整旧版包解压到新的空目录，只从新目录启动。"
)
_ROLLBACK_INCOMPLETE_EN = (
    "Rollback did not fully finish. The remaining backup may be incomplete. Do not start a "
    "mixed folder and do not delete a backup that is still present. Extract a verified "
    "complete old package into a new empty folder and start only from there."
)
_ROLLBACK_INCOMPLETE_LINES = (
    "rollback_incomplete",
    _ROLLBACK_INCOMPLETE_ZH,
    _ROLLBACK_INCOMPLETE_EN,
)


def consume_portable_user_notice(directory: Path) -> str:
    """Return and remove a one-shot notice left beside a running portable app.

    A single known code is accepted. ``rollback_incomplete`` may also be the
    fixed recovery text. Any other body, including one that contains a path,
    is left in place.
    """
    try:
        _portable_entry(Path(directory))
        root = _physical_app_dir(Path(directory))
        _require_write_root(root)
        path = root / ".mouseshare_update_user_notice"
        info = _portable_entry(path)
        if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return ""
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError, RuntimeError):
        return ""
    lines = tuple(line.strip() for line in text.splitlines() if line.strip())
    if len(lines) == 1 and lines[0] in _PORTABLE_NOTICE_CODES:
        code = lines[0]
    elif lines == _ROLLBACK_INCOMPLETE_LINES:
        code = "rollback_incomplete"
    else:
        return ""
    try:
        if not _unchanged_file(path, info):
            return ""
        path.unlink()
    except OSError:
        return ""
    return code


_MANIFEST_FILE_RE = re.compile(r"^F ([0-9a-f]{64}) (\S(?:.*\S)?)$")
_MANIFEST_ABSENT_RE = re.compile(r"^A (\S(?:.*\S)?)$")
_UNRESTORED_MARKER = ".mouseshare_update_unrestored"


def _safe_relative_parts(relative: str) -> tuple[str, ...] | None:
    """Return portable relative parts, or None for an absolute, drive, or parent path."""
    if not isinstance(relative, str) or not relative or relative.startswith(("/", "\\")) or ":" in relative:
        return None
    parts = tuple(re.split(r"[/\\]", relative))
    if not parts:
        return None
    for part in parts:
        if not part or part in {".", ".."} or ".." in part:
            return None
    return parts


def _portable_entry(path: Path) -> os.stat_result | None:
    """Only a missing path counts as absent. Never follow a junction or link."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode) or (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        raise OSError("Linked portable path")
    return info


def windows_path_warning() -> str:
    return tr(
        '无法核实程序路径或安装方式。可能原因包括程序有多个硬链接、文件身份无法确认、程序或目录是云占位项。\n'
        '请退出 MouseShare，保留旧目录、配置、恢复标志和备份，勿删除或覆盖。\n'
        '便携版请从可信来源取得同架构的完整便携 ZIP，核对 SHA-256。在本地非同步位置建一个新的空目录，完整解压后只从那里运行 MouseShare.exe。\n'
        '安装版请联系管理员，核实安装位置和同架构的官方 Setup 安装包。\n'
        '不确定安装方式时，请先联系提供方确认，暂勿安装或解压。'
    )


def _unchanged_file(path: Path, before: os.stat_result) -> bool:
    after = _portable_entry(path)
    return bool(after and before.st_ino and os.path.samestat(before, after)
                and after.st_nlink == 1 and before.st_size == after.st_size
                and before.st_mtime_ns == after.st_mtime_ns)


def _directory_alias(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or getattr(info, "st_reparse_tag", 0) == 0xA0000003  # junction


def _physical_app_dir(directory: Path) -> Path:
    """Read through a known name surrogate only after checking the physical directory."""
    entry = directory.lstat()
    if _directory_alias(entry):
        before = directory.stat()
    else:
        before = _portable_entry(directory)
    root = directory.resolve(strict=True)
    after = _portable_entry(root)
    if (before is None or after is None or not stat.S_ISDIR(after.st_mode)
            or not after.st_ino or not os.path.samestat(before, after)):
        raise OSError("Unverified application directory")
    return root


def _require_write_root(root: Path) -> None:
    # A residual reparse attribute may be harmless for a verified read.
    # Do not write through it or delete even a one-shot notice there.
    try:
        for directory in (*reversed(root.parents), root):
            info = _portable_entry(directory)
            if info is None or not stat.S_ISDIR(info.st_mode):
                raise OSError("Invalid write directory")
    except OSError as exc:
        raise UpdateError(windows_path_warning()) from exc


def _windows_kind(root: Path) -> str:
    for name in ("unins000.exe", "unins000.dat"):
        info = _portable_entry(root / name)
        if info is not None:
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise OSError("Invalid uninstaller")
            return "windows_installer"
    return "windows_portable"


def _windows_install_mode(path: Path, arch: str) -> InstallMode:
    """Resolve the *file* too. An exe link's container cannot establish install identity."""
    try:
        root = _physical_app_dir(path.parent)
        source = path.lstat()
        linked = stat.S_ISLNK(source.st_mode)
        if not linked and getattr(source, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise OSError("Unknown executable reparse point")
        exe = path.resolve(strict=True)
        if linked:
            root = _physical_app_dir(exe.parent)
        info = _portable_entry(exe)
        if (root != exe.parent or info is None or not stat.S_ISREG(info.st_mode)
                or not info.st_ino or info.st_nlink != 1 or not os.path.samestat(path.stat(), info)
                or (not linked and not os.path.samestat(source, info))):
            raise OSError("Unverified executable")
        directory = root.stat()
        identity = (directory.st_dev, directory.st_ino, info.st_dev, info.st_ino)
        alias = linked or _directory_alias(path.parent.lstat())
        return InstallMode("win32", arch, _windows_kind(root), root, exe, True, identity, alias)
    except (OSError, ValueError, RuntimeError) as exc:
        raise UpdateError(windows_path_warning()) from exc


def verify_windows_location(mode: InstallMode) -> None:
    """Do not reuse a directory or executable replaced since startup."""
    current = _windows_install_mode(mode.executable, mode.arch)
    if (current.app_dir != mode.app_dir or current.executable != mode.executable
            or current.kind != mode.kind
            or (mode.windows_identity is not None and current.windows_identity != mode.windows_identity)):
        raise UpdateError(windows_path_warning())


def check_update_target(mode: InstallMode) -> None:
    """A verified repair permits startup, never overwriting the recovery evidence."""
    if not mode.frozen or mode.platform_name != "win32":
        return
    verify_windows_location(mode)
    if mode.kind != "windows_portable":
        return
    try:
        has_marker = _portable_entry(mode.app_dir / _UNRESTORED_MARKER) is not None
    except OSError:
        has_marker = True
    if has_marker:
        raise UpdateError(tr('此目录有恢复标志或无法检查标志，不能原地更新。请保留原目录和备份，将已核验的完整便携包解压到新的空目录，从那里启动。'))
    if mode.linked_entry:
        raise UpdateError(tr('程序目录或可执行文件是链接。请直接从实际程序目录运行 MouseShare.exe 后再更新。'))
    _require_write_root(mode.app_dir)


def confirm_portable_unrestored(directory: Path) -> str:
    """Only absence and a verified repair allow normal portable startup.

    Leave the evidence intact, including unreadable or malformed markers.
    Installed builds use the same uninstaller names as detect_install_mode.
    """
    try:
        root = _physical_app_dir(Path(directory))
        if _windows_kind(root) == "windows_installer":
            return ""
    except (OSError, ValueError, RuntimeError):
        return "unverified_path"
    marker = root / _UNRESTORED_MARKER
    try:
        info = _portable_entry(marker)
        if info is None:
            return ""
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return "rollback_incomplete"
        text = marker.read_text(encoding="utf-8-sig")
        if not _unchanged_file(marker, info):
            return "rollback_incomplete"
    except (OSError, UnicodeError, ValueError):
        return "rollback_incomplete"
    # Writers always terminate the last record. New markers also carry a
    # count ahead of the records so a truncated prefix ending in LF fails.
    if not text.endswith("\n"):
        return "rollback_incomplete"
    lines = text.splitlines()
    if len(lines) < 2 or lines[0] != "rollback_incomplete":
        return "rollback_incomplete"
    body = lines[1:]
    if body[0].startswith("N "):
        if body[0] != f"N {len(body) - 1}":
            return "rollback_incomplete"
        body = body[1:]
    if not body:
        return "rollback_incomplete"
    parsed: list[tuple[str, str, str]] = []
    for line in body:
        file_match = _MANIFEST_FILE_RE.fullmatch(line)
        absent_match = _MANIFEST_ABSENT_RE.fullmatch(line)
        if file_match:
            parsed.append(("F", file_match.group(1), file_match.group(2)))
        elif absent_match:
            parsed.append(("A", "", absent_match.group(1)))
        else:
            return "rollback_incomplete"
    seen: set[tuple[str, ...]] = set()
    for kind, digest, relative in parsed:
        parts = _safe_relative_parts(relative)
        if parts is None or any(part.endswith((" ", ".")) or "\x00" in part for part in parts):
            return "rollback_incomplete"
        key = tuple(part.casefold() for part in parts)
        if key in seen:
            return "rollback_incomplete"
        seen.add(key)
        if key[0].startswith(".mouseshare_update_"):
            return "rollback_incomplete"
        target = root
        try:
            for index, part in enumerate(parts):
                target = target / part
                info = _portable_entry(target)
                if info is None:
                    break
                if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
                    return "rollback_incomplete"
            if kind == "A":
                if info is not None:
                    return "rollback_incomplete"
                continue
            if info is None or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return "rollback_incomplete"
            actual = file_sha256(target)
            if not _unchanged_file(target, info):
                return "rollback_incomplete"
        except (OSError, ValueError):
            return "rollback_incomplete"
        if actual != digest:
            return "rollback_incomplete"
    return ""


def _tree_has_symlink(entry: Path) -> bool:
    if _path_is_linked(entry):
        return True
    try:
        children = entry.rglob("*")
    except OSError:
        return True
    for path in children:
        if _path_is_linked(path):
            return True
    return False


def _within_directory(entry: Path, root: Path) -> bool:
    try:
        if _path_is_linked(entry) or _path_is_linked(root):
            return False
        resolved = entry.resolve()
        root_resolved = root.resolve()
    except OSError:
        return False
    return resolved == root_resolved or root_resolved in resolved.parents


def backup_dir_removable(entry: Path, root: Path) -> bool:
    """True when cleanup may remove this round's backup or stale directory.

    A directory that still holds files is the only old copy unless this round
    wrote `.cleanup_ok` after a confirmed takeover. `.preserve` always stays.
    Symlinks are left alone so cleanup cannot follow them outside `root`.
    """
    if not entry.is_dir() or _path_is_linked(entry) or not _within_directory(entry, root):
        return False
    if _tree_has_symlink(entry):
        return False
    preserve = entry / ".preserve"
    if preserve.is_file() and not _path_is_linked(preserve):
        return False
    cleanup_ok = entry / ".cleanup_ok"
    if cleanup_ok.is_file() and not _path_is_linked(cleanup_ok):
        return True
    try:
        paths = list(entry.rglob("*"))
    except OSError:
        return False
    for path in paths:
        if path.is_file() and path.name not in _BACKUP_MARKER_NAMES:
            return False
    return True


# Static PowerShell sidecar script: ZERO string interpolation of paths or user values.
# All parameters arrive via UTF-8 JSON file verified against immutable CLI -ParamsSha256.
# Early-exit paths always relaunch -FallbackExe after -ParentPid exits. A portable
# process that is still running is a takeover. Exit code 0 is not. A handoff counts
# only for the same round, the same executable path, the exact target version, and a
# live process at that path. Blank paths of other images do not block rollback.
# Any uncertain result keeps the backup and writes a notice, including exit code 0
# with no valid handoff even when no target process is running. That result does
# not start the unconfirmed build or request elevation again. A failed or incomplete
# process query, including a dropped row or a result that misses this PowerShell
# process, is not a reason to roll back. Idle and System stay in a complete query
# and do not count as the target. Before an old file is moved, the sidecar writes
# a relative-path SHA-256 manifest, including nested files. restored means every
# recorded file matches those bytes, every new manifest path is absent, and the
# backup has no link and no extra payload. A same-length change is not a match.
# Restore deletes a destination only after that backup source is present and is
# not a link. A second entry does not delete the only remaining copy. Stage
# cleanup cannot start another restore. The backup directory is private to this
# round and is not reused. Only manifest files are replaced, so an unlisted user
# file or an empty directory stays. An incomplete rollback keeps the remaining
# material and `.preserve`, writes a fixed notice, and writes a durable marker
# for this directory only. The notice says the leftover backup may be incomplete
# and to restore from a verified complete old package. It has no path and no
# private data. If the marker or the notice cannot be written, the status file
# remains the visible fallback and the mixed folder is not started. A later
# manual start checks that marker before elevation. Files that all match still
# start the previous program, including when only the empty backup directory
# cannot be removed.
WINDOWS_SIDECAR_SCRIPT = """param(
  [Parameter(Mandatory=$true)][string]$ParamsFile,
  [Parameter(Mandatory=$true)][string]$ParamsSha256,
  [Parameter(Mandatory=$true)][string]$ExpectedSha256,
  [Parameter(Mandatory=$true)][string]$FallbackExe,
  [Parameter(Mandatory=$true)][int]$ParentPid
)
$ErrorActionPreference = 'Stop'

# --- FUNCTION LIBRARY START ---
function Get-Sha256Hex([string]$FilePath) {
  return (Get-FileHash -LiteralPath $FilePath -Algorithm SHA256).Hash.ToLowerInvariant()
}

function Write-UpdateLog([string]$LogPath, [string]$Message) {
  if (-not $LogPath) { return }
  try {
    $stamp = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
    Add-Content -LiteralPath $LogPath -Value ($stamp + ' ' + $Message) -Encoding UTF8
  } catch {}
}

function Wait-ParentExit([int]$PidToWait) {
  for ($i = 0; $i -lt 120; $i++) {
    if (-not (Get-Process -Id $PidToWait -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Milliseconds 250
  }
  Start-Sleep -Milliseconds 300
}

function Test-SafeLeaf([string]$Name) {
  if ([string]::IsNullOrWhiteSpace($Name)) { return $false }
  if ($Name -eq '.' -or $Name -eq '..') { return $false }
  $slash = [string]([char]92)
  if ($Name.Contains($slash) -or $Name.Contains('/') -or $Name.Contains('..')) { return $false }
  return $true
}

function Test-SafeRelativePath([string]$Relative) {
  if ([string]::IsNullOrWhiteSpace($Relative)) { return $false }
  if ($Relative.Contains(':')) { return $false }
  $slash = [string]([char]92)
  if ($Relative.StartsWith($slash) -or $Relative.StartsWith('/')) { return $false }
  $parts = $Relative.Split(@([char]92, [char]47), [StringSplitOptions]::None)
  if ($parts.Length -lt 1) { return $false }
  foreach ($part in $parts) {
    if (-not (Test-SafeLeaf $part)) { return $false }
  }
  return $true
}

function Test-ManifestLine([string]$Line) {
  if ([string]::IsNullOrWhiteSpace($Line)) { return $false }
  $text = $Line.Trim()
  if ($text.StartsWith('F ')) {
    $rest = $text.Substring(2)
    $space = $rest.IndexOf(' ')
    if ($space -ne 64) { return $false }
    $hash = $rest.Substring(0, 64)
    $rel = $rest.Substring(65)
    if ($hash -notmatch '^[0-9a-f]{64}$') { return $false }
    return Test-SafeRelativePath $rel
  }
  if ($text.StartsWith('A ')) {
    return Test-SafeRelativePath $text.Substring(2).Trim()
  }
  return $false
}

function Get-ManifestTarget([string]$Root, [string]$Relative) {
  if (-not (Test-SafeRelativePath $Relative)) { return '' }
  if (Test-ReparsePoint $Root) { return '' }
  $target = $Root
  foreach ($part in $Relative.Split(@([char]92, [char]47), [StringSplitOptions]::None)) {
    try { $target = Join-Path $target $part } catch { return '' }
    if (-not (Test-SameOrUnder $Root $target) -or (Test-ReparsePoint $target)) { return '' }
  }
  return $target
}

function New-RoundExclusiveDir([string]$AppDir, [string]$Prefix, [int]$ParentPid, [string]$RoundId) {
  if ([string]::IsNullOrWhiteSpace($AppDir) -or [string]::IsNullOrWhiteSpace($Prefix)) { return '' }
  $suffix = ''
  if ($RoundId -match '^[0-9a-fA-F]{32}$') { $suffix = '_' + $RoundId.ToLowerInvariant() }
  else { $suffix = '_' + ([guid]::NewGuid().ToString('N')) }
  for ($attempt = 0; $attempt -lt 5; $attempt++) {
    $leaf = $Prefix + [string]$ParentPid + $suffix
    if (-not (Test-SafeLeaf $leaf)) {
      $suffix = '_' + ([guid]::NewGuid().ToString('N'))
      continue
    }
    $path = Join-Path $AppDir $leaf
    if (-not (Test-SameOrUnder $AppDir $path)) {
      $suffix = '_' + ([guid]::NewGuid().ToString('N'))
      continue
    }
    if (Test-Path -LiteralPath $path) {
      $suffix = '_' + ([guid]::NewGuid().ToString('N'))
      continue
    }
    return $path
  }
  return ''
}

function Test-SameOrUnder([string]$Root, [string]$Candidate) {
  if ([string]::IsNullOrWhiteSpace($Root) -or [string]::IsNullOrWhiteSpace($Candidate)) { return $false }
  try {
    $rootFull = [IO.Path]::GetFullPath($Root)
    $full = [IO.Path]::GetFullPath($Candidate)
  } catch { return $false }
  if ($full.Equals($rootFull, [StringComparison]::OrdinalIgnoreCase)) { return $true }
  $prefix = $rootFull.TrimEnd(([char]92), [char]47) + [IO.Path]::DirectorySeparatorChar
  return $full.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase)
}

function Test-ReparsePoint([string]$Path) {
  if ([string]::IsNullOrWhiteSpace($Path)) { return $true }
  try {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction Stop
  } catch [System.Management.Automation.ItemNotFoundException] {
    return $false
  } catch { return $true }
  return [bool](($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0)
}

function Test-BackupPayloadRemains([string]$BackupDir) {
  if (-not (Test-Path -LiteralPath $BackupDir)) { return $false }
  $pending = New-Object System.Collections.Generic.Queue[string]
  $pending.Enqueue($BackupDir)
  while ($pending.Count -gt 0) {
    $current = $pending.Dequeue()
    foreach ($child in @(Get-ChildItem -LiteralPath $current -Force)) {
      if ($child.Name -eq '.cleanup_ok' -or $child.Name -eq '.preserve' -or $child.Name -eq '.original-manifest') { continue }
      if (Test-ReparsePoint $child.FullName) { return $true }
      if ($child.PSIsContainer) { $pending.Enqueue([string]$child.FullName) }
      else { return $true }
    }
  }
  return $false
}

function Test-TreeHasReparse([string]$Root) {
  if ([string]::IsNullOrWhiteSpace($Root) -or -not (Test-Path -LiteralPath $Root)) { return $false }
  $pending = New-Object System.Collections.Generic.Queue[string]
  $pending.Enqueue($Root)
  while ($pending.Count -gt 0) {
    $current = $pending.Dequeue()
    if (Test-ReparsePoint $current) { return $true }
    try { $item = Get-Item -LiteralPath $current -Force -ErrorAction Stop } catch { return $true }
    if (-not $item.PSIsContainer) { continue }
    foreach ($child in @(Get-ChildItem -LiteralPath $current -Force)) {
      $pending.Enqueue([string]$child.FullName)
    }
  }
  return $false
}

function Set-BackupMarker([string]$BackupDir, [string]$AppDir, [string]$MarkerName) {
  if ($MarkerName -ne '.cleanup_ok' -and $MarkerName -ne '.preserve') { return $false }
  if ([string]::IsNullOrWhiteSpace($BackupDir) -or -not (Test-Path -LiteralPath $BackupDir)) { return $false }
  if (Test-ReparsePoint $BackupDir) { return $false }
  if (-not (Test-SameOrUnder $AppDir $BackupDir)) { return $false }
  $path = Join-Path $BackupDir $MarkerName
  if (-not (Test-SameOrUnder $BackupDir $path)) { return $false }
  if ((Test-Path -LiteralPath $path) -and (Test-ReparsePoint $path)) { return $false }
  try {
    New-Item -ItemType File -Path $path -Force -ErrorAction Stop | Out-Null
    return $true
  } catch {
    return $false
  }
}

function Remove-PathInPlace([string]$Target) {
  if (-not (Test-Path -LiteralPath $Target)) { return $true }
  if (Test-ReparsePoint $Target) { return $false }
  for ($attempt = 0; $attempt -lt 10; $attempt++) {
    try {
      Remove-Item -LiteralPath $Target -Recurse -Force -ErrorAction Stop
      if (-not (Test-Path -LiteralPath $Target)) { return $true }
    } catch {
      Start-Sleep -Milliseconds 200
    }
  }
  return -not (Test-Path -LiteralPath $Target)
}

function Remove-PathWithRetry([string]$Target, [string]$StaleDir, [string]$LeafName) {
  if (-not (Test-Path -LiteralPath $Target)) { return $true }
  if (Test-ReparsePoint $Target) { return $false }
  for ($attempt = 0; $attempt -lt 10; $attempt++) {
    try {
      Remove-Item -LiteralPath $Target -Recurse -Force -ErrorAction Stop
      if (-not (Test-Path -LiteralPath $Target)) { return $true }
    } catch {
      Start-Sleep -Milliseconds 200
    }
  }
  if (-not (Test-Path -LiteralPath $Target)) { return $true }
  if (-not (Test-SafeLeaf $LeafName)) { return $false }
  $dest = Join-Path $StaleDir $LeafName
  if (-not (Test-SameOrUnder $StaleDir $dest)) { return $false }
  if ((Test-Path -LiteralPath $StaleDir) -and (Test-ReparsePoint $StaleDir)) { return $false }
  if (Test-Path -LiteralPath $dest) { return $false }
  try {
    New-Item -ItemType Directory -Path $StaleDir -Force -ErrorAction Stop | Out-Null
    if (Test-ReparsePoint $StaleDir) { return $false }
    Move-Item -LiteralPath $Target -Destination $dest -ErrorAction Stop
  } catch {
    return $false
  }
  return -not (Test-Path -LiteralPath $Target)
}

function Get-OriginalManifestEntries([string]$BackupDir, [string]$ExpectedManifest) {
  if (Test-ReparsePoint $BackupDir) { return $null }
  $path = Join-Path $BackupDir '.original-manifest'
  if (-not (Test-Path -LiteralPath $path) -or (Test-ReparsePoint $path)) { return $null }
  try { $raw = [IO.File]::ReadAllText($path) } catch { return $null }
  if ($ExpectedManifest -and -not $raw.Equals($ExpectedManifest, [StringComparison]::Ordinal)) { return $null }
  if ($raw.Length -gt 0 -and [int][char]$raw[0] -eq 65279) { $raw = $raw.Substring(1) }
  $rows = New-Object System.Collections.Generic.List[object]
  $saw = $false
  foreach ($line in ($raw -split "`r`n|`n|`r")) {
    if ([string]::IsNullOrWhiteSpace($line)) { continue }
    $saw = $true
    if (-not (Test-ManifestLine $line)) { return $null }
    $text = $line.Trim()
    if ($text.StartsWith('F ')) {
      $rest = $text.Substring(2)
      $hash = $rest.Substring(0, 64)
      $rel = $rest.Substring(65)
      $rows.Add([pscustomobject]@{ Kind = 'F'; Hash = $hash; Rel = $rel }) | Out-Null
    } else {
      $rows.Add([pscustomobject]@{ Kind = 'A'; Hash = ''; Rel = $text.Substring(2).Trim() }) | Out-Null
    }
  }
  if (-not $saw) { return $null }
  return ,$rows.ToArray()
}

function Write-OriginalManifest([string]$AppDir, [string]$BackupDir, $FileHashes, [ref]$Snapshot) {
  if ([string]::IsNullOrWhiteSpace($BackupDir) -or (Test-ReparsePoint $BackupDir)) { return $false }
  if ($null -eq $FileHashes) { return $false }
  $lines = New-Object System.Collections.Generic.List[string]
  foreach ($prop in @($FileHashes.PSObject.Properties)) {
    $posix = [string]$prop.Name
    if (-not (Test-SafeRelativePath $posix)) { return $false }
    $dest = Get-ManifestTarget $AppDir $posix
    if (-not $dest) { return $false }
    if ((Test-Path -LiteralPath $dest) -and (Test-ReparsePoint $dest)) { return $false }
    if (Test-Path -LiteralPath $dest) {
      $item = $null
      try { $item = Get-Item -LiteralPath $dest -Force -ErrorAction Stop } catch { return $false }
      if ($item.PSIsContainer) { return $false }
      $hash = ''
      try { $hash = Get-Sha256Hex $dest } catch { return $false }
      if ($hash -notmatch '^[0-9a-f]{64}$') { return $false }
      $lines.Add(('F ' + $hash + ' ' + $posix)) | Out-Null
    } else {
      $lines.Add(('A ' + $posix)) | Out-Null
    }
  }
  if ($lines.Count -lt 1) { return $false }
  $manifest = Join-Path $BackupDir '.original-manifest'
  if (-not (Test-SameOrUnder $BackupDir $manifest)) { return $false }
  if ((Test-Path -LiteralPath $manifest) -and (Test-ReparsePoint $manifest)) { return $false }
  try {
    $utf8 = New-Object System.Text.UTF8Encoding $false
    $text = (($lines.ToArray()) -join "`n") + "`n"
    [IO.File]::WriteAllText($manifest, $text, $utf8)
  } catch { return $false }
  $read = Get-OriginalManifestEntries $BackupDir $text
  if ($null -eq $read) { return $false }
  $count = 0
  foreach ($row in (ConvertTo-ItemList $read)) { if ($null -ne $row) { $count += 1 } }
  if ($count -ne $lines.Count) { return $false }
  if ($null -ne $Snapshot) { $Snapshot.Value = $text }
  return $true
}

function Restore-BackupItems([string]$AppDir, [string]$BackupDir, [string]$StaleDir, [string[]]$Copied, [string[]]$Moved, [string]$LogPath, [string]$ExpectedManifest) {
  $preserve = $false
  try {
    if (-not (Test-SameOrUnder $AppDir $BackupDir)) { return 'preserved' }
    if (Test-ReparsePoint $BackupDir) {
      Write-UpdateLog $LogPath ('Rollback refused a linked backup: ' + $BackupDir)
      return 'preserved'
    }
    $entries = Get-OriginalManifestEntries $BackupDir $ExpectedManifest
    if ($null -eq $entries) {
      Write-UpdateLog $LogPath 'Rollback cannot verify the original file manifest'
      Set-BackupMarker $BackupDir $AppDir '.preserve' | Out-Null
      return 'preserved'
    }
    $staleOk = (Test-SameOrUnder $AppDir $StaleDir) -and -not ((Test-Path -LiteralPath $StaleDir) -and (Test-ReparsePoint $StaleDir))
    foreach ($entry in (ConvertTo-ItemList $entries)) {
      if ($null -eq $entry) { continue }
      $rel = [string]$entry.Rel
      if (-not (Test-SafeRelativePath $rel)) { $preserve = $true; continue }
      $dst = Get-ManifestTarget $AppDir $rel
      $bak = Get-ManifestTarget $BackupDir $rel
      if (-not $dst -or -not $bak) { $preserve = $true; continue }
      if (Test-Path -LiteralPath $dst -PathType Container) { $preserve = $true; continue }
      if ((Test-Path -LiteralPath $bak) -and (Test-ReparsePoint $bak)) {
        Write-UpdateLog $LogPath ('Rollback refused a linked path: ' + $rel)
        $preserve = $true
        continue
      }
      if ((Test-Path -LiteralPath $dst) -and (Test-ReparsePoint $dst)) {
        Write-UpdateLog $LogPath ('Rollback refused a linked path: ' + $rel)
        $preserve = $true
        continue
      }
      if ($entry.Kind -eq 'A') {
        if (-not (Test-Path -LiteralPath $dst)) { continue }
        $leaf = Split-Path -Leaf $rel
        $removed = $false
        if ($staleOk -and (Test-SafeLeaf $leaf)) {
          $removed = Remove-PathWithRetry $dst $StaleDir $leaf
        } else {
          $removed = Remove-PathInPlace $dst
        }
        if (-not $removed -or (Test-Path -LiteralPath $dst)) {
          Write-UpdateLog $LogPath ('Rollback could not remove a new file: ' + $rel)
          $preserve = $true
        }
        continue
      }
      if (-not (Test-Path -LiteralPath $bak)) {
        if (-not (Test-Path -LiteralPath $dst) -or (Test-ReparsePoint $dst)) {
          Write-UpdateLog $LogPath ('Rollback cannot verify a missing backup item: ' + $rel)
          $preserve = $true
          continue
        }
      } else {
        $bakHash = ''
        try { $bakHash = Get-Sha256Hex $bak } catch { $bakHash = '' }
        if ($bakHash -ne [string]$entry.Hash) {
          Write-UpdateLog $LogPath ('Rollback retry exhausted or verify failed: ' + $rel)
          $preserve = $true
          continue
        }
        if (Test-Path -LiteralPath $dst) {
          $leaf = Split-Path -Leaf $rel
          $removed = $false
          if ($staleOk -and (Test-SafeLeaf $leaf)) {
            $removed = Remove-PathWithRetry $dst $StaleDir $leaf
          } else {
            $removed = Remove-PathInPlace $dst
          }
          if (-not $removed -or (Test-Path -LiteralPath $dst)) {
            Write-UpdateLog $LogPath ('Rollback skipped existing locked target to avoid nesting: ' + $dst)
            $preserve = $true
            continue
          }
        }
        $parent = Split-Path -Parent $dst
        if ($parent -and -not (Test-Path -LiteralPath $parent)) {
          New-Item -ItemType Directory -Path $parent -Force -ErrorAction Stop | Out-Null
        }
        $movedOk = $false
        for ($attempt = 0; $attempt -lt 10; $attempt++) {
          try {
            Move-Item -LiteralPath $bak -Destination $dst -ErrorAction Stop
            $movedOk = $true
            break
          } catch {
            Start-Sleep -Milliseconds 200
          }
        }
        if (-not $movedOk -or -not (Test-Path -LiteralPath $dst) -or (Test-Path -LiteralPath $bak) -or (Test-ReparsePoint $dst)) {
          Write-UpdateLog $LogPath ('Rollback retry exhausted or verify failed: ' + $rel)
          $preserve = $true
          continue
        }
      }
      $actual = ''
      try { $actual = Get-Sha256Hex $dst } catch { $actual = '' }
      if ($actual -ne [string]$entry.Hash) {
        Write-UpdateLog $LogPath ('Rollback retry exhausted or verify failed: ' + $rel)
        $preserve = $true
      }
    }
    $linked = $false
    if (Test-Path -LiteralPath $BackupDir) { $linked = Test-TreeHasReparse $BackupDir }
    if ($preserve -or (Test-BackupPayloadRemains $BackupDir) -or $linked) {
      if ($linked) { Write-UpdateLog $LogPath 'Rollback left the backup in place because it contains a link' }
      Set-BackupMarker $BackupDir $AppDir '.preserve' | Out-Null
      return 'preserved'
    }
    foreach ($entry in (ConvertTo-ItemList $entries)) {
      if ($null -eq $entry) { continue }
      $rel = [string]$entry.Rel
      $dst = Get-ManifestTarget $AppDir $rel
      if (-not $dst -or ((Test-Path -LiteralPath $dst) -and (Test-ReparsePoint $dst))) {
        Set-BackupMarker $BackupDir $AppDir '.preserve' | Out-Null
        return 'preserved'
      }
      if ($entry.Kind -eq 'A') {
        if (Test-Path -LiteralPath $dst) {
          Set-BackupMarker $BackupDir $AppDir '.preserve' | Out-Null
          return 'preserved'
        }
        continue
      }
      $actual = ''
      try { $actual = Get-Sha256Hex $dst } catch { $actual = '' }
      if ($actual -ne [string]$entry.Hash) {
        Set-BackupMarker $BackupDir $AppDir '.preserve' | Out-Null
        return 'preserved'
      }
    }
    try {
      if (Test-Path -LiteralPath $BackupDir) {
        Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction Stop
      }
    } catch {
      Set-BackupMarker $BackupDir $AppDir '.preserve' | Out-Null
      Write-UpdateLog $LogPath ('Rollback restored files but could not remove the backup directory: ' + $_.Exception.Message)
      return 'restored'
    }
    if (Test-Path -LiteralPath $BackupDir) {
      Set-BackupMarker $BackupDir $AppDir '.preserve' | Out-Null
      return 'restored'
    }
    return 'restored'
  } catch {
    Write-UpdateLog $LogPath ('Rollback exception; backup preserved: ' + $_.Exception.Message)
    try { Set-BackupMarker $BackupDir $AppDir '.preserve' | Out-Null } catch {}
    return 'preserved'
  }
}

function Start-MouseShareProcess([string]$ExePath, [string]$NoticeCode, [string]$RoundId, [string]$ReceiptDir) {
  if (-not $ExePath -or -not (Test-Path -LiteralPath $ExePath)) { return $null }
  # PyInstaller 6.9+ inherits _PYI_* and treats the relaunch as a worker subprocess,
  # which exits immediately. Reset makes this a new top-level instance. Do not run
  # the downloaded archive itself; only the already-verified MouseShare.exe.
  $env:PYINSTALLER_RESET_ENVIRONMENT = '1'
  Remove-Item Env:_PYI_ARCHIVE_FILE -ErrorAction SilentlyContinue
  Remove-Item Env:_PYI_APPLICATION_HOME_DIR -ErrorAction SilentlyContinue
  Remove-Item Env:_PYI_PARENT_PROCESS_LEVEL -ErrorAction SilentlyContinue
  Remove-Item Env:_PYI_SPLASH_IPC -ErrorAction SilentlyContinue
  Remove-Item Env:_PYI_LINUX_PROCESS_NAME -ErrorAction SilentlyContinue
  $argList = @()
  if ($RoundId) { $argList += @('--update-round', $RoundId) }
  if ($ReceiptDir) { $argList += @('--update-receipt-dir', ('"' + $ReceiptDir + '"')) }
  if ($NoticeCode) { $argList += @('--update-notice', $NoticeCode) }
  try {
    if ($argList.Count -gt 0) {
      return Start-Process -FilePath $ExePath -ArgumentList $argList -PassThru -ErrorAction Stop
    }
    return Start-Process -FilePath $ExePath -PassThru -ErrorAction Stop
  } catch {
    return $null
  }
}

function Get-ProcRunState($Proc) {
  if ($null -eq $Proc) { return 'absent' }
  try { $Proc.Refresh() } catch { return 'unknown' }
  try {
    if ($Proc.HasExited) { return 'exited' }
  } catch { return 'unknown' }
  return 'alive'
}

function Get-ExeIdentity([string]$Path) {
  if ([string]::IsNullOrWhiteSpace($Path)) { return '' }
  $text = ($Path -replace '/', ([string]([char]92))).Trim().TrimEnd([char]92)
  return $text.ToLowerInvariant()
}

function Get-ImageFileName([string]$Path) {
  if ([string]::IsNullOrWhiteSpace($Path)) { return '' }
  $text = ($Path -replace '/', ([string]([char]92))).Trim().TrimEnd([char]92)
  $slash = [string]([char]92)
  $idx = $text.LastIndexOf($slash)
  if ($idx -ge 0 -and $idx -lt ($text.Length - 1)) { $text = $text.Substring($idx + 1) }
  return $text.ToLowerInvariant()
}

function ConvertTo-ItemList($Value) {
  # Windows PowerShell 5.1 throws ArgumentException when @() wraps List[object],
  # and @() of $null counts as one empty item. Copy arrays and generic lists by
  # enumerator, and keep a single process object as one row.
  $list = New-Object System.Collections.Generic.List[object]
  if ($null -eq $Value) { return ,$list.ToArray() }
  if ($Value -is [System.Array]) {
    foreach ($item in $Value) {
      if ($null -ne $item) { $list.Add($item) | Out-Null }
    }
    return ,$list.ToArray()
  }
  $typeName = $Value.GetType().FullName
  if ($typeName.StartsWith('System.Collections.Generic.List')) {
    foreach ($item in $Value) {
      if ($null -ne $item) { $list.Add($item) | Out-Null }
    }
    return ,$list.ToArray()
  }
  $list.Add($Value) | Out-Null
  return ,$list.ToArray()
}

function Test-OrdinalText([string]$Left, [string]$Right) {
  return [string]::Equals([string]$Left, [string]$Right, [StringComparison]::Ordinal)
}

function Test-JsonPid($Value) {
  # JSON true and "77" must not become process ids. Only an unquoted number can.
  if ($null -eq $Value -or $Value -is [bool] -or $Value -is [string]) { return $false }
  if (-not (($Value -is [int]) -or ($Value -is [long]))) { return $false }
  $number = [int64]$Value
  if ($number -le 0 -or $number -gt [int32]::MaxValue) { return $false }
  return $true
}

function Get-TargetPresence($ProcessRows, [string]$ExpectedExe) {
  if ($null -eq $ProcessRows) { return 'unknown' }
  $want = Get-ExeIdentity $ExpectedExe
  $image = Get-ImageFileName $ExpectedExe
  if (-not $want -or -not $image) { return 'unknown' }
  $unreadable = $false
  foreach ($row in (ConvertTo-ItemList $ProcessRows)) {
    if ($null -eq $row) { continue }
    $raw = ''
    try { $raw = [string]$row.Path } catch { $raw = '' }
    if (-not [string]::IsNullOrWhiteSpace($raw)) {
      if (Test-OrdinalText (Get-ExeIdentity $raw) $want) { return 'yes' }
      continue
    }
    $name = ''
    try { $name = [string]$row.Name } catch { $name = '' }
    if (Test-OrdinalText $name.Trim().ToLowerInvariant() $image) { $unreadable = $true }
  }
  if ($unreadable) { return 'unknown' }
  return 'no'
}

function Test-ExactJsonString($Obj, [string]$Name, [ref]$Out) {
  # Exact key, and the value must already be a string. Arrays and bools are rejected.
  $Out.Value = $null
  if ($null -eq $Obj) { return $false }
  $matched = $false
  $value = $null
  foreach ($prop in $Obj.PSObject.Properties) {
    if ([string]::Equals([string]$prop.Name, $Name, [StringComparison]::Ordinal)) {
      $matched = $true
      $value = $prop.Value
      break
    }
  }
  if (-not $matched) { return $false }
  if ($value -is [System.Array]) { return $false }
  if (-not ($value -is [string])) { return $false }
  $Out.Value = $value
  return $true
}

function Test-ExactJsonPid($Obj, [string]$Name, [ref]$Out) {
  $Out.Value = $null
  if ($null -eq $Obj) { return $false }
  $matched = $false
  $value = $null
  foreach ($prop in $Obj.PSObject.Properties) {
    if ([string]::Equals([string]$prop.Name, $Name, [StringComparison]::Ordinal)) {
      $matched = $true
      $value = $prop.Value
      break
    }
  }
  if (-not $matched) { return $false }
  if ($value -is [System.Array]) { return $false }
  if (-not (Test-JsonPid $value)) { return $false }
  $Out.Value = [int]$value
  return $true
}

function Read-HandoffReceipts([string]$ReceiptDir) {
  $items = New-Object System.Collections.Generic.List[object]
  if ([string]::IsNullOrWhiteSpace($ReceiptDir) -or -not (Test-Path -LiteralPath $ReceiptDir)) { return ,$items.ToArray() }
  if (Test-ReparsePoint $ReceiptDir) { return ,$items.ToArray() }
  $dirItem = Get-Item -LiteralPath $ReceiptDir -Force
  if (-not $dirItem.PSIsContainer) { return ,$items.ToArray() }
  $files = Get-ChildItem -LiteralPath $ReceiptDir -File -Force -ErrorAction SilentlyContinue
  foreach ($file in (ConvertTo-ItemList $files)) {
    if ($null -eq $file) { continue }
    if ($file.Attributes -band [IO.FileAttributes]::ReparsePoint) { continue }
    if (-not (Test-OrdinalText ([string]$file.Extension).ToLowerInvariant() '.json')) { continue }
    try {
      $obj = Get-Content -LiteralPath $file.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
    } catch { continue }
    if ($null -eq $obj) { continue }
    $round = $null
    $state = $null
    $version = $null
    $exe = $null
    $itemPid = 0
    $accept = $true
    try {
      if (-not (Test-ExactJsonString $obj 'round_id' ([ref]$round))) { $accept = $false }
      elseif (-not (Test-ExactJsonString $obj 'state' ([ref]$state))) { $accept = $false }
      elseif (-not (Test-ExactJsonString $obj 'version' ([ref]$version))) { $accept = $false }
      elseif (-not (Test-ExactJsonString $obj 'exe' ([ref]$exe))) { $accept = $false }
      elseif (-not (Test-ExactJsonPid $obj 'pid' ([ref]$itemPid))) { $accept = $false }
    } catch { $accept = $false }
    if (-not $accept) { continue }
    if ($round -cnotmatch '^[0-9a-f]{32}$') { continue }
    $stateOk = (Test-OrdinalText $state 'elevated_handoff') -or (Test-OrdinalText $state 'yielded_to_instance') -or (Test-OrdinalText $state 'primary')
    if (-not $stateOk) { continue }
    if ([string]::IsNullOrWhiteSpace($version) -or $version.Length -gt 64) { continue }
    if ($version.Contains([string][char]10) -or $version.Contains([string][char]13)) { continue }
    if ([string]::IsNullOrWhiteSpace($exe) -or $exe.Length -gt 32768) { continue }
    $items.Add([pscustomobject]@{
      round_id = $round
      state = $state
      version = $version
      exe = $exe
      pid = $itemPid
    }) | Out-Null
  }
  return ,$items.ToArray()
}

function Test-ValidPrimaryHandoff([string]$ReceiptDir, [string]$RoundId, [string]$ExpectedExe, [string]$ExpectedVersion, $SpawnPid, $ProcessRows) {
  if ([string]::IsNullOrWhiteSpace($RoundId) -or [string]::IsNullOrWhiteSpace($ExpectedVersion) -or $null -eq $ProcessRows) { return $false }
  $want = Get-ExeIdentity $ExpectedExe
  if (-not $want) { return $false }
  $live = @{}
  foreach ($row in (ConvertTo-ItemList $ProcessRows)) {
    if ($null -eq $row) { continue }
    $raw = ''
    try { $raw = [string]$row.Path } catch { $raw = '' }
    if ([string]::IsNullOrWhiteSpace($raw)) { continue }
    $rowPid = $null
    if ($row.PSObject.Properties.Name -contains 'Pid') { $rowPid = $row.PSObject.Properties['Pid'].Value }
    if (-not (Test-JsonPid $rowPid)) { continue }
    $live["$([int]$rowPid)"] = Get-ExeIdentity $raw
  }
  $spawnPid = $null
  if ($null -ne $SpawnPid -and (Test-JsonPid $SpawnPid)) { $spawnPid = [int]$SpawnPid }
  foreach ($item in (ConvertTo-ItemList (Read-HandoffReceipts $ReceiptDir))) {
    if ($null -eq $item) { continue }
    if (-not (Test-OrdinalText ([string]$item.state) 'primary')) { continue }
    if (-not (Test-OrdinalText ([string]$item.round_id) $RoundId)) { continue }
    if (-not (Test-OrdinalText ([string]$item.version) $ExpectedVersion)) { continue }
    $exeId = Get-ExeIdentity ([string]$item.exe)
    if (-not (Test-OrdinalText $exeId $want)) { continue }
    if (-not (Test-JsonPid $item.pid)) { continue }
    $itemPid = [int]$item.pid
    if ($null -ne $spawnPid -and $itemPid -eq $spawnPid) { continue }
    $seen = [string]$live["$itemPid"]
    if (-not (Test-OrdinalText $seen $want)) { continue }
    return $true
  }
  return $false
}

function Get-UncertainFollowup([string]$Presence) {
  # Uncertain never starts the unconfirmed build or asks for elevation again.
  # Exit 0 with no live handoff is included, even when no target process is running.
  # A confirmed crash is failed, not this function.
  if ($null -eq $Presence) { return 'notice' }
  return 'notice'
}

function Resolve-PortableOutcome([string]$SpawnState, $ExitCode, $SpawnPid, [string]$RoundId, [string]$ExpectedExe, [string]$ExpectedVersion, [string]$ReceiptDir, $ProcessRows) {
  # Exit code 0 is not takeover and not failure. handed_off needs the same round,
  # the same path, the exact version, and a live primary process.
  if (Test-OrdinalText $SpawnState 'alive') { return 'alive' }
  if (Test-OrdinalText $SpawnState 'unknown') { return 'uncertain' }
  if (Test-ValidPrimaryHandoff $ReceiptDir $RoundId $ExpectedExe $ExpectedVersion $SpawnPid $ProcessRows) { return 'handed_off' }
  if (-not (Test-OrdinalText (Get-TargetPresence $ProcessRows $ExpectedExe) 'no')) { return 'uncertain' }
  if (Test-OrdinalText $SpawnState 'absent') { return 'failed' }
  if (-not (Test-OrdinalText $SpawnState 'exited')) { return 'uncertain' }
  if ($null -eq $ExitCode -or $ExitCode -is [bool]) { return 'uncertain' }
  $code = 0
  try { $code = [int]$ExitCode } catch { return 'uncertain' }
  if ($code -eq 0) { return 'uncertain' }
  return 'failed'
}

function Test-ProcessTablePid($Value) {
  # Pid 0 is Idle and pid 4 is System. Both stay. Booleans and strings do not.
  if ($null -eq $Value -or $Value -is [bool] -or $Value -is [string]) { return $false }
  $numeric = ($Value -is [int]) -or ($Value -is [long]) -or ($Value -is [uint32]) -or ($Value -is [uint64])
  if (-not $numeric) { return $false }
  $number = [int64]$Value
  if ($number -lt 0 -or $number -gt [int32]::MaxValue) { return $false }
  return $true
}

function ConvertTo-ImageProcessRows($Found, $SelfPid) {
  # Null when a row is dropped or this process is missing. That is not "no such process".
  if ($null -eq $Found) { return $null }
  if (-not (Test-ProcessTablePid $SelfPid)) { return $null }
  $selfNumber = [int64]$SelfPid
  if ($selfNumber -le 0) { return $null }
  $rows = New-Object System.Collections.Generic.List[object]
  $discarded = $false
  foreach ($item in (ConvertTo-ItemList $Found)) {
    if ($null -eq $item) { $discarded = $true; continue }
    $path = ''
    $name = ''
    try { $path = [string]$item.ExecutablePath } catch { $path = '' }
    try { $name = [string]$item.Name } catch { $name = '' }
    $rawPid = $null
    $seenPid = $false
    try {
      foreach ($prop in $item.PSObject.Properties) {
        if ([string]::Equals([string]$prop.Name, 'ProcessId', [StringComparison]::Ordinal)) {
          $seenPid = $true
          $rawPid = $prop.Value
          break
        }
      }
    } catch {
      $discarded = $true
      continue
    }
    if (-not $seenPid -or -not (Test-ProcessTablePid $rawPid)) { $discarded = $true; continue }
    $number = [int64]$rawPid
    $rows.Add([pscustomobject]@{ Pid = [int]$number; Name = $name; Path = $path }) | Out-Null
  }
  if ($discarded) { return $null }
  $sawSelf = $false
  foreach ($row in (ConvertTo-ItemList $rows)) {
    if ($null -eq $row) { continue }
    if ([int64]$row.Pid -eq $selfNumber) { $sawSelf = $true; break }
  }
  if (-not $sawSelf) { return $null }
  return ,$rows.ToArray()
}

function Get-ImageProcessRows {
  # Ask WMI for the process id, the image name, and the executable path. Nothing else.
  # The result must include this process. A dropped row or an empty result is unknown.
  try {
    $found = Get-CimInstance -Query 'SELECT ProcessId, Name, ExecutablePath FROM Win32_Process' -ErrorAction Stop
  } catch {
    return $null
  }
  $rows = ConvertTo-ImageProcessRows $found $PID
  if ($null -eq $rows) { return $null }
  return ,$rows
}

function Write-UnrestoredMarker([string]$AppDir, [string]$BackupDir, [string]$ExpectedManifest) {
  if ([string]::IsNullOrWhiteSpace($AppDir) -or -not (Test-Path -LiteralPath $AppDir)) { return $false }
  if (Test-ReparsePoint $AppDir) { return $false }
  $path = Join-Path $AppDir '.mouseshare_update_unrestored'
  if (-not (Test-SameOrUnder $AppDir $path)) { return $false }
  if ((Test-Path -LiteralPath $path) -and (Test-ReparsePoint $path)) { return $false }
  if ((Test-Path -LiteralPath $path) -and (Test-Path -LiteralPath $path -PathType Container)) { return $false }
  $lines = New-Object System.Collections.Generic.List[string]
  $lines.Add('rollback_incomplete') | Out-Null
  $copied = $false
  $entries = $null
  if (-not [string]::IsNullOrWhiteSpace($BackupDir)) { $entries = Get-OriginalManifestEntries $BackupDir $ExpectedManifest }
  if ($null -ne $entries) {
    foreach ($entry in (ConvertTo-ItemList $entries)) {
      if ($null -eq $entry) { continue }
      $rel = [string]$entry.Rel
      if (-not (Test-SafeRelativePath $rel)) { $copied = $false; break }
      if ($entry.Kind -eq 'A') {
        $lines.Add(('A ' + $rel)) | Out-Null
      } else {
        $hash = [string]$entry.Hash
        if ($hash -notmatch '^[0-9a-f]{64}$') { $copied = $false; break }
        $lines.Add(('F ' + $hash + ' ' + $rel)) | Out-Null
      }
      $copied = $true
    }
  }
  if (-not $copied) {
    $lines = New-Object System.Collections.Generic.List[string]
    $lines.Add('rollback_incomplete') | Out-Null
    $lines.Add('U') | Out-Null
  } else {
    $lines.Insert(1, ('N ' + [string]($lines.Count - 1)))
  }
  try {
    $utf8 = New-Object System.Text.UTF8Encoding $false
    $bytes = $utf8.GetBytes((($lines.ToArray()) -join "`n") + "`n")
    $stream = [IO.File]::Open($path, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
    try { $stream.Write($bytes, 0, $bytes.Length) } finally { $stream.Dispose() }
    return $true
  } catch { return $false }
}

function Write-PortableUserNotice([string]$AppDir, [string]$Code) {
  if ($Code -ne 'uncertain' -and $Code -ne 'rollback_incomplete') { return $false }
  if ([string]::IsNullOrWhiteSpace($AppDir) -or -not (Test-Path -LiteralPath $AppDir)) { return $false }
  if (Test-ReparsePoint $AppDir) { return $false }
  $path = Join-Path $AppDir '.mouseshare_update_user_notice'
  if (-not (Test-SameOrUnder $AppDir $path)) { return $false }
  if ((Test-Path -LiteralPath $path) -and (Test-ReparsePoint $path)) { return $false }
  if ((Test-Path -LiteralPath $path) -and (Test-Path -LiteralPath $path -PathType Container)) { return $false }
  $text = $Code
  $bom = $false
  if ($Code -eq 'rollback_incomplete') {
    $bom = $true
    $text = "rollback_incomplete`r`n回滚没有全部完成，残留备份可能不完整。请不要启动混合目录，也不要删除仍在的备份。请将已核验的完整旧版包解压到新的空目录，只从新目录启动。`r`nRollback did not fully finish. The remaining backup may be incomplete. Do not start a mixed folder and do not delete a backup that is still present. Extract a verified complete old package into a new empty folder and start only from there."
  }
  try {
    $utf8 = New-Object System.Text.UTF8Encoding $bom
    [IO.File]::WriteAllText($path, $text, $utf8)
    return $true
  } catch { return $false }
}

function Wait-PortableOutcome($Proc, [int]$WaitMs, [string]$ReceiptDir, [string]$RoundId, [string]$ExpectedExe, [string]$ExpectedVersion) {
  if ($WaitMs -lt 0) { $WaitMs = 0 }
  $elapsed = 0
  $state = Get-ProcRunState $Proc
  while ($elapsed -lt $WaitMs -and $state -eq 'alive') {
    Start-Sleep -Milliseconds 100
    $elapsed += 100
    $state = Get-ProcRunState $Proc
  }
  if ($state -eq 'alive') { return 'alive' }
  if ($state -eq 'unknown') { return 'uncertain' }
  $exitCode = $null
  $spawnPid = $null
  if ($null -ne $Proc) {
    try { $spawnPid = [int]$Proc.Id } catch { $spawnPid = $null }
    if ($state -eq 'exited') {
      try { $exitCode = $Proc.ExitCode } catch { $exitCode = $null }
    }
  }
  while ($true) {
    $rows = Get-ImageProcessRows
    $outcome = Resolve-PortableOutcome $state $exitCode $spawnPid $RoundId $ExpectedExe $ExpectedVersion $ReceiptDir $rows
    if ($outcome -eq 'handed_off' -or $outcome -eq 'failed' -or $outcome -eq 'alive') { return $outcome }
    if ($elapsed -ge $WaitMs) { return $outcome }
    Start-Sleep -Milliseconds 100
    $elapsed += 100
  }
}

function Confirm-NewProcessHealthy($Proc, [int]$WaitMs) {
  if ($null -eq $Proc) { return 'absent' }
  # Still running at the end of the wait is an ordinary takeover.
  # Leaving during the wait is not, even when the exit code is 0.
  $elapsed = 0
  while ($elapsed -lt $WaitMs) {
    try { $Proc.Refresh() } catch { return 'unknown' }
    try {
      if ($Proc.HasExited) { return 'exited' }
    } catch { return 'unknown' }
    Start-Sleep -Milliseconds 100
    $elapsed += 100
  }
  try { $Proc.Refresh() } catch { return 'unknown' }
  try {
    if ($Proc.HasExited) { return 'exited' }
  } catch { return 'unknown' }
  return 'alive'
}

# --- FUNCTION LIBRARY END ---
# Early-exit paths: ALWAYS wait for parent exit and relaunch $FallbackExe so app never disappears.
if (-not (Test-Path -LiteralPath $ParamsFile)) {
  Wait-ParentExit $ParentPid
  Start-MouseShareProcess $FallbackExe 'failed' | Out-Null
  exit 2
}
if ((Get-Sha256Hex $ParamsFile) -ne $ParamsSha256.ToLowerInvariant()) {
  Wait-ParentExit $ParentPid
  Start-MouseShareProcess $FallbackExe 'hash_mismatch' | Out-Null
  exit 3
}

$cfg = $null
try {
  $cfg = Get-Content -LiteralPath $ParamsFile -Raw -Encoding UTF8 | ConvertFrom-Json
} catch {
  Wait-ParentExit $ParentPid
  Start-MouseShareProcess $FallbackExe 'failed' | Out-Null
  exit 4
}

$mode = [string]$cfg.mode
$appDir = [string]$cfg.app_dir
$packagePath = [string]$cfg.package_path
$logPath = [string]$cfg.log_path
$statusFile = [string]$cfg.status_file
$healthWaitMs = 3000
if ($cfg.PSObject.Properties.Name -contains 'health_wait_ms' -and [int]$cfg.health_wait_ms -gt 0) {
  $healthWaitMs = [int]$cfg.health_wait_ms
}
$roundId = ''
$receiptDir = ''
$targetVersion = ''
if ($cfg.PSObject.Properties.Name -contains 'round_id') { $roundId = [string]$cfg.round_id }
if ($cfg.PSObject.Properties.Name -contains 'receipt_dir') { $receiptDir = [string]$cfg.receipt_dir }
if ($cfg.PSObject.Properties.Name -contains 'target_version') { $targetVersion = [string]$cfg.target_version }
$relaunchExe = Join-Path $appDir 'MouseShare.exe'
$status = 'failed'
$backupDir = New-RoundExclusiveDir $appDir '.mouseshare_update_backup_' $ParentPid $roundId
$staleDir = New-RoundExclusiveDir $appDir '.mouseshare_update_stale_' $ParentPid $roundId
$moved = @()
$copied = @()
$restoreFinished = $false
$mutationStarted = $false
$restartBlocked = $false
$originalManifest = ''

Write-UpdateLog $logPath ('Sidecar started mode=' + $mode + ' parentPid=' + $ParentPid)
Wait-ParentExit $ParentPid

try {
  # Re-verify downloaded package SHA-256 right before execution (closes elevated TOCTOU window).
  if (-not (Test-Path -LiteralPath $packagePath)) {
    throw 'Downloaded update package is missing'
  }
  $actualPkgHash = Get-Sha256Hex $packagePath
  if ($actualPkgHash -ne $ExpectedSha256.ToLowerInvariant()) {
    Write-UpdateLog $logPath ('Package SHA-256 mismatch: expected=' + $ExpectedSha256 + ' actual=' + $actualPkgHash)
    $status = 'hash_mismatch'
  } elseif ($mode -eq 'windows_installer') {
    $dirArg = '/DIR="' + $appDir + '"'
    $setupArgs = @('/SILENT', '/CLOSEAPPLICATIONS', '/NORESTART', '/SP-', $dirArg)
    try {
      $proc = Start-Process -FilePath $packagePath -ArgumentList $setupArgs -Wait -PassThru -ErrorAction Stop
      if ($proc.ExitCode -eq 0) {
        $status = 'ok'
      } elseif ($proc.ExitCode -eq 2 -or $proc.ExitCode -eq 5) {
        $status = 'cancelled'
      } else {
        Write-UpdateLog $logPath ('Setup exited with code ' + $proc.ExitCode)
        $status = 'failed'
      }
    } catch {
      $win32Code = 0
      if ($_.Exception -and ($_.Exception.PSObject.Properties.Name -contains 'NativeErrorCode')) {
        $win32Code = [int]$_.Exception.NativeErrorCode
      } elseif ($_.Exception -and $_.Exception.InnerException -and ($_.Exception.InnerException.PSObject.Properties.Name -contains 'NativeErrorCode')) {
        $win32Code = [int]$_.Exception.InnerException.NativeErrorCode
      }
      if ($win32Code -eq 1223 -or ($_.Exception.Message -match 'canceled by the user|被用户取消')) {
        Write-UpdateLog $logPath 'Installer UAC prompt cancelled by user'
        $status = 'cancelled'
      } else {
        Write-UpdateLog $logPath ('Installer error: ' + $_.Exception.Message)
        $status = 'failed'
      }
    }
  } elseif ($mode -eq 'windows_portable') {
    $payloadDir = [string]$cfg.payload_dir
    $stageRoot = [string]$cfg.stage_root
    $fileHashes = $cfg.file_hashes
    $manifestProps = @($fileHashes.PSObject.Properties)
    $actualFiles = @(Get-ChildItem -LiteralPath $payloadDir -File -Recurse -Force)
    $hashOk = ($actualFiles.Count -eq $manifestProps.Count)
    if ($hashOk) {
      foreach ($prop in $manifestProps) {
        $relPath = $prop.Name -replace '/', [IO.Path]::DirectorySeparatorChar
        $fullPath = Join-Path $payloadDir $relPath
        if (-not (Test-Path -LiteralPath $fullPath)) { $hashOk = $false; break }
        if ((Get-Sha256Hex $fullPath) -ne ([string]$prop.Value).ToLowerInvariant()) { $hashOk = $false; break }
      }
    }
    if (-not $hashOk) {
      Write-UpdateLog $logPath 'Staged portable file manifest SHA-256 verification failed'
      $status = 'hash_mismatch'
    } else {
      try {
        # A link or previous recovery marker is not a safe relaunch target.
        $restartBlocked = $true
        $markerPath = Join-Path $appDir '.mouseshare_update_unrestored'
        if ((Test-ReparsePoint $appDir) -or (Test-ReparsePoint $markerPath) -or (Test-Path -LiteralPath $markerPath)) {
          throw 'Portable directory needs manual inspection'
        }
        foreach ($prop in @($fileHashes.PSObject.Properties)) {
          if ($prop.Name -like '.mouseshare_update_*' -or -not (Get-ManifestTarget $appDir $prop.Name)) {
            throw 'Unsafe portable target'
          }
        }
        $restartBlocked = $false
        if (-not $backupDir -or -not $staleDir) { throw 'Could not choose an unused backup directory' }
        New-Item -ItemType Directory -Path $backupDir -ErrorAction Stop | Out-Null
        if (Test-ReparsePoint $backupDir) { throw 'Backup directory is a link' }
        if (-not (Write-OriginalManifest $appDir $backupDir $fileHashes ([ref]$originalManifest))) { throw 'Original manifest was not written' }
        foreach ($prop in @($fileHashes.PSObject.Properties)) {
          $rel = [string]$prop.Name
          $dest = Get-ManifestTarget $appDir $rel
          $bak = Get-ManifestTarget $backupDir $rel
          if (-not $dest -or -not $bak) { throw 'Unsafe manifest path' }
          if (Test-Path -LiteralPath $dest) {
            if (Test-ReparsePoint $dest) { throw 'Refused to move a link' }
            $parent = Split-Path -Parent $bak
            if ($parent -and -not (Test-Path -LiteralPath $parent)) {
              New-Item -ItemType Directory -Path $parent -Force -ErrorAction Stop | Out-Null
            }
            $ok = $false
            for ($try = 0; $try -lt 20; $try++) {
              try {
                # A provider can change the filesystem and then throw before registration.
                $mutationStarted = $true
                Move-Item -LiteralPath $dest -Destination $bak -ErrorAction Stop
                $moved += $rel
                $ok = $true
                break
              } catch {
                Start-Sleep -Milliseconds 300
              }
            }
            if (-not $ok) { throw ('Cannot replace locked path: ' + $dest) }
          }
        }
        foreach ($prop in @($fileHashes.PSObject.Properties)) {
          $rel = [string]$prop.Name
          $srcRel = $rel -replace '/', [IO.Path]::DirectorySeparatorChar
          $src = Join-Path $payloadDir $srcRel
          $dest = Get-ManifestTarget $appDir $rel
          if (-not $dest -or -not (Test-SameOrUnder $payloadDir $src)) { throw 'Unsafe manifest path' }
          # Directory creation and partial writes count, even with no old files.
          $mutationStarted = $true
          $parent = Split-Path -Parent $dest
          if ($parent -and -not (Test-Path -LiteralPath $parent)) {
            New-Item -ItemType Directory -Path $parent -Force -ErrorAction Stop | Out-Null
          }
          $copied += $rel
          Copy-Item -LiteralPath $src -Destination $dest -Force -ErrorAction Stop
        }
        $status = 'ok'
      } catch {
        if (-not $mutationStarted) {
          $status = 'failed'
          Write-UpdateLog $logPath ('Portable preparation failed before replacement: ' + $_.Exception.Message)
        } else {
          $status = 'rollback_incomplete'
          Write-UpdateLog $logPath ('Portable replace failed, rolling back: ' + $_.Exception.Message)
          $restoreFinished = $true
          $restored = Restore-BackupItems $appDir $backupDir $staleDir $copied $moved $logPath $originalManifest
          if ($restored -eq 'restored') { $status = 'rolled_back' }
        }
      }
    }
    if ($stageRoot) {
      try {
        Remove-Item -LiteralPath $stageRoot -Recurse -Force -ErrorAction Stop
      } catch {
        Write-UpdateLog $logPath 'Stage cleanup failed and was ignored'
      }
    }
  }
} catch {
  Write-UpdateLog $logPath ('Sidecar unexpected error: ' + $_.Exception.Message)
  if ($mutationStarted -and -not $restoreFinished) {
    $status = 'rollback_incomplete'
    $restoreFinished = $true
    try {
      $restored = Restore-BackupItems $appDir $backupDir $staleDir $copied $moved $logPath $originalManifest
      if ($restored -eq 'restored') { $status = 'rolled_back' }
    } catch { Write-UpdateLog $logPath 'Unexpected rollback error; backup preserved' }
  }
} finally {
  if ($status -eq 'ok') {
    $child = Start-MouseShareProcess $relaunchExe '' $roundId $receiptDir
    if ($mode -eq 'windows_portable' -and $moved.Count -gt 0) {
      $outcome = Wait-PortableOutcome $child $healthWaitMs $receiptDir $roundId $relaunchExe $targetVersion
      if ($outcome -eq 'alive') {
        Set-BackupMarker $backupDir $appDir '.cleanup_ok' | Out-Null
        Write-UpdateLog $logPath 'New portable MouseShare.exe still running; takeover kept and backup retained'
      } elseif ($outcome -eq 'handed_off') {
        Set-BackupMarker $backupDir $appDir '.cleanup_ok' | Out-Null
        Write-UpdateLog $logPath 'New portable MouseShare.exe handed off for this round; takeover kept and backup retained'
      } elseif ($outcome -eq 'failed') {
        Write-UpdateLog $logPath 'New portable MouseShare.exe failed during health wait; rolling back to backup'
        Start-Sleep -Milliseconds 300
        $restored = 'preserved'
        if (-not $restoreFinished) {
          $restoreFinished = $true
          try {
            $restored = Restore-BackupItems $appDir $backupDir $staleDir $copied $moved $logPath $originalManifest
          } catch { $restored = 'preserved' }
        }
        if ($restored -eq 'restored') {
          $status = 'rolled_back'
          Start-MouseShareProcess $relaunchExe 'rolled_back' | Out-Null
        } else {
          $status = 'rollback_incomplete'
          Write-UpdateLog $logPath 'Rollback incomplete; backup preserved'
          $marked = Set-BackupMarker $backupDir $appDir '.preserve'
          $noted = Write-PortableUserNotice $appDir 'rollback_incomplete'
          $durable = Write-UnrestoredMarker $appDir $backupDir $originalManifest
          if (-not $marked -or -not $noted -or -not $durable) {
            Write-UpdateLog $logPath 'Could not write the update marker or the user notice; the status file is the visible fallback'
          }
        }
      } else {
        $marked = Set-BackupMarker $backupDir $appDir '.preserve'
        $status = 'uncertain'
        Write-UpdateLog $logPath 'Takeover uncertain; backup preserved and running target left untouched'
        $noted = Write-PortableUserNotice $appDir 'uncertain'
        if (-not $marked -or -not $noted) {
          Write-UpdateLog $logPath 'Could not write the update marker or the user notice; the status file is the visible fallback'
        }
      }
    } elseif ($null -eq $child) {
      Start-MouseShareProcess $FallbackExe 'failed' | Out-Null
    }
  } else {
    if ($status -eq 'rollback_incomplete') {
      $marked = Set-BackupMarker $backupDir $appDir '.preserve'
      $noted = Write-PortableUserNotice $appDir 'rollback_incomplete'
      $durable = Write-UnrestoredMarker $appDir $backupDir $originalManifest
      if (-not $marked -or -not $noted -or -not $durable) {
        Write-UpdateLog $logPath 'Could not write the update marker or the user notice; the status file is the visible fallback'
      }
    } elseif (-not $restartBlocked) {
      $restarted = Start-MouseShareProcess $relaunchExe $status
      if ($null -eq $restarted -and $FallbackExe -ne $relaunchExe) {
        Start-MouseShareProcess $FallbackExe $status | Out-Null
      }
    }
  }
  if ($statusFile) {
    try { Set-Content -LiteralPath $statusFile -Value $status -Encoding UTF8 } catch {}
  }
  Write-UpdateLog $logPath ('Sidecar finished status=' + $status)
}
"""


def update_process_env(base: dict | None = None) -> dict[str, str]:
    """Environment for the Windows updater sidecar and the restarted app.

    PyInstaller 6.9+ stores the running archive in ``_PYI_ARCHIVE_FILE`` and the
    process level in ``_PYI_PARENT_PROCESS_LEVEL``. A portable replace keeps the
    same executable path, so a relaunch that inherits those variables is classified
    as a worker subprocess (level 2) and does not stay up as the new version.
    ``PYINSTALLER_RESET_ENVIRONMENT=1`` is the bootloader's own independent-instance
    switch. The returned mapping is a copy. The parent process environment,
    including its settings directory, is left unchanged.
    """
    source = os.environ if base is None else base
    env = {str(key): str(value) for key, value in source.items()}
    for key in list(env):
        if key.startswith("_PYI_"):
            env.pop(key, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def _read_windows_dll_directory():
    """Return the current DLL directory, None when unset, or a sentinel when unreadable."""
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        get_dir = getattr(kernel32, "GetDllDirectoryW", None)
        if get_dir is None:
            return _DLL_UNREADABLE
        buf = ctypes.create_unicode_buffer(32768)
        n = int(get_dir(32768, buf) or 0)
        if n >= 32768:
            return _DLL_UNREADABLE
        if n > 0:
            return buf.value
        get_error = getattr(kernel32, "GetLastError", None)
        if get_error is None or int(get_error() or 0) != 0:
            return _DLL_UNREADABLE
        return None
    except Exception:
        return _DLL_UNREADABLE


@contextlib.contextmanager
def _windows_dll_directory_scope():
    """Clear the process DLL search path for one spawn, then restore it.

    SetDllDirectoryW changes this process. A failed PowerShell start must not
    leave the bundled DLL directory cleared, and a ctypes failure must not abort
    the update. When the current directory cannot be read, it is left alone.
    """
    if sys.platform != "win32":
        yield
        return
    previous = _read_windows_dll_directory()
    if previous is _DLL_UNREADABLE:
        yield
        return
    cleared = False
    try:
        import ctypes
        ctypes.windll.kernel32.SetDllDirectoryW(None)
        cleared = True
    except Exception:
        cleared = False
    try:
        yield
    finally:
        if cleared:
            try:
                import ctypes
                ctypes.windll.kernel32.SetDllDirectoryW(previous)
            except Exception:
                pass


def _windows_package_matches(mode: InstallMode, filename: str) -> bool:
    """True when a frozen Windows install is given its own arch and package kind."""
    lower = Path(filename).name.lower()
    token = f"-windows-{mode.arch.lower()}-"
    if token not in lower:
        return False
    if mode.kind == "windows_installer":
        return lower.endswith("-setup.exe")
    if mode.kind == "windows_portable":
        return lower.endswith("-portable.zip")
    return False


def _windows_powershell_exe() -> str:
    if sys.platform == "win32":
        candidate = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        if candidate.is_file():
            return str(candidate)
    return "powershell.exe"


def write_windows_sidecar(
    *,
    work_dir: Path,
    params: dict,
    expected_sha256: str,
    fallback_exe: Path,
    parent_pid: int,
) -> tuple[Path, Path, list[str]]:
    """Write static `apply_update.ps1` + JSON `update_params.json` and return PowerShell argv."""
    work_dir.mkdir(parents=True, exist_ok=True)
    script_path = work_dir / "apply_update.ps1"
    params_path = work_dir / "update_params.json"
    script_path.write_text(WINDOWS_SIDECAR_SCRIPT, encoding="utf-8-sig", newline="\r\n")
    params_bytes = json.dumps(params, ensure_ascii=False, indent=2).encode("utf-8")
    params_path.write_bytes(params_bytes)
    params_sha = hashlib.sha256(params_bytes).hexdigest()
    cmd = [
        _windows_powershell_exe(),
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-WindowStyle",
        "Hidden",
        "-File",
        str(script_path),
        "-ParamsFile",
        str(params_path),
        "-ParamsSha256",
        params_sha,
        "-ExpectedSha256",
        expected_sha256.strip().lower(),
        "-FallbackExe",
        str(fallback_exe),
        "-ParentPid",
        str(int(parent_pid)),
    ]
    return script_path, params_path, cmd


def build_posix_portable_script(
    *,
    parent_pid: int,
    payload_dir: Path,
    app_dir: Path,
    executable_name: str = "MouseShare",
) -> str:
    """Build a POSIX sh sidecar script for Linux portable replacement and restart."""
    import shlex
    q = shlex.quote
    return "\n".join([
        "#!/bin/sh",
        "set -eu",
        f"PARENT_PID={int(parent_pid)}",
        f"PAYLOAD={q(str(payload_dir))}",
        f"APP_DIR={q(str(app_dir))}",
        f"EXE={q(str(app_dir / executable_name))}",
        "i=0",
        "while kill -0 \"$PARENT_PID\" 2>/dev/null && [ $i -lt 120 ]; do sleep 0.25; i=$((i+1)); done",
        "cp -Rf \"$PAYLOAD\"/. \"$APP_DIR\"/",
        "\"$EXE\" >/dev/null 2>&1 &",
        "",
    ])


def cleanup_after_update(
    data_dir: Path,
    *,
    current_version: str = __version__,
    install_mode: InstallMode | None = None,
) -> None:
    """Prune old downloads, and remove only portable backups this round has released.

    A backup that still holds files stays put unless takeover wrote ``.cleanup_ok``.
    ``.preserve`` and any directory that contains a symlink stay. Empty directories
    from an already-finished round are removed.
    """
    try:
        mode = install_mode or detect_install_mode()
        check_update_target(mode)
    except UpdateError:
        return
    if mode.frozen and mode.kind == "windows_portable":
        root = mode.app_dir
        for pattern in (".mouseshare_update_backup_*", ".mouseshare_update_stale_*"):
            for entry in list(root.glob(pattern)):
                if backup_dir_removable(entry, root):
                    shutil.rmtree(entry, ignore_errors=True)
    updates_root = Path(data_dir) / "updates"
    if updates_root.is_dir():
        try:
            current_parsed = parse_version(current_version)
        except ValueError:
            return
        for entry in updates_root.iterdir():
            if not entry.is_dir():
                continue
            try:
                if parse_version(entry.name) <= current_parsed:
                    shutil.rmtree(entry, ignore_errors=True)
            except ValueError:
                continue


def launch_update(
    verified_file: Path,
    mode: InstallMode,
    work_dir: Path,
    *,
    expected_sha256: str | None = None,
    parent_pid: int | None = None,
    target_version: str | None = None,
    spawn=None,
) -> tuple[bool, str]:
    """Prepare and launch the platform-appropriate updater sidecar.

    Returns (should_quit_now, status_message).
    """
    pid = os.getpid() if parent_pid is None else int(parent_pid)
    runner = spawn or subprocess.Popen

    if not mode.frozen:
        return False, tr('已下载并通过 SHA-256 校验：{p0}（源码运行模式不自动覆盖文件）', p0=str(verified_file))

    check_update_target(mode)
    work_dir.mkdir(parents=True, exist_ok=True)
    actual_sha = file_sha256(verified_file)
    if expected_sha256 is not None:
        expected = expected_sha256.strip().lower()
        if not _SHA256_RE.match(expected) or not hmac.compare_digest(actual_sha, expected):
            raise UpdateError(tr('下载文件 SHA-256 二次校验失败，已中止更新'))
    else:
        expected = actual_sha

    if mode.platform_name == "win32":
        creationflags = (
            getattr(subprocess, "CREATE_NO_WINDOW", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
        child_env = update_process_env()
        if mode.kind not in {"windows_installer", "windows_portable"} or not _windows_package_matches(mode, verified_file.name):
            raise UpdateError(tr('不支持的 Windows 更新包格式：{p0}', p0=verified_file.name))
        if mode.kind == "windows_installer":
            params = {
                "parent_pid": pid,
                "mode": "windows_installer",
                "app_dir": str(mode.app_dir),
                "package_path": str(verified_file),
                "log_path": str(work_dir / "update.log"),
                "status_file": str(work_dir / "update.status"),
            }
            _, _, cmd = write_windows_sidecar(
                work_dir=work_dir, params=params, expected_sha256=expected,
                fallback_exe=mode.executable, parent_pid=pid,
            )
            with _windows_dll_directory_scope():
                check_update_target(mode)
                runner(cmd, close_fds=True, creationflags=creationflags, env=child_env)
            return True, tr('校验通过，正在启动安装程序并重启 MouseShare…')
        stage_root = work_dir / "staged"
        payload_dir, file_hashes = stage_verified_portable_zip(verified_file, stage_root, expected)
        round_id = secrets.token_hex(16)
        receipt_dir = work_dir / "handoff"
        receipt_dir.mkdir(parents=True, exist_ok=True)
        params = {
            "parent_pid": pid,
            "mode": "windows_portable",
            "app_dir": str(mode.app_dir),
            "package_path": str(verified_file),
            "payload_dir": str(payload_dir),
            "stage_root": str(stage_root),
            "file_hashes": file_hashes,
            "health_wait_ms": 3000,
            "round_id": round_id,
            "target_version": (target_version or "").strip(),
            "receipt_dir": str(receipt_dir),
            "log_path": str(work_dir / "update.log"),
            "status_file": str(work_dir / "update.status"),
        }
        _, _, cmd = write_windows_sidecar(
            work_dir=work_dir, params=params, expected_sha256=expected,
            fallback_exe=mode.executable, parent_pid=pid,
        )
        with _windows_dll_directory_scope():
            check_update_target(mode)
            runner(cmd, close_fds=True, creationflags=creationflags, env=child_env)
        return True, tr('校验通过，正在替换文件并重启 MouseShare…')

    if mode.platform_name == "darwin":
        runner(["open", str(verified_file)], close_fds=True)
        return False, tr('已下载并通过 SHA-256 校验，正在打开安装包：{p0}', p0=verified_file.name)

    if mode.platform_name.startswith("linux"):
        if mode.kind == "linux_portable" and verified_file.name.endswith(".tar.gz"):
            stage_root = work_dir / "staged"
            payload_dir = stage_linux_tarball(verified_file, stage_root)
            script_path = work_dir / "apply_update.sh"
            script_path.write_text(
                build_posix_portable_script(parent_pid=pid, payload_dir=payload_dir, app_dir=mode.app_dir),
                encoding="utf-8",
            )
            script_path.chmod(0o700)
            runner(["/bin/sh", str(script_path)], close_fds=True, start_new_session=True)
            return True, tr('校验通过，正在替换文件并重启 MouseShare…')
        return False, tr('已下载并通过 SHA-256 校验：{p0}，请使用系统包管理器安装', p0=str(verified_file))

    return False, tr('已下载并通过 SHA-256 校验：{p0}', p0=str(verified_file))
