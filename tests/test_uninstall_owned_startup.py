"""Uninstall removes only the login command owned by this MouseShare.exe.

The registry here is synthetic. These tests do not open the host registry,
run an installer, or write a login item.
"""
import copy
import os
import subprocess
import sys
from pathlib import Path

import pytest

import mouseshare.startup as startup

RUN = r"Software\Microsoft\Windows\CurrentVersion\Run"
APPROVED = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
NAME = "MouseShare"
INSTALLED = r"D:\程序 文件\MouseShare\MouseShare.exe"
PORTABLE = r"E:\压缩 版\鼠标共享\MouseShare.exe"
ROOT = Path(__file__).resolve().parents[1]


class FakeWinreg:
    REG_SZ = 1
    REG_EXPAND_SZ = 2
    REG_BINARY = 3
    REG_DWORD = 4
    HKEY_CURRENT_USER = 1
    HKEY_LOCAL_MACHINE = 2
    KEY_SET_VALUE = 2

    def __init__(self):
        self.values = {}
        self.opened = []
        self.fail_read = False
        self.fail_delete = False
        self.missing_key = False

    def OpenKey(self, root, subkey, *args):
        self.opened.append((root, subkey))
        if self.missing_key:
            raise FileNotFoundError(subkey)
        if root != self.HKEY_CURRENT_USER or subkey != RUN:
            raise AssertionError((root, subkey))
        if self.fail_read and self.KEY_SET_VALUE not in args:
            raise PermissionError("read")
        if self.fail_delete and self.KEY_SET_VALUE in args:
            raise PermissionError("delete")
        return _Key(self, subkey)

    def QueryValueEx(self, key, name):
        try:
            return self.values[(key.subkey, name)]
        except KeyError:
            raise FileNotFoundError(name) from None

    def DeleteValue(self, key, name):
        try:
            del self.values[(key.subkey, name)]
        except KeyError:
            raise FileNotFoundError(name) from None

    def SetValueEx(self, *args):
        raise AssertionError("created or replaced a value")

    def CreateKey(self, *args):
        raise AssertionError("created a key")


class _Key:
    def __init__(self, reg, subkey):
        self.reg = reg
        self.subkey = subkey

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _quoted(path, *args):
    return subprocess.list2cmdline([path, *args])


def _case(name, value, expect, kind="sz", approved=None):
    return {"name": name, "value": value, "kind": kind, "expect": expect, "approved": approved}


