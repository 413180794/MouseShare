"""Opt-in login startup using each platform's user-scoped mechanism."""
import os
import plistlib
import re
import subprocess
import sys
from pathlib import Path

from .i18n import tr

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
RUN_VALUE = "MouseShare"
# Portable copies use a separate value so an old installer log, which deletes
# MouseShare by name, cannot remove them. Both copies read both names.
PORTABLE_RUN_VALUE = "MouseSharePortable"
# Uninstall passes this exact argument. It never creates a login item.
RELEASE_OWNED_LOGIN_ARG = "--release-owned-login-startup"
# Observed Task Manager "enabled" blob. An odd first byte means the user turned the item off.
_APPROVED_ENABLED = bytes((2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0))


def _windows():
    return sys.platform == "win32"


def command():
    if getattr(sys, "frozen", False):
        return [sys.executable, "--minimized"]
    return [sys.executable, "-m", "mouseshare", "--minimized"]


def split_command_line(cmdline):
    """Split a Windows command line the way CommandLineToArgvW reads list2cmdline output."""
    args = []
    current = []
    quoted = False
    index = 0
    length = len(cmdline)
    while index < length:
        char = cmdline[index]
        if char == "\\":
            slashes = 0
            while index < length and cmdline[index] == "\\":
                slashes += 1
                index += 1
            if index < length and cmdline[index] == '"':
                current.append("\\" * (slashes // 2))
                if slashes % 2 == 1:
                    current.append('"')
                    index += 1
                    continue
                if quoted and index + 1 < length and cmdline[index + 1] == '"':
                    current.append('"')
                    index += 2
                    continue
                quoted = not quoted
                index += 1
                continue
            current.append("\\" * slashes)
            continue
        if char == '"':
            if quoted and index + 1 < length and cmdline[index + 1] == '"':
                current.append('"')
                index += 2
                continue
            quoted = not quoted
            index += 1
            continue
        if char in " \t" and not quoted:
            if current:
                args.append("".join(current))
                current = []
            index += 1
            continue
        current.append(char)
        index += 1
    if current:
        args.append("".join(current))
    return args


def _same_path(left, right):
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def _matches_current(value):
    try:
        args = split_command_line(value)
    except ValueError:
        return False
    expected = command()
    if len(args) != len(expected) or not args:
        return False
    return _same_path(args[0], expected[0]) and args[1:] == expected[1:]


def _read_named_value(subkey, name=RUN_VALUE):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey) as key:
            return winreg.QueryValueEx(key, name)
    except FileNotFoundError:
        return None


def _user_disabled(name=RUN_VALUE):
    import winreg
    found = _read_named_value(APPROVED_KEY, name)
    if found is None:
        return False
    data, kind = found
    if kind != winreg.REG_BINARY or not isinstance(data, (bytes, bytearray)) or not data:
        return False
    return data[0] % 2 == 1


def _proven_portable(executable=None):
    """Use the recovery check's physical executable, never a link's container."""
    if not getattr(sys, "frozen", False):
        return False
    executable = sys.executable if executable is None else executable
    if not isinstance(executable, str) or executable == "":
        return False
    from .updater import detect_install_mode
    try:
        mode = detect_install_mode(platform_name="win32", frozen=True, executable=executable)
    except OSError:
        return False
    return mode.kind == "windows_portable"


def _login_value_name(executable=None):
    return PORTABLE_RUN_VALUE if _proven_portable(executable) else RUN_VALUE


def _other_login_value_name(name):
    return RUN_VALUE if name == PORTABLE_RUN_VALUE else PORTABLE_RUN_VALUE


_POLICY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Policies\Explorer"
_POLICY_VALUE = "DisableCurrentUserRun"
_WINDOWS_VAR = re.compile(r"%([^%]+)%")
_UNKNOWN = object()
_DELETED = object()


class _PartialWrite(Exception):
    def __init__(self, exc, written):
        self.exc = exc
        self.written = written


class _DisableOutcome(OSError):
    """Disable result chosen by the registry, not by translated wording.

    outcome is failed, foreign, restored, or reported. A later rollback must
    keep a failed outcome instead of describing it as restored.
    """

    def __init__(self, message, outcome):
        super().__init__(message)
        self.outcome = outcome


def _launch_target_exists(path):
    try:
        return Path(path).is_file()
    except OSError:
        return False


def _expand_windows_value(value):
    """Expand %NAME% the way a Windows REG_EXPAND_SZ Run value does, on any host."""
    def replace(match):
        return os.environ.get(match.group(1), match.group(0))
    return _WINDOWS_VAR.sub(replace, value)


def _expand_stored_command(value, kind):
    """Classify REG_EXPAND_SZ after expansion. REG_SZ is left unchanged."""
    import winreg
    if kind != winreg.REG_EXPAND_SZ:
        return value, False
    expanded = _expand_windows_value(value)
    return expanded, bool(_WINDOWS_VAR.search(expanded))


def _value_state(name):
    """Classify one Run value. foreign-disabled is another exe that will not start."""
    import winreg
    found = _read_named_value(RUN_KEY, name)
    if found is None:
        return "absent"
    value, kind = found
    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or not isinstance(value, str):
        return "foreign"
    value, unresolved = _expand_stored_command(value, kind)
    if unresolved:
        # An environment variable may be valid at the next logon. Do not call it missing.
        return "unresolved"
    if _matches_current(value):
        label = "current"
    else:
        try:
            executable = split_command_line(value)[0]
        except (ValueError, IndexError):
            return "stale"
        if not executable:
            return "stale"
        if _same_path(executable, sys.executable):
            label = "mismatch"
        elif _extended_prefix_names_this_copy(executable):
            # \\?\ and \\.\ are not proof, but they are still this copy.
            label = "unproven"
        elif _launch_target_exists(executable):
            label = "foreign"
        else:
            return "stale"
    if not _user_disabled(name):
        return label
    if label == "foreign":
        return "foreign-disabled"
    if label == "unproven":
        return "unproven-disabled"
    return "disabled"


def _program_path_key(value):
    if not isinstance(value, str):
        return None
    try:
        args = split_command_line(value)
    except ValueError:
        return None
    if not args or not args[0]:
        return None
    return _windows_path_key(args[0])


def _owned_plain_command(found, executable):
    """REG_SZ whose program path key is exactly this executable.

    REG_EXPAND_SZ is not proof. Windows uppercases environment names with
    Unicode case mapping, so an expansion can select a different variable.
    """
    import winreg
    if found is None or not isinstance(executable, str):
        return False
    value, kind = found
    if kind != winreg.REG_SZ:
        return False
    exe_key = _program_path_key(value)
    app_key = _windows_path_key(executable)
    return exe_key is not None and app_key is not None and exe_key == app_key


def _legacy_plain_owned():
    if not _proven_portable():
        return False
    try:
        found = _read_named_value(RUN_KEY, RUN_VALUE)
    except OSError:
        return False
    return _owned_plain_command(found, sys.executable)


def registration_status():
    """Return absent, current, disabled, stale, mismatch, unresolved, foreign, legacy, paired, or protected."""
    own_name = _login_value_name()
    other_name = _other_login_value_name(own_name)
    own = _value_state(own_name)
    if own == "foreign-disabled":
        own = "foreign"
    other = _value_state(other_name)
    proven = own_name == PORTABLE_RUN_VALUE
    # This copy is already registered. A second name must not hide that, or the
    # user could not turn this copy off. The hint explains the other name.
    if own == "current":
        return "current"
    if own in ("unproven", "unproven-disabled"):
        return "protected"
    if other == "foreign":
        return "foreign"
    if other == "unresolved":
        return "unresolved"
    if other in ("unproven", "unproven-disabled"):
        return "protected"
    if not proven and other in ("current", "mismatch"):
        return "paired"
    if proven and own == "absent" and other == "stale":
        # The old value names a program that is gone. Say so, and do not delete it:
        # a missing path is not proof that it was this copy.
        return "stale"
    if proven and own == "absent" and other in ("current", "mismatch", "disabled"):
        if _legacy_plain_owned():
            return "disabled" if other == "disabled" else "legacy"
        # normcase can call this copy current when the path key cannot.
        return "protected"
    return own


def _name_launches(name):
    """True when this value would start this executable at login."""
    return _value_state(name) in ("current", "mismatch", "unproven")


def _login_item_is_on(status):
    """True when a registration we can see will still start this copy."""
    if status in ("current", "legacy", "paired"):
        return True
    if status != "protected":
        return False
    own_name = _login_value_name()
    for name in (own_name, _other_login_value_name(own_name)):
        if _value_state(name) in ("current", "mismatch", "unproven"):
            return True
    return False


def _owned_other_value():
    other_name = _other_login_value_name(_login_value_name())
    try:
        found = _read_named_value(RUN_KEY, other_name)
    except OSError:
        return False
    return _owned_plain_command(found, sys.executable)


def _removable_on_uncheck(name, found):
    """Whether an explicit uncheck may delete this one value.

    The other value name must be a plain path-key match. This copy's own value
    may also be the exact REG_SZ command line, which does not expand variables.
    A path key is not required for that exact command: the string is this
    process's command. REG_EXPAND_SZ and a lookalike path stay put.
    """
    if _owned_plain_command(found, sys.executable):
        return True
    if name != _login_value_name() or found is None:
        return False
    import winreg
    value, kind = found
    if kind != winreg.REG_SZ or not isinstance(value, str):
        return False
    return _matches_current(value)


def _current_hint():
    own_name = _login_value_name()
    other_name = _other_login_value_name(own_name)
    other = _value_state(other_name)
    if own_name == PORTABLE_RUN_VALUE and _legacy_plain_owned() and other in ("current", "mismatch"):
        return tr("旧值名也指向这一份便携版。取消勾选并保存会同时去掉这两个已确认的值名；只保存其他设置不会自动迁移。")
    if other == "foreign":
        return tr("另一份 MouseShare 也在另一个登录值名上登记了启动。取消勾选并保存只会去掉这一份。")
    if other in ("current", "mismatch"):
        if _owned_other_value():
            return tr("另一个登录值名也指向这一份程序。取消勾选并保存会同时去掉这两个已确认的值名。")
        return tr("另一个登录值名也指向这一份程序，但无法确认可以安全删除，所以取消勾选不会关闭自启。请打开任务管理器，在「启动应用」里关闭 MouseShare。")
    if other == "unresolved":
        return tr("另一个登录值名含有未能展开的环境变量。保存不会改写它。")
    return ""


def is_enabled():
    """Read whether this copy will still start at login."""
    if not _windows():
        return None
    return _login_item_is_on(registration_status())


def migration_available():
    """True only for a proven portable REG_SZ that still starts this copy under the old name."""
    if not _windows():
        return False
    try:
        return registration_status() == "legacy"
    except OSError:
        return False


def _freeze_value(found):
    if found is None:
        return None
    data, kind = found
    if isinstance(data, bytearray):
        data = bytes(data)
    return (data, kind)


def _marker_disabled(approved):
    import winreg
    if approved is None:
        return False
    data, kind = approved
    if kind != winreg.REG_BINARY or not isinstance(data, (bytes, bytearray)) or len(data) == 0:
        return False
    return data[0] % 2 == 1


def _policy_snapshot():
    """Raw DisableCurrentUserRun values for the roots this process can see."""
    import winreg
    roots = [winreg.HKEY_CURRENT_USER]
    machine = getattr(winreg, "HKEY_LOCAL_MACHINE", None)
    if machine is not None and machine != winreg.HKEY_CURRENT_USER:
        roots.append(machine)
    found = []
    for root in roots:
        try:
            with winreg.OpenKey(root, _POLICY_KEY) as key:
                data, kind = winreg.QueryValueEx(key, _POLICY_VALUE)
        except FileNotFoundError:
            found.append(None)
            continue
        found.append(_freeze_value((data, kind)))
    return tuple(found)


def _name_binding(name):
    run = _read_named_value(RUN_KEY, name)
    approved = _read_named_value(APPROVED_KEY, name)
    frozen_approved = _freeze_value(approved)
    return {
        "run": _freeze_value(run),
        "approved": frozen_approved,
        "disabled": _marker_disabled(frozen_approved),
        "owned": bool(_owned_plain_command(run, sys.executable)),
    }


def _read_login_binding():
    """Both login names, as they are right now. Raises OSError when a read fails."""
    names = (RUN_VALUE, PORTABLE_RUN_VALUE)
    return {
        "names": names,
        "values": {name: _name_binding(name) for name in names},
        "policy": _policy_snapshot(),
        "status": registration_status(),
        "portable": bool(_proven_portable()),
    }


def migration_binding():
    """Snapshot a confirmable legacy migration, or None when it must not start."""
    if not _windows():
        return None
    try:
        binding = _read_login_binding()
    except OSError:
        return None
    if binding["status"] != "legacy" or not binding["portable"]:
        return None
    return binding


def migration_still_bound(binding):
    """Return ok, changed, or unreadable for a snapshot taken when migration was chosen."""
    if not isinstance(binding, dict) or not _windows():
        return "unreadable"
    try:
        current = _read_login_binding()
    except OSError:
        return "unreadable"
    if current != binding:
        return "changed"
    return "ok"


def _delete_named_value(subkey, name=RUN_VALUE):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_SET_VALUE) as key:
            winreg.DeleteValue(key, name)
    except FileNotFoundError:
        return


