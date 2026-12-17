---
paths:
  - "db/migrations/**"
  - "db/dashboard/migrations/**"
---

# Migrations

Conventions of `CLAUDE.md` sections 7 and 8 for a schema change (moved here by #695 Loop D PR 4). They load when a migration file is read or edited.

- Every schema change is an Alembic migration, tested up **and** down (Definition of Done).
- A CHECK constraint or server default goes into the migration and the model alike: `api/tests/test_schema_matches_models.py` compares both, as Postgres renders them, and fails on any difference; a deliberate one goes into its `ALLOWED` list with a one-line reason.
- Before any production migration: backup (`scripts/backup.sh`). Claude runs the production migration itself too (Maxi, 2026-12-08): backup, `bash scripts/migrate.sh` (`--operator` for the operator stack), the check of `alembic_version`, and the backups no longer needed deleted once that state is checked (the dumps' own period, `docs/13_DEPLOYMENT.md` §4, is the latest date).
- The workbench database Claude migrates itself, one step at a time, and hands Maxi only a step that failed: the backup and migration of the workbench database (`bash scripts/backup.sh --label before_migration_<NNN>`, `make migrate`, `docker compose restart api dispatcher`, then `voice` where the phone line runs, the check of `alembic_version`; recipe `docs/13_DEPLOYMENT.md` §4).