CASES = [
    _case("own quoted chinese spaces", _quoted(INSTALLED, "--minimized"), "deleted"),
    _case("own without arguments", _quoted(INSTALLED), "deleted"),
    _case("own different arguments", _quoted(INSTALLED, "--demo"), "deleted"),
    _case("own unquoted path without spaces", r"D:\MouseShare\MouseShare.exe --minimized", "deleted"),
    _case(
        "own case difference",
        _quoted(r"d:\程序 文件\mouseshare\mouseshare.exe", "--minimized"),
        "deleted",
    ),
    _case("own forward slashes", _quoted(r"D:/程序 文件/MouseShare/MouseShare.exe", "--minimized"), "deleted"),
    _case(
        "own parent segment",
        _quoted(r"D:\程序 文件\MouseShare\unused\..\MouseShare.exe", "--minimized"),
        "deleted",
    ),
    _case("portable other directory", _quoted(PORTABLE, "--minimized"), "kept"),
    _case("similar prefix extra directory", _quoted(r"D:\程序 文件\MouseShare Extra\MouseShare.exe", "--minimized"), "kept"),
    _case("similar prefix MouseShare2", _quoted(r"D:\程序 文件\MouseShare2\MouseShare.exe", "--minimized"), "kept"),
    _case("similar prefix MouseShareX", _quoted(r"D:\程序 文件\MouseShareX\MouseShare.exe", "--minimized"), "kept"),
    _case("similar file suffix", _quoted(r"D:\程序 文件\MouseShare\MouseShare.exe.bak", "--minimized"), "kept"),
    _case("similar dotted suffix", _quoted(r"D:\程序 文件\MouseShare\MouseShare.exe.extra", "--minimized"), "kept"),
    _case("stale other directory", _quoted(r"D:\已经 删除\MouseShare.exe", "--minimized"), "kept"),
    _case("unquoted spaces do not match", r"D:\程序 文件\MouseShare\MouseShare.exe --minimized", "kept"),
    _case("unbalanced quote", '"D:\\程序 文件\\MouseShare\\MouseShare.exe --minimized', "kept"),
    _case("short path", _quoted(r"D:\PROGRA~1\MouseShare\MouseShare.exe", "--minimized"), "kept"),
    _case("extended path", _quoted(r"\\?\D:\程序 文件\MouseShare\MouseShare.exe", "--minimized"), "kept"),
    _case("trailing separator", '"D:\\程序 文件\\MouseShare\\MouseShare.exe\\\\" --minimized', "kept"),
    _case(
        "parent segment to another directory",
        _quoted(r"D:\程序 文件\MouseShare\..\MouseShare Extra\MouseShare.exe", "--minimized"),
        "kept",
    ),
    _case("relative name", "MouseShare.exe --minimized", "kept"),
    _case("empty command", "", "kept"),
    _case("blank command", "   ", "kept"),
    _case("foreign exe with our path as an argument", _quoted(PORTABLE, INSTALLED), "kept"),
    # REG_EXPAND_SZ is not proof. Windows uppercases environment names with Unicode
    # case mapping, so an ASCII lookup can select a variable that launches another copy.
    _case("quoted expand to this install", '"%InstallDir%\\MouseShare\\MouseShare.exe" --minimized', "kept", "expand"),
    _case("unquoted expand without spaces", r"%PlainDir%\MouseShare\MouseShare.exe --minimized", "kept", "expand"),
    _case("expand variable case", '"%installdir%\\MouseShare\\MouseShare.exe" --minimized', "kept", "expand"),
    _case("unquoted expand gains spaces", r"%InstallDir%\MouseShare\MouseShare.exe --minimized", "kept", "expand"),
    _case("unresolved variable", r'"%MissingDir%\MouseShare\MouseShare.exe" --minimized', "kept", "expand"),
    _case("expand to portable", r'"%PortableDir%\MouseShare.exe" --minimized', "kept", "expand"),
    _case("reg sz is not expanded", r'"%InstallDir%\MouseShare\MouseShare.exe" --minimized', "kept", "sz"),
    _case("binary value", b"\x01\x02", "kept", "binary"),
    _case("dword value", 1, "kept", "dword"),
    _case("own while disabled", _quoted(INSTALLED, "--minimized"), "deleted", approved=bytes((3, 0, 0, 0))),
    _case("own while disabled odd one", _quoted(INSTALLED, "--minimized"), "deleted", approved=bytes((1, 9))),
    _case("own while approved even", _quoted(INSTALLED, "--minimized"), "deleted", approved=bytes((2, 0, 0, 0))),
    _case("portable while disabled", _quoted(PORTABLE, "--minimized"), "kept", approved=bytes((3, 4, 5))),
    _case("not registered", None, "absent"),
    _case("not registered with orphan marker", None, "absent", approved=bytes((3, 0))),
]


def _own_app(case):
    if case["name"] == "own unquoted path without spaces":
        return r"D:\MouseShare\MouseShare.exe"
    if case["name"] == "unquoted expand without spaces":
        return r"D:\Plain\MouseShare\MouseShare.exe"
    return INSTALLED


def _kind(fake, label):
    return {"sz": fake.REG_SZ, "expand": fake.REG_EXPAND_SZ, "binary": fake.REG_BINARY, "dword": fake.REG_DWORD}[label]


def legacy_uninsdeletevalue(values):
    """Model of Inno Setup uninsdeletevalue: delete the value name, ignore its data."""
    key = (RUN, NAME)
    if key not in values:
        return "absent"
    del values[key]
    return "deleted"


