# AI Service database migrations

The AI Service uses its own Alembic history table,
`ai_service_alembic_version`, because Quote and Booking services share the
PostgreSQL server but own their own tables. The first migration creates the
legacy AI tables only when absent; it checks required columns and preserves
existing rows. The second migration adds `trip_locations` and
`trip_location_actions`.

Set `DATABASE_URL` to the intended PostgreSQL database, verify that target,
and run from the repository root using the project virtual environment:

```sh
.venv/bin/alembic -c services/ai-service/alembic.ini current
.venv/bin/alembic -c services/ai-service/alembic.ini upgrade head
```

Run the migration before enabling the pickup/drop-off API. The current
application startup still bootstraps only legacy AI tables for compatibility;
it does not create the new tables. Do not use `Base.metadata.create_all()` as a
replacement for `upgrade head`. No migration command should be run against a
database until its `DATABASE_URL` has been checked. Downgrading the new tables
removes their data; the baseline deliberately does not drop preexisting AI
tables.