def _drive_prefix(part):
    return len(part) == 2 and part[0].isalpha() and part[1] == ":"


_ASCII_CASEFOLD = str.maketrans(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
    "abcdefghijklmnopqrstuvwxyz",
)


def _ascii_casefold(text):
    """Fold A-Z only. Every other character stays as written."""
    return text.translate(_ASCII_CASEFOLD)


def _windows_path_key(path):
    """Return an absolute Windows path with ASCII letters folded, or None when it is not certain.

    This only rewrites the string. It does not read the disk, so a short path,
    a trailing separator, or a \\\\?\\ prefix stays unknown and must be kept.
    Non-ASCII characters are not folded: ß and ss, ﬁ and fi, and the Kelvin sign
    and k are different files and must not compare equal.
    """
    if not isinstance(path, str) or path == "" or path.endswith(("/", "\\")):
        return None
    if any(char in path for char in '<>"|?*\x00\n\r'):
        return None
    if path.startswith("\\\\?\\") or path.startswith("\\\\.\\"):
        return None
    text = path.replace("/", "\\")
    unc = text.startswith("\\\\")
    parts = []
    for part in (text[2:] if unc else text).split("\\"):
        if part in ("", "."):
            continue
        if part == "..":
            if not parts or (not unc and len(parts) == 1 and _drive_prefix(parts[0])):
                return None
            parts.pop()
            continue
        drive = (not unc) and (not parts) and _drive_prefix(part)
        if part.endswith((" ", ".")) or (":" in part and not drive):
            return None
        parts.append(part)
    if unc:
        if len(parts) < 3:
            return None
        normalized = "\\\\" + "\\".join(parts)
    else:
        if not parts or not _drive_prefix(parts[0]):
            return None
        normalized = "\\".join(parts)
    return _ascii_casefold(normalized)


