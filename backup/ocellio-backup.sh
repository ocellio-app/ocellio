#!/bin/sh
# shellcheck shell=busybox
# ocellio backup sidecar (ADR-BR 06ad35e1, WP-BR1a).
#
# Every OCELLIO_BACKUP_INTERVAL_MIN minutes: pg_dump -Fc | age -r <recipients>
# into $OCELLIO_BACKUP_DIR as ocellio-<instance>-<UTC>.dump.age plus .sha256,
# then latest.json. Dumps older than OCELLIO_BACKUP_KEEP_HOURS are removed; the
# NAS pulls the files over SSH (read-only rrsync) long before that.
#
# Refuses to start without a valid age recipient: there is never a plaintext
# dump. Only public keys live here; the private keys stay with the owner.
#
# Usage: ocellio-backup [loop|once]
#   loop (default): dump every OCELLIO_BACKUP_INTERVAL_MIN (first after
#                   OCELLIO_BACKUP_FIRST_DELAY_S) and, every OCELLIO_BACKUP_POLL_S
#                   seconds, serve the app's backup requests (a58 migration guard):
#                   an open row in _backup_requests gets a dump right away and the
#                   result (file, sha256 or error) written back. Every
#                   scheduled run is reported there too, as a finished row
#                   with reason 'scheduled' (Settings → About shows the last).
#   once:           one run; exit 0 on success, 1 on a failed dump.
# Exit 2: configuration error (instance, numbers, recipients).
# Connection: the standard libpq variables PGHOST, PGUSER, PGDATABASE, PGPASSWORD.
set -eu
set -o pipefail
umask 027

INSTANCE="${OCELLIO_INSTANCE:-}"
DIR="${OCELLIO_BACKUP_DIR:-/backup}"
INTERVAL_MIN="${OCELLIO_BACKUP_INTERVAL_MIN:-60}"
KEEP_HOURS="${OCELLIO_BACKUP_KEEP_HOURS:-48}"
FIRST_DELAY_S="${OCELLIO_BACKUP_FIRST_DELAY_S:-120}"
POLL_S="${OCELLIO_BACKUP_POLL_S:-10}"

log() { echo "backup: $*"; }
die() { echo "backup: $*" >&2; exit 2; }

case "$INSTANCE" in
  '' | *[!a-z0-9-]*) die "OCELLIO_INSTANCE must match [a-z0-9-]+ (got '$INSTANCE')" ;;
esac
for n in "$INTERVAL_MIN" "$KEEP_HOURS" "$FIRST_DELAY_S" "$POLL_S"; do
  case "$n" in '' | *[!0-9]*) die "interval, keep, delay and poll must be whole numbers (got '$n')" ;; esac
done
[ "$INTERVAL_MIN" -ge 1 ] || die "OCELLIO_BACKUP_INTERVAL_MIN must be at least 1"
[ "$POLL_S" -ge 1 ] || die "OCELLIO_BACKUP_POLL_S must be at least 1"

# X25519 recipients: "age1" + 58 bech32 characters (no 1, b, i, o).
RECIPIENT_ARGS=""
RECIPIENTS=0
for r in $(echo "${OCELLIO_BACKUP_AGE_RECIPIENTS:-}" | tr ',' ' '); do
  echo "$r" | grep -Eq '^age1[02-9ac-hj-np-z]{58}$' || die "invalid age recipient: $r"
  RECIPIENT_ARGS="$RECIPIENT_ARGS -r $r"
  RECIPIENTS=$((RECIPIENTS + 1))
