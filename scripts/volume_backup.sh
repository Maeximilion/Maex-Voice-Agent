#!/usr/bin/env bash
# Copy a Docker volume into BACKUP_DIR, encrypted, and bring such a copy back (#1141).
# For volumes scripts/backup.sh does not cover, first of all n8n's before a major
# upgrade: it holds the stored credentials and the key they are encrypted with.
#
#   bash scripts/volume_backup.sh save <compose service> [--volume NAME]
#   bash scripts/volume_backup.sh restore <file> <compose service> [--volume NAME]
#
# The volume is the one named volume of the service in the Compose project of the
# current folder (`docker compose volumes <service>`), or NAME as `docker volume ls`
# shows it. A copy is gpg-encrypted with BACKUP_PASSPHRASE_FILE (as scripts/backup.sh),
# kept only once it was read back to the end, and never overwrites a file. A restore
# reads the whole copy first, refuses while a container uses the volume, and replaces
# the volume's content only after the copy was unpacked next to it.
# Configuration from the environment or .env: BACKUP_DIR (default backups/),
# BACKUP_PASSPHRASE_FILE. Needs docker, gpg and tar. The nightly scripts/backup.sh
# removes copies before they are older than BACKUP_KEEP_DAYS, as it does its dumps.
set -euo pipefail
source "$(dirname "${BASH_SOURCE[0]}")/lib_pg.sh"

# By digest (the index of alpine:3.24, the same as in deploy/asterisk/image/Dockerfile;
# Dependabot moves only that one, a test fails until this follows), with no network
# and only the capabilities tar needs: the container sees n8n's stored
# credentials (#1158 E2). DAC_OVERRIDE reads and replaces files of any owner;
# never DAC_READ_SEARCH, which opens host files by handle (#1158 E5).
IMAGE=alpine:3.24@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf
RUN=(docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges)
usage="usage in the head of scripts/volume_backup.sh"

volume_of() { # volume_of <service> <explicit name or empty>
    if [ -n "$2" ]; then
        echo "$2"
        return
    fi
    # From the project's configuration, not from its containers: before a restore
    # the service's container is removed, and `docker compose volumes` lists nothing.
    local config found
    config="$(docker compose config --format json 2>/dev/null)" ||
        die 2 "docker compose finds no project here: run it in the stack's folder or name the volume with --volume"
    found="$(python3 -c '
import json, sys
config, service = json.load(sys.stdin), sys.argv[1]
keys = [v["source"] for v in config.get("services", {}).get(service, {}).get("volumes", []) if v.get("type") == "volume"]
print("\n".join(config.get("volumes", {}).get(k, {}).get("name", k) for k in keys))
' "$1" <<<"$config")" || die 2 "cannot read the volumes of service $1 from the Compose configuration"
    [ -n "$found" ] || die 2 "service $1 has no named volume in this Compose project"
    [ "$(wc -l <<<"$found")" = 1 ] || die 2 "service $1 has several volumes, name one with --volume"
    echo "$found"
}

entries() { # entries <encrypted copy>: number of entries, after reading it to the end
    gpg_quiet --decrypt "$1" | tar -tzf - | wc -l
}

save() {
    local volume="$1" dir final partial count
    docker volume inspect "$volume" >/dev/null 2>&1 || die 1 "volume $volume does not exist, nothing kept"
    require_passphrase
    env_default BACKUP_DIR
    dir="${BACKUP_DIR:-$REPO_ROOT/backups}"
    umask 077
    mkdir -p "$dir"
    final="$dir/volume_${volume}_$(date -u +%Y%m%dT%H%M%SZ).tar.gz.gpg"
    partial="$dir/.partial_$$_$(basename "$final")"
    [ ! -e "$final" ] || die 1 "$final exists already, nothing kept"
    trap 'rm -f "$partial"' EXIT
    "${RUN[@]}" --cap-add DAC_OVERRIDE --read-only -v "$volume:/d:ro" "$IMAGE" \
        tar -czpf - -C /d . | encrypt_stream >"$partial" ||
        die 1 "reading volume $volume failed, nothing kept"
    count="$(entries "$partial")" || die 1 "the copy cannot be read back, nothing kept"
    [ "$count" -gt 1 ] || die 1 "volume $volume is empty, nothing kept"
    mv -n "$partial" "$final"
    [ ! -e "$partial" ] || die 1 "$final appeared meanwhile, nothing kept"
    trap - EXIT
    echo "saved $volume ($count entries) to $final"
}

restore() {
    local file="$1" volume="$2" count
    [ -s "$file" ] || die 2 "no copy at $file"
    require_passphrase
    docker volume inspect "$volume" >/dev/null 2>&1 || die 1 "volume $volume does not exist"
    [ -z "$(docker ps -aq --filter "volume=$volume")" ] ||
        die 1 "a container still uses volume $volume: stop and remove it first (docker compose rm -sf <service>)"
    count="$(entries "$file")" || die 1 "$file cannot be read with this passphrase, volume left alone"
    # Unpacked next to the old content first: a copy that breaks off midway leaves
    # the volume as it was.
    gpg_quiet --decrypt "$file" | "${RUN[@]}" -i --cap-add CHOWN --cap-add DAC_OVERRIDE \
        --cap-add FOWNER -v "$volume:/d" "$IMAGE" sh -c '
        set -e
        rm -rf /d/.incoming && mkdir /d/.incoming
        tar -xzpf - -C /d/.incoming || { rm -rf /d/.incoming; exit 1; }
        find /d -mindepth 1 -maxdepth 1 ! -name .incoming -exec rm -rf {} +
        find /d/.incoming -mindepth 1 -maxdepth 1 -exec mv {} /d/ \;
        chown "$(stat -c %u:%g /d/.incoming)" /d
        chmod "$(stat -c %a /d/.incoming)" /d
        rmdir /d/.incoming' || die 1 "unpacking into $volume failed"
    echo "restored $volume ($count entries) from $file"
}

[ $# -ge 2 ] || die 2 "$usage"
command="$1"
shift
explicit=""
args=()
while [ $# -gt 0 ]; do
    case "$1" in
        --volume)
            [ $# -ge 2 ] || die 2 "--volume needs a name"
            explicit="$2"
            shift 2
            ;;
        *)
            args+=("$1")
            shift
            ;;
    esac
done
case "$command" in
    save)
        [ ${#args[@]} = 1 ] || die 2 "$usage"
        # A die inside $(...) ends only that subshell: hand its status on.
        volume="$(volume_of "${args[0]}" "$explicit")" || exit $?
        save "$volume"
        ;;
    restore)
        [ ${#args[@]} = 2 ] || die 2 "$usage"
        volume="$(volume_of "${args[1]}" "$explicit")" || exit $?
        restore "${args[0]}" "$volume"
        ;;
    *) die 2 "$usage" ;;
esac