@pytest.fixture
def reg(monkeypatch):
    fake = FakeWinreg()
    monkeypatch.setitem(sys.modules, "winreg", fake)
    monkeypatch.setattr(startup, "_windows", lambda: True)
    monkeypatch.setattr(startup.sys, "frozen", True, raising=False)
    monkeypatch.setattr(startup.sys, "executable", INSTALLED, raising=False)
    monkeypatch.setenv("InstallDir", r"D:\程序 文件")
    monkeypatch.setenv("PlainDir", r"D:\Plain")
    monkeypatch.setenv("PortableDir", r"E:\压缩 版\鼠标共享")
    return fake


def _load(fake, case):
    fake.values[(RUN, "MouseShareExtra")] = ("leave-this-name", fake.REG_SZ)
    if case["approved"] is not None:
        fake.values[(APPROVED, NAME)] = (case["approved"], fake.REG_BINARY)
    if case["value"] is not None:
        fake.values[(RUN, NAME)] = (case["value"], _kind(fake, case["kind"]))


@pytest.mark.parametrize("case", CASES, ids=[item["name"] for item in CASES])
def test_uninstall_keeps_commands_it_does_not_own(case, reg, monkeypatch):
    if case["name"] == "own unquoted path without spaces":
        monkeypatch.setattr(startup.sys, "executable", r"D:\MouseShare\MouseShare.exe", raising=False)
    _load(reg, case)
    before = copy.deepcopy(reg.values)
    legacy_values = copy.deepcopy(reg.values)
    legacy = legacy_uninsdeletevalue(legacy_values)
    result = startup.release_owned_login_startup(_own_app(case))

    assert result == case["expect"]
    assert legacy == ("absent" if case["value"] is None else "deleted")
    assert reg.values.get((RUN, "MouseShareExtra")) == ("leave-this-name", reg.REG_SZ)
    assert legacy_values.get((RUN, "MouseShareExtra")) == ("leave-this-name", reg.REG_SZ)
    assert reg.values.get((APPROVED, NAME)) == before.get((APPROVED, NAME))
    assert legacy_values.get((APPROVED, NAME)) == before.get((APPROVED, NAME))
    if case["expect"] == "kept":
        assert reg.values[(RUN, NAME)] == before[(RUN, NAME)]
        assert (RUN, NAME) not in legacy_values
    elif case["expect"] == "deleted":
        assert (RUN, NAME) not in reg.values
        assert (RUN, NAME) not in legacy_values
    else:
        assert (RUN, NAME) not in reg.values
        assert (RUN, NAME) not in legacy_values
    assert all(root == reg.HKEY_CURRENT_USER and subkey == RUN for root, subkey in reg.opened)


def _other_file(name, installed, registered):
    return {"name": name, "installed": installed, "registered": registered}


# str.casefold() collapses every pair below. ß/ss, ﬁ/fi and Kelvin stay different files.
# Final sigma is kept because this comparison does not guess a Windows uppercase table.
OTHER_FILES = [
    _other_file("sharp s", r"C:\Straße\MouseShare\MouseShare.exe", r"C:\Strasse\MouseShare\MouseShare.exe"),
    _other_file("sharp s swapped", r"C:\Strasse\MouseShare\MouseShare.exe", r"C:\Straße\MouseShare\MouseShare.exe"),
    _other_file("kelvin", "C:\\\u212aelvin\\MouseShare\\MouseShare.exe", r"C:\Kelvin\MouseShare\MouseShare.exe"),
    _other_file("kelvin swapped", r"C:\Kelvin\MouseShare\MouseShare.exe", "C:\\\u212aelvin\\MouseShare\\MouseShare.exe"),
    _other_file("ligature", "C:\\ﬁle\\MouseShare\\MouseShare.exe", r"C:\file\MouseShare\MouseShare.exe"),
    _other_file("ligature swapped", r"C:\file\MouseShare\MouseShare.exe", "C:\\ﬁle\\MouseShare\\MouseShare.exe"),
    # Final sigma and sigma are the same character on NTFS. This comparison does not
    # guess that table, so a difference here is kept rather than deleted.
    _other_file("final sigma", r"C:\ςigma\MouseShare\MouseShare.exe", r"C:\σigma\MouseShare\MouseShare.exe"),
]


