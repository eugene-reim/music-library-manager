#!/usr/bin/env python3
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from catalog_core import CatalogDB, now_iso, sha256_file

INBOX = Path(os.environ.get("MUSIC_INBOX", "/music/inbox"))
DATABASE_DIR = Path(os.environ.get("MUSIC_DATABASE_DIR", "/music/database"))


def db_connect():
    return CatalogDB(DATABASE_DIR / "catalog.sqlite3")


def cmd_list(db, args):
    rows = db.pending_reviews()
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    if not rows:
        print("pending reviews: 0")
        return
    for row in rows:
        print(f"{row['id']:>3} | {row['reason']:<24} | {row['artist'] or '-'} - {row['title'] or '-'} | {row['quarantined_path']}")


def cmd_show(db, args):
    row = db.get_review(args.review_id)
    if not row:
        print(f"review {args.review_id} not found", file=sys.stderr)
        return 1
    if row.get("details_json"):
        row["details"] = json.loads(row["details_json"])
    print(json.dumps(row, ensure_ascii=False, indent=2))
    return 0


def queue_approval(db, review, metadata, note_prefix="metadata approved"):
    source = Path(review["quarantined_path"])
    if not source.exists():
        raise FileNotFoundError(f"quarantined file not found: {source}")
    digest = review.get("sha256") or sha256_file(source)
    INBOX.mkdir(parents=True, exist_ok=True)
    destination = INBOX / source.name
    if destination.exists():
        destination = INBOX / f"{source.stem}.{time.strftime('%Y%m%d-%H%M%S')}{source.suffix}"
    db.save_override(digest, review["id"], metadata)
    shutil.move(str(source), str(destination))
    db.set_review_status(review["id"], "queued", f"{note_prefix}; inbox/{destination.name}")
    db.add_history(destination.name, review.get("quarantined_path"), digest, "review_approved", review_id=review["id"],
                   note=json.dumps(metadata, ensure_ascii=False)[:2000])
    return {"review_id": review["id"], "status": "queued", "inbox_path": str(destination), "sha256": digest, "metadata": metadata}


def cmd_approve(db, args):
    review = db.get_review(args.review_id)
    if not review:
        print(f"review {args.review_id} not found", file=sys.stderr)
        return 1
    if review["status"] != "pending":
        print(f"review {args.review_id} has status {review['status']}, expected pending", file=sys.stderr)
        return 1
    artist = (args.artist or review.get("artist") or "").strip()
    title = (args.title or review.get("title") or "").strip()
    if not artist or not title:
        print("artist and title are required (provide --artist and --title)", file=sys.stderr)
        return 1
    metadata = {"artist": artist, "title": title}
    optional = {
        "album": args.album,
        "albumartist": args.albumartist,
        "track": args.track,
        "disc": args.disc,
        "date": args.date,
        "version_type": args.version_type,
        "base_title": args.base_title,
    }
    for key, value in optional.items():
        if value is not None:
            metadata[key] = value
    if args.flag:
        metadata["version_flags"] = sorted(set(args.flag))
    if args.accept_distinct:
        metadata["accept_similar_version"] = True
    print(json.dumps(queue_approval(db, review, metadata), ensure_ascii=False, indent=2))
    return 0


def _number(value):
    text = str(value or "").split("/", 1)[0].strip()
    return int(text) if text.isdigit() and int(text) > 0 else None


def cmd_autoapprove_batch(db, args):
    prefix = args.batch_id + "/"
    rows = db.conn.execute(
        "SELECT * FROM review_queue WHERE status='pending' AND reason='metadata_review' AND inbox_path LIKE ? ORDER BY id",
        (prefix + "%",),
    ).fetchall()
    approved = []
    skipped = []
    for row in rows:
        review = dict(row)
        source = Path(review["quarantined_path"])
        if not source.exists():
            skipped.append({"id": review["id"], "reason": "file_missing"})
            continue
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", str(source)],
            capture_output=True, text=True, timeout=60,
        )
        if result.returncode != 0:
            skipped.append({"id": review["id"], "reason": "ffprobe_failed"})
            continue
        try:
            raw_tags = json.loads(result.stdout).get("format", {}).get("tags", {})
        except Exception:
            skipped.append({"id": review["id"], "reason": "invalid_ffprobe_json"})
            continue
        tags = {str(key).lower(): str(value).strip() for key, value in raw_tags.items() if str(value).strip()}
        artist = tags.get("artist") or tags.get("albumartist") or tags.get("album_artist")
        title = tags.get("title")
        if not artist or not title:
            skipped.append({"id": review["id"], "reason": "missing_artist_or_title"})
            continue
        metadata = {"artist": artist, "title": title}
        album = tags.get("album")
        if album:
            metadata["album"] = album
            metadata["albumartist"] = tags.get("album_artist") or tags.get("albumartist") or artist
        if _number(tags.get("track")):
            metadata["track"] = _number(tags.get("track"))
        if _number(tags.get("disc")):
            metadata["disc"] = _number(tags.get("disc"))
        if tags.get("date") or tags.get("year"):
            metadata["date"] = tags.get("date") or tags.get("year")
        try:
            queue_approval(db, review, metadata, "auto-approved from file tags")
            approved.append(review["id"])
        except Exception as error:
            skipped.append({"id": review["id"], "reason": f"{type(error).__name__}: {error}"})
    print(json.dumps({"approved": len(approved), "approved_ids": approved, "skipped": skipped}, ensure_ascii=False))
    return 0


