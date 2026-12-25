# -*- coding: utf-8 -*-
"""Modbus addresses and number formats. Shared by Odoo (to check what is typed) and the factory program (to read it)."""
import re
import struct

AREAS = {"coil": 1, "discrete": 2, "holding": 3, "input": 4}  # area: Modbus read function
CLASSIC = {"0": "coil", "1": "discrete", "3": "input", "4": "holding"}
FORMATS = {  # type: (registers, struct code)
    "int16": (1, "h"), "uint16": (1, "H"), "int32": (2, "i"), "uint32": (2, "I"), "float32": (2, "f"),
    "int64": (4, "q"), "uint64": (4, "Q"), "float64": (4, "d"),
}
BIT_AREAS = ("coil", "discrete")


def parse(address):
    """(area, number on the wire, bit) of "40001", "400001", "holding:0" or "40001.3". ValueError if it is none of these."""
    text = str(address or "").strip().lower().replace(" ", "")
    match = re.fullmatch(r"(?:([a-z]+):(\d{1,5})|(\d{5,6}))(?:\.(\d{1,2}))?", text)
    if not match:
        raise ValueError("Use the number from the manual, such as 40001, or area and number, such as holding:0.")
    if match.group(1):
        area, number = match.group(1), int(match.group(2))
        if area not in AREAS:
            raise ValueError("The area must be holding, input, coil or discrete.")
    else:
        digits = match.group(3)
        area, number = CLASSIC.get(digits[0]), int(digits[1:]) - 1
        if not area:
            raise ValueError("A register number starts with 4 (holding), 3 (input), 1 (discrete input) or 0 (coil).")
        if number < 0:
            raise ValueError("Numbers in this form start at 1, so the first holding register is 40001.")
    if number > 65535:
        raise ValueError("The highest register is 65535 (465536 in the long form).")
    bit = int(match.group(4)) if match.group(4) else None
    if bit is not None and (area in BIT_AREAS or bit > 15):
        raise ValueError("A bit goes from 0 to 15 and only with holding or input registers.")
    return area, number, bit


def size(area, bit, data_type):
    """How many registers (or bits) one signal takes."""
    if area in BIT_AREAS or bit is not None or data_type in ("bool", "auto"):
        return 1
    return FORMATS[data_type][0]


def decode(words, data_type, bit=None, low_word_first=False, swap_bytes=False):
    """Turn 16-bit register values into one number."""
    if swap_bytes:
        words = [((w & 0xFF) << 8) | (w >> 8) for w in words]
    if bit is not None:
        return float((words[0] >> bit) & 1)
    if data_type in ("bool", "auto"):
        return float(words[0])
    if low_word_first:
        words = list(reversed(words))
    return float(struct.unpack(">" + FORMATS[data_type][1], b"".join(struct.pack(">H", w) for w in words))[0])
