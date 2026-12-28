#!/bin/zsh

# Build, migrate, and start the complete local development stack.
set -euo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "$0")" && pwd)
PROJECT_DIR=$(cd -- "$SCRIPT_DIR/.." && pwd)

compose() {
  docker compose -f "$PROJECT_DIR/docker-compose.yml"     -f "$PROJECT_DIR/docker-compose.override.yml" "$@"
}

if [[ ! -f "$PROJECT_DIR/.env" ]]; then
  print -u2 "Create .env yourself using .env.example and configure your local database and API keys."
  exit 1
fi

echo "Building RidePilot AI..."
compose build

# Pause database clients so startup hooks cannot race with schema migrations.
echo "Stopping application services before migrating..."
compose stop frontend ai-service quote-service booking-service

echo "Starting PostgreSQL and waiting for it to be healthy..."
compose up -d --wait --wait-timeout 90 postgres

echo "Applying AI Service migrations..."
compose run --rm --no-deps ai-service alembic -c alembic.ini upgrade head

echo "Initializing Quote Service tables when needed..."
compose run --rm --no-deps quote-service python -c   'import asyncio; from db.database import database; asyncio.run(database.init_db())'

echo "Applying Quote Service migration..."
compose exec -T postgres sh -c   'exec psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1'   < "$PROJECT_DIR/services/quote-service/migrations/0001_confirmed_locations.sql"

echo "Starting application services..."
compose up -d --wait --wait-timeout 90

echo ""
echo "Migrations completed and services started:"
echo "  Frontend         → http://localhost:3000"
echo "  AI Service       → http://localhost:8001/health"
echo "  Quote Service    → http://localhost:8002/health"
echo "  Booking Service  → http://localhost:8003/health"
echo "  Mock Providers   → http://localhost:8004/health"
