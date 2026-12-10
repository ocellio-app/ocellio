#!/bin/bash
# Restore drill for ocellio backups (ADR-BR 06ad35e1, WP-BR1c). Monthly, on the owner's machine.
#
#   scripts/restore_drill.sh <dump.age> [latest.json]
#
# Decrypts the dump with the private age key, restores it into a throwaway
# pgvector:pg16 container on a private Docker network, counts nodes/edges/events,
# compares them with latest.json (written by the sidecar in the same run) and
# prints the duration. Touches no server; everything is removed afterwards.
#
# The key is streamed, never written to disk:
#   OCELLIO_DRILL_KEY_REF   1Password reference, read with `op read` (default)
#   OCELLIO_DRILL_KEY_FILE  a key file instead (tests, break-glass from paper)
# The sidecar image (backup/Dockerfile) brings age and pg_restore 16, so the Mac
# needs only Docker (and the 1Password CLI for the default path).
#
# Migration probe (a57; on the owner's machine with the monthly drill, the app itself
# guards every start since a58 — src/ocellio/db/migration_guard.py):
#   OCELLIO_DRILL_APP_IMAGE     release image; after the restore it runs
#                               `python -m ocellio.db.migrate` and the dry-run of
#                               `python -m ocellio.ops.canonicalize_scopes` against
#                               the restored copy, on the same private network.
#   OCELLIO_DRILL_ALLOW_SHRINK  comma list of tables a migration may shrink or
#                               drop on purpose (the owner's decision per release).
# Every table's row count is taken before and after; a table that loses rows or
# disappears is a FAIL unless it is listed.
#
# Exit 0: PASS. Exit 1: restore failed, counts off, migration failed or a table
# lost rows. Exit 2: usage.
set -euo pipefail

DUMP=${1:-}
LATEST=${2:-}
[[ -n "$DUMP" && -f "$DUMP" ]] || { echo "usage: $0 <dump.age> [latest.json]" >&2; exit 2; }
[[ -z "$LATEST" || -f "$LATEST" ]] || { echo "latest.json not found: $LATEST" >&2; exit 2; }
# Dump and latest.json come from a server: treat both as untrusted input. The
# name never reaches a shell, and only validated integers reach arithmetic.
NAME_RE='^ocellio-[a-z0-9-]+-[0-9]{8}T[0-9]{6}Z(-[0-9]+)?\.dump\.age$'

REPO=$(cd "$(dirname "$0")/.." && pwd)
IMAGE=${OCELLIO_DRILL_IMAGE:-ocellio-backup:drill}
TAG=$(od -An -N4 -tx4 /dev/urandom | tr -d ' ')
NET="ocellio-drill-$TAG"
PG="ocellio-drill-pg-$TAG"
PW="drill-$TAG"

key() {
  if [[ -n "${OCELLIO_DRILL_KEY_FILE:-}" ]]; then
    cat "$OCELLIO_DRILL_KEY_FILE"
  else
    op read "${OCELLIO_DRILL_KEY_REF:?set OCELLIO_DRILL_KEY_REF (op://…) or OCELLIO_DRILL_KEY_FILE}"
  fi
}

cleanup() {
  docker rm -f "$PG" >/dev/null 2>&1 || true
  docker network rm "$NET" >/dev/null 2>&1 || true
}
trap cleanup EXIT

[[ "$IMAGE" != "ocellio-backup:drill" ]] || docker build -q -t "$IMAGE" "$REPO/backup" >/dev/null
docker network create --internal "$NET" >/dev/null
docker run -d --name "$PG" --network "$NET" -e POSTGRES_USER=ocellio -e POSTGRES_PASSWORD="$PW" \
  -e POSTGRES_DB=ocellio pgvector/pgvector:pg16 >/dev/null
for _ in $(seq 1 60); do
  docker exec "$PG" pg_isready -h 127.0.0.1 -U ocellio -d ocellio >/dev/null 2>&1 && break
  sleep 1
done

NAME=$(basename "$DUMP")
[[ "$NAME" =~ $NAME_RE ]] || { echo "FAIL: unexpected dump name: $NAME" >&2; exit 1; }
DUMP_ABS="$(cd "$(dirname "$DUMP")" && pwd)/$NAME"
start=$(date +%s)
# The single file is mounted at a fixed path; host and file reach the shell as
# positional arguments, never spliced into the script text.
# shellcheck disable=SC2016 # $1/$2 expand inside the container
# Decrypts as the calling user: the dump is 0640 like every sidecar file, and
# plain Linux Docker keeps file ownership on the bind mount (Docker Desktop maps it).
key | docker run -i --rm --user "$(id -u):$(id -g)" --network "$NET" -v "$DUMP_ABS:/in/dump.age:ro" -e PGPASSWORD="$PW" \
  --entrypoint sh "$IMAGE" -c \
  'age -d -i /dev/stdin "$1" | pg_restore -h "$2" -U ocellio -d ocellio --no-owner --exit-on-error' \
  _ /in/dump.age "$PG"
