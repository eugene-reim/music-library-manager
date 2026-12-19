import json

from catalog_core import LOSSLESS_CODECS, now_iso

QUALITY_RANK_TITLES = {
    1: "24-bit Lossless",
    2: "16-bit Lossless",
    3: "MP3 320 kbps or other 320 kbps Lossy",
    4: "Lower Lossy",
}


class QualityError(ValueError):
    pass


def _value(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def _positive_number(name, value, *, required=False):
    if value is None or value == "":
        if required:
            raise QualityError(f"{name} is required")
        return None
    try:
        number = float(value) if name == "duration" else int(value)
    except (TypeError, ValueError) as error:
        raise QualityError(f"{name} must be numeric") from error
    if number <= 0:
        raise QualityError(f"{name} must be positive")
    return number


def validate_quality_fields(row):
    codec = str(_value(row, "codec", "") or "").strip().lower()
    if not codec:
        raise QualityError("codec is required")
    lossless = bool(int(_value(row, "lossless", 0) or 0)) if str(_value(row, "lossless", 0)).isdigit() else bool(_value(row, "lossless", False))
    try:
        quality_rank = int(_value(row, "quality_rank"))
    except (TypeError, ValueError) as error:
        raise QualityError("quality_rank must be an integer") from error
    if quality_rank not in QUALITY_RANK_TITLES:
        raise QualityError(f"unsupported quality_rank: {quality_rank}")
    bitrate = _positive_number("bitrate", _value(row, "bitrate"))
    _positive_number("sample_rate", _value(row, "sample_rate"))
    bit_depth = _positive_number("bit_depth", _value(row, "bit_depth"))
    _positive_number("duration", _value(row, "duration"), required=True)

    codec_is_lossless = codec in LOSSLESS_CODECS or codec.startswith("pcm_")
    if codec_is_lossless and not lossless:
        raise QualityError("lossless codec cannot be marked lossy")
    if not codec_is_lossless and lossless:
        raise QualityError("lossy codec cannot be marked lossless")

    if quality_rank in (1, 2) and not lossless:
        raise QualityError("lossless rank requires lossless file")
    if quality_rank in (3, 4) and lossless:
        raise QualityError("lossy rank cannot be marked lossless")
    if quality_rank == 1 and (bit_depth is None or bit_depth < 24):
        raise QualityError("24-bit Lossless rank requires bit depth >= 24")
    if quality_rank == 2 and bit_depth is not None and bit_depth >= 24:
        raise QualityError("16-bit Lossless rank conflicts with 24-bit depth")
    if quality_rank == 3 and (bitrate is None or bitrate < 300000):
        raise QualityError("320 kbps Lossy rank requires bitrate >= 300000")
    if quality_rank == 4 and bitrate is not None and bitrate >= 300000:
        raise QualityError("lower Lossy rank conflicts with bitrate >= 300000")
    return True


def quality_passport(row):
    validate_quality_fields(row)
    lossless_value = _value(row, "lossless", 0)
    lossless = bool(lossless_value) if isinstance(lossless_value, bool) else bool(int(lossless_value or 0))
    return {
        "file_id": _value(row, "id", _value(row, "file_id")),
        "recording_id": _value(row, "recording_id"),
        "path": _value(row, "path"),
        "source_path": _value(row, "source_path"),
        "sha256": _value(row, "sha256"),
        "fingerprint_algorithm": _value(row, "fingerprint_algorithm"),
        "fingerprint_present": bool(_value(row, "fingerprint", None)),
        "codec": str(_value(row, "codec", "")).strip().lower(),
        "bitrate": _positive_number("bitrate", _value(row, "bitrate")),
        "sample_rate": _positive_number("sample_rate", _value(row, "sample_rate")),
        "bit_depth": _positive_number("bit_depth", _value(row, "bit_depth")),
        "duration": _positive_number("duration", _value(row, "duration"), required=True),
        "lossless": lossless,
        "quality_rank": int(_value(row, "quality_rank")),
        "quality_label": _value(row, "quality_label"),
        "rank_title": QUALITY_RANK_TITLES[int(_value(row, "quality_rank"))],
        "status": _value(row, "status"),
        "source_type": _value(row, "source_type"),
        "source_url": _value(row, "source_url"),
        "imported_at": _value(row, "imported_at"),
        "revision": _value(row, "revision", 1),
    }


def _file_row(db, file_id):
    row = db.conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
    if row is None:
        raise QualityError(f"file not found: {file_id}")
    return dict(row)


def _ensure_lossy_candidate(db, file_id, source_url=None, source_type=None, note=None, commit=True):
    row = _file_row(db, file_id)
    validate_quality_fields(row)
    if row["lossless"]:
        return {"upgrade_id": None, "created": False, "linked_sources": 0}
    existing = db.conn.execute(
        "SELECT id FROM quality_upgrades WHERE recording_id=? AND current_file_id=?",
        (row["recording_id"], file_id),
    ).fetchone()
    created = False
    if existing is None:
        cursor = db.conn.execute(
            "INSERT INTO quality_upgrades(recording_id, current_file_id, desired_rank, status, note, created_at) "
            "VALUES(?,?,2,'pending',?,?)",
            (
                row["recording_id"],
                file_id,
                note or "lossy file imported; lossless upgrade pending",
                now_iso(),
            ),
        )
        upgrade_id = cursor.lastrowid
        created = True
    else:
        upgrade_id = existing[0]
    linked = 0
    cursor = db.conn.execute(
        "UPDATE sources SET quality_upgrade_id=? WHERE file_id=? AND quality_upgrade_id IS NULL",
        (upgrade_id, file_id),
    )
    linked += max(cursor.rowcount, 0)
    source_url = source_url if source_url is not None else row.get("source_url")
    source_type = source_type if source_type is not None else row.get("source_type")
    if source_url or source_type:
        already_linked = db.conn.execute(
            "SELECT 1 FROM sources WHERE quality_upgrade_id=? LIMIT 1",
            (upgrade_id,),
        ).fetchone()
        if already_linked is None:
            db.conn.execute(
                "INSERT INTO sources(file_id, quality_upgrade_id, url, kind, notes, created_at) "
                "VALUES(?,?,?,?,?,?)",
                (file_id, upgrade_id, source_url, source_type, None, now_iso()),
            )
            linked += 1
    if commit:
        db.conn.commit()
    return {"upgrade_id": upgrade_id, "created": created, "linked_sources": linked}


def ensure_lossy_candidate(db, file_id, source_url=None, source_type=None, note=None, commit=True):
    return _ensure_lossy_candidate(
        db,
        file_id,
        source_url=source_url,
        source_type=source_type,
        note=note,
        commit=commit,
    )["upgrade_id"]


def scan_quality_upgrades(db, commit=True):
    created = 0
    existing = 0
    linked_sources = 0
    candidates = []
    rows = db.conn.execute("SELECT * FROM files WHERE status='active' ORDER BY id").fetchall()
    for raw in rows:
        row = dict(raw)
        validate_quality_fields(row)
        if row["lossless"]:
            continue
        details = _ensure_lossy_candidate(db, row["id"], commit=False)
        if details["created"]:
            created += 1
        else:
            existing += 1
        linked_sources += details["linked_sources"]
        candidates.append(details["upgrade_id"])
    if commit:
        db.conn.commit()
    return {
        "created": created,
        "existing": existing,
        "linked_sources": linked_sources,
        "candidates": candidates,
    }


def list_quality_upgrades(db, status=None):
    clauses = []
    params = {}
    if status is not None:
        clauses.append("qu.status = :status")
        params["status"] = status
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.conn.execute(
        "SELECT qu.*, r.title, r.base_title, r.version_type, r.version_flags, r.version_key "
        "FROM quality_upgrades qu JOIN recordings r ON r.id=qu.recording_id"
        f"{where} ORDER BY qu.id",
        params,
    ).fetchall()
    results = []
    for raw in rows:
        item = dict(raw)
        file_row = _file_row(db, item["current_file_id"])
        passport = quality_passport(file_row)
        linked_sources = [
            {"id": source["id"], "url": source["url"], "kind": source["kind"]}
            for source in db.conn.execute(
                "SELECT id, url, kind FROM sources WHERE quality_upgrade_id=? ORDER BY id",
                (item["id"],),
            ).fetchall()
        ]
        file_sources = [
            {"id": source["id"], "url": source["url"], "kind": source["kind"]}
            for source in db.conn.execute(
                "SELECT id, url, kind FROM sources WHERE file_id=? AND quality_upgrade_id IS NULL ORDER BY id",
                (item["current_file_id"],),
            ).fetchall()
        ]
        sources = linked_sources or file_sources
        source = sources[0] if sources else {}
        flags = item.get("version_flags")
        try:
            flags = json.loads(flags or "[]")
        except (TypeError, ValueError):
            flags = []
        results.append({
            "upgrade_id": item["id"],
            "recording_id": item["recording_id"],
            "current_file_id": item["current_file_id"],
            "candidate_file_id": item.get("candidate_file_id"),
            "desired_rank": item["desired_rank"],
            "status": item["status"],
            "note": item.get("note"),
            "revision": item.get("revision", 1),
            "created_at": item["created_at"],
            "title": item["title"],
            "base_title": item["base_title"],
            "version_type": item["version_type"],
            "version_flags": flags,
            "version_key": item["version_key"],
            "quality_rank": passport["quality_rank"],
            "codec": passport["codec"],
            "source_url": source.get("url") if source else file_row.get("source_url"),
            "source_type": source.get("kind") if source else file_row.get("source_type"),
            "sources": sources,
            "passport": passport,
        })
    return results


def apply_quality_upgrade(db, upgrade_id, new_file_id, *, delete_old_copy=False, confirm_delete_old_copy=False):
    if delete_old_copy and not confirm_delete_old_copy:
        raise QualityError("deleting the old copy requires explicit confirmation")
    upgrade_row = db.conn.execute("SELECT * FROM quality_upgrades WHERE id=?", (upgrade_id,)).fetchone()
    if upgrade_row is None:
        raise QualityError(f"quality upgrade not found: {upgrade_id}")
    upgrade = dict(upgrade_row)
    if upgrade["status"] not in ("pending", "candidate_ready"):
        raise QualityError(f"quality upgrade is not applicable in status {upgrade['status']}")
    if upgrade.get("candidate_file_id") != new_file_id:
        raise QualityError("new_file_id does not match the upgrade candidate")
    old = _file_row(db, upgrade["current_file_id"])
    new = _file_row(db, new_file_id)
    validate_quality_fields(old)
    validate_quality_fields(new)
    if old["status"] != "active":
        raise QualityError("current file is not active")
    if new["status"] != "pending_replacement":
        raise QualityError("candidate file is not pending_replacement")
    if old["recording_id"] != upgrade["recording_id"] or new["recording_id"] != upgrade["recording_id"]:
        raise QualityError("candidate recording or version does not match the upgrade")
    if new["quality_rank"] >= old["quality_rank"]:
        raise QualityError("candidate quality is not better than current file")
    recording_row = db.conn.execute(
        "SELECT id, version_key, version_type, version_flags FROM recordings WHERE id=?",
        (old["recording_id"],),
    ).fetchone()
    if recording_row is None:
        raise QualityError("recording not found for quality upgrade")
    recording = dict(recording_row)
    old_status = "purged" if delete_old_copy else "replaced"
    created_at = now_iso()
    audit = {
        "upgrade_id": upgrade_id,
        "old_file_id": old["id"],
        "new_file_id": new_file_id,
        "recording_id": old["recording_id"],
        "version_key": recording["version_key"],
        "version_type": recording["version_type"],
        "version_flags": recording["version_flags"],
        "old_quality_rank": old["quality_rank"],
        "new_quality_rank": new["quality_rank"],
        "old_quality_label": old["quality_label"],
        "new_quality_label": new["quality_label"],
        "old_sha256": old["sha256"],
        "new_sha256": new["sha256"],
        "old_path": old["path"],
        "new_path": new["path"],
        "delete_old_copy": bool(delete_old_copy),
        "old_status": old_status,
        "new_status": "active",
        "applied_at": created_at,
    }
    try:
        with db.conn:
            db.conn.execute(
                "UPDATE files SET status=?, replaced_by_file_id=?, revision=COALESCE(revision, 1) + 1 WHERE id=?",
                (old_status, new_file_id, old["id"]),
            )
            db.conn.execute(
                "UPDATE files SET status='active', revision=COALESCE(revision, 1) + 1 WHERE id=?",
                (new_file_id,),
            )
            db.conn.execute(
                "UPDATE quality_upgrades SET status='applied', candidate_file_id=?, "
                "revision=COALESCE(revision, 1) + 1 WHERE id=?",
                (new_file_id, upgrade_id),
            )
            db.conn.execute(
                "INSERT INTO import_history(inbox_path, quarantined_path, sha256, outcome, "
                "recording_id, file_id, review_id, note, created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    None,
                    None,
                    new["sha256"],
                    "quality_upgrade_applied",
                    old["recording_id"],
                    new_file_id,
                    None,
                    json.dumps(audit, ensure_ascii=False),
                    created_at,
                ),
            )
    except Exception:
        db.conn.rollback()
        raise
    return {
        "outcome": "quality_upgrade_applied",
        "upgrade_id": upgrade_id,
        "old_file_id": old["id"],
        "new_file_id": new_file_id,
        "recording_id": old["recording_id"],
        "version_key": recording["version_key"],
        "old_status": old_status,
        "new_status": "active",
        "audit": audit,
    }
