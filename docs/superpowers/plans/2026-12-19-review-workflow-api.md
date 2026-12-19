# Import Review Workflow API Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add review queue read/command API endpoints with idempotency, revision checks, RFC 9457 errors and audit, plus atomic worker execution of queued `review.apply` jobs with safe quarantine-to-inbox file transitions.

**Architecture:** Alembic migration `0004_review_workflow` and worker schema v5 add `jobs`, `job_attempts`, `job_events`, `idempotency_keys` and `audit_events`. FastAPI `/api/v1/reviews` endpoints validate requests, write job/idempotency/audit in one transaction and return `202` without touching files. `worker/review_worker.py` claims jobs atomically with `BEGIN IMMEDIATE` lease, applies approve/reject/requeue transitions, moves files safely, records history/events/audit and enqueues `ingest.process`.

**Tech Stack:** Python 3.12, FastAPI, SQLAlchemy, SQLite, Alembic, unittest/pytest, ruff, CI.

**Spec:** GitHub Issue #12, `docs/api-contracts.md` review/audit/job rules and approved design discussion.

## Global Constraints

- Endpoints list, inspect, approve with metadata overrides, reject and requeue.
- Every action is stored in audit history.
- Approval returns the file to inbox through a safe transition; reject never deletes the file.
- Concurrent claims cannot process the same review twice; stale/duplicate jobs fail safely.
- API error responses explain what must be corrected (`application/problem+json` with stable code/detail/errors).
- API never modifies domain catalog/file volumes directly; worker is sole file/domain writer.
- No secrets/music/databases in git; English docs/commits; Russian chat; no em/en dashes in repository files.

## Review Focus

- Review list/detail expose revision/ETag, parsed details/filters/pagination.
- Commands require Idempotency-Key and If-Match; replay same body returns same response/job; different body or active duplicate job conflicts; errors are problem+json.
- API transaction stores job, idempotency key and audit; does not alter review/file volume.
- Worker atomic claim prevents double processing; duplicate/stale jobs fail terminal without moving files twice.
- Approve/requeue safely move quarantine file to inbox, preserve override semantics and enqueue ingest; reject keeps file; audit/history complete.
- Schema migration 0004 upgrades fresh/worker DBs and downgrades cleanly.

---

### Task 1: Operational schema tables

**Files:** `backend/migrations/versions/0004_review_workflow.py`, `worker/catalog_core.py`, `worker/test_quality_schema.py`, `tests/backend/test_migration_v4.py`, version expectations.

- [ ] Write failing fresh/worker migration/downgrade and worker schema v5 tests.
- [ ] Implement migration and worker schema tables/migrate; update existing version tests; commit.

### Task 2: Review API endpoints

**Files:** `backend/review_api.py` or `backend/api/v1.py`, `backend/schemas.py`, `backend/errors.py`, tests `tests/backend/test_review_api.py`.

**Interfaces:** `GET /reviews`, `GET /reviews/{id}`, `POST /reviews/{id}/approve|reject|requeue`.

- [ ] Write failing tests for list/detail/errors/idempotency/If-Match/audit/state conflicts/no direct file/review mutation.
- [ ] Implement handlers/error helpers/schemas; commit.

### Task 3: Worker review executor

**Files:** `worker/review_worker.py`, `worker/test_review_worker.py`.

**Interfaces:** `claim_review_job`, `process_review_job`, `run_review_jobs`.

- [ ] Write failing tests for approve/reject/requeue transitions, safe move, override/history/audit/ingest job, stale/duplicate job, concurrent claim.
- [ ] Implement worker executor; commit.

### Task 4: Docs, verification, review, merge

**Files:** `docs/review-workflow.md`, `README.md`, `docs/current-state.md`.

- [ ] Document endpoints, headers/errors, worker execution and audit; run full verification; review/fix/re-review; PR/CI/merge.