done
# Self-hosting (task 06b09312-1057): with OCELLIO_BACKUP_AUTO_KEY=true and no
# recipient, one age identity is created in the backup folder, so a fresh
# instance backs up encrypted without a manual step. It lies next to the dumps:
# copy it somewhere safe - restores need it, and losing the volume loses both.
if [ "$RECIPIENTS" -eq 0 ] && [ "${OCELLIO_BACKUP_AUTO_KEY:-false}" = "true" ]; then
  KEYFILE="$DIR/backup-key.txt"
  mkdir -p "$DIR" || die "cannot create $DIR"
  if [ ! -s "$KEYFILE" ]; then
    (umask 077 && age-keygen -o "$KEYFILE" 2>/dev/null) || die "cannot create $KEYFILE"
    log "created backup key $KEYFILE - copy it somewhere safe, restores need it"
  fi
  pub=$(age-keygen -y "$KEYFILE") || die "unreadable backup key $KEYFILE"
  RECIPIENT_ARGS=" -r $pub"
  RECIPIENTS=1
fi
[ "$RECIPIENTS" -ge 1 ] || die "no age recipient in OCELLIO_BACKUP_AGE_RECIPIENTS - refusing to start, never a plaintext dump"

write_status() {
  printf '%s\n' "$1" > "$DIR/latest.json.part" && mv -f "$DIR/latest.json.part" "$DIR/latest.json"
}

dump() {
  # Compose points OCELLIO_BACKUP_DIR at /backup/<instance>; the first run creates
  # it below the host root (setgid there keeps it readable for the NAS user).
  mkdir -p "$DIR" || return 1
  # Counts first, for the restore drill; writes during the dump can make the
  # restored numbers slightly larger, never smaller for the append-only events.
  counts=$(psql -X -At -v ON_ERROR_STOP=1 -c \
    "select (select count(*) from nodes)||','||(select count(*) from edges)||','||(select count(*) from events)") || return 1
  # shellcheck disable=SC2086 # RECIPIENT_ARGS is a validated word list
  pg_dump -Fc --no-password | age $RECIPIENT_ARGS > "$part" || return 1
  mv -f "$part" "$DIR/$name" || return 1
  created=1
  (cd "$DIR" && sha256sum "$name" > "$name.sha256.part" && mv -f "$name.sha256.part" "$name.sha256")
}

run_once() {
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  name="ocellio-$INSTANCE-$ts.dump.age"
  # A manual run in the same second as the loop must not reuse (and on failure
  # delete) the other run's file.
  [ ! -e "$DIR/$name" ] && [ ! -e "$DIR/$name.part" ] || name="ocellio-$INSTANCE-$ts-$$.dump.age"
  part="$DIR/$name.part"
  created=0
  err=$(mktemp)
  start=$(date +%s)
  if dump 2>"$err"; then
    duration=$(($(date +%s) - start))
    bytes=$(stat -c %s "$DIR/$name")
    sha=$(cut -d' ' -f1 "$DIR/$name.sha256")
    nodes=$(echo "$counts" | cut -d, -f1)
    edges=$(echo "$counts" | cut -d, -f2)
    events=$(echo "$counts" | cut -d, -f3)
    write_status "{\"instance\":\"$INSTANCE\",\"file\":\"$name\",\"finished_at\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"bytes\":$bytes,\"sha256\":\"$sha\",\"duration_s\":$duration,\"ok\":true,\"counts\":{\"nodes\":$nodes,\"edges\":$edges,\"events\":$events}}" \
      || log "cannot write $DIR/latest.json"
    log "ok $name bytes=$bytes duration_s=$duration"
    rc=0
  else
    # Only what this run wrote: never another run's dump.
    rm -f "$part" "$DIR/$name.sha256.part"
    [ "$created" -eq 0 ] || rm -f "$DIR/$name" "$DIR/$name.sha256"
    # shellcheck disable=SC1003 # strips quotes and backslashes, no escaping intended
    msg=$(grep -v '^[[:space:]]*$' "$err" | head -n 1 | tr '\r\t' '  ' | tr -d '"\\' | tr -d '[:cntrl:]' | cut -c1-200)
    [ -n "$msg" ] || msg="unknown error"
    write_status "{\"instance\":\"$INSTANCE\",\"file\":null,\"finished_at\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\",\"ok\":false,\"error\":\"$msg\"}" \
      || log "cannot write $DIR/latest.json"
    log "FAILED: $msg"
    rc=1
  fi
  rm -f "$err"
  return "$rc"
}

