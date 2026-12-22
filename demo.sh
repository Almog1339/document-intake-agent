#!/bin/sh
# The public demo in one container: the policy index, the mock ERP and the API.
# A company would run its own ERP and leave this script out.
set -e
if [ -z "$INTAKE_API_KEY" ]; then
  echo "INTAKE_API_KEY must be set: this service is reachable from the internet." >&2
  exit 1
fi
.venv/bin/python -m app.index_policies
ERP_URL=http://127.0.0.1:8001 MOCK_ERP_KEEP_SECONDS=60
export ERP_URL MOCK_ERP_KEEP_SECONDS
.venv/bin/uvicorn app.integrations.mock_erp:app --host 127.0.0.1 --port 8001 &
exec .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}"
