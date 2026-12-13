#!/usr/bin/env bash
# Restore a dump written by backup.sh (T-9.3, docs/13 §4).
#
#   bash scripts/restore.sh FILE --check [--without-owners]
#   bash scripts/restore.sh FILE --replace DATABASE [--without-owners]
#
#   --check              rehearsal: restore into a scratch database, report, drop it.
#                        The database of DATABASE_URL is not touched
#   --replace DATABASE   restore and put the result in place of the database of
#                        DATABASE_URL; DATABASE must be its name, as a confirmation
#   --without-owners     for a server without the roles of the dump: everything
#                        belongs to the user who restores, grants of the dump are
#                        left out (the application's role still gets its rights)
#
# Owners and grants come back as the dump holds them (#984), and the settings of the
# database replaced (alter database ... set) carry over to the restored one.
#
# The dump always goes into a new database first. --replace then renames the current
# database to <name>_before_restore_<time> and the new one into its place: nothing is
# dropped, the way back is a rename. That copy is dropped by hand within
# BACKUP_KEEP_DAYS days (docs/13 §4). Stop api, dispatcher and voice before, a database with
# open sessions cannot be renamed. Afterwards, before anything takes a call: migrate.sh
# where the code is newer, then the replay of the erasure ledger it prints (#1085).
#
# Exit codes: 0 done, 1 failed and nothing changed, 2 wrong call or configuration.
set -euo pipefail
# shellcheck source=scripts/lib_pg.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib_pg.sh"

file=""
mode=""
confirm=""
without_owners=0
while [ $# -gt 0 ]; do
    case "$1" in
        --check)
            mode=check
            shift
            ;;
        --replace)
            [ $# -ge 2 ] || die 2 "--replace needs the name of the database"
            mode=replace
            confirm="$2"
            shift 2
            ;;
        --without-owners)
            without_owners=1
            shift
            ;;
        -*) die 2 "unknown argument: $1 (usage in the head of scripts/restore.sh)" ;;
        *)
            [ -z "$file" ] || die 2 "one dump file at a time"
            file="$1"
            shift
            ;;
    esac
done
[ -n "$file" ] || die 2 "name the dump file (usage in the head of scripts/restore.sh)"
[ -f "$file" ] || die 2 "no such file: $file"
[ -n "$mode" ] || die 2 "say --check or --replace DATABASE"

pg_resolve_target
pg_resolve_client
if [ "$mode" = replace ] && [ "$confirm" != "$PGDATABASE" ]; then
    die 2 "--replace names '$confirm', but DATABASE_URL points at '$PGDATABASE'"
fi
case "$file" in
    *.gpg) require_passphrase ;;
esac