@pytest.mark.parametrize("pair", OTHER_FILES, ids=[item["name"] for item in OTHER_FILES])
def test_unicode_casefold_does_not_delete_another_file(pair, reg):
    command = _quoted(pair["registered"], "--minimized")
    _load(reg, _case(pair["name"], command, "kept", approved=bytes((3, 9))))
    left = startup._windows_path_key(pair["installed"])
    right = startup._windows_path_key(pair["registered"])
    assert left is not None and right is not None and left != right
    assert startup.release_owned_login_startup(pair["installed"]) == "kept"
    assert reg.values[(RUN, NAME)] == (command, reg.REG_SZ)
    assert reg.values[(APPROVED, NAME)] == (bytes((3, 9)), reg.REG_BINARY)
    assert reg.values[(RUN, "MouseShareExtra")] == ("leave-this-name", reg.REG_SZ)
    assert all(root == reg.HKEY_CURRENT_USER and subkey == RUN for root, subkey in reg.opened)


def test_identical_non_ascii_still_matches_ascii_case(reg):
    installed = r"C:\Straße\MouseShare\MouseShare.exe"
    command = _quoted(r"c:\straße\mouseshare\mouseshare.exe", "--minimized")
    _load(reg, _case("own ascii case", command, "deleted", approved=bytes((1, 0))))
    assert startup._windows_path_key(installed) == startup._windows_path_key(
        r"c:\straße\mouseshare\mouseshare.exe")
    assert startup.release_owned_login_startup(installed) == "deleted"
    assert (RUN, NAME) not in reg.values
    assert reg.values[(APPROVED, NAME)] == (bytes((1, 0)), reg.REG_BINARY)
    assert reg.values[(RUN, "MouseShareExtra")] == ("leave-this-name", reg.REG_SZ)


def test_casefolded_environment_name_does_not_select_another_variable(reg, monkeypatch):
    monkeypatch.delenv("Straße", raising=False)
    monkeypatch.delenv("ﬁledir", raising=False)
    monkeypatch.delenv("\u212aelvinDir", raising=False)
    monkeypatch.setenv("STRASSE", r"D:\程序 文件")
    monkeypatch.setenv("filedir", r"D:\程序 文件")
    monkeypatch.setenv("KelvinDir", r"D:\程序 文件")
    marker = bytes((3, 2))
    for command in (
        r'"%Straße%\MouseShare\MouseShare.exe" --minimized',
        '"%ﬁledir%\\MouseShare\\MouseShare.exe" --minimized',
        '"%\u212aelvinDir%\\MouseShare\\MouseShare.exe" --minimized',
    ):
        reg.values.clear()
        reg.opened.clear()
        _load(reg, _case("env-fold", command, "kept", "expand", marker))
        assert startup.release_owned_login_startup(INSTALLED) == "kept", command
        assert reg.values[(RUN, NAME)] == (command, reg.REG_EXPAND_SZ)
        assert reg.values[(APPROVED, NAME)] == (marker, reg.REG_BINARY)


def test_expand_sz_is_kept_even_when_the_variable_text_matches(reg, monkeypatch):
    monkeypatch.setenv("Straße", r"D:\程序 文件")
    command = r'"%Straße%\MouseShare\MouseShare.exe" --minimized'
    _load(reg, _case("env-exact", command, "kept", "expand", bytes((2, 0))))
    assert startup.release_owned_login_startup(INSTALLED) == "kept"
    assert reg.values[(RUN, NAME)] == (command, reg.REG_EXPAND_SZ)
    assert reg.values[(APPROVED, NAME)] == (bytes((2, 0)), reg.REG_BINARY)


def test_value_replaced_before_delete_is_kept(reg):
    own = _quoted(INSTALLED, "--minimized")
    other = _quoted(PORTABLE, "--minimized")
    _load(reg, _case("swap", own, "kept", approved=bytes((3, 1))))
    reads = {"n": 0}
    original = reg.QueryValueEx

    def query(key, name):
        reads["n"] += 1
        if reads["n"] == 2 and name == NAME:
            reg.values[(RUN, NAME)] = (other, reg.REG_SZ)
        return original(key, name)

    reg.QueryValueEx = query
    assert startup.release_owned_login_startup(INSTALLED) == "kept"
    assert reg.values[(RUN, NAME)] == (other, reg.REG_SZ)
    assert reg.values[(APPROVED, NAME)] == (bytes((3, 1)), reg.REG_BINARY)
    assert reg.values[(RUN, "MouseShareExtra")] == ("leave-this-name", reg.REG_SZ)


