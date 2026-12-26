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


# ------------------------------------------------------------------ Siemens S7
S7_AREAS = {"I": 0x81, "E": 0x81, "Q": 0x82, "A": 0x82, "M": 0x83, "DB": 0x84}  # E and A are the German names of I and Q


def parse_s7(address):
    """(area, data block, byte, bit, letter) of "DB10.DBW4", "DB10.DBX0.3", "M10.2" or "IW64". The letter is X, B, W or D."""
    text = str(address or "").strip().upper().replace(" ", "").lstrip("%")
    match = re.fullmatch(r"(?:DB(\d{1,5})\.DB([XBWD])|([IEQAM])([XBWD])?)(\d{1,5})(?:\.(\d))?", text)
    if not match:
        raise ValueError("Use an S7 address such as DB10.DBW4, DB10.DBX0.3, M10.2 or IW64.")
    block, letter = int(match.group(1) or 0), match.group(2) or match.group(4) or "X"
    byte, bit = int(match.group(5)), match.group(6)
    if match.group(1) and not 1 <= block <= 65535:
        raise ValueError("The data block number goes from 1 to 65535.")
    if byte > 65535:
        raise ValueError("The byte number goes up to 65535.")
    if letter == "X" and (bit is None or int(bit) > 7):
        raise ValueError("One bit needs its number from 0 to 7, such as DB10.DBX0.3 or M10.2.")
    if letter != "X" and bit is not None:
        raise ValueError("Only a single bit has a number after the point, such as DB10.DBX0.3 or M10.2.")
    return S7_AREAS["DB" if match.group(1) else match.group(3)], block, byte, int(bit) if letter == "X" else None, letter


def s7_code(letter, data_type):
    """(bytes, struct code) for an address letter and a number format. ValueError if they don't fit together."""
    if letter == "X":
        return 1, "B"
    if data_type in (None, "", "auto", "bool"):
        if letter == "D" and data_type != "bool":
            raise ValueError("Choose the number format: 32-bit decimal for REAL, 32-bit signed for DINT.")
        return {"B": (1, "B"), "W": (2, "h" if data_type != "bool" else "H"), "D": (4, "I")}[letter]
    registers, code = FORMATS[data_type]
    if letter != "B" and registers * 2 != {"W": 2, "D": 4}[letter]:
        raise ValueError("The number format doesn't fit the address. DBW is 16 bits and DBD is 32 bits. "
                         "For 64 bits, type the first byte, such as DB10.DBB8.")
    return registers * 2, code


# ------------------------------------------------------------------ MQTT
def parse_mqtt(address):
    """(topic, place inside the message) of "plant/line1/speed" or "plant/line1/state#motor.speed"."""
    topic, sign, place = str(address or "").strip().partition("#")
    topic, place = topic.strip(), place.strip()
    if not topic or "+" in topic or "\0" in topic or (sign and (not place or topic.endswith("/"))):
        raise ValueError("Type one full topic such as plant/line1/speed, without + or #. For a value inside a JSON message, "
                         "add # and its name: plant/line1/state#motor.speed")
    return topic, place


def pick(data, place):
    """The value at "motor.speed" or "values.0" in a decoded JSON message. KeyError if there is none."""
    parts = place.split(".") if place else []
    while parts:
        if isinstance(data, list):
            if not parts[0].isdigit() or int(parts[0]) >= len(data):
                raise KeyError(place)
            data, parts = data[int(parts[0])], parts[1:]
            continue
        # a name may contain points itself, so the longest one that exists wins
        size = next((n for n in range(len(parts), 0, -1) if isinstance(data, dict) and ".".join(parts[:n]) in data), 0)
        if not size:
            raise KeyError(place)
        data, parts = data[".".join(parts[:size])], parts[size:]
    return data