prune() {
  find "$DIR" -maxdepth 1 -type f \( -name 'ocellio-*.dump.age' -o -name 'ocellio-*.dump.age.sha256' \) \
    -mmin +$((KEEP_HOURS * 60)) -delete 2>/dev/null || log "prune failed in $DIR"
  # Leftovers of a run that was killed mid-dump.
  find "$DIR" -maxdepth 1 -type f -name '*.part' -mmin +$((INTERVAL_MIN * 2)) -delete 2>/dev/null || true
}

# The app's migration guard asks for a dump before it migrates (a58). The app
# creates _backup_requests with its first request; until then the query fails
# and is ignored. Values reach SQL only as psql variables, never spliced.
serve_request() {
  rid=$(psql -X -At -v ON_ERROR_STOP=1 -c \
    "select id from _backup_requests where finished_at is null order by requested_at limit 1" 2>/dev/null) || return 0
  [ -n "$rid" ] || return 0
  echo "$rid" | grep -Eq '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' \
    || { log "ignoring malformed request id"; return 0; }
  log "request $rid"
  if run_once; then
    psql -X -q -v ON_ERROR_STOP=1 -v id="$rid" -v file="$name" -v sha="$sha" >/dev/null <<'SQL' || log "cannot record request $rid"
update _backup_requests set finished_at = now(), ok = true, file = :'file', sha256 = :'sha' where id = :'id';
SQL
  else
    psql -X -q -v ON_ERROR_STOP=1 -v id="$rid" -v err="$msg" >/dev/null <<'SQL' || log "cannot record request $rid"
update _backup_requests set finished_at = now(), ok = false, error = :'err' where id = :'id';
SQL
  fi
  prune
}

# Each scheduled run as a finished row (task 06b1aa53): the guard reuses only
# rows with its own reason and serves only open rows, so these never answer a
# request. Rows older than 30 days are dropped. Until the app has created the
# table this fails and is ignored, like serve_request.
record_run() {
  if [ "$1" -eq 0 ]; then
    psql -X -q -v ON_ERROR_STOP=1 -v file="$name" -v sha="$sha" >/dev/null 2>&1 <<'SQL' || true
insert into _backup_requests (id, reason, finished_at, ok, file, sha256)
  values (gen_random_uuid(), 'scheduled', now(), true, :'file', :'sha');
delete from _backup_requests where reason = 'scheduled' and finished_at < now() - interval '30 days';
SQL
  else
    psql -X -q -v ON_ERROR_STOP=1 -v err="$msg" >/dev/null 2>&1 <<'SQL' || true
insert into _backup_requests (id, reason, finished_at, ok, error)
  values (gen_random_uuid(), 'scheduled', now(), false, :'err');
delete from _backup_requests where reason = 'scheduled' and finished_at < now() - interval '30 days';
SQL
  fi
}

case "${1:-loop}" in
  once)
    if run_once; then rc=0; else rc=1; fi
    prune
    exit "$rc"
    ;;
  loop)
    log "start instance=$INSTANCE recipients=$RECIPIENTS interval_min=$INTERVAL_MIN keep_hours=$KEEP_HOURS poll_s=$POLL_S dir=$DIR"
    next=$(($(date +%s) + FIRST_DELAY_S))
    while :; do
      serve_request
      if [ "$(date +%s)" -ge "$next" ]; then
        if run_once; then record_run 0; else record_run 1; fi
        prune
        next=$(($(date +%s) + INTERVAL_MIN * 60))
      fi
      sleep "$POLL_S"
    done
    ;;
  *) die "usage: ocellio-backup [loop|once]" ;;
esac
