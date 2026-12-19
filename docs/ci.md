# CI and repository hygiene

The repository uses one GitHub Actions workflow, `.github/workflows/ci.yml`, for pushes to `main` and pull requests. It has three parallel jobs and requires no production credentials.

## Jobs

| Job | What it checks |
| --- | --- |
| `backend` | Installs Python 3.12 dependencies, runs `ruff check .`, runs backend/repository pytest suites and runs worker unittest discovery. |
| `frontend` | Uses Node 22, installs with `npm ci` in `frontend`, runs `npm run lint`, `npm run typecheck`, `npm test` and `npm run build`. |
| `hygiene` | Runs `pytest tests/repository -q` and scans git history with gitleaks 8.30.1 using `.gitleaks.toml`. |

Every job reports its result as a pull request check. The hygiene job also has `pull-requests: write` so gitleaks can comment on a pull request when it finds a secret; all other permissions are read-only.

Actions are pinned to full commit SHAs. The new workflow uses `actions/checkout`, `actions/setup-python`, `actions/setup-node` and `gitleaks/gitleaks-action`. The only secret reference is the built-in read-only `GITHUB_TOKEN`; no production tokens, API keys, cookies or host credentials are configured.

## Secret protection

- GitHub secret scanning and push protection are enabled for the public repository.
- `.gitleaks.toml` extends the default gitleaks rules with rules for Yandex Music access/refresh tokens in JSON, long `OAuth` authorization headers, `YANDEX_OAUTH_CLIENT_SECRET` assignments and non-trivial `Cookie` headers.
- Short fake values in worker tests stay below the custom rule thresholds so they do not cause false positives. Narrow allowlists should be added only for verified test fixtures.
- Runtime secret files and token/cookie filenames are ignored by `.gitignore` and `.dockerignore`; see `tests/repository/test_hygiene.py`.
- Never paste real tokens or cookies into issues, pull requests, logs or test fixtures. If a real secret is committed, rotate it first; deleting the file is not enough.

## Local checks

Run the same checks locally from the repository root.

Backend, lint and repository tests:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
python -m ruff check .
python -m pytest -q
python -m unittest discover -s worker -p 'test_*.py'
```

Frontend checks:

```sh
cd frontend
npm ci
npm run lint
npm run typecheck
npm test
npm run build
```

Gitleaks scan (optional locally; CI installs gitleaks 8.30.1 through the action):

```sh
gitleaks detect --source . --config .gitleaks.toml --redact
```

## Ignore rule coverage

`tests/repository/test_hygiene.py` verifies that sample runtime artifacts are ignored by both `.gitignore` and `.dockerignore`:

- `.env` and `.env.*`;
- SQLite databases, WAL/SHM companions and `.sqlite3.bak*`/`.db.bak*` backups;
- audio files, archives, logs, pid files, runtime directories and reports;
- token, secret and cookie files such as `tokens/`, `secrets/`, `cookies.txt`, `*.cookies.json`, `*.token` and `yandex_token*.json`.

The same suite verifies that source files are not accidentally ignored and that no prohibited runtime artifact or secret file is tracked by git.

`tests/repository/test_workflows.py` protects the workflow structure: required jobs, pinned action SHAs, minimal permissions, no production credential references and no old backend-only workflow.
