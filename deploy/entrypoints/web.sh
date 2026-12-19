#!/bin/sh
set -eu
exec uvicorn backend.main:create_app --factory --host 0.0.0.0 --port "${MLM_WEB_PORT:-8000}"
