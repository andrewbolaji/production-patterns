#!/usr/bin/env bash
# Start a throwaway Postgres, load the schema as a normal role, run every check.
set -euo pipefail
cd "$(dirname "$0")"

db=$(docker run --rm -d --network none -e POSTGRES_HOST_AUTH_METHOD=trust postgres:17-alpine)
trap 'docker stop "$db" >/dev/null' EXIT
sql() { docker exec -i "$db" psql -X -q -U postgres -h 127.0.0.1 -v ON_ERROR_STOP=1 "$@"; }

for _ in {1..60}; do sql -c 'SELECT 1' >/dev/null 2>&1 && break; sleep 0.5; done

# Superusers skip row level security even with FORCE, so neither role is one.
sql -c 'CREATE ROLE app_owner; CREATE ROLE app_user; GRANT CREATE ON SCHEMA public TO app_owner'
{ echo 'SET ROLE app_owner;'; cat schema.sql; } | sql
sql < test.sql 2>&1 | sed 's/^.*NOTICE:  //'
