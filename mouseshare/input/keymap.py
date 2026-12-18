"""USB HID usage IDs make physical keyboard positions portable across operating systems."""
WIN_SCANS = {
    0x1E: 4, 0x30: 5, 0x2E: 6, 0x20: 7, 0x12: 8, 0x21: 9, 0x22: 10,
    0x23: 11, 0x17: 12, 0x24: 13, 0x25: 14, 0x26: 15, 0x32: 16, 0x31: 17,
    0x18: 18, 0x19: 19, 0x10: 20, 0x13: 21, 0x1F: 22, 0x14: 23, 0x16: 24,
    0x2F: 25, 0x11: 26, 0x2D: 27, 0x15: 28, 0x2C: 29,
    **{0x02 + i: 30 + i for i in range(10)},
    0x1C: 40, 0x01: 41, 0x0E: 42, 0x0F: 43, 0x39: 44, 0x0C: 45, 0x0D: 46,
    0x1A: 47, 0x1B: 48, 0x2B: 49, 0x27: 51, 0x28: 52, 0x29: 53,
    0x33: 54, 0x34: 55, 0x35: 56, 0x3A: 57,
    **{0x3B + i: 58 + i for i in range(10)}, 0x57: 68, 0x58: 69,
    0xE037: 70, 0x46: 71, 0xE052: 73, 0xE047: 74, 0xE049: 75,
    0xE053: 76, 0xE04F: 77, 0xE051: 78, 0xE04D: 79, 0xE04B: 80,
    0xE050: 81, 0xE048: 82, 0xE045: 83, 0x45: 83, 0xE035: 84, 0x37: 85, 0x4A: 86,
    0x4E: 87, 0xE01C: 88, 0x4F: 89, 0x50: 90, 0x51: 91, 0x4B: 92,
    0x4C: 93, 0x4D: 94, 0x47: 95, 0x48: 96, 0x49: 97, 0x52: 98, 0x53: 99,
    0x56: 100, 0xE05D: 101,
    0x1D: 224, 0x2A: 225, 0x38: 226, 0xE05B: 227,
    0xE01D: 228, 0x36: 229, 0xE038: 230, 0xE05C: 231,
}
MAC_CODES = {
    0: 4, 11: 5, 8: 6, 2: 7, 14: 8, 3: 9, 5: 10, 4: 11, 34: 12, 38: 13,
    40: 14, 37: 15, 46: 16, 45: 17, 31: 18, 35: 19, 12: 20, 15: 21, 1: 22,
    17: 23, 32: 24, 9: 25, 13: 26, 7: 27, 16: 28, 6: 29,
    18: 30, 19: 31, 20: 32, 21: 33, 23: 34, 22: 35, 26: 36, 28: 37, 25: 38, 29: 39,
    36: 40, 53: 41, 51: 42, 48: 43, 49: 44, 27: 45, 24: 46, 33: 47, 30: 48,
    42: 49, 41: 51, 39: 52, 50: 53, 43: 54, 47: 55, 44: 56, 57: 57,
    122: 58, 120: 59, 99: 60, 118: 61, 96: 62, 97: 63, 98: 64, 100: 65,
    101: 66, 109: 67, 103: 68, 111: 69, 105: 70, 107: 71, 113: 72,
    114: 73, 115: 74, 116: 75, 117: 76, 119: 77, 121: 78, 124: 79, 123: 80,
    125: 81, 126: 82, 71: 83, 75: 84, 67: 85, 78: 86, 69: 87, 76: 88,
    83: 89, 84: 90, 85: 91, 86: 92, 87: 93, 88: 94, 89: 95, 91: 96, 92: 97,
    82: 98, 65: 99, 10: 100,
    59: 224, 56: 225, 58: 226, 55: 227, 62: 228, 60: 229, 61: 230, 54: 231,
}
HID_TO_WIN = {hid: scan for scan, hid in WIN_SCANS.items()}
HID_TO_MAC = {hid: code for code, hid in MAC_CODES.items()}

