"""Synthetic ESP image for unit and container tests."""

import hashlib
import struct
import zlib


def image_bytes(version="1.0", signed=False):
    header = bytearray(24)
    header[0:2] = bytes([0xE9, 1])
    header[23] = 1
    data = bytearray(256)
    struct.pack_into("<I", data, 0, 0xABCD5432)
    data[16 : 16 + len(version)] = version.encode()
    result = bytes(header) + struct.pack("<II", 0x3F400020, len(data)) + bytes(data)
    checksum = 0xEF
    for byte in data:
        checksum ^= byte
    result += b"\0" * ((15 - len(result) % 16) % 16) + bytes([checksum])
    result += hashlib.sha256(result).digest()
    if signed:
        block = bytearray(1216)
        block[:2] = bytes([0xE7, 2])
        struct.pack_into("<I", block, 1196, zlib.crc32(block[:1196]))
        result += b"\xff" * (-len(result) % 4096) + block + b"\xff" * (4096 - 1216)
    return result