def _strip_extended_prefix(path):
    """Return a path without a \\\\?\\ or \\\\.\\ prefix, or None when it has none.

    \\\\?\\UNC\\server\\share\\file becomes \\\\server\\share\\file. Only the
    prefix is recognized. The remainder is not expanded or case-folded here.
    """
    if not isinstance(path, str) or len(path) < 5:
        return None
    if path[:4] not in ("\\\\?\\", "\\\\.\\"):
        return None
    rest = path[4:]
    if rest == "":
        return None
    if _ascii_casefold(rest).startswith("unc\\"):
        tail = rest[4:]
        if tail == "":
            return None
        return "\\\\" + tail
    return rest


def _extended_prefix_names_this_copy(executable):
    """True when stripping \\\\?\\ or \\\\.\\ leaves this executable's path key.

    An 8.3 name is not expanded, so it does not match the long path.
    """
    stripped = _strip_extended_prefix(executable)
    if stripped is None:
        return False
    left = _windows_path_key(stripped)
    right = _windows_path_key(sys.executable)
    if right is None:
        bare = _strip_extended_prefix(sys.executable)
        if bare is not None:
            right = _windows_path_key(bare)
    return left is not None and right is not None and left == right


def _env_lookup(name):
    """Match an environment name by ASCII case only. Two different values are unknown.

    A non-ASCII difference is a different name. str.casefold() would treat ß and ss,
    ﬁ and fi, or a Kelvin sign and k as one variable and could select the wrong path.
    """
    found = []
    folded = _ascii_casefold(name)
    for key, value in os.environ.items():
        if _ascii_casefold(key) == folded and value not in found:
            found.append(value)
    if len(found) == 1:
        return found[0]
    return None


