#!/usr/bin/env python3
import argparse
import csv
import hashlib
import json
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

BASE = Path(__file__).resolve().parent
SOURCE = Path("/home/eugene/Downloads/MusicDownloader")
LEDGER = BASE / "migration-ledger.csv"
LOG = BASE / "bulk-import.log"
AUDIO = {".flac", ".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".aiff", ".aif"}
REMOTE = "homelab"
INBOX = "/home/eugene/Music/inbox"
DB = "/home/eugene/Music/database/catalog.sqlite3"


def log(message):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {message}"
    print(line, flush=True)
    with LOG.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def load_ledger():
    if not LEDGER.exists():
        return []
    with LEDGER.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def ssh(command, input_text=None, timeout=60):
    result = subprocess.run(["ssh", "-o", "BatchMode=yes", REMOTE, command], input=input_text, text=True, capture_output=True, timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"ssh failed ({result.returncode}): {result.stderr.strip()[:500]}")
    return result.stdout.strip()


def choose_files(count, root_only, max_mb):
    processed = {row["source_path"] for row in load_ledger()}
    candidates = []
    for path in SOURCE.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in AUDIO:
            continue
        rel = path.relative_to(SOURCE).as_posix()
        if rel in processed:
            continue
        if root_only and len(path.relative_to(SOURCE).parts) != 1:
            continue
        candidates.append((rel, path))
    candidates.sort(key=lambda item: item[0].casefold())
    selected = []
    total = 0
    for rel, path in candidates:
        size = path.stat().st_size
        if selected and total + size > max_mb * 1024 * 1024:
            continue
        selected.append((rel, path, size))
        total += size
        if len(selected) >= count:
            break
    return selected


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=60)
    parser.add_argument("--max-mb", type=int, default=900)
    parser.add_argument("--root-only", action="store_true")
    parser.add_argument("--wait-seconds", type=int, default=600)
    args = parser.parse_args()

    selected = choose_files(args.count, args.root_only, args.max_mb)
    if not selected:
        log("no unprocessed files selected")
        return 0
    batch_id = time.strftime("bulk-%Y%m%d-%H%M%S")
    batch_local = BASE / "bulk-batches" / batch_id
    if batch_local.exists():
        shutil.rmtree(batch_local)
    stage = batch_local / "upload"
    stage.mkdir(parents=True)
    manifest = []
    for rel, path, size in selected:
        target = stage / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        manifest.append({"relative_path": rel, "size": size, "sha256": sha256(path), "outcome": "pending", "home_received": "no"})
    with (batch_local / "manifest.json").open("w", encoding="utf-8") as handle:
        json.dump({"batch_id": batch_id, "files": manifest}, handle, ensure_ascii=False, indent=2)

    max_history_id = int(ssh(f"sqlite3 -readonly {shlex.quote(DB)} 'SELECT COALESCE(MAX(id),0) FROM import_history;'"))
    remote_hidden = f"{INBOX}/.{batch_id}"
    remote_visible = f"{INBOX}/{batch_id}"
    tar_ssh = (
        f"rm -rf {shlex.quote(remote_hidden)} && mkdir -p {shlex.quote(remote_hidden)} && "
        f"tar -C {shlex.quote(remote_hidden)} -xf - && mv {shlex.quote(remote_hidden)} {shlex.quote(remote_visible)}"
    )
    started = time.monotonic()
    log(f"{batch_id}: upload {len(manifest)} files, {sum(x['size'] for x in manifest)/1048576:.1f} MiB")
    tar = subprocess.Popen(["tar", "-C", str(stage), "-cf", "-", "."], stdout=subprocess.PIPE)
    ssh_proc = subprocess.run(["ssh", "-o", "BatchMode=yes", REMOTE, tar_ssh], stdin=tar.stdout, capture_output=True)
    tar.stdout.close()
    tar.wait()
    if tar.returncode != 0 or ssh_proc.returncode != 0:
        log(f"{batch_id}: upload failed: {ssh_proc.stderr.decode('utf-8', 'replace')[:500]}")
        return 2

    def wait_for_inbox():
        script = f"""
inbox={shlex.quote(INBOX)}
for i in $(seq 1 {args.wait_seconds // 5}); do
  count=$(find "$inbox" -type f 2>/dev/null | wc -l || true)
  if [ "$count" -eq 0 ]; then echo PROCESSED; exit 0; fi
  sleep 5
done
echo TIMEOUT
exit 2
"""
        ssh("bash -s", input_text=script, timeout=args.wait_seconds + 30)

    try:
        wait_for_inbox()
    except Exception as error:
        log(f"{batch_id}: wait failed: {error}")
        return 2

    auto = {"approved": 0, "approved_ids": [], "skipped": []}
    try:
        auto_raw = ssh(
            f"docker exec music-catalog /lsiopy/bin/python3 /scripts/catalog_admin.py autoapprove-batch {shlex.quote(batch_id)}",
            timeout=300,
        )
        auto = json.loads(auto_raw)
        log(f"{batch_id}: auto-approved {auto.get('approved', 0)} complete-tag reviews, skipped {len(auto.get('skipped', []))}")
        if auto.get("approved", 0):
            wait_for_inbox()
    except Exception as error:
        log(f"{batch_id}: auto-approval failed: {error}")
        return 2

    rows = json.loads(ssh(f"sqlite3 -readonly -json {shlex.quote(DB)} \"SELECT id,inbox_path,outcome FROM import_history WHERE id > {max_history_id} ORDER BY id;\""))
    by_path = {}
    for row in rows:
        path = row.get("inbox_path") or ""
        if path.startswith(batch_id + "/"):
            by_path[path[len(batch_id) + 1:]] = row["outcome"]
    review_rows = json.loads(ssh(
        f"sqlite3 -readonly -json {shlex.quote(DB)} \"SELECT inbox_path,status FROM review_queue WHERE inbox_path LIKE '{batch_id}/%' ORDER BY id;\""
    ))
    review_status = {}
    for row in review_rows:
        path = row.get("inbox_path") or ""
        if path.startswith(batch_id + "/"):
            review_status[path[len(batch_id) + 1:]] = row.get("status")
    counts = Counter()
    ledger_rows = load_ledger()
    for item in manifest:
        rel = item["relative_path"]
        outcome = by_path.get(rel, "no_history")
        if review_status.get(rel) == "resolved":
            outcome = "imported_manual"
        item["outcome"] = outcome
        item["home_received"] = "yes"
        counts[outcome] += 1
        ledger_rows.append({
            "batch": batch_id,
            "source_path": rel,
            "sha256": item["sha256"],
            "status": outcome,
        })
    with (batch_local / "manifest.json").open("w", encoding="utf-8") as handle:
        json.dump({"batch_id": batch_id, "files": manifest, "autoapprove": auto}, handle, ensure_ascii=False, indent=2)
    with LEDGER.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["batch", "source_path", "sha256", "status"])
        writer.writeheader()
        writer.writerows(ledger_rows)
    elapsed = time.monotonic() - started
    log(f"{batch_id}: complete in {elapsed:.0f}s: {dict(counts)}; autoapproved={auto.get('approved', 0)}")
    print(json.dumps({"batch_id": batch_id, "counts": dict(counts), "autoapproved": auto.get("approved", 0), "seconds": round(elapsed)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
