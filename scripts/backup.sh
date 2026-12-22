#!/usr/bin/env bash
# Dump the database of DATABASE_URL, encrypted, into BACKUP_DIR (T-9.3, docs/13 §4).
#
#   bash scripts/backup.sh [--label NAME] [--no-encrypt]
#
#   --label NAME   goes into the file name (before_menu_import); a labelled dump is
#                  removed by the retention like any other, it holds the same
#                  customer data (docs/03 "Loeschkonzept")
#   --no-encrypt   plain dump, only for a database without customer data
#
# Configuration from the environment or .env: DATABASE_URL, BACKUP_PASSPHRASE_FILE,
# BACKUP_DIR (default backups/), BACKUP_KEEP_DAYS (1 to 30, default 14: docs/03 keeps
# backups 30 days at most; a file goes in the last nightly run before it reaches that
# age; the volume copies of scripts/volume_backup.sh in BACKUP_DIR go with the dumps),
# BACKUP_DOCKER_NETWORK, BACKUP_PG_CLIENT (auto, local, docker).
#
# Exit codes: 0 dump written and read back, 1 dump failed and nothing was kept,
# 2 wrong call or configuration.
set -euo pipefail
# shellcheck source=scripts/lib_pg.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib_pg.sh"

label=""
encrypt=1
while [ $# -gt 0 ]; do
    case "$1" in
        --label)
            [ $# -ge 2 ] || die 2 "--label needs a name"
            label="$2"
            shift 2
            ;;
        --no-encrypt)
            encrypt=0
            shift
            ;;
        *) die 2 "unknown argument: $1 (usage in the head of scripts/backup.sh)" ;;
    esac
done
[[ -z "$label" || "$label" =~ ^[a-z0-9_]+$ ]] ||
    die 2 "--label may only hold lower-case letters, digits and underscores"

pg_resolve_target
pg_resolve_client
env_default BACKUP_DIR
env_default BACKUP_KEEP_DAYS
backup_dir="${BACKUP_DIR:-$REPO_ROOT/backups}"
keep_days="${BACKUP_KEEP_DAYS:-14}"
# Checked before the dump: a value outside the period would keep customer data
# longer than docs/03 allows, and the missing backup.done row raises the alarm.
# At most nine digits, so the arithmetic cannot wrap a huge value into the range.
if ! [[ "$keep_days" =~ ^[0-9]{1,9}$ ]] || ((10#$keep_days < 1 || 10#$keep_days > 30)); then
    die 2 "BACKUP_KEEP_DAYS must be a number of days from 1 to 30 (docs/03: backups 30 days at most), not '$keep_days'; nothing dumped"
fi
keep_days=$((10#$keep_days))
# In minutes. A file that would pass the period before the next nightly run goes in
# this one; that run counts as on time for 26 hours (ALARM_BACKUP_HOURS). With one
# day that is every file but the dump just written (#1322 E2).
max_age=$((keep_days > 1 ? (keep_days * 24 - 26) * 60 : 0))
suffix=dump
if [ "$encrypt" = 1 ]; then
    require_passphrase
    suffix=dump.gpg
fi

umask 077
mkdir -p "$backup_dir"
name="maex_${PGDATABASE}_$(date -u +%Y%m%dT%H%M%SZ)${label:+_$label}.$suffix"
final="$backup_dir/$name"
# Its own file per process: two backups started in the same second get the same
# name and must never write into the same file. Keeps the suffix, so read_dump
# knows whether to decrypt it.
partial="$backup_dir/.partial_$$_$name"
taken="$final exists already (another backup in the same second?), nothing kept"
[ ! -e "$final" ] || die 1 "$taken"
trap 'rm -f "$partial"' EXIT

echo "backup of $TARGET_LABEL"
pg_sql "$PGDATABASE" "select 1" >/dev/null || die 1 "cannot connect to $TARGET_LABEL: $CONNECT_HINT"
pg_match_server_version "$PGDATABASE"

if [ "$encrypt" = 1 ]; then
    pg pg_dump --format=custom </dev/null | encrypt_stream >"$partial" ||
        die 1 "pg_dump failed, nothing kept"
else
    pg pg_dump --format=custom </dev/null >"$partial" || die 1 "pg_dump failed, nothing kept"
fi

# A dump only counts once it was read back to the end with the same passphrase.
verify_dump "$partial" || die 1 "the dump cannot be read back, nothing kept"
tables="$(dump_table_count "$partial")"
[ "$tables" -gt 0 ] || die 1 "the dump holds no table data, nothing kept"

# Publish without ever replacing a file: a hard link fails when the name is taken.
# Where the file system has no hard links, a rename that refuses an existing target.
if ! ln "$partial" "$final" 2>/dev/null; then
    [ ! -e "$final" ] || die 1 "$taken"
    mv -n "$partial" "$final"
    [ ! -e "$partial" ] || die 1 "$taken"
fi
echo "written: $final ($(wc -c <"$final" | tr -d ' ') bytes, $tables tables)"

# The operator's alarm misses this row when backups stop (api/jobs/monitor.py).
# The dump is good either way, so a failure here is a warning, not an exit.
# The operator stack's database (#827 F9) has no tenants and no such alarm.
if [ "$(pg_sql "$PGDATABASE" "select to_regclass('public.tenants') is null" 2>/dev/null)" = t ]; then
    echo "no tenants table (the operator database): no mark for the backup alarm"
else
    pg_sql "$PGDATABASE" "insert into audit_log (tenant_id, actor, action, entity)
        select id, 'backup', 'backup.done', 'database' from tenants" >/dev/null ||
        echo "warning: backup not recorded in audit_log, the backup alarm will fire" >&2
fi

# Only after a good run, and only dumps of this database, labelled ones included.
# A label is lower case; another database whose name starts with this one and a
# stamp (shop_20260101T000000Z next to shop) has its own stamp, with upper-case
# T and Z, behind the part that matches here, so an upper-case letter after the
# stamp means the dump is not ours (Codex PR #386).
find "$backup_dir" -maxdepth 1 -type f \
    -name "maex_${PGDATABASE}_????????T??????Z*.dump*" \
    ! -name "maex_${PGDATABASE}_????????T??????Z?*[[:upper:]]*" \
    ! -name "$name" -mmin "+$max_age" \
    -print -delete | sed "s/^/removed, BACKUP_KEEP_DAYS is $keep_days: /"
# The copies of scripts/volume_backup.sh follow the same period (#1158 E3,
# Maxi 2026-12-11: "Same as DB dumps"): n8n's holds guest events. They
# have no database in their name, so every copy in the folder counts.
find "$backup_dir" -maxdepth 1 -type f \
    -name "volume_*_????????T??????Z.tar.gz.gpg" -mmin "+$max_age" \
    -print -delete | sed "s/^/removed, BACKUP_KEEP_DAYS is $keep_days: /"
