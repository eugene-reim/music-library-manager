# CI, Linting and Repository Hygiene Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add CI jobs for Python linting/tests, frontend checks and repository hygiene with secret scanning, plus automated tests proving runtime artifacts are ignored.

**Architecture:** One GitHub Actions workflow `ci.yml` runs three parallel jobs without production credentials: backend (ruff, pytest, worker unittest), frontend (npm ci, lint, typecheck, test, build) and hygiene (repository ignore/hygiene pytest suite plus gitleaks). A `.gitleaks.toml` extends default rules with Yandex Music token and cookie patterns. Repository tests verify `.gitignore`, `.dockerignore` and tracked files against sample runtime artifacts.

**Tech Stack:** GitHub Actions (pinned action SHAs), Python 3.12, ruff, pytest, Node 22, npm, SvelteKit checks, gitleaks 8.30.1 and gitleaks-action v3.

**Spec:** GitHub Issue #6, `AGENTS.md`, `SECURITY.md` and `docs/github-workflow.md`.

## Global Constraints

- CI runs Python tests, frontend checks and basic repository hygiene.
- Ignore rules are verified against sample runtime artifacts.
- No tokens or cookies can be committed accidentally.
- Failure reports are visible in pull requests.
- CI needs no production credentials.
- No secrets, music, SQLite databases, backups or logs in git or images.
- Repository docs and commits in English; chat with the user in Russian; no em/en dashes in repository files.
- Use least-privilege workflow permissions and pin actions to full commit SHAs.
- Do not mass-reformat existing code or change runtime behavior in this task.

## Review Focus

- Ignore tests must fail if `.gitignore` or `.dockerignore` loses protection for `.env`, SQLite/WAL/SHM, backups, audio, logs, token/cookie files.
- Tracked-file hygiene must fail if runtime artifacts, backups, env files or token/cookie files are added to git.
- Gitleaks custom rules must catch realistic Yandex access/refresh tokens and Cookie headers while not flagging short test fixtures; config must be valid for gitleaks 8.30.1.
- CI must stay secret-free (no production credentials, only built-in read-only GITHUB_TOKEN and PR comment permission for hygiene job), pinned and parallel with visible failure statuses.
- Ruff configuration must not silently ignore project code or fail on intentional existing style.

---

### Task 1: Repository ignore rules and hygiene tests

**Files:**
- Modify: `.gitignore`
- Modify: `.dockerignore`
- Create: `tests/repository/test_hygiene.py`
- Modify: `pyproject.toml` (pytest testpaths)

- [ ] Write failing tests for sample runtime artifacts ignored by git (`git check-ignore --no-index`), Docker ignore matching, and tracked runtime files.
- [ ] Run `pytest tests/repository -q` and verify red.
- [ ] Add missing ignore patterns for tokens/secrets/cookies and SQLite backups in both ignore files.
- [ ] Run `pytest tests/repository -q` and verify green.
- [ ] Commit.

### Task 2: Ruff lint configuration and fixes

**Files:**
- Modify: `pyproject.toml` (dev dependency and `[tool.ruff]`)
- Modify: Python files flagged by ruff only.

- [ ] Add ruff to dev dependencies and minimal config.
- [ ] Run `python -m ruff check .` and address real findings without behavior changes.
- [ ] Verify `ruff check .` passes and all test suites pass.
- [ ] Commit.

### Task 3: Gitleaks configuration

**Files:**
- Create: `.gitleaks.toml`
- Test: `tests/repository/test_hygiene.py` (config structure rules)

- [ ] Add failing tests asserting custom Yandex token/cookie rules and default extension are present.
- [ ] Add `.gitleaks.toml` with `useDefault = true` and custom rules matching realistic long tokens and Cookie headers, with narrow allowlists only for known test fixtures if needed.
- [ ] Run repository tests and gitleaks scan locally (download pinned binary to `/tmp/opencode`) against the repo and a temporary repo containing synthetic secret samples; verify red/green behavior.
- [ ] Commit.

### Task 4: Unified CI workflow

**Files:**
- Create: `.github/workflows/ci.yml`
- Delete: `.github/workflows/backend.yml`
- Test: repository test asserting workflow structure and pinned actions.

- [ ] Add failing test for workflow presence, three jobs, pinned action SHAs, no production secrets, profile-safe triggers.
- [ ] Create `ci.yml` with backend, frontend and hygiene jobs; remove old backend workflow.
- [ ] Validate YAML syntax locally; verify gitleaks config and action pin SHAs.
- [ ] Commit.

### Task 5: Documentation and full verification

**Files:**
- Create: `docs/ci.md`
- Modify: `README.md`
- Modify: `docs/current-state.md`

- [ ] Document local checks, CI jobs, secret scanning, permissions and no production credentials.
- [ ] Run complete verification: backend pytest, repository pytest, worker unittest, ruff, frontend lint/typecheck/test/build, gitleaks scan, workflow YAML check, git diff --check.
- [ ] Commit, push, open PR with review verdict, wait checks, merge, update project status.
