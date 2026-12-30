#!/bin/sh
# Offline only. Restore into a new, empty cluster. No cleanup of the source on failure.
set -eu
umask 077
name=$2
case "$name" in ""|[!A-Za-z0-9]*|*[!A-Za-z0-9._-]*) exit 2 ;; esac
dir="/vault/$name"

query() {
    psql -XAtq -v ON_ERROR_STOP=1 -c "$1"
}

offline() {
    busy=$(query "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
        AND backend_type='client backend' AND pid<>pg_backend_pid()")
    [ "$busy" = 0 ] || { echo "Other clients are connected" >&2; exit 1; }
}

drained() {
    safe=$(query "SELECT max_inflight=0 AND NOT EXISTS (SELECT FROM run_dispatch)
        AND NOT EXISTS (SELECT FROM agent_runs WHERE status IN ('queued','running'))
        AND NOT EXISTS (SELECT FROM workspace_runtimes WHERE status NOT IN ('collected','missing','expired'))
        AND NOT EXISTS (SELECT FROM run_recovery WHERE resolved_at IS NULL)
        AND NOT EXISTS (SELECT FROM shell_jobs WHERE state IN ('starting','running'))
        AND NOT EXISTS (SELECT FROM tool_resource_leases WHERE expires>extract(epoch FROM clock_timestamp()))
        FROM runtime_rollout")
    [ "$safe" = t ] || { echo "Close gate, drain, reconcile effects and collect workspaces first" >&2; exit 1; }
}

verify_payload() {
    cd "$dir"
    sha256sum -c SHA256SUMS
    pg_restore --list database.dump >/dev/null
    tar -tf storage.tar >/dev/null
}

case "$1" in
    backup)
        offline
        drained
        mkdir "$dir"
        cd "$dir"
        printf '%s\n' "$RUNTIME_IMAGE" > image
        pg_dump --no-acl --no-owner -Fc -f database.dump
        tar -cf storage.tar -C /data .
        offline
        drained
        sha256sum database.dump storage.tar image > SHA256SUMS
        verify_payload
        touch COMPLETE
        ;;
    restore)
        [ -f "$dir/COMPLETE" ]
        verify_payload
        [ "$(cat image)" = "$RUNTIME_IMAGE" ] || { echo "Restore with the recorded release image" >&2; exit 1; }
        offline
        tables=$(query "SELECT count(*) FROM pg_class WHERE relnamespace='public'::regnamespace")
        [ "$tables" = 0 ] && [ -z "$(ls -A /data)" ] || { echo "Restore requires empty targets" >&2; exit 1; }
        tar -xf storage.tar -C /data
        pg_restore --no-owner --no-acl --exit-on-error --single-transaction -d runtime database.dump
        drained
        ;;
    verify) [ -f "$dir/COMPLETE" ]; verify_payload ;;
    *) exit 2 ;;
esac