def _expand_run_command(value, kind):
    """Expand a REG_EXPAND_SZ command once. REG_SZ is returned unchanged."""
    import winreg
    if kind == winreg.REG_SZ:
        return value, False
    if kind != winreg.REG_EXPAND_SZ or not isinstance(value, str):
        return None, True

    def replace(match):
        found = _env_lookup(match.group(1))
        if found is None:
            return match.group(0)
        return found

    expanded = _WINDOWS_VAR.sub(replace, value)
    return expanded, bool(_WINDOWS_VAR.search(expanded))


def _command_targets_executable(value, kind, app_executable):
    """True only when the command's program is exactly this executable."""
    import winreg
    if not isinstance(value, str) or not isinstance(app_executable, str):
        return False
    if kind == winreg.REG_EXPAND_SZ:
        # The app writes REG_SZ. An expandable value is not proof of ownership:
        # on Windows, environment names are uppercased with Unicode case mapping,
        # so ß/SS or ﬁ/FI can select a variable that launches a different copy.
        return False
    expanded, unresolved = _expand_run_command(value, kind)
    if expanded is None or unresolved:
        return False
    try:
        args = split_command_line(expanded)
    except ValueError:
        return False
    if not args or not args[0]:
        return False
    exe_key = _windows_path_key(args[0])
    app_key = _windows_path_key(app_executable)
    return exe_key is not None and exe_key == app_key


def _release_one(name, app_executable):
    """Delete one Run value when a second read still proves this executable owns it."""
    try:
        found = _read_named_value(RUN_KEY, name)
    except OSError:
        return "kept"
    if found is None:
        return "absent"
    value, kind = found
    try:
        owned = _command_targets_executable(value, kind, app_executable)
    except OSError:
        return "kept"
    if not owned:
        return "kept"
    try:
        again = _read_named_value(RUN_KEY, name)
        if again != found:
            return "absent" if again is None else "kept"
        if not _command_targets_executable(again[0], again[1], app_executable):
            return "kept"
        _delete_named_value(RUN_KEY, name)
    except OSError:
        return "kept"
    return "deleted"


def release_owned_login_startup(app_executable=None):
    """Delete HKCU Run values that are certainly this executable. Keep every other command.

    Checks MouseShare and MouseSharePortable separately. Does not create a login
    item and does not open the StartupApproved disable marker. REG_EXPAND_SZ is
    never certain. Each value is read again immediately before its delete. A
    different value, a failed read, or a command that is no longer this file is
    kept. The delete itself is not atomic: the registry has no compare-and-delete.
    Returns deleted when an owned value was removed and nothing uncertain remains,
    kept when any value was left in place, or absent when neither name exists.
    """
    if app_executable is None:
        app_executable = sys.executable
    if not _windows():
        return "kept"
    results = (
        _release_one(RUN_VALUE, app_executable),
        _release_one(PORTABLE_RUN_VALUE, app_executable),
    )
    if "kept" in results:
        return "kept"
    if "deleted" in results:
        return "deleted"
    return "absent"


