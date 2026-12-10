"""GitHub Release update checker, SHA-256 verifier, and sidecar updater."""
from __future__ import annotations

import dataclasses
import hashlib
import hmac
import io
import json
import os
import platform
import re
import shutil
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

_SEMVER_RE = re.compile(
    r"^v?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$"
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TAG_URL_RE = re.compile(r"/releases/tag/([^/?#\"'<>]+)")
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
    exe = Path(executable or sys.executable).resolve()
    app_dir = exe.parent
    if not is_frozen:
        return InstallMode(plat, arch, "source", app_dir, exe, False)
    if plat == "win32":
        has_uninstaller = (app_dir / "unins000.exe").exists() or (app_dir / "unins000.dat").exists()
        kind = "windows_installer" if has_uninstaller else "windows_portable"
        return InstallMode(plat, arch, kind, app_dir, exe, True)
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
        setup = f"MouseShare-{ver}-Windows-x64-Setup.exe"
        portable = f"MouseShare-{ver}-Windows-x64-portable.zip"
        if mode.kind == "windows_installer":
            return [setup, portable]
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


def _require_https(url: str) -> str:
    parsed = urllib.parse.urlparse(str(url or ""))
    if parsed.scheme != "https" or not parsed.netloc:
        raise UpdateError(tr('更新下载地址不安全，已中止更新'))
    return url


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
    _require_https(html_url)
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
    """Pick the newest non-draft release from `/releases`; prefer formal over prerelease."""
    formal: list[ReleaseInfo] = []
    any_non_draft: list[ReleaseInfo] = []
    for item in items:
        try:
            rel = _release_from_api_payload(item, allow_prerelease=True)
        except (UpdateError, ValueError):
            continue
        if rel is None:
            continue
        any_non_draft.append(rel)
        if not rel.prerelease:
            formal.append(rel)
    pool = formal or any_non_draft
    if not pool:
        return None
    return max(pool, key=lambda r: parse_version(r.version))


def _fetch_release_from_list_api(opener, timeout: float) -> ReleaseInfo | None:
    req = urllib.request.Request(RELEASES_LIST_API, headers=_headers())
    with opener.open(req, timeout=timeout) as resp:
        payload = json.loads(resp.read(2097152).decode("utf-8"))
    if not isinstance(payload, list):
        raise UpdateError(tr('无法解析更新信息'))
    return _select_latest_from_list(payload)


def _build_release_from_tag_and_sums(opener, tag: str, timeout: float) -> ReleaseInfo:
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
    """Rate-limit fallback: follow /releases/latest redirect, else read /releases.atom."""
    req = urllib.request.Request(LATEST_RELEASE_WEB, headers=_headers("text/html"))
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl()
    match = _TAG_URL_RE.search(urllib.parse.urlparse(final_url).path)
    if match:
        return _build_release_from_tag_and_sums(opener, urllib.parse.unquote(match.group(1)), timeout)
    # No formal "latest" release yet: inspect releases.atom for the newest non-draft tag.
    atom_req = urllib.request.Request(RELEASES_ATOM_FEED, headers=_headers("application/atom+xml"))
    with opener.open(atom_req, timeout=timeout) as resp:
        atom_text = resp.read(524288).decode("utf-8", errors="replace")
    candidates: list[str] = []
    for raw_tag in _TAG_URL_RE.findall(atom_text):
        tag = urllib.parse.unquote(raw_tag)
        try:
            parse_version(normalize_version(tag))
        except ValueError:
            continue
        if tag not in candidates:
            candidates.append(tag)
    if not candidates:
        return None
    best_tag = max(candidates, key=lambda t: parse_version(normalize_version(t)))
    return _build_release_from_tag_and_sums(opener, best_tag, timeout)


def check_for_update(
    *,
    current_version: str = __version__,
    install_mode: InstallMode | None = None,
    timeout: float = 12.0,
    opener=None,
) -> UpdateCheckResult:
    """Check GitHub Releases for a newer version of MouseShare.

    Queries `/releases/latest` first; if 404 (e.g. only pre-releases exist), falls back
    to `/releases` and selects the newest non-draft release; on API rate-limit (403/429),
    falls back to web redirect / Atom feed + SHA256SUMS.txt.
    """
    mode = install_mode or detect_install_mode()
    url_opener = opener or urllib.request.build_opener()
    release: ReleaseInfo | None = None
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
                        release = _fetch_release_via_web_fallback(url_opener, timeout)
                    elif list_exc.code == 404:
                        release = None
                    else:
                        raise
            elif exc.code in {403, 429}:
                release = _fetch_release_via_web_fallback(url_opener, timeout)
            else:
                raise
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return UpdateCheckResult(
            status="error",
            current_version=current_version,
            install_mode=mode,
            message=tr('检查更新失败：{p0}', p0=type(exc).__name__),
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
    url_opener = opener or urllib.request.build_opener()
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
    url_opener = opener or urllib.request.build_opener()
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


# Static PowerShell sidecar script: ZERO string interpolation of paths or user values.
# All parameters arrive via UTF-8 JSON file verified against immutable CLI -ParamsSha256,
# early-exit paths always relaunch -FallbackExe after -ParentPid exits, and portable updates
# monitor the newly launched process and roll back automatically if it crashes on startup.
WINDOWS_SIDECAR_SCRIPT = """param(
  [Parameter(Mandatory=$true)][string]$ParamsFile,
  [Parameter(Mandatory=$true)][string]$ParamsSha256,
  [Parameter(Mandatory=$true)][string]$ExpectedSha256,
  [Parameter(Mandatory=$true)][string]$FallbackExe,
  [Parameter(Mandatory=$true)][int]$ParentPid
)
$ErrorActionPreference = 'Stop'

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

function Remove-PathWithRetry([string]$Target, [string]$StaleDir, [string]$LeafName) {
  if (-not (Test-Path -LiteralPath $Target)) { return }
  for ($attempt = 0; $attempt -lt 10; $attempt++) {
    try {
      Remove-Item -LiteralPath $Target -Recurse -Force -ErrorAction Stop
      return
    } catch {
      Start-Sleep -Milliseconds 200
    }
  }
  if (Test-Path -LiteralPath $Target) {
    try {
      New-Item -ItemType Directory -Path $StaleDir -Force | Out-Null
      Move-Item -LiteralPath $Target -Destination (Join-Path $StaleDir $LeafName) -Force -ErrorAction Stop
    } catch {}
  }
}

function Restore-BackupItems([string]$AppDir, [string]$BackupDir, [string]$StaleDir, [string[]]$Copied, [string[]]$Moved, [string]$LogPath) {
  $toClean = @()
  foreach ($n in $Copied) { if ($toClean -notcontains $n) { $toClean += $n } }
  foreach ($n in $Moved) { if ($toClean -notcontains $n) { $toClean += $n } }
  foreach ($name in $toClean) {
    Remove-PathWithRetry (Join-Path $AppDir $name) $StaleDir $name
  }
  foreach ($name in $Moved) {
    $bak = Join-Path $BackupDir $name
    $dst = Join-Path $AppDir $name
    if (Test-Path -LiteralPath $bak) {
      if (Test-Path -LiteralPath $dst) {
        Write-UpdateLog $LogPath ('Rollback skipped existing locked target to avoid nesting: ' + $dst)
        continue
      }
      for ($attempt = 0; $attempt -lt 10; $attempt++) {
        try {
          Move-Item -LiteralPath $bak -Destination $dst -Force -ErrorAction Stop
          break
        } catch {
          Start-Sleep -Milliseconds 200
        }
      }
    }
  }
  Remove-Item -LiteralPath $BackupDir -Recurse -Force -ErrorAction SilentlyContinue
}

function Start-MouseShareProcess([string]$ExePath, [string]$NoticeCode) {
  if (-not $ExePath -or -not (Test-Path -LiteralPath $ExePath)) { return $null }
  try {
    if ($NoticeCode) {
      return Start-Process -FilePath $ExePath -ArgumentList @('--update-notice', $NoticeCode) -PassThru -ErrorAction Stop
    }
    return Start-Process -FilePath $ExePath -PassThru -ErrorAction Stop
  } catch {
    return $null
  }
}

function Confirm-NewProcessHealthy($Proc, [int]$WaitMs) {
  if ($null -eq $Proc) { return $false }
  $elapsed = 0
  while ($elapsed -lt $WaitMs) {
    try { $Proc.Refresh() } catch {}
    if ($Proc.HasExited) {
      return ($Proc.ExitCode -eq 0)
    }
    Start-Sleep -Milliseconds 100
    $elapsed += 100
  }
  return $true
}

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
$relaunchExe = Join-Path $appDir 'MouseShare.exe'
$status = 'failed'
$backupDir = Join-Path $appDir ('.mouseshare_update_backup_' + $ParentPid)
$staleDir = Join-Path $appDir ('.mouseshare_update_stale_' + $ParentPid)
$moved = @()
$copied = @()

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
        New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
        $items = @(Get-ChildItem -LiteralPath $payloadDir -Force)
        foreach ($item in $items) {
          $dest = Join-Path $appDir $item.Name
          if (Test-Path -LiteralPath $dest) {
            $ok = $false
            for ($try = 0; $try -lt 20; $try++) {
              try {
                Move-Item -LiteralPath $dest -Destination (Join-Path $backupDir $item.Name) -Force -ErrorAction Stop
                $moved += $item.Name
                $ok = $true
                break
              } catch {
                Start-Sleep -Milliseconds 300
              }
            }
            if (-not $ok) { throw ('Cannot replace locked path: ' + $dest) }
          }
        }
        foreach ($item in $items) {
          $copied += $item.Name
          Copy-Item -LiteralPath $item.FullName -Destination (Join-Path $appDir $item.Name) -Recurse -Force -ErrorAction Stop
        }
        $status = 'ok'
      } catch {
        Write-UpdateLog $logPath ('Portable replace failed, rolling back: ' + $_.Exception.Message)
        Restore-BackupItems $appDir $backupDir $staleDir $copied $moved $logPath
        if ($moved.Count -gt 0) { $status = 'rolled_back' } else { $status = 'failed' }
      }
    }
    if ($stageRoot) {
      Remove-Item -LiteralPath $stageRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
  }
} catch {
  Write-UpdateLog $logPath ('Sidecar unexpected error: ' + $_.Exception.Message)
  if ($moved.Count -gt 0) {
    Restore-BackupItems $appDir $backupDir $staleDir $copied $moved $logPath
    $status = 'rolled_back'
  }
} finally {
  if ($status -eq 'ok') {
    $child = Start-MouseShareProcess $relaunchExe ''
    if ($mode -eq 'windows_portable' -and $moved.Count -gt 0) {
      $healthy = Confirm-NewProcessHealthy $child $healthWaitMs
      if (-not $healthy) {
        Write-UpdateLog $logPath 'New portable MouseShare.exe failed or crashed on startup; rolling back to backup'
        Start-Sleep -Milliseconds 300
        Restore-BackupItems $appDir $backupDir $staleDir $copied $moved $logPath
        $status = 'rolled_back'
        Start-MouseShareProcess $relaunchExe 'rolled_back' | Out-Null
      }
    } elseif ($null -eq $child) {
      Start-MouseShareProcess $FallbackExe 'failed' | Out-Null
    }
  } else {
    $restarted = Start-MouseShareProcess $relaunchExe $status
    if ($null -eq $restarted -and $FallbackExe -ne $relaunchExe) {
      Start-MouseShareProcess $FallbackExe $status | Out-Null
    }
  }
  if ($statusFile) {
    try { Set-Content -LiteralPath $statusFile -Value $status -Encoding UTF8 } catch {}
  }
  Write-UpdateLog $logPath ('Sidecar finished status=' + $status)
}
"""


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
    """Remove leftover portable backups after a successful launch and prune old update downloads."""
    mode = install_mode or detect_install_mode()
    if mode.frozen and mode.platform_name == "win32":
        for pattern in (".mouseshare_update_backup_*", ".mouseshare_update_stale_*"):
            for entry in mode.app_dir.glob(pattern):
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
    spawn=None,
) -> tuple[bool, str]:
    """Prepare and launch the platform-appropriate updater sidecar.

    Returns (should_quit_now, status_message).
    """
    pid = os.getpid() if parent_pid is None else int(parent_pid)
    runner = spawn or subprocess.Popen

    if not mode.frozen:
        return False, tr('已下载并通过 SHA-256 校验：{p0}（源码运行模式不自动覆盖文件）', p0=str(verified_file))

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
        if mode.kind == "windows_installer" and verified_file.suffix.lower() == ".exe":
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
            runner(cmd, close_fds=True, creationflags=creationflags)
            return True, tr('校验通过，正在启动安装程序并重启 MouseShare…')
        if verified_file.suffix.lower() == ".zip":
            stage_root = work_dir / "staged"
            payload_dir, file_hashes = stage_verified_portable_zip(verified_file, stage_root, expected)
            params = {
                "parent_pid": pid,
                "mode": "windows_portable",
                "app_dir": str(mode.app_dir),
                "package_path": str(verified_file),
                "payload_dir": str(payload_dir),
                "stage_root": str(stage_root),
                "file_hashes": file_hashes,
                "health_wait_ms": 3000,
                "log_path": str(work_dir / "update.log"),
                "status_file": str(work_dir / "update.status"),
            }
            _, _, cmd = write_windows_sidecar(
                work_dir=work_dir, params=params, expected_sha256=expected,
                fallback_exe=mode.executable, parent_pid=pid,
            )
            runner(cmd, close_fds=True, creationflags=creationflags)
            return True, tr('校验通过，正在替换文件并重启 MouseShare…')
        raise UpdateError(tr('不支持的 Windows 更新包格式：{p0}', p0=verified_file.name))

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
