#!/usr/bin/env bash
# Set PGHOST, PGDATABASE, PGUSER and PGPASSFILE or PGSERVICE. Do not pass credentials on the command line.
set -euo pipefail
umask 077
: "${1:?Destination directory on an encrypted volume is required}"
mkdir -p "$1"
file=$(mktemp "$1/guard-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
pg_dump --no-owner --format=custom --file="$file"
pg_restore --list "$file" >/dev/null
sha256sum "$file" > "$file.sha256"
printf '%s\n' "$file"
