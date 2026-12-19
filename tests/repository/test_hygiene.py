import fnmatch
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


GIT_IGNORED_SAMPLES = [
    ".env",
    ".env.local",
    "catalog.sqlite3",
    "catalog.sqlite3-wal",
    "catalog.sqlite3-shm",
    "catalog.sqlite3.bak-20261219-120000",
    "catalog.db",
    "catalog.db-wal",
    "logs/app.log",
    "backups/catalog.sqlite3",
    "track.flac",
    "inbox/song.mp3",
    "runtime/worker.pid",
    "reports/report.json",
    "tokens/yandex.json",
    "secrets/yandex.json",
    "cookies.txt",
    "data/yandex.cookies.json",
    "yandex_token.json",
    "data/service.token",
]

DOCKER_IGNORED_SAMPLES = [
    ".env",
    ".env.production",
    "catalog.sqlite3",
    "data/catalog.sqlite3-wal",
    "data/catalog.sqlite3-shm",
    "backups/catalog.sqlite3.bak-20261219",
    "inbox/song.mp3",
    "logs/app.log",
    "tokens/yandex.json",
    "secrets/yandex.json",
    "cookies.txt",
    "config/yandex.cookies.json",
    "worker/yandex_token.json",
    "service.token",
]

REQUIRED_SOURCE_FILES = [
    "backend/main.py",
    "worker/watch_inbox.py",
    "frontend/src/routes/+page.svelte",
    "frontend/package.json",
    "deploy/compose.media.yml",
    "alembic.ini",
    "pyproject.toml",
]


def _load_patterns(filename):
    paths = []
    for line in (ROOT / filename).read_text(encoding="utf-8").splitlines():
        entry = line.strip()
        if not entry or entry.startswith("#") or entry.startswith("!"):
            continue
        paths.append(entry)
    return paths


def _dockerignore_matches(path, patterns):
    parts = path.split("/")
    for raw in patterns:
        pattern = raw.lstrip("/").rstrip("/")
        if pattern.startswith("**/"):
            pattern = pattern[3:]
        if "/" not in pattern:
            if any(fnmatch.fnmatch(part, pattern) for part in parts):
                return True
            continue
        if path == pattern or path.startswith(pattern + "/"):
            return True
        if fnmatch.fnmatch(path, pattern):
            return True
    return False


def _assert_git_ignored(sample):
    result = subprocess.run(
        ["git", "check-ignore", "--no-index", "-q", sample],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"expected git to ignore runtime artifact: {sample}"


def test_gitignore_covers_sample_runtime_artifacts():
    for sample in GIT_IGNORED_SAMPLES:
        _assert_git_ignored(sample)


def test_gitignore_does_not_ignore_source_files():
    for sample in REQUIRED_SOURCE_FILES:
        result = subprocess.run(
            ["git", "check-ignore", "--no-index", "-q", sample],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1, f"source file must not be ignored by git: {sample}"


def test_dockerignore_covers_sample_runtime_artifacts():
    patterns = _load_patterns(".dockerignore")
    for sample in DOCKER_IGNORED_SAMPLES:
        assert _dockerignore_matches(sample, patterns), f"expected dockerignore to exclude: {sample}"


def test_dockerignore_keeps_required_source_files():
    patterns = _load_patterns(".dockerignore")
    for sample in REQUIRED_SOURCE_FILES:
        assert not _dockerignore_matches(sample, patterns), f"source file must stay in build context: {sample}"


def _tracked_prohibited_reason(path):
    name = path.rsplit("/", 1)[-1]
    lower = path.lower()
    if name == ".env" or name.startswith(".env."):
        return "env file"
    if name == "cookies.txt" or name.endswith(".cookies.json") or name.endswith(".token") or name.startswith("yandex_token"):
        return "token or cookie file"
    if (
        lower.endswith((".sqlite3", "-wal", "-shm", ".db", ".db-wal", ".db-shm"))
        or ".sqlite3.bak" in lower
        or ".db.bak" in lower
    ):
        return "database or backup"
    if lower.endswith((".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".aiff", ".aif")):
        return "audio file"
    if lower.endswith((".log", ".pid")):
        return "runtime log or pid"
    if path.split("/", 1)[0] in {"tokens", "secrets", "backups", "reports", "runtime", "quarantine"}:
        return "runtime directory"
    return None


def test_tracked_files_exclude_runtime_artifacts_and_secrets():
    result = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, capture_output=True, check=True)
    tracked = [item.decode("utf-8") for item in result.stdout.split(b"\0") if item]
    violations = [f"{path}: {_tracked_prohibited_reason(path)}" for path in tracked if _tracked_prohibited_reason(path)]
    assert violations == []
