"""Validate complete ESP application images and publish immutable artifacts."""

import hashlib
import os
import stat
import struct
import zlib
from pathlib import Path

from app.errors import APIError
from app.schemas import ReleaseMetadata

CHIPS = {
    0: "esp32",
    2: "esp32s2",
    5: "esp32c3",
    9: "esp32s3",
    12: "esp32c2",
    13: "esp32c6",
    16: "esp32h2",
    18: "esp32p4",
}


def validate_artifact(path: Path, metadata: ReleaseMetadata) -> dict:
    def invalid():
        raise APIError(422, "invalid_firmware")

    with path.open("rb") as image:
        header = image.read(24)
        if len(header) != 24 or header[0] != 0xE9 or not 1 <= header[1] <= 16:
            invalid()
        chip = CHIPS.get(struct.unpack_from("<H", header, 12)[0])
        if chip is None or chip != metadata.chip or header[23] not in (0, 1):
            invalid()
        checksum = 0xEF
        version = None
        for index in range(header[1]):
            segment_header = image.read(8)
            if len(segment_header) != 8:
                invalid()
            length = struct.unpack_from("<I", segment_header, 4)[0]
            address = struct.unpack_from("<I", segment_header)[0]
            if (
                not length and (index == 0 or address != 0)
            ) or length > path.stat().st_size - image.tell():
                invalid()
            remaining = length
            while remaining:
                chunk = image.read(min(65536, remaining))
                if not chunk:
                    invalid()
                if index == 0 and remaining == length:
                    if len(chunk) < 256 or struct.unpack_from("<I", chunk)[0] != 0xABCD5432:
                        invalid()
                    try:
                        version = chunk[16:48].split(b"\0", 1)[0].decode("utf-8")
                    except UnicodeError:
                        invalid()
                for byte in chunk:
                    checksum ^= byte
                remaining -= len(chunk)
        padding = (15 - image.tell() % 16) % 16
        if image.read(padding) != b"\0" * padding or image.read(1) != bytes([checksum]):
            invalid()
        end = image.tell()
        if header[23]:
            digest = image.read(32)
            with path.open("rb") as source:
                hasher = hashlib.sha256()
                remaining = end
                while remaining:
                    chunk = source.read(min(65536, remaining))
                    hasher.update(chunk)
                    remaining -= len(chunk)
            if digest != hasher.digest():
                invalid()
        # A signature block follows alignment padding. Its cryptographic trust is
        # checked by the device; server validation preserves its exact bytes.
        tail = image.read(8193)
        if tail:
            position = image.tell() - len(tail)
            alignment = (-position) % 4096
            if (
                len(tail) != alignment + 4096
                or tail[:alignment] != b"\xff" * alignment
                or tail[alignment] != 0xE7
            ):
                invalid()
            for offset in range(0, 3 * 1216, 1216):
                block = tail[alignment + offset : alignment + offset + 1216]
                if block == b"\xff" * 1216:
                    continue
                if (
                    len(block) != 1216
                    or block[0] != 0xE7
                    or block[1] not in (2, 3)
                    or struct.unpack_from("<I", block, 1196)[0] != zlib.crc32(block[:1196])
                ):
                    invalid()
        if version != metadata.version:
            raise APIError(422, "firmware_metadata_mismatch")
    return {
        "verified": {"chip": chip, "version": version},
        "declared": ["product", "hardware_revision", "ota_layout", "signing_profile", "build"],
        "signature_verification": "device",
    }


def publish_artifact(staged: Path, destination: Path, expected_hash: str) -> None:
    try:
        os.link(staged, destination)
    except FileExistsError:
        stored = destination.lstat()
        if not stat.S_ISREG(stored.st_mode) or stored.st_size != staged.stat().st_size:
            raise APIError(503, "artifact_corrupt") from None
        hasher = hashlib.sha256()
        with destination.open("rb") as existing:
            while chunk := existing.read(65536):
                hasher.update(chunk)
        if hasher.hexdigest() != expected_hash:
            raise APIError(503, "artifact_corrupt") from None
    if os.name == "posix":
        descriptor = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