duration=$(( $(date +%s) - start ))

counts=$(docker exec "$PG" psql -h 127.0.0.1 -U ocellio -d ocellio -At -c \
  "select (select count(*) from nodes)||' '||(select count(*) from edges)||' '||(select count(*) from events)")
read -r nodes edges events <<<"$counts"
echo "restored: nodes=$nodes edges=$edges events=$events duration_s=$duration file=$NAME"

if [[ -n "$LATEST" ]]; then
  parsed=$(python3 -c '
import json, re, sys
s = json.load(open(sys.argv[1]))
c = s["counts"]
nums = [c["nodes"], c["edges"], c["events"]]
if not all(type(n) is int and n >= 0 for n in nums):
    sys.exit("counts are not non-negative integers")
if not isinstance(s["file"], str) or not re.fullmatch(sys.argv[2], s["file"]):
    sys.exit("file is not a dump name")
print(s["file"], *nums)' "$LATEST" "$NAME_RE") || { echo "FAIL: latest.json is malformed"; exit 1; }
  read -r want_file want_nodes want_edges want_events <<<"$parsed"
  for n in "$want_nodes" "$want_edges" "$want_events"; do
    [[ "$n" =~ ^[0-9]+$ ]] || { echo "FAIL: latest.json is malformed"; exit 1; }
  done
  echo "recorded: nodes=$want_nodes edges=$want_edges events=$want_events file=$want_file"
  if [[ "$want_file" != "$NAME" ]]; then
    echo "FAIL: latest.json describes $want_file, not $NAME"; exit 1
  fi
  # Counts are taken just before pg_dump: writes in between only add rows.
  if (( events < want_events || nodes < want_nodes )); then
    echo "FAIL: fewer rows restored than recorded"; exit 1
  fi
fi
if [[ -n "${OCELLIO_DRILL_APP_IMAGE:-}" ]]; then
  APP_IMAGE=$OCELLIO_DRILL_APP_IMAGE
  DSN="postgresql://ocellio:$PW@$PG:5432/ocellio"
  # One row per base table: name and exact row count (query_to_xml runs count(*)
  # per table inside a single statement).
  table_counts() {
    docker exec "$PG" psql -h 127.0.0.1 -U ocellio -d ocellio -At -F ' ' -c \
      "select table_name, (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', table_schema, table_name), false, true, '')))[1]::text
         from information_schema.tables
        where table_schema = 'public' and table_type = 'BASE TABLE' order by 1"
  }
  before=$(table_counts) || { echo "FAIL: cannot count tables before the migration"; exit 1; }
  echo "probe: migrating the restored copy with $APP_IMAGE"
  # The copy is throwaway and itself restored from a backup: no backup wait here.
  docker run --rm --network "$NET" -e OCELLIO_DATABASE_URL="$DSN" -e OCELLIO_MIGRATION_BACKUP_REQUIRED=false \
    "$APP_IMAGE" python -m ocellio.db.migrate || { echo "FAIL: migration failed on the restored copy"; exit 1; }
  docker run --rm --network "$NET" -e OCELLIO_DATABASE_URL="$DSN" "$APP_IMAGE" \
    python -m ocellio.ops.canonicalize_scopes || { echo "FAIL: canonicalize_scopes dry-run failed"; exit 1; }
  after=$(table_counts) || { echo "FAIL: cannot count tables after the migration"; exit 1; }
  python3 -c '
import sys
def parse(text):
    rows = {}
    for line in text.splitlines():
        name, _, count = line.rpartition(" ")
        rows[name] = int(count)
    return rows
before, after = parse(sys.argv[1]), parse(sys.argv[2])
allowed = {t for t in sys.argv[3].split(",") if t}
lost = []
for table, n in sorted(before.items()):
    m = after.get(table)
    if m is None or m < n:
        note = "dropped" if m is None else f"{n} -> {m} rows"
        tag = "allowed" if table in allowed else "LOST"
        print(f"probe: {tag} {table}: {note}")
        if table not in allowed:
            lost.append(table)
added = sorted(set(after) - set(before))
print(f"probe: tables before={len(before)} after={len(after)} new={added}")
sys.exit(1 if lost else 0)' "$before" "$after" "${OCELLIO_DRILL_ALLOW_SHRINK:-}" \
    || { echo "FAIL: the migration lost rows on the restored copy"; exit 1; }
fi
echo "PASS"