env_default BACKUP_MAINTENANCE_DB
maintenance="${BACKUP_MAINTENANCE_DB:-postgres}"
stamp="$(date -u +%Y%m%d_%H%M%S)"
scratch="${PGDATABASE}_restore_${stamp}_$$"
previous="${PGDATABASE}_before_restore_${stamp}"
if [ ${#scratch} -gt 63 ] || [ ${#previous} -gt 63 ]; then
    die 2 "database name too long for the names restore needs next to it"
fi

echo "restore of $(basename "$file") on $TARGET_LABEL ($mode)"
pg_sql "$maintenance" "select 1" >/dev/null ||
    die 1 "cannot connect to ${PGHOST}:${PGPORT}/${maintenance}: $CONNECT_HINT; nothing changed"
pg_match_server_version "$maintenance"
verify_dump "$file" || die 1 "cannot read the dump to its end; nothing changed"
tables="$(dump_table_count "$file")"
[ "$tables" -gt 0 ] || die 1 "the dump holds no table data; nothing changed"

# Every earlier --replace left a full copy of the data behind on purpose. Nothing
# expires them, so each run names them until somebody drops them.
kept="$(pg_sql "$maintenance" "select string_agg(datname, ', ' order by datname) from pg_database where datname like '${PGDATABASE}\_before\_restore\_%'")"
if [ -n "$kept" ]; then
    echo "kept from earlier restores, with customer data, drop them within BACKUP_KEEP_DAYS days of their restore (docs/13 §4): $kept"
fi

# Whose data a database holds (#1130 finding 21): every stack's database has the
# same name, so --replace compares the tenants as well. Empty: no table at all, or
# an empty tenants table, a database where nothing can be lost.
tenants_of() {
    local has
    has="$(pg_sql "$1" "select to_regclass('public.tenants') is not null")" || return 1
    if [ "$has" = t ]; then
        pg_sql "$1" "select coalesce(string_agg(k, ', ' order by k), '') from (select coalesce(customer_key, id::text) k from tenants) t"
    else
        pg_sql "$1" "select case when count(*) > 0 then '(no tenants table)' else '' end from information_schema.tables where table_schema = 'public'"
    fi
}

scratch_exists=0
drop_scratch() {
    [ "$scratch_exists" = 1 ] || return 0
    scratch_exists=0
    pg_sql "$maintenance" "drop database if exists \"$scratch\"" ||
        echo "warning: scratch database $scratch is left behind, drop it by hand" >&2
}
trap drop_scratch EXIT

# template0: the dump brings its own extensions and must not meet leftovers.
pg_sql "$maintenance" "create database \"$scratch\" template template0" ||
    die 1 "cannot create the scratch database; nothing changed"
scratch_exists=1
restore_args=(--exit-on-error --dbname "$scratch")
if [ "$without_owners" = 1 ]; then
    restore_args+=(--no-owner --no-privileges)
    echo "without owners and grants of the dump: everything belongs to the user who restores"
fi
pg_restore_from "$file" "${restore_args[@]}" ||
    die 1 "pg_restore failed; nothing changed. If a role of the dump does not exist on this server, create it first (bash scripts/db_role.sh for the application's) or restore with --without-owners"

# The application's role gets its rights here as well, before the swap: a dump from
# before the role, or one restored --without-owners, has none, and a restored
# database the application cannot read would be the next outage (#252).
connected_as="$(pg_sql "$maintenance" "select current_user")" ||
    die 1 "the server no longer answers; nothing changed"
pg_resolve_app_role "$connected_as"
if [ -n "$APP_ROLE" ]; then
    app_grants_sql "$scratch" "$APP_ROLE" | pg_script "$scratch" ||
        die 1 "cannot give the role $APP_ROLE its rights on the restored database (bash scripts/db_role.sh creates the role); nothing changed"
    echo "rights of the application's role $APP_ROLE set"
fi

# Settings of the database itself are no part of a dump without --create. Those of
# the database replaced carry over, in --check as well, so a setting this user may
# not set fails the rehearsal and not the real run.
# shortcut: a list setting (search_path) comes back as one quoted value; none is set today.
pg_sql "$maintenance" "select format('alter database %I set %s = %L;', '$scratch', split_part(c, '=', 1), substr(c, strpos(c, '=') + 1)) from pg_db_role_setting s join pg_database d on d.oid = s.setdatabase, unnest(s.setconfig) c where d.datname = '$PGDATABASE' and s.setrole = 0" |
    pg_script "$maintenance" ||
    die 1 "cannot carry the settings of $PGDATABASE over to the restored database; nothing changed"

revision="$(pg_sql "$scratch" "select version_num from alembic_version" 2>/dev/null || true)"
restored="$(pg_sql "$scratch" "select count(*) from information_schema.tables where table_schema = 'public'")"
dumped_tenants="$(tenants_of "$scratch")" ||
    die 1 "cannot read the tenants of the restored database; nothing changed"
echo "restored: $restored of $tables tables, schema revision ${revision:-unknown}, tenants: ${dumped_tenants:-none}"

if [ "$mode" = check ]; then
    drop_scratch
    echo "restore check passed, $PGDATABASE untouched"
    exit 0
fi

swap="alter database \"$scratch\" rename to \"$PGDATABASE\""
exists="$(pg_sql "$maintenance" "select count(*) from pg_database where datname = '$PGDATABASE'")"
if [ "$exists" = 1 ]; then
    current_tenants="$(tenants_of "$PGDATABASE")" ||
        die 1 "cannot read the tenants of $PGDATABASE; nothing changed"
    if [ -n "$current_tenants" ] && [ "$current_tenants" != "$dumped_tenants" ]; then
        die 1 "the dump holds tenants ${dumped_tenants:-none}, $PGDATABASE holds $current_tenants, so the dump is another stack's; nothing changed. To put it there all the same, rename $PGDATABASE aside by hand first"
    fi
    sessions="$(pg_sql "$maintenance" "select count(*) from pg_stat_activity where datname = '$PGDATABASE' and backend_type = 'client backend'")"
    [ "$sessions" = 0 ] ||
        die 1 "$sessions session(s) still connected to $PGDATABASE, stop api, dispatcher and voice first (docker compose stop api dispatcher voice); nothing changed"
    # One statement string is one transaction: both renames or none.
    swap="alter database \"$PGDATABASE\" rename to \"$previous\"; $swap"
fi
if ! pg_sql "$maintenance" "$swap"; then
    # The connection may have dropped after the server committed. Both renames are
    # one transaction, so the scratch name is gone exactly when the swap happened.
    left="$(pg_sql "$maintenance" "select count(*) from pg_database where datname = '$scratch'" 2>/dev/null || true)"
    case "$left" in
        1) die 1 "could not swap the databases; nothing changed" ;;
        0) echo "warning: the swap reported an error, but the server has renamed the databases" >&2 ;;
        *)
            # Unknown is unknown: no cleanup on a guess.
            scratch_exists=0
            die 1 "the swap reported an error and the server cannot be asked: outcome unknown. If a database $scratch still exists, nothing changed and it can be dropped; if not, $PGDATABASE holds the restored state"
            ;;
    esac
fi
scratch_exists=0

echo "$PGDATABASE now holds the restored state, schema revision ${revision:-unknown}"
if [ "$exists" = 1 ]; then
    echo "previous state kept as $previous; once the restored state is checked: drop database \"$previous\""
fi
echo "if the code is newer than that revision: bash scripts/migrate.sh"
# U7 (#1085): what was erased after the dump is in the dump again. The replay runs
# in the application's image on the code's schema, so after migrate.sh, and before
# anything takes a call. The time comes from the name backup.sh gave the dump.
dumped="$(basename "$file" | grep -oE '_[0-9]{8}T[0-9]{6}Z' | tail -n 1 | tr -d _ || true)"
echo "then, before api, dispatcher and voice start, replay the erasure ledger (docs/09 §2 step 5): docker compose run --rm --no-deps -T api python -m api.jobs.data_requests replay --since ${dumped:-<UTC time of the dump>} < ~/erasure_ledger.csv"
