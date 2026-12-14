"""Local persistent storage used by server lifecycle checks."""

import tempfile
from pathlib import Path


class Storage:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.firmware_dir = data_dir / "firmware"
        self.tmp_dir = data_dir / "tmp"

    def initialize(self) -> None:
        for directory in (self.data_dir, self.firmware_dir, self.tmp_dir):
            directory.mkdir(parents=True, exist_ok=True)

    def verify_ready(self) -> None:
        for directory in (self.data_dir, self.firmware_dir, self.tmp_dir):
            if not directory.is_dir():
                raise OSError("Storage directory unavailable")
            with tempfile.TemporaryFile(dir=directory) as probe:
                probe.write(b"ready")
                probe.flush()
