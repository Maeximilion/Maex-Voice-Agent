"""The migrated schema and the models agree on CHECK constraints and server
defaults (round 2 plan #1275 item 7, part of #1266).

`compare_metadata` in test_migration_002 compares tables, columns and types,
but not CHECK constraints and only loosely server defaults. Here both sides
are rendered by Postgres itself: one database is migrated to head, a second
one gets `Base.metadata.create_all`, and the two are reflected the same way.
Postgres normalises every expression on the way in (`IN (...)` becomes
`= ANY (ARRAY[...])`, casts are added), so equal text means equal rules.
"""

from sqlalchemy import create_engine, inspect, text

from api.models import Base

# (table, kind, name) -> one-line reason why migration and model may differ.
# kind is "check" (a constraint name) or "default" (a column name).
ALLOWED: dict[tuple[str, str, str], str] = {}


def _create_all(url: str) -> None:
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            # Database-wide, so migration 002 creates it outside any model.
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            Base.metadata.create_all(conn)
    finally:
        engine.dispose()


def _rules(url: str) -> dict[tuple[str, str, str], str | None]:
    engine = create_engine(url)
    try:
        insp = inspect(engine)
        rules: dict[tuple[str, str, str], str | None] = {}
        for table in insp.get_table_names():
            if table == "alembic_version":
                continue
            for check in insp.get_check_constraints(table):
                rules[(table, "check", str(check["name"]))] = check["sqltext"]
            for column in insp.get_columns(table):
                rules[(table, "default", column["name"])] = column["default"]
        return rules
    finally:
        engine.dispose()


def _mismatches(migrated: dict, modelled: dict) -> list[str]:
    lines = []
    for key in sorted(migrated.keys() | modelled.keys()):
        if key in ALLOWED:
            continue
        got, want = migrated.get(key, "<missing>"), modelled.get(key, "<missing>")
        if got != want:
            lines.append(f"{key}: migration {got!r}, model {want!r}")
    return lines


def test_checks_and_server_defaults_match_the_models(
    migrated_template_url, scratch_db_url
):
    # The template is migrated to head once per run; it is only read here.
    _create_all(scratch_db_url)
    migrated, modelled = _rules(migrated_template_url), _rules(scratch_db_url)
    assert any(kind == "check" for _, kind, _ in migrated), "no CHECK reflected"
    problems = _mismatches(migrated, modelled)
    assert not problems, "Migration and models differ:\n" + "\n".join(problems)
    # A fixed mismatch leaves its allowlist line behind; this keeps the list honest.
    stale = [key for key in ALLOWED if migrated.get(key) == modelled.get(key)]
    assert not stale, f"Allowlist entries that match now, remove them: {stale}"