# Unambiguous Win32 virtual keys (never shared with dedicated navigation keys).
WIN_VK_DIRECT = {
    0x13: 72,   # VK_PAUSE
    0x2C: 70,   # VK_SNAPSHOT (PrintScreen)
    0x5B: 227,  # VK_LWIN
    0x5C: 231,  # VK_RWIN
    0x5D: 101,  # VK_APPS (Menu)
    0x60: 98,   # VK_NUMPAD0
    0x61: 89,   # VK_NUMPAD1
    0x62: 90,   # VK_NUMPAD2
    0x63: 91,   # VK_NUMPAD3
    0x64: 92,   # VK_NUMPAD4
    0x65: 93,   # VK_NUMPAD5
    0x66: 94,   # VK_NUMPAD6
    0x67: 95,   # VK_NUMPAD7
    0x68: 96,   # VK_NUMPAD8
    0x69: 97,   # VK_NUMPAD9
    0x6A: 85,   # VK_MULTIPLY
    0x6B: 87,   # VK_ADD
    0x6D: 86,   # VK_SUBTRACT
    0x6E: 99,   # VK_DECIMAL
    0x6F: 84,   # VK_DIVIDE
    0x90: 83,   # VK_NUMLOCK
    0xA0: 225,  # VK_LSHIFT
    0xA1: 229,  # VK_RSHIFT
    0xA2: 224,  # VK_LCONTROL
    0xA3: 228,  # VK_RCONTROL
    0xA4: 226,  # VK_LMENU
    0xA5: 230,  # VK_RMENU
}

# Unassigned Win32 virtual keys commonly injected by macro tools (e.g. AutoHotkey
# #MenuMaskKey / PowerToys) to suppress the Windows Start Menu or Alt menu bar.
MENU_MASK_VKS = frozenset({0x07, 0xE8, 0xFF})
VK_PACKET = 0xE7
KEYEVENTF_UNICODE = 0x0004
KEYEVENTF_KEYUP = 0x0002


# These units are not text we will inject on another computer. Tab and line
# feed stay allowed: macros use them as characters. The hook still owns whether
# a unit reaches this process at all.
ILLEGAL_TEXT_UNITS = frozenset({0x0000, 0x0008, 0x000D, 0x001B, 0x007F})


def classify_text_unit(unit) -> str:
    """Classify one UTF-16 code unit. The result is a label, never the unit itself."""
    if type(unit) is not int or unit < 0 or unit > 0xFFFF:
        return "invalid"
    if 0xD800 <= unit <= 0xDBFF:
        return "high"
    if 0xDC00 <= unit <= 0xDFFF:
        return "low"
    if unit in ILLEGAL_TEXT_UNITS:
        return "illegal"
    return "scalar"


def packet_hook_action(vk: int, scan: int, down: bool) -> tuple[str, int | None]:
    """Route one VK_PACKET hook event without treating the unit as a HID key.

    Key-down is a single UTF-16 unit. Key-up is swallowed so the receiver's
    own down/up pair is not typed a second time. Any other virtual key is
    not a packet.
    """
    if vk != VK_PACKET:
        return "", None
    if not down:
        return "swallow", None
    return "text", scan & 0xFFFF


