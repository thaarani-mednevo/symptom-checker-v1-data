#!/usr/bin/env bash
# Runs on the VPS (called by GitHub Actions after `git reset --hard <tested commit>`).
# Safe to run by hand too:  bash deploy/deploy.sh
set -euo pipefail

APP_DIR=/home/ubuntu/apps/mednevo/symptom_checker_v1
VENV="$APP_DIR/venv"
SERVICE=symptom-checker-v1
SOCK=/run/symptom-checker-v1/gunicorn.sock

cd "$APP_DIR"

echo "==> Deploying $(git rev-parse --short HEAD): $(git log -1 --pretty=%s)"

# shared/.env is the single source of config; load it for manage.py commands
set -a; . "$APP_DIR/shared/.env"; set +a

if [ -z "${DATAHUB_API_KEY:-}" ]; then
  echo "!! DATAHUB_API_KEY is empty in shared/.env - the API would be public" >&2
  exit 1
fi
if [ -z "${DB_NAME:-}" ] && [ -z "${DATABASE_URL:-}" ]; then
  echo "!! No database configured in shared/.env" >&2
  exit 1
fi

echo "==> Installing dependencies"
"$VENV/bin/pip" install --quiet --upgrade pip
"$VENV/bin/pip" install --quiet -r requirements.txt

echo "==> Django checks"
"$VENV/bin/python" manage.py check --deploy

echo "==> Migrating"
"$VENV/bin/python" manage.py migrate --noinput

echo "==> Collecting static"
"$VENV/bin/python" manage.py collectstatic --noinput --clear -v 0

echo "==> Restarting $SERVICE"
sudo -n /usr/bin/systemctl restart "$SERVICE"

echo "==> Health check"
for i in $(seq 1 15); do
  code=$(curl -s -o /dev/null -w '%{http_code}' --unix-socket "$SOCK" \
         -H 'Host: v1.data.mednevo.com' -H 'X-Forwarded-Proto: https' \
         http://localhost/login/ || true)
  if [ "$code" = "200" ]; then
    echo "==> OK (HTTP 200) - deploy finished"
    exit 0
  fi
  sleep 2
done

echo "!! Health check failed (last HTTP code: ${code:-none})" >&2
systemctl status "$SERVICE" --no-pager -l | tail -n 30 >&2 || true
exit 1