def checkbox_state(saved):
    """Checked state to show when settings open, plus a warning for a registration we will not touch."""
    if not _windows():
        return bool(saved), ""
    try:
        status = registration_status()
        current_hint = _current_hint() if status == "current" else ""
    except OSError:
        return bool(saved), ""
    if status == "current":
        return True, current_hint
    if status == "legacy":
        return True, tr(
            "这份便携版仍会在登录时启动，登记在旧值名上，安装版卸载可能按名称删掉它。"
            "取消勾选并保存会关闭自启，不会迁移。要换到独立值名，请点「迁到独立登录值名」，再点「保存设置」。"
            "只保存其他设置不会迁移。")
    if status == "paired":
        if _owned_other_value():
            return True, tr(
                "另一个登录值名也指向这一份程序，登录时仍会启动。"
                "取消勾选并保存会去掉这个已确认的值名；只保存其他设置不会改登录项。")
        return True, tr(
            "另一个登录值名也指向这一份程序，登录时仍会启动，但无法确认可以安全删除。"
            "请打开任务管理器，在「启动应用」里关闭 MouseShare。")
    if status == "protected":
        if _login_item_is_on(status):
            return True, tr(
                "无法确认这条登录命令属于这一份程序，所以不会迁移，也不会删除。"
                "它仍会在登录时启动。请打开任务管理器，在「启动应用」里关闭 MouseShare。")
        return False, tr(
            "无法确认这条登录命令属于这一份程序。保存不会删除它，也不会重新启用。"
            "请打开任务管理器，在「启动应用」里查看 MouseShare。")
    hints = {
        "stale": tr("登录启动仍指向已经不存在的程序。勾选并保存后才会改为当前程序。"),
        "mismatch": tr("登录启动的程序是这一份，但参数不同。勾选并保存后才会改为当前命令。"),
        "disabled": tr("Windows 已禁用这项登录启动。勾选并保存后才会重新启用。"),
        "foreign": tr("另一份 MouseShare 已登记登录启动。保存时不会覆盖它。"),
        "unresolved": tr("登录启动路径含有未能展开的环境变量。保存其他设置不会改写它。"),
    }
    return False, hints.get(status, "")


def _policy_dword_blocks(kind, data, winreg):
    dword = getattr(winreg, "REG_DWORD", 4)
    little = getattr(winreg, "REG_DWORD_LITTLE_ENDIAN", dword)
    return kind in (dword, little) and isinstance(data, int) and data != 0


def _policy_blocks_user_run():
    """User Run keys are ignored when policy sets DisableCurrentUserRun. Never clear that policy."""
    import winreg
    roots = [winreg.HKEY_CURRENT_USER]
    machine = getattr(winreg, "HKEY_LOCAL_MACHINE", None)
    if machine is not None and machine != winreg.HKEY_CURRENT_USER:
        roots.append(machine)
    for root in roots:
        try:
            with winreg.OpenKey(root, _POLICY_KEY) as key:
                data, kind = winreg.QueryValueEx(key, _POLICY_VALUE)
        except FileNotFoundError:
            continue
        if _policy_dword_blocks(kind, data, winreg):
            return True
    return False


def _require_policy_clear():
    try:
        blocked = _policy_blocks_user_run()
    except OSError as exc:
        raise OSError(tr("无法确认系统是否禁止登录启动，未更改登录项。")) from exc
    if blocked:
        raise OSError(tr("系统策略已禁止当前用户的登录启动，未更改登录项。"))


def _read_quietly(subkey, name=RUN_VALUE):
    try:
        return _read_named_value(subkey, name)
    except OSError:
        return _UNKNOWN


def _refuse_if_changed(before_run, before_approved, name=RUN_VALUE,
                       before_legacy=None, before_legacy_approved=None, check_legacy=False):
    current_run = _read_quietly(RUN_KEY, name)
    current_approved = _read_quietly(APPROVED_KEY, name)
    if current_run is _UNKNOWN or current_approved is _UNKNOWN:
        raise OSError(tr("无法读取登录启动项，未更改登录项。"))
    if current_run != before_run or current_approved != before_approved:
        raise OSError(tr("登录项刚刚被其他程序修改，未覆盖。"))
    if not check_legacy:
        return
    current_legacy = _read_quietly(RUN_KEY, RUN_VALUE)
    current_legacy_approved = _read_quietly(APPROVED_KEY, RUN_VALUE)
    if current_legacy is _UNKNOWN or current_legacy_approved is _UNKNOWN:
        raise OSError(tr("无法读取登录启动项，未更改登录项。"))
    if current_legacy != before_legacy or current_legacy_approved != before_legacy_approved:
        raise OSError(tr("登录项刚刚被其他程序修改，未覆盖。"))


def _write_named_value(subkey, kind, value, name=RUN_VALUE):
    import winreg
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, subkey) as key:
        winreg.SetValueEx(key, name, 0, kind, value)


def _restore_named_value(subkey, snapshot, written, name=RUN_VALUE):
    """Restore snapshot only while the value is still the one written by this attempt."""
    current = _read_quietly(subkey, name)
    if current is _UNKNOWN:
        return "failed"
    if written is None:
        return "same" if current == snapshot else "foreign"
    expected = None if written is _DELETED else written
    if current != expected:
        return "same" if current == snapshot else "foreign"
    if current == snapshot:
        return "same"
    try:
        if snapshot is None:
            _delete_named_value(subkey, name)
        else:
            _write_named_value(subkey, snapshot[1], snapshot[0], name)
    except OSError:
        return "failed"
    return "restored"