def test_environment_changed_before_delete_is_kept(reg, monkeypatch):
    command = r'"%InstallDir%\MouseShare\MouseShare.exe" --minimized'
    _load(reg, _case("env-swap", command, "kept", "expand", bytes((3, 4))))
    reads = {"n": 0}
    original = reg.QueryValueEx

    def query(key, name):
        reads["n"] += 1
        if reads["n"] == 2 and name == NAME:
            monkeypatch.setenv("InstallDir", r"E:\别处")
        return original(key, name)

    reg.QueryValueEx = query
    assert startup.release_owned_login_startup(INSTALLED) == "kept"
    assert reg.values[(RUN, NAME)] == (command, reg.REG_EXPAND_SZ)
    assert reg.values[(APPROVED, NAME)] == (bytes((3, 4)), reg.REG_BINARY)


def test_confirming_read_failure_keeps_the_value(reg):
    command = _quoted(INSTALLED, "--minimized")
    _load(reg, _case("second-read", command, "kept", approved=bytes((3,))))
    reads = {"n": 0}
    original = reg.QueryValueEx

    def query(key, name):
        reads["n"] += 1
        if reads["n"] >= 2 and name == NAME:
            raise PermissionError("second read")
        return original(key, name)

    reg.QueryValueEx = query
    assert startup.release_owned_login_startup(INSTALLED) == "kept"
    assert reg.values[(RUN, NAME)] == (command, reg.REG_SZ)
    assert reg.values[(APPROVED, NAME)] == (bytes((3,)), reg.REG_BINARY)


def test_ambiguous_environment_values_are_kept(reg, monkeypatch):
    monkeypatch.setenv("installdir", r"E:\其他目录")
    if os.environ.get("InstallDir") == os.environ.get("installdir"):
        pytest.skip("this host folds environment names")
    command = r'"%InstallDir%\MouseShare\MouseShare.exe" --minimized'
    _load(reg, _case("ambiguous", command, "kept", "expand", bytes((3, 1))))
    assert startup.release_owned_login_startup(INSTALLED) == "kept"
    assert reg.values[(RUN, NAME)][0] == command
    assert reg.values[(APPROVED, NAME)][0] == bytes((3, 1))


def test_read_and_delete_failures_keep_the_value(reg):
    command = _quoted(INSTALLED, "--minimized")
    _load(reg, _case("read", command, "kept", approved=bytes((3,))))
    reg.fail_read = True
    assert startup.release_owned_login_startup(INSTALLED) == "kept"
    assert reg.values[(RUN, NAME)][0] == command

    reg.fail_read = False
    reg.fail_delete = True
    assert startup.release_owned_login_startup(INSTALLED) == "kept"
    assert reg.values[(RUN, NAME)][0] == command
    assert reg.values[(APPROVED, NAME)][0] == bytes((3,))


def test_release_does_not_stat_or_run_off_windows(reg, monkeypatch):
    def fail_stat(self):
        raise AssertionError("touched the disk")

    monkeypatch.setattr(startup.Path, "is_file", fail_stat)
    _load(reg, _case("stat", _quoted(INSTALLED, "--minimized"), "deleted"))
    assert startup.release_owned_login_startup(INSTALLED) == "deleted"
    monkeypatch.setattr(startup, "_windows", lambda: False)
    _load(reg, _case("off", _quoted(INSTALLED, "--minimized"), "kept"))
    opened = len(reg.opened)
    assert startup.release_owned_login_startup(INSTALLED) == "kept"
    assert len(reg.opened) == opened
    assert reg.values[(RUN, NAME)][0] == _quoted(INSTALLED, "--minimized")


