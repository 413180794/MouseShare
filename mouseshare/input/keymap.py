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
    0xE050: 81, 0xE048: 82, 0x45: 83, 0xE035: 84, 0x37: 85, 0x4A: 86,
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

TRIGGER_BUTTONS = {
    'middle': (3, 'Middle'), 'mouse3': (3, 'Middle'), 'mb3': (3, 'Middle'), '中键': (3, 'Middle'),
    'x1': (4, 'X1'), 'mouse4': (4, 'X1'), 'mb4': (4, 'X1'), 'side1': (4, 'X1'), '侧键1': (4, 'X1'), '后退': (4, 'X1'),
    'x2': (5, 'X2'), 'mouse5': (5, 'X2'), 'mb5': (5, 'X2'), 'side2': (5, 'X2'), '侧键2': (5, 'X2'), '前进': (5, 'X2'),
}

TRIGGER_KEYS = {
    **{chr(ord('a') + i): (4 + i, chr(ord('A') + i)) for i in range(26)},
    **{str(i): (29 + i, str(i)) for i in range(1, 10)},
    '0': (39, '0'),
    **{f'f{i}': (57 + i, f'F{i}') for i in range(1, 13)},
    **{f'num{i}': (88 + i, f'Num{i}') for i in range(1, 10)},
    'num0': (98, 'Num0'),
    'num/': (84, 'NumDiv'), 'numdiv': (84, 'NumDiv'),
    'num*': (85, 'NumMul'), 'nummul': (85, 'NumMul'),
    'num-': (86, 'NumSub'), 'numsub': (86, 'NumSub'),
    'num+': (87, 'NumAdd'), 'numadd': (87, 'NumAdd'),
    'numenter': (88, 'NumEnter'),
    'num.': (99, 'NumDot'), 'numdot': (99, 'NumDot'),
    'enter': (40, 'Enter'), 'return': (40, 'Enter'),
    'esc': (41, 'Esc'), 'escape': (41, 'Esc'),
    'backspace': (42, 'Backspace'),
    'tab': (43, 'Tab'),
    'space': (44, 'Space'), '空格': (44, 'Space'),
    '`': (53, 'Grave'), '~': (53, 'Grave'), 'grave': (53, 'Grave'), 'tilde': (53, 'Grave'),
    'capslock': (57, 'CapsLock'), 'caps': (57, 'CapsLock'),
    'scrolllock': (71, 'ScrollLock'),
    'insert': (73, 'Insert'), 'ins': (73, 'Insert'),
    'home': (74, 'Home'),
    'pageup': (75, 'PageUp'), 'pgup': (75, 'PageUp'),
    'delete': (76, 'Delete'), 'del': (76, 'Delete'),
    'end': (77, 'End'),
    'pagedown': (78, 'PageDown'), 'pgdn': (78, 'PageDown'),
    'right': (79, 'Right'), 'left': (80, 'Left'), 'down': (81, 'Down'), 'up': (82, 'Up'),
}


def split_trigger_text(text: str) -> list[str]:
    if not text:
        return []
    normalized = text
    for sep in ('；', ',', '，'):
        normalized = normalized.replace(sep, ';')
    return [part.strip() for part in normalized.split(';') if part.strip()]


def parse_passthrough_triggers(tokens) -> tuple[frozenset[int], frozenset[int], list[str], list[str]]:
    buttons, keys, canonical, invalid = set(), set(), [], []
    seen = set()
    items = split_trigger_text(tokens) if isinstance(tokens, str) else list(tokens or ())
    for raw in items:
        token = str(raw).strip()
        if not token:
            continue
        lookup = token.casefold().replace(' ', '').replace('-', '').replace('_', '')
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

