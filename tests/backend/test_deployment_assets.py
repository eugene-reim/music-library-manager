from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEPLOYMENT_DOC = ROOT / "docs" / "deployment.md"


def test_deployment_doc_requires_host_ownership_preflight():
    text = DEPLOYMENT_DOC.read_text(encoding="utf-8")

    assert "stat -c" in text
    assert "MLM_UID" in text
    assert "MLM_GID" in text
    assert "config.yaml" in text
    assert "approval before changing ownership" in text


def test_rollback_doc_restarts_existing_music_catalog_service():
    text = DEPLOYMENT_DOC.read_text(encoding="utf-8")

    assert "docker compose -f /opt/docker/media/compose.yml up -d music-catalog" in text
