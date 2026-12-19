# Security Policy

## Secrets and private data

- Never commit Yandex Music tokens, cookies, API keys, `.env` files, SSH keys or personal listening data.
- Do not paste tokens, cookies, request headers or private screenshots into issues, pull requests, discussions or logs.
- Runtime secrets must live outside the repository in a secret file or environment passed to Docker.
- Logs and UI must mask credentials and sensitive values.

## Authorized integrations

- Yandex Music integration must use official or user-authorized APIs.
- Do not bypass authentication, access controls, rate limits or DRM.
- Download only from sources that permit the requested download.
- Report access limitations as product limitations instead of implementing workarounds.

## Reporting a vulnerability

If a vulnerability is found in this public repository, use GitHub private vulnerability reporting when enabled, or contact the repository owner outside public issues. Do not publish credentials or exploit details in a public issue.

## Supported versions

The `main` branch is the only actively supported development line.