def cmd_requeue(db, args):
    review = db.get_review(args.review_id)
    if not review:
        print(f"review {args.review_id} not found", file=sys.stderr)
        return 1
    if review["status"] != "pending":
        print(f"review {args.review_id} has status {review['status']}, expected pending", file=sys.stderr)
        return 1
    source = Path(review["quarantined_path"])
    if not source.exists():
        print(f"quarantined file not found: {source}", file=sys.stderr)
        return 1
    digest = review.get("sha256") or sha256_file(source)
    INBOX.mkdir(parents=True, exist_ok=True)
    destination = INBOX / source.name
    if destination.exists():
        destination = INBOX / f"{source.stem}.{time.strftime('%Y%m%d-%H%M%S')}{source.suffix}"
    db.conn.execute("DELETE FROM manual_overrides WHERE sha256=?", (digest,))
    db.conn.commit()
    shutil.move(str(source), str(destination))
    db.set_review_status(args.review_id, "queued", f"requeued for automatic processing; inbox/{destination.name}")
    db.add_history(destination.name, review.get("quarantined_path"), digest, "review_requeued_auto", review_id=args.review_id,
                   note="requeued for automatic matching after matcher update")
    print(json.dumps({"review_id": args.review_id, "status": "queued", "inbox_path": str(destination), "sha256": digest}, ensure_ascii=False, indent=2))
    return 0


def cmd_reject(db, args):
    review = db.get_review(args.review_id)
    if not review:
        print(f"review {args.review_id} not found", file=sys.stderr)
        return 1
    if review["status"] not in {"pending", "failed", "queued"}:
        print(f"review {args.review_id} has status {review['status']}", file=sys.stderr)
        return 1
    note = args.note or "rejected during manual review"
    db.set_review_status(args.review_id, "rejected", note)
    db.add_history(review.get("inbox_path"), review.get("quarantined_path"), review.get("sha256"), "review_rejected",
                   review_id=args.review_id, note=note)
    print(json.dumps({"review_id": args.review_id, "status": "rejected", "note": note}, ensure_ascii=False, indent=2))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Manual review queue for music-catalog")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="show pending reviews")
    p_list.add_argument("--json", action="store_true")

    p_show = sub.add_parser("show", help="show one review with details")
    p_show.add_argument("review_id", type=int)

    p_approve = sub.add_parser("approve", help="approve metadata and return file to inbox")
    p_approve.add_argument("review_id", type=int)
    p_approve.add_argument("--artist")
    p_approve.add_argument("--title")
    p_approve.add_argument("--album")
    p_approve.add_argument("--albumartist")
    p_approve.add_argument("--track", type=int)
    p_approve.add_argument("--disc", type=int)
    p_approve.add_argument("--date")
    p_approve.add_argument("--version-type", choices=["original", "slowed", "sped_up", "remix", "acoustic", "instrumental", "live", "radio_edit", "extended", "remaster", "cover", "other"])
    p_approve.add_argument("--base-title")
    p_approve.add_argument("--flag", action="append", help="version flag, may be repeated")
    p_approve.add_argument("--accept-distinct", action="store_true", help="confirm a user-validated similar version and allow import despite acoustic similarity")

    p_reject = sub.add_parser("reject", help="reject a review without deleting the file")
    p_reject.add_argument("review_id", type=int)
    p_reject.add_argument("--note")

    p_requeue = sub.add_parser("requeue", help="return a pending review to inbox for automatic matching")
    p_requeue.add_argument("review_id", type=int)

    p_auto = sub.add_parser("autoapprove-batch", help="approve metadata_review entries from complete file tags for one batch")
    p_auto.add_argument("batch_id")

    args = parser.parse_args(argv)
    db = db_connect()
    try:
        if args.command == "list":
            cmd_list(db, args)
            return 0
        if args.command == "show":
            return cmd_show(db, args)
        if args.command == "approve":
            return cmd_approve(db, args)
        if args.command == "reject":
            return cmd_reject(db, args)
        if args.command == "requeue":
            return cmd_requeue(db, args)
        if args.command == "autoapprove-batch":
            return cmd_autoapprove_batch(db, args)
    finally:
        db.close()
    return 1


if __name__ == "__main__":
    sys.exit(main())