def _abort_windows_change(before_run, before_approved, written_run, written_approved, reason, exc,
                          name=RUN_VALUE):
    states = {
        _restore_named_value(RUN_KEY, before_run, written_run, name),
        _restore_named_value(APPROVED_KEY, before_approved, written_approved, name),
    }
    failed = "failed" in states
    if "foreign" in states and not failed:
        message = tr("无法完成登录启动设置。登录项已被其他程序修改，未再覆盖。")
    elif reason == "permission" and failed:
        message = tr("没有权限完成登录启动设置，而且无法恢复原来的登录项。")
    elif reason == "permission":
        message = tr("没有权限完成登录启动设置，已恢复原来的登录项。")
    elif reason == "readback" and failed:
        message = tr("无法读回登录启动设置，而且无法恢复原来的登录项。")
    elif reason == "readback":
        message = tr("无法读回登录启动设置，已恢复原来的登录项。")
    elif reason == "legacy" and failed:
        message = tr("无法去掉旧的登录值名，而且无法恢复这次写入前的登录项。")
    elif reason == "legacy":
        message = tr("无法去掉旧的登录值名，已恢复这次写入前的登录项。")
    elif failed:
        message = tr("无法验证登录启动设置，而且无法恢复原来的登录项。")
    else:
        message = tr("无法验证登录启动设置，已恢复原来的登录项。")
    if exc is None:
        raise OSError(message)
    raise OSError(message) from exc


def _commit_value(subkey, kind, value, before, name=RUN_VALUE):
    current = _read_quietly(subkey, name)
    if current is _UNKNOWN:
        raise OSError(tr("无法读取登录启动项，未更改登录项。"))
    if current != before:
        raise OSError(tr("登录项刚刚被其他程序修改，未覆盖。"))
    try:
        _write_named_value(subkey, kind, value, name)
    except OSError as exc:
        after = _read_quietly(subkey, name)
        if after == before:
            raise OSError(tr("没有权限修改登录启动项，登录项未更改。")) from exc
        written = (value, kind) if after is _UNKNOWN else after
        raise _PartialWrite(exc, written) from exc
    return value, kind


def _commit_delete(subkey, before, name=RUN_VALUE):
    current = _read_quietly(subkey, name)
    if current is _UNKNOWN:
        raise OSError(tr("无法读取登录启动项，未更改登录项。"))
    if current != before:
        raise OSError(tr("登录项刚刚被其他程序修改，未覆盖。"))
    try:
        _delete_named_value(subkey, name)
    except OSError as exc:
        after = _read_quietly(subkey, name)
        if after == before:
            raise OSError(tr("没有权限修改登录启动项，登录项未更改。")) from exc
        raise _PartialWrite(exc, _DELETED if after is None else after) from exc
    return _DELETED


def _confirm_windows(expected, before_run, before_approved, written_run, written_approved, name=RUN_VALUE):
    try:
        if expected == "absent":
            # Another value name may still describe a different copy. This confirm
            # only checks the name this attempt was allowed to change.
            ok = _value_state(name) == "absent"
        else:
            ok = registration_status() == expected
    except OSError as exc:
        _abort_windows_change(
            before_run, before_approved, written_run, written_approved, "readback", exc, name)
    if not ok:
        _abort_windows_change(
            before_run, before_approved, written_run, written_approved, "verify", None, name)


def _delete_approved_if_unchanged(name, snapshot):
    """Drop a disable marker only while it is still the snapshot. Failure leaves the orphan."""
    if snapshot is None:
        return
    try:
        current = _read_named_value(APPROVED_KEY, name)
    except OSError:
        return
    if current != snapshot:
        return
    try:
        _delete_named_value(APPROVED_KEY, name)
    except OSError:
        return


def _retire_legacy(before_legacy, before_legacy_approved, executable):
    """Delete the old MouseShare value when a second read still proves this portable exe.

    Returns cleared when that value is gone, or left when a different command remains.
    Raises when this executable's plain command is still registered and could not be removed.
    Does not delete REG_EXPAND_SZ and does not recreate a value that changed.
    """
    try:
        current = _read_named_value(RUN_KEY, RUN_VALUE)
    except OSError as exc:
        raise OSError(tr("无法读取旧的登录值名。")) from exc
    if current is None:
        if before_legacy is None or _owned_plain_command(before_legacy, executable):
            _delete_approved_if_unchanged(RUN_VALUE, before_legacy_approved)
        return "cleared"
    if current == before_legacy and _owned_plain_command(current, executable):
        try:
            _delete_named_value(RUN_KEY, RUN_VALUE)
            after = _read_named_value(RUN_KEY, RUN_VALUE)
        except OSError as exc:
            raise OSError(tr("无法去掉旧的登录值名。")) from exc
        if after is not None:
            raise OSError(tr("无法去掉旧的登录值名。"))
        _delete_approved_if_unchanged(RUN_VALUE, before_legacy_approved)
        return "cleared"
    if _owned_plain_command(before_legacy, executable) or _owned_plain_command(current, executable):
        raise OSError(tr("旧的登录值名已经变化，未删除它。"))
    return "left"


def _live_other_command(state):
    """True when the other Run name would still start a program at login."""
    return state in ("foreign", "current", "mismatch", "unresolved", "unproven")