def unicode_key_inputs(unit: int) -> tuple[tuple[int, int, int], tuple[int, int, int]]:
    """Return (wVk, wScan, dwFlags) for one KEYEVENTF_UNICODE down/up pair.

    wVk stays 0. The unit is wScan. KEYEVENTF_SCANCODE is not set.
    """
    unit &= 0xFFFF
    down = (0, unit, KEYEVENTF_UNICODE)
    up = (0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
    return down, up


def is_altgr_fake_ctrl(vk: int, scan: int) -> bool:
    """Return True for Windows' synthetic LCtrl prefix (scanCode 0x21D) paired with AltGr."""
    return vk in (0x11, 0xA2) and (scan & 0x2FF) == 0x21D


def decode_windows_key(vk: int, scan: int, flags: int, map_vk=None) -> int | None:
    """Decode a Win32 KBDLLHOOKSTRUCT (vkCode, scanCode, flags) to a USB HID usage ID."""
    key = WIN_VK_DIRECT.get(vk)
    if key is not None:
        return key
    extended_flag = bool(flags & 1)
    extended_scan = (scan & 0xE000) == 0xE000
    if vk == 0x10:  # VK_SHIFT
        return 229 if (scan & 0xFF) == 0x36 else 225
    if vk == 0x11:  # VK_CONTROL
        return 228 if extended_flag or extended_scan or (scan & 0x100) else 224
    if vk == 0x12:  # VK_MENU
        return 230 if extended_flag or extended_scan or (scan & 0x100) else 226
    if vk == VK_PACKET:
        # KEYEVENTF_UNICODE text: scanCode is a UTF-16 code unit, not a key position.
        return None
    if scan == 0 and vk in WIN_VK_ZERO_SCAN_NAV:
        return WIN_VK_ZERO_SCAN_NAV[vk]
    key = WIN_SCANS.get(scan | (0xE000 if extended_flag else 0))
    if key is None and map_vk is not None:
        # Some firmware / keyboard layouts omit a scan code.
        # Prefer the physical code, then ask Windows for its VK mapping.
        mapped = map_vk(vk, 4)
        extended = mapped | (0xE000 if extended_flag else 0)
        key = WIN_SCANS.get(extended, WIN_SCANS.get(mapped))
    return key

# Navigation/clear VKs when software injection omits scanCode (scanCode == 0).
WIN_VK_ZERO_SCAN_NAV = {
    0x0C: 93,   # VK_CLEAR (Numpad 5 with NumLock off)
    0x21: 75,   # VK_PRIOR (PageUp)
    0x22: 78,   # VK_NEXT (PageDown)
    0x23: 77,   # VK_END
    0x24: 74,   # VK_HOME
    0x25: 80,   # VK_LEFT
    0x26: 82,   # VK_UP
    0x27: 79,   # VK_RIGHT
    0x28: 81,   # VK_DOWN
    0x2D: 73,   # VK_INSERT
    0x2E: 76,   # VK_DELETE
}

TRIGGER_BUTTONS = {
    'rightclick': (2, 'RightClick'), 'mouseright': (2, 'RightClick'), 'rightbutton': (2, 'RightClick'),
    'rbutton': (2, 'RightClick'), 'rmb': (2, 'RightClick'), 'mouse2': (2, 'RightClick'),
    'mb2': (2, 'RightClick'), '右键': (2, 'RightClick'), '鼠标右键': (2, 'RightClick'),
    'middle': (3, 'Middle'), 'mouse3': (3, 'Middle'), 'mb3': (3, 'Middle'), 'mmb': (3, 'Middle'),
    'wheel': (3, 'Middle'), 'wheelclick': (3, 'Middle'), '中键': (3, 'Middle'),
    '鼠标中键': (3, 'Middle'), '滚轮': (3, 'Middle'), '滚轮按下': (3, 'Middle'),
    'x1': (4, 'X1'), 'mouse4': (4, 'X1'), 'mb4': (4, 'X1'), 'side1': (4, 'X1'),
    'xbutton1': (4, 'X1'), '侧键1': (4, 'X1'), '后退': (4, 'X1'), '鼠标侧键1': (4, 'X1'),
    'x2': (5, 'X2'), 'mouse5': (5, 'X2'), 'mb5': (5, 'X2'), 'side2': (5, 'X2'),
    'xbutton2': (5, 'X2'), '侧键2': (5, 'X2'), '前进': (5, 'X2'), '鼠标侧键2': (5, 'X2'),
}

TRIGGER_KEYS = {
    **{chr(ord('a') + i): (4 + i, chr(ord('A') + i)) for i in range(26)},
    **{str(i): (29 + i, str(i)) for i in range(1, 10)},
    '0': (39, '0'),
    **{f'f{i}': (57 + i, f'F{i}') for i in range(1, 13)},
    **{f'num{i}': (88 + i, f'Num{i}') for i in range(1, 10)},
    **{f'numpad{i}': (88 + i, f'Num{i}') for i in range(1, 10)},
    **{f'kp{i}': (88 + i, f'Num{i}') for i in range(1, 10)},
    **{f'小键盘{i}': (88 + i, f'Num{i}') for i in range(1, 10)},
    'num0': (98, 'Num0'), 'numpad0': (98, 'Num0'), 'kp0': (98, 'Num0'), '小键盘0': (98, 'Num0'),
    'numlock': (83, 'NumLock'), 'numlk': (83, 'NumLock'), 'nlk': (83, 'NumLock'), 'num': (83, 'NumLock'),
    'num/': (84, 'NumDiv'), 'numdiv': (84, 'NumDiv'), 'numdivide': (84, 'NumDiv'), 'numpad/': (84, 'NumDiv'), 'kp/': (84, 'NumDiv'),
    'num*': (85, 'NumMul'), 'nummul': (85, 'NumMul'), 'nummultiply': (85, 'NumMul'), 'numpad*': (85, 'NumMul'), 'kp*': (85, 'NumMul'),
    'num-': (86, 'NumSub'), 'numsub': (86, 'NumSub'), 'numsubtract': (86, 'NumSub'), 'numpad-': (86, 'NumSub'), 'kp-': (86, 'NumSub'),
    'num+': (87, 'NumAdd'), 'numadd': (87, 'NumAdd'), 'numpad+': (87, 'NumAdd'), 'kp+': (87, 'NumAdd'),
    'numenter': (88, 'NumEnter'), 'numret': (88, 'NumEnter'), 'numpadenter': (88, 'NumEnter'), 'kpenter': (88, 'NumEnter'),
    'num.': (99, 'NumDot'), 'numdot': (99, 'NumDot'), 'numdel': (99, 'NumDot'), 'numdecimal': (99, 'NumDot'), 'numpad.': (99, 'NumDot'), 'kp.': (99, 'NumDot'),
    'enter': (40, 'Enter'), 'return': (40, 'Enter'), 'ret': (40, 'Enter'), '回车': (40, 'Enter'),
    'esc': (41, 'Esc'), 'escape': (41, 'Esc'),
    'backspace': (42, 'Backspace'), 'bksp': (42, 'Backspace'), 'bs': (42, 'Backspace'), '退格': (42, 'Backspace'),
    'tab': (43, 'Tab'),
    'space': (44, 'Space'), 'spacebar': (44, 'Space'), '空格': (44, 'Space'),
    '-': (45, 'Minus'), 'minus': (45, 'Minus'), 'hyphen': (45, 'Minus'), 'dash': (45, 'Minus'), '减号': (45, 'Minus'),
    '=': (46, 'Equal'), 'equal': (46, 'Equal'), 'equals': (46, 'Equal'), '等号': (46, 'Equal'),
    '[': (47, 'LeftBracket'), 'leftbracket': (47, 'LeftBracket'), 'lbracket': (47, 'LeftBracket'), 'openbracket': (47, 'LeftBracket'), '左方括号': (47, 'LeftBracket'), '左中括号': (47, 'LeftBracket'),
    ']': (48, 'RightBracket'), 'rightbracket': (48, 'RightBracket'), 'rbracket': (48, 'RightBracket'), 'closebracket': (48, 'RightBracket'), '右方括号': (48, 'RightBracket'), '右中括号': (48, 'RightBracket'),
    '\\': (49, 'Backslash'), 'backslash': (49, 'Backslash'), '反斜杠': (49, 'Backslash'),
    ';': (51, 'Semicolon'), 'semicolon': (51, 'Semicolon'), 'semi': (51, 'Semicolon'), '分号': (51, 'Semicolon'),
    "'": (52, 'Quote'), 'quote': (52, 'Quote'), 'apostrophe': (52, 'Quote'), 'singlequote': (52, 'Quote'), '引号': (52, 'Quote'), '单引号': (52, 'Quote'),
    '`': (53, 'Grave'), '~': (53, 'Grave'), 'grave': (53, 'Grave'), 'tilde': (53, 'Grave'), 'backtick': (53, 'Grave'), '反引号': (53, 'Grave'), '波浪号': (53, 'Grave'),
    ',': (54, 'Comma'), 'comma': (54, 'Comma'), '逗号': (54, 'Comma'),
    '.': (55, 'Period'), 'period': (55, 'Period'), 'dot': (55, 'Period'), '句号': (55, 'Period'), '点': (55, 'Period'),
    '/': (56, 'Slash'), 'slash': (56, 'Slash'), 'forwardslash': (56, 'Slash'), '斜杠': (56, 'Slash'),
    'capslock': (57, 'CapsLock'), 'caps': (57, 'CapsLock'), 'cap': (57, 'CapsLock'),
    'printscreen': (70, 'PrintScreen'), 'prtsc': (70, 'PrintScreen'), 'prtscr': (70, 'PrintScreen'),
    'prtsrc': (70, 'PrintScreen'), 'prscr': (70, 'PrintScreen'), 'prt': (70, 'PrintScreen'),
    'ps': (70, 'PrintScreen'), 'print': (70, 'PrintScreen'), 'sysrq': (70, 'PrintScreen'),
    '截屏': (70, 'PrintScreen'), '打印屏幕': (70, 'PrintScreen'),
    'scrolllock': (71, 'ScrollLock'), 'scrlk': (71, 'ScrollLock'), 'scr': (71, 'ScrollLock'),
    'slk': (71, 'ScrollLock'), 'scroll': (71, 'ScrollLock'),
    'pause': (72, 'Pause'), 'break': (72, 'Pause'), 'pausebreak': (72, 'Pause'), 'pau': (72, 'Pause'), 'pb': (72, 'Pause'),
    'insert': (73, 'Insert'), 'ins': (73, 'Insert'),
    'home': (74, 'Home'), 'hm': (74, 'Home'),
    'pageup': (75, 'PageUp'), 'pgup': (75, 'PageUp'), 'pup': (75, 'PageUp'), 'pu': (75, 'PageUp'),
    'delete': (76, 'Delete'), 'del': (76, 'Delete'),
    'end': (77, 'End'),
    'pagedown': (78, 'PageDown'), 'pgdn': (78, 'PageDown'), 'pdn': (78, 'PageDown'), 'pd': (78, 'PageDown'),
    'right': (79, 'Right'), 'arrowright': (79, 'Right'), '右': (79, 'Right'), '右方向': (79, 'Right'),
    'left': (80, 'Left'), 'arrowleft': (80, 'Left'), '左': (80, 'Left'), '左方向': (80, 'Left'),
    'down': (81, 'Down'), 'arrowdown': (81, 'Down'), '下': (81, 'Down'), '下方向': (81, 'Down'),
    'up': (82, 'Up'), 'arrowup': (82, 'Up'), '上': (82, 'Up'), '上方向': (82, 'Up'),
    'menu': (101, 'Menu'), 'apps': (101, 'Menu'), 'app': (101, 'Menu'), 'contextmenu': (101, 'Menu'), '菜单': (101, 'Menu'),
    'lctrl': (224, 'LCtrl'), 'leftctrl': (224, 'LCtrl'), 'lcontrol': (224, 'LCtrl'),
    'leftcontrol': (224, 'LCtrl'), 'lctl': (224, 'LCtrl'), '左ctrl': (224, 'LCtrl'), '左control': (224, 'LCtrl'),
    'lshift': (225, 'LShift'), 'leftshift': (225, 'LShift'), 'lshft': (225, 'LShift'), '左shift': (225, 'LShift'),
    'lalt': (226, 'LAlt'), 'leftalt': (226, 'LAlt'), 'lmenu': (226, 'LAlt'), '左alt': (226, 'LAlt'),
    'lwin': (227, 'LWin'), 'leftwin': (227, 'LWin'), 'lmeta': (227, 'LWin'), 'leftmeta': (227, 'LWin'),
    'lsuper': (227, 'LWin'), 'lcmd': (227, 'LWin'), '左win': (227, 'LWin'),
    'rctrl': (228, 'RCtrl'), 'rightctrl': (228, 'RCtrl'), 'rcontrol': (228, 'RCtrl'),
    'rightcontrol': (228, 'RCtrl'), 'rctl': (228, 'RCtrl'), '右ctrl': (228, 'RCtrl'), '右control': (228, 'RCtrl'),
    'rshift': (229, 'RShift'), 'rightshift': (229, 'RShift'), 'rshft': (229, 'RShift'), '右shift': (229, 'RShift'),
    'ralt': (230, 'RAlt'), 'rightalt': (230, 'RAlt'), 'altgr': (230, 'RAlt'), 'rmenu': (230, 'RAlt'), '右alt': (230, 'RAlt'),
    'rwin': (231, 'RWin'), 'rightwin': (231, 'RWin'), 'rmeta': (231, 'RWin'), 'rightmeta': (231, 'RWin'),
    'rsuper': (231, 'RWin'), 'rcmd': (231, 'RWin'), '右win': (231, 'RWin'),
}


def split_trigger_text(text: str) -> list[str]:
    if not text:
        return []
    normalized = text.replace('；', ';').replace('，', ';')
    parts = []
    for segment in normalized.split(';'):
        stripped = segment.strip()
        if not stripped:
            continue
        if stripped == ',':
            parts.append(',')
        else:
            parts.extend(item.strip() for item in stripped.split(',') if item.strip())
    return parts


def parse_passthrough_triggers(tokens) -> tuple[frozenset[int], frozenset[int], list[str], list[str]]:
    buttons, keys, canonical, invalid = set(), set(), [], []
    seen = set()
    items = split_trigger_text(tokens) if isinstance(tokens, str) else list(tokens or ())
    for raw in items:
        token = str(raw).strip()
        if not token:
            continue
        compact = token.casefold().replace(' ', '')
        if compact in TRIGGER_BUTTONS or compact in TRIGGER_KEYS:
            lookup = compact
        else:
            lookup = compact.replace('-', '').replace('_', '')
        if lookup in TRIGGER_BUTTONS:
            code, label = TRIGGER_BUTTONS[lookup]
            buttons.add(code)
            if label not in seen:
                seen.add(label)
                canonical.append(label)
        elif lookup in TRIGGER_KEYS:
            code, label = TRIGGER_KEYS[lookup]
            keys.add(code)
            if label not in seen:
                seen.add(label)
                canonical.append(label)
        else:
            invalid.append(token)
    return frozenset(buttons), frozenset(keys), canonical, invalid