def test_absent_value_is_not_created(reg):
    assert startup.release_owned_login_startup(INSTALLED) == "absent"
    assert reg.values == {}
    reg.missing_key = True
    reg.values[(APPROVED, NAME)] = (bytes((3,)), reg.REG_BINARY)
    assert startup.release_owned_login_startup(INSTALLED) == "absent"
    assert (RUN, NAME) not in reg.values
    assert reg.values[(APPROVED, NAME)][0] == bytes((3,))


def test_uninstall_flag_returns_before_startup(reg, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    foreign = _quoted(PORTABLE, "--minimized")
    _load(reg, _case("cli", foreign, "kept", approved=bytes((3, 7))))
    monkeypatch.setattr(sys, "argv", [INSTALLED, startup.RELEASE_OWNED_LOGIN_ARG, "--minimized"])

    def fail(*args, **kwargs):
        raise AssertionError("uninstall flag continued into normal startup")

    monkeypatch.setattr("mouseshare.app.QApplication", fail)
    monkeypatch.setattr("mouseshare.app.Settings", fail)
    monkeypatch.setattr("mouseshare.app.set_language", fail)
    monkeypatch.setattr("mouseshare.app.relaunch_as_admin", fail)
    from mouseshare.app import main
    assert main() == 0
    assert reg.values[(RUN, NAME)][0] == foreign
    assert reg.values[(APPROVED, NAME)][0] == bytes((3, 7))

    reg.values[(RUN, NAME)] = (_quoted(INSTALLED, "--minimized"), reg.REG_SZ)
    assert main() == 0
    assert (RUN, NAME) not in reg.values
    assert reg.values[(APPROVED, NAME)][0] == bytes((3, 7))


def test_installer_script_no_longer_deletes_by_name():
    text = (ROOT / "packaging" / "windows.iss").read_text(encoding="utf-8")
    code = text.split("[Code]", 1)[1]
    assert '#define AppVersion "0.7.13"' in text
    assert "PrivilegesRequired=admin" in text
    assert "uninsdeletevalue" not in text
    assert "UninstallLogMode" not in text
    assert "StartupApproved" not in text
    assert "RegDelete" not in text.lower()
    assert "regwrite" not in text.lower()
    assert startup.RELEASE_OWNED_LOGIN_ARG in code
    assert code.count(startup.RELEASE_OWNED_LOGIN_ARG) == 1
    assert "usUninstall" in code
    assert "FileExists" in code
    assert "HKLM" not in text
    assert 'Subkey: "Software\\Classes\\Directory\\Background\\shell\\MouseSharePaste"' in text
    assert 'Subkey: "Software\\Classes\\Directory\\shell\\MouseSharePaste"' in text
    stripped = []
    index = 0
    while index < len(code):
        if code.startswith("//", index):
            newline = code.find("\n", index)
            index = len(code) if newline < 0 else newline
            continue
        if code[index] == "'":
            index += 1
            while index < len(code) and code[index] != "'":
                index += 1
            index += 1
            continue
        stripped.append(code[index])
        index += 1
    words = __import__("re").findall(r"[A-Za-z_]+", "".join(stripped))
    assert words.count("begin") == words.count("end") == 1
    assert "CurUninstallStepChanged" in words
    app = (ROOT / "mouseshare" / "app.py").read_text(encoding="utf-8")
    source = (ROOT / "mouseshare" / "startup.py").read_text(encoding="utf-8")
    assert source.count(startup.RELEASE_OWNED_LOGIN_ARG) == 1
    assert startup.RELEASE_OWNED_LOGIN_ARG not in app
    assert "RELEASE_OWNED_LOGIN_ARG in sys.argv[1:]" in app


def test_unicode_environment_collision_cannot_delete_an_expandable_value(reg, monkeypatch):
    monkeypatch.setenv("filedir", r"E:\压缩 版\鼠标共享")
    monkeypatch.setenv("ﬁledir", r"D:\程序 文件")
    monkeypatch.setenv("STRASSE", r"E:\压缩 版\鼠标共享")
    monkeypatch.setenv("Straße", r"D:\程序 文件")
    marker = bytes((3, 9))
    commands = (
        r'"%filedir%\MouseShare.exe" --minimized',
        r'"%ﬁledir%\MouseShare.exe" --minimized',
        r'"%STRASSE%\MouseShare\MouseShare.exe" --minimized',
        r'"%Straße%\MouseShare\MouseShare.exe" --minimized',
    )
    for command in commands:
        reg.values.clear()
        reg.opened.clear()
        _load(reg, _case("unicode-env", command, "kept", "expand", marker))
        assert startup.release_owned_login_startup(INSTALLED) == "kept", command
        assert reg.values[(RUN, NAME)] == (command, reg.REG_EXPAND_SZ)
        assert reg.values[(APPROVED, NAME)] == (marker, reg.REG_BINARY)
        assert reg.values[(RUN, "MouseShareExtra")] == ("leave-this-name", reg.REG_SZ)


def test_release_keeps_another_copys_portable_value(reg):
    own = _quoted(INSTALLED, "--minimized")
    other = _quoted(PORTABLE, "--minimized")
    marker = bytes((3, 4, 5))
    _load(reg, _case("both", own, "deleted", approved=bytes((2, 0))))
    reg.values[(RUN, startup.PORTABLE_RUN_VALUE)] = (other, reg.REG_SZ)
    reg.values[(APPROVED, startup.PORTABLE_RUN_VALUE)] = (marker, reg.REG_BINARY)
    legacy = copy.deepcopy(reg.values)
    assert legacy_uninsdeletevalue(legacy) == "deleted"
    assert (RUN, NAME) not in legacy
    assert legacy[(RUN, startup.PORTABLE_RUN_VALUE)] == (other, reg.REG_SZ)
    assert startup.release_owned_login_startup(INSTALLED) == "kept"
    assert (RUN, NAME) not in reg.values
    assert reg.values[(RUN, startup.PORTABLE_RUN_VALUE)] == (other, reg.REG_SZ)
    assert reg.values[(APPROVED, startup.PORTABLE_RUN_VALUE)] == (marker, reg.REG_BINARY)
    assert reg.values[(APPROVED, NAME)] == (bytes((2, 0)), reg.REG_BINARY)
    assert all(root == reg.HKEY_CURRENT_USER and subkey == RUN for root, subkey in reg.opened)


def test_release_deletes_both_plain_names_when_both_are_this_exe(reg):
    own = _quoted(INSTALLED, "--minimized")
    reg.values[(RUN, NAME)] = (own, reg.REG_SZ)
    reg.values[(RUN, startup.PORTABLE_RUN_VALUE)] = (own, reg.REG_SZ)
    reg.values[(APPROVED, startup.PORTABLE_RUN_VALUE)] = (bytes((9,)), reg.REG_BINARY)
    assert startup.release_owned_login_startup(INSTALLED) == "deleted"
    assert (RUN, NAME) not in reg.values
    assert (RUN, startup.PORTABLE_RUN_VALUE) not in reg.values
    assert reg.values[(APPROVED, startup.PORTABLE_RUN_VALUE)] == (bytes((9,)), reg.REG_BINARY)


def test_release_keeps_expand_sz_on_the_portable_name(reg, monkeypatch):
    monkeypatch.setenv("InstallDir", r"D:\程序 文件")
    command = r'"%InstallDir%\MouseShare\MouseShare.exe" --minimized'
    reg.values[(RUN, startup.PORTABLE_RUN_VALUE)] = (command, reg.REG_EXPAND_SZ)
    assert startup.release_owned_login_startup(INSTALLED) == "kept"
    assert reg.values[(RUN, startup.PORTABLE_RUN_VALUE)] == (command, reg.REG_EXPAND_SZ)


def test_portable_login_survives_legacy_uninstall(reg):
    # v0.7.10 used uninsdeletevalue for the literal "MouseShare" Run value.
    # Simulate that uninstall without requiring git history in a source archive.
    command = _quoted(PORTABLE, "--minimized")
    reg.values[(RUN, NAME)] = (_quoted(INSTALLED, "--minimized"), reg.REG_SZ)
    reg.values[(RUN, startup.PORTABLE_RUN_VALUE)] = (command, reg.REG_SZ)
    del reg.values[(RUN, "MouseShare")]
    assert reg.values[(RUN, startup.PORTABLE_RUN_VALUE)] == (command, reg.REG_SZ)