def _finish_portable_enable(name, before_run, before_approved, written_run, written_approved,
                            before_legacy, before_legacy_approved):
    # Confirm the new value before removing the old one. A failed readback then
    # still has the old command to restore from, instead of deleting both.
    _confirm_windows("current", before_run, before_approved, written_run, written_approved, name)
    if name != PORTABLE_RUN_VALUE:
        return
    try:
        outcome = _retire_legacy(before_legacy, before_legacy_approved, sys.executable)
        if outcome == "left" and _live_other_command(_value_state(RUN_VALUE)):
            raise OSError(tr("旧的登录值名仍会启动程序。"))
    except OSError as exc:
        _abort_windows_change(
            before_run, before_approved, written_run, written_approved, "legacy", exc, name)


def _enable_windows(before_run, before_approved, status, name, before_legacy,
                    before_legacy_approved, check_legacy):
    if status == "current":
        return
    if status == "foreign":
        raise OSError(tr("另一份有效的 MouseShare 安装已占用登录启动，未覆盖它"))
    if status == "paired":
        raise OSError(tr("另一个登录值名已经指向这一份程序，未再登记第二个值。"))
    if status == "unresolved":
        raise OSError(tr("登录启动路径含有未能展开的环境变量，未改写它。"))
    if status == "protected":
        raise OSError(tr("无法确认这条登录命令属于这一份便携版，未迁移，也未另建一项。"))
    _require_policy_clear()
    _refuse_if_changed(
        before_run, before_approved, name, before_legacy, before_legacy_approved, check_legacy)
    import winreg
    desired = subprocess.list2cmdline(command())
    try:
        written_run = _commit_value(RUN_KEY, winreg.REG_SZ, desired, before_run, name)
    except _PartialWrite as partial:
        _abort_windows_change(
            before_run, before_approved, partial.written, None, "permission", partial.exc, name)
    try:
        written_approved = _commit_value(
            APPROVED_KEY, winreg.REG_BINARY, _APPROVED_ENABLED, before_approved, name)
    except _PartialWrite as partial:
        _abort_windows_change(
            before_run, before_approved, written_run, partial.written, "permission", partial.exc, name)
    except OSError as exc:
        _abort_windows_change(before_run, before_approved, written_run, None, "permission", exc, name)
    _finish_portable_enable(
        name, before_run, before_approved, written_run, written_approved,
        before_legacy, before_legacy_approved)


def _pair_matches(name, run, approved):
    current_run = _read_quietly(RUN_KEY, name)
    current_approved = _read_quietly(APPROVED_KEY, name)
    if current_run is _UNKNOWN or current_approved is _UNKNOWN:
        raise OSError(tr("无法读取登录启动项，未更改登录项。"))
    if current_run != run or current_approved != approved:
        raise _DisableOutcome(tr("登录项刚刚被其他程序修改，未关闭。"), "reported")


def _restore_deleted(name, run, approved):
    """Put back values removed in this attempt. A newer value is left in place."""
    run_state = _restore_named_value(RUN_KEY, run, _DELETED, name)
    approved_state = _restore_named_value(APPROVED_KEY, approved, _DELETED, name)
    return run_state, approved_state


def _raise_disable_failure(exc, restored):
    if "failed" in restored:
        outcome = "failed"
        message = tr("无法去掉这一份的登录值名，而且无法恢复这次关闭前的登录项。")
    elif "foreign" in restored:
        outcome = "foreign"
        message = tr("登录项刚刚被其他程序修改，未再覆盖。")
    else:
        outcome = "restored"
        message = tr("无法去掉这一份的登录值名，已恢复这次关闭前的登录项。")
    raise _DisableOutcome(message, outcome) from exc


