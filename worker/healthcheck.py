#!/usr/bin/env python3
import fcntl
import os
import sys
from pathlib import Path

LOCK_NAME = "catalog-worker.lock"


def lock_path_from_env() -> Path:
    return Path(os.environ.get("MUSIC_CONFIG_DIR", "/config")) / LOCK_NAME


def lock_is_held(lock_path: Path) -> bool:
    if not lock_path.is_file():
        return False
    try:
        with lock_path.open("r+") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def main() -> int:
    return 0 if lock_is_held(lock_path_from_env()) else 1


if __name__ == "__main__":
    sys.exit(main())
