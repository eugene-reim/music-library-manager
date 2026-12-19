#!/usr/bin/env python3
import json
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
LOG = BASE / "bulk-run-all.log"


def append(text):
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(text)

for iteration in range(1, 30):
    result = subprocess.run(
        [sys.executable, str(BASE / "bulk_import.py"), "--count", "60", "--max-mb", "900", "--wait-seconds", "480"],
        capture_output=True, text=True,
    )
    output = result.stdout + ("\nSTDERR:\n" + result.stderr if result.stderr.strip() else "")
    append(output + "\n")
    print(f"iteration {iteration}: rc={result.returncode}", flush=True)
    print(result.stdout, flush=True)
    if result.returncode != 0:
        print("STOPPED WITH ERROR", flush=True)
        sys.exit(result.returncode)
    if "no unprocessed files selected" in result.stdout:
        print("ALL_DONE", flush=True)
        break
else:
    print("STOPPED AFTER ITERATION LIMIT", flush=True)
    sys.exit(2)

summary = subprocess.check_output(
    ["ssh", "-o", "BatchMode=yes", "homelab",
     "sqlite3 -readonly -json /home/eugene/Music/database/catalog.sqlite3 \"SELECT (SELECT COUNT(*) FROM files) files, (SELECT COUNT(*) FROM review_queue WHERE status='pending') pending;\""],
    text=True,
)
print(summary.strip(), flush=True)
append(summary)
