# GitHub workflow

Working board: [Music Library Manager - Development](https://github.com/users/eugene-reim/projects/5).

## Source of truth

- GitHub Issues are the source of truth for tasks and decisions.
- GitHub Project reflects status, priority, milestone and work sequence.
- Public issues and documentation must not contain tokens, cookies, private URLs with keys or personal data.

## Project fields

- `Status`: Backlog, Waiting, Ready, In Progress, Verification, Done.
- `Priority`: Critical, High, Normal, Low.
- `Start date`, `Target date`.
- Built-in GitHub fields: Assignees, Labels, Milestone, Repository, Parent issue, Sub-issues progress.

## Views

- Backlog: task table for Backlog and Ready statuses.
- Kanban: task flow by status.
- Roadmap: dates and milestones.
- Bug Tracker: tasks with the `bug` label.
- Release QA: tasks with the `status: needs-verification` label.
- History: closed tasks.

## Statuses

- Backlog: the task is defined but not ready for immediate implementation.
- Waiting: blocked by an external condition or decision.
- Ready: enough context and acceptance criteria to start.
- In Progress: implementation or verification is underway.
- Verification: implementation is complete and requires review and acceptance.
- Done: acceptance criteria are confirmed.

## Priorities

- Critical: security, data safety or a blocking architectural prerequisite.
- High: required work for the current milestone.
- Normal: planned work.
- Low: improvement outside the main scenario.

## Milestones

- v0.1 - Foundation.
- v0.2 - Catalog and metadata.
- v0.3 - Yandex Music.
- v0.4 - Web UI.
- v1.0 - Production cutover.

## Change rules

- Every task must have a clear outcome, acceptance criteria and constraints.
- Data schema changes require a migration and a test.
- Secrets and runtime data must not enter the repository or issues.
- Navidrome and Music Assistant production cutover happens only after verified library safety and approval.
- Deleting the old collection and unique recordings is not part of automated tasks.
