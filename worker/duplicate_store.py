import json

from catalog_core import now_iso


def record_duplicate_check(db, result, source="import"):
    incoming = result.get("incoming") or {}
    matched = result.get("matched_file") or {}
    values = {
        "checked_at": result.get("checked_at") or now_iso(),
        "decision": result["decision"],
        "reason": result.get("reason"),
        "source": source,
        "incoming_sha256": incoming.get("sha256") or result.get("incoming_sha256"),
        "incoming_path": incoming.get("source_path") or incoming.get("path"),
        "incoming_version_key": incoming.get("version_key") or result.get("incoming_version_key"),
        "matched_file_id": matched.get("file_id"),
        "matched_recording_id": matched.get("recording_id"),
        "similarity": result.get("similarity"),
        "coverage": result.get("coverage"),
        "offset_frames": result.get("offset_frames"),
        "overlap_frames": result.get("overlap_frames"),
        "score": result.get("score"),
        "same_version": 1 if result.get("same_version") else 0,
        "details_json": json.dumps(result, ensure_ascii=False),
    }
    cursor = db.conn.execute(
        "INSERT INTO duplicate_checks("
        "checked_at, decision, reason, source, incoming_sha256, incoming_path, "
        "incoming_version_key, matched_file_id, matched_recording_id, similarity, "
        "coverage, offset_frames, overlap_frames, score, same_version, details_json) "
        "VALUES(:checked_at, :decision, :reason, :source, :incoming_sha256, :incoming_path, "
        ":incoming_version_key, :matched_file_id, :matched_recording_id, :similarity, "
        ":coverage, :offset_frames, :overlap_frames, :score, :same_version, :details_json)",
        values,
    )
    db.conn.commit()
    return cursor.lastrowid


def list_duplicate_checks(db, incoming_sha256=None, source=None, decision=None):
    clauses = []
    params = {}
    for name, value in (
        ("incoming_sha256", incoming_sha256),
        ("source", source),
        ("decision", decision),
    ):
        if value is not None:
            clauses.append(f"{name} = :{name}")
            params[name] = value
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = db.conn.execute(
        f"SELECT * FROM duplicate_checks{where} ORDER BY id",
        params,
    ).fetchall()
    results = []
    for row in rows:
        item = dict(row)
        item["details"] = json.loads(item.pop("details_json") or "{}")
        results.append(item)
    return results
