#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")/course-service"

echo "==> 1/7 Unit tests (coverage >= 75%)"
uv run pytest -v -m unit --cov=src --cov-report=term-missing --cov-fail-under=75

echo "==> 2/7 isort check"
uv run isort --check ./src ./tests

echo "==> 3/7 black check"
uv run black --check ./src ./tests

echo "==> 4/7 mypy strict"
uv run mypy ./src --config-file pyproject.toml

echo "==> 5/7 ruff check"
uv run ruff check ./src ./tests --config pyproject.toml

echo "==> 6/7 pylint check"
uv run pylint ./src --rcfile pyproject.toml

echo "==> 7/7 Docker build (course-service/yagid:20261219)"
docker build . -t course-service/yagid:20261219