def _disable_owned_login_items():
    """Remove plain REG_SZ values that launch this copy. Leave everything else.

    Each name is read again before it is deleted. A name that changed, a foreign
    command, a disabled item, and any command that is not a plain owned path are
    not deleted and are not re-enabled. If one delete fails, names already removed
    in this attempt are restored. Both names are read again at the end. Success
    means neither name would still start this copy.
    """
    names = (RUN_VALUE, PORTABLE_RUN_VALUE)
    try:
        before = {
            name: (_read_named_value(RUN_KEY, name), _read_named_value(APPROVED_KEY, name))
            for name in names
        }
    except OSError as exc:
        raise OSError(tr("无法读取登录启动项，未更改登录项。")) from exc
    for name in names:
        _pair_matches(name, *before[name])

    own = _login_value_name()
    order = (own, _other_login_value_name(own))
    targets = []
    blocked = False
    for name in order:
        run, _approved = before[name]
        if not _name_launches(name):
            continue
        if _removable_on_uncheck(name, run):
            targets.append(name)
        else:
            blocked = True
    if blocked:
        raise OSError(tr(
            "无法确认这条登录命令属于这一份程序，未关闭它。"
            "请打开任务管理器，在「启动应用」里关闭 MouseShare。"))
    if not targets:
        return

    removed = []
    try:
        for name in targets:
            run, approved = before[name]
            _pair_matches(name, run, approved)
            fresh_run = _read_named_value(RUN_KEY, name)
            fresh_approved = _read_named_value(APPROVED_KEY, name)
            if (fresh_run, fresh_approved) != (run, approved) or not _removable_on_uncheck(name, fresh_run):
                raise _DisableOutcome(tr("登录项刚刚被其他程序修改，未关闭。"), "reported")
            if not _name_launches(name):
                raise _DisableOutcome(tr("登录项刚刚被其他程序修改，未关闭。"), "reported")
            try:
                _commit_delete(RUN_KEY, run, name)
            except _PartialWrite as partial:
                restored = (_restore_named_value(RUN_KEY, run, partial.written, name),)
                _raise_disable_failure(partial.exc, restored)
            try:
                _commit_delete(APPROVED_KEY, approved, name)
            except _PartialWrite as partial:
                restored = _restore_deleted(name, run, approved)
                _raise_disable_failure(partial.exc, restored)
            except OSError as exc:
                restored = _restore_deleted(name, run, approved)
                _raise_disable_failure(exc, restored)
            if _read_named_value(RUN_KEY, name) is not None or _name_launches(name):
                restored = _restore_deleted(name, run, approved)
                _raise_disable_failure(OSError(tr("无法去掉这一份的登录值名。")), restored)
            removed.append((name, run, approved))
        for name in names:
            _read_named_value(RUN_KEY, name)
            _read_named_value(APPROVED_KEY, name)
            if _name_launches(name):
                raise OSError(tr("登录启动仍会启动这一份程序，未把它报告为已关闭。"))
    except OSError as exc:
        if not removed:
            raise
        restored = []
        for name, run, approved in reversed(removed):
            restored.extend(_restore_deleted(name, run, approved))
        outcome = getattr(exc, "outcome", None)
        if outcome == "failed":
            raise
        if outcome in ("foreign", "reported", "restored"):
            if "failed" in restored:
                raise _DisableOutcome(
                    tr("无法去掉这一份的登录值名，而且无法恢复这次关闭前的登录项。"),
                    "failed",
                ) from exc
            raise
        _raise_disable_failure(exc, restored)


def _set_windows_enabled(enabled):
    if enabled:
        _require_policy_clear()
    name = _login_value_name()
    check_legacy = name == PORTABLE_RUN_VALUE
    try:
        before_run = _read_named_value(RUN_KEY, name)
        before_approved = _read_named_value(APPROVED_KEY, name)
        before_legacy = _read_named_value(RUN_KEY, RUN_VALUE) if check_legacy else None
        before_legacy_approved = _read_named_value(APPROVED_KEY, RUN_VALUE) if check_legacy else None
        status = registration_status()
    except OSError as exc:
        raise OSError(tr("无法读取登录启动项，未更改登录项。")) from exc
    if enabled:
        _refuse_if_changed(
            before_run, before_approved, name, before_legacy, before_legacy_approved, check_legacy)
        _enable_windows(
            before_run, before_approved, status, name, before_legacy, before_legacy_approved, check_legacy)
        return
    _disable_owned_login_items()


def apply_checkbox(enabled, saved, explicit=None):
    """Persist a checkbox change. On Windows, only an explicit user change may touch login items."""
    enabled = bool(enabled)
    saved = bool(saved)
    if explicit is None:
        explicit = enabled != saved
    if not explicit:
        return
    if not _windows():
        if enabled != saved:
            set_enabled(enabled)
        return
    _set_windows_enabled(enabled)


def set_enabled(enabled):
    args = command()
    if _windows():
        _set_windows_enabled(bool(enabled))
        return
    elif sys.platform == "darwin":
        if enabled and getattr(sys, "frozen", False) and not sys.executable.startswith("/Applications/"):
            raise OSError(tr('请先把 MouseShare 拖入「应用程序」，再开启登录启动'))
        path = Path.home() / "Library/LaunchAgents/io.github.makesail.mouseshare.plist"
        if enabled:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {"Label": "io.github.makesail.mouseshare", "ProgramArguments": args,
                    "RunAtLoad": True, "ProcessType": "Interactive"}
            path.write_bytes(plistlib.dumps(data))
            os.chmod(path, 0o600)
        else:
            path.unlink(missing_ok=True)

    elif sys.platform.startswith('linux'):
        path = Path(os.environ.get('XDG_CONFIG_HOME', Path.home() / '.config')) / 'autostart/mouseshare.desktop'
        if enabled:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(desktop_entry(args), encoding='utf-8')
            path.chmod(0o600)
        else:
            path.unlink(missing_ok=True)


def desktop_entry(args):
    # Desktop Entry Exec has its own escaping rules; no shell is involved.
    def quote(arg):
        if '\n' in arg or '\r' in arg or '\0' in arg:
            raise OSError(tr('启动路径包含无效字符'))
        arg = arg.replace('%', '%%')
        for char in ('\\', '"', '`', '$'):
            arg = arg.replace(char, '\\' + char)
        return '"' + arg + '"'
    return ('[Desktop Entry]\nType=Application\nName=MouseShare\n'
            'Comment=Share keyboard, mouse, clipboard and files\nTerminal=false\n'
            'Categories=Utility;Network;\nExec=' + ' '.join(quote(a) for a in args) + '\n')
