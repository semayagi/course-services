#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"

if [ ! -f .env ]; then
    echo "==> Creating .env from .env.example"
    cp .env.example .env
fi

echo "==> 1/4 Starting infrastructure (db, redis)"
docker compose --file docker-compose.yml up db redis -d --wait

echo "==> 2/4 Running Alembic migrations (one-shot)"
docker compose --file docker-compose.yml up migrate --exit-code-from migrate

echo "==> 3/4 Starting course-service API"
docker compose --file docker-compose.yml up course-service -d --wait

echo "==> 4/4 Starting Celery worker and beat scheduler"
docker compose --file docker-compose.yml up celery-worker celery-beat -d

docker compose --file docker-compose.yml ps
