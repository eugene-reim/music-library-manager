from sqlalchemy import Inspector

EXPECTED_ARTIST_COLUMNS = {"id", "name", "name_key", "musicbrainz_id", "created_at"}
ARTIST_REQUIRED_COLUMNS = ("name", "name_key", "created_at")


def check_artists_table_compatibility(inspector: Inspector) -> tuple[bool, str | None]:
    table_names = set(inspector.get_table_names())
    if "artists" not in table_names:
        return True, None
    columns = {column["name"]: column for column in inspector.get_columns("artists")}
    missing = sorted(EXPECTED_ARTIST_COLUMNS - set(columns))
    if missing:
        return False, f"missing columns: {', '.join(missing)}"
    for column_name in ARTIST_REQUIRED_COLUMNS:
        if columns[column_name].get("nullable", True):
            return False, f"column {column_name} must be NOT NULL"
    unique_name_key = any(
        list(constraint.get("column_names") or []) == ["name_key"]
        for constraint in inspector.get_unique_constraints("artists")
    )
    if not unique_name_key:
        unique_name_key = any(
            bool(index.get("unique")) and list(index.get("column_names") or []) == ["name_key"]
            for index in inspector.get_indexes("artists")
        )
    if not unique_name_key:
        return False, "name_key must have a unique constraint"
    return True, None
