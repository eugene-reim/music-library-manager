import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
OLD_WORKFLOW = ROOT / ".github" / "workflows" / "backend.yml"

CHECKOUT_SHA = "11d5960a326750d5838078e36cf38b85af677262"
SETUP_PYTHON_SHA = "a26af69be951a213d495a4c3e4e4022e16d87065"
SETUP_NODE_SHA = "8fccf151e3ba8038c300f83b40c8fd1e94f9c5ce"
GITLEAKS_ACTION_SHA = "e0c47f4f8be36e29cdc102c57e68cb5cbf0e8d1e"


def _workflow():
    assert CI_WORKFLOW.is_file(), "missing unified CI workflow"
    assert not OLD_WORKFLOW.exists(), "old backend-only workflow should be removed"
    return yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))


def _triggers(data):
    return data.get("on", data.get(True))


def _steps(job):
    return job["steps"]


def _uses_list(data):
    return [step["uses"] for job in data["jobs"].values() for step in job["steps"] if "uses" in step]


def _run_commands(job):
    return "\n".join(step.get("run", "") for step in _steps(job))


def test_ci_workflow_has_backend_frontend_hygiene_jobs():
    data = _workflow()
    assert set(data["jobs"]) == {"backend", "frontend", "hygiene"}
    for job in data["jobs"].values():
        assert job["runs-on"] == "ubuntu-latest"
        assert "needs" not in job
    triggers = _triggers(data)
    assert "pull_request" in triggers
    assert "main" in triggers["push"]["branches"]


def test_ci_workflow_actions_are_pinned_to_commit_shas():
    data = _workflow()
    uses = _uses_list(data)
    assert all(re.fullmatch(r"[^@]+@[0-9a-f]{40}", item) for item in uses), uses
    assert {
        f"actions/checkout@{CHECKOUT_SHA}",
        f"actions/setup-python@{SETUP_PYTHON_SHA}",
        f"actions/setup-node@{SETUP_NODE_SHA}",
        f"gitleaks/gitleaks-action@{GITLEAKS_ACTION_SHA}",
    }.issubset(set(uses))


def test_ci_workflow_has_no_production_credentials_and_least_privilege():
    text = CI_WORKFLOW.read_text(encoding="utf-8")
    data = _workflow()
    assert data["permissions"] == {"contents": "read"}
    assert data["jobs"]["hygiene"]["permissions"] == {
        "contents": "read",
        "pull-requests": "write",
    }
    secret_refs = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", text))
    assert secret_refs <= {"GITHUB_TOKEN"}, secret_refs


def test_backend_job_runs_lint_and_both_python_suites():
    commands = _run_commands(_workflow()["jobs"]["backend"])
    assert "ruff check ." in commands
    assert "pytest" in commands
    assert "unittest discover -s worker" in commands


def test_frontend_job_runs_all_checks_and_build():
    frontend = _workflow()["jobs"]["frontend"]
    commands = _run_commands(frontend)
    for expected in ["npm ci", "npm run lint", "npm run typecheck", "npm test", "npm run build"]:
        assert expected in commands
    node_step = next(step for step in _steps(frontend) if step.get("uses", "").startswith("actions/setup-node@"))
    assert str(node_step["with"]["node-version"]) == "22"


def test_hygiene_job_runs_repository_tests_and_gitleaks_with_history():
    hygiene = _workflow()["jobs"]["hygiene"]
    commands = _run_commands(hygiene)
    assert "pytest tests/repository" in commands
    checkout = next(step for step in _steps(hygiene) if step.get("uses") == f"actions/checkout@{CHECKOUT_SHA}")
    assert checkout["with"]["fetch-depth"] == 0
    gitleaks = next(step for step in _steps(hygiene) if step.get("uses") == f"gitleaks/gitleaks-action@{GITLEAKS_ACTION_SHA}")
    assert gitleaks["env"]["GITLEAKS_CONFIG"] == ".gitleaks.toml"
    assert gitleaks["env"]["GITLEAKS_VERSION"] == "8.30.1"
    assert gitleaks["env"]["GITHUB_TOKEN"] == "${{ secrets.GITHUB_TOKEN }}"
