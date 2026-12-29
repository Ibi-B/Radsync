#!/usr/bin/env bash
# Radio Browser mirror diagnostics for Radsync.
# Requires: bash, curl, jq
set -Eeuo pipefail

USER_AGENT="${USER_AGENT:-Radsync/1.0}"
OUTPUT_DIR="${OUTPUT_DIR:-radio-browser-audit-$(date -u +%Y%m%dT%H%M%SZ)}"
REQUEST_TIMEOUT="${REQUEST_TIMEOUT:-180}"
CONNECT_TIMEOUT="${CONNECT_TIMEOUT:-20}"

command -v curl >/dev/null 2>&1 || { echo "ERROR: curl is required" >&2; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "ERROR: jq is required" >&2; exit 1; }

mkdir -p "$OUTPUT_DIR"
SUMMARY="$OUTPUT_DIR/summary.tsv"
printf 'mirror\thttp_status\tstats_stations\traw_rows\tnormalizable_rows\tdropped_rows\tdistinct_resolved_urls\tdistinct_original_urls\tstations_bytes\tcontent_length\tcontent_encoding\tetag\tlast_modified\tlink\n' > "$SUMMARY"

TMP_SERVERS="$OUTPUT_DIR/servers.json"
echo "Discovering Radio Browser mirrors..."
curl --fail --silent --show-error --location \
  --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" \
  -A "$USER_AGENT" \
  "https://all.api.radio-browser.info/json/servers" -o "$TMP_SERVERS"

mapfile -t MIRRORS < <(
  { printf '%s\n' "de1"; jq -r '.[]? | .name // empty' "$TMP_SERVERS" 2>/dev/null || true; } |
    awk 'NF && !seen[$0]++' | head -n 2
)
if [[ "${#MIRRORS[@]}" -lt 2 ]]; then
  echo "ERROR: Could not discover a second mirror. See $TMP_SERVERS" >&2
  exit 1
fi

echo "Mirrors selected: ${MIRRORS[*]}"
for MIRROR in "${MIRRORS[@]}"; do
  HOST="${MIRROR}.api.radio-browser.info"
  BASE="https://$HOST"
  PREFIX="$OUTPUT_DIR/$MIRROR"
  HEADERS="$PREFIX.headers.txt"
  STATIONS="$PREFIX.stations.json"
  STATS="$PREFIX.stats.json"

  echo "===== $HOST ====="
  set +e
  HTTP_STATUS="$(curl --silent --show-error --location \
    --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" \
    -A "$USER_AGENT" -D "$HEADERS" -o "$STATIONS" -w '%{http_code}' \
    "$BASE/json/stations" 2>"$PREFIX.stations.stderr")"
  STATIONS_RC=$?
  set -e

  if [[ "$STATIONS_RC" -ne 0 || ! -s "$STATIONS" ]]; then
    echo "ERROR: station request failed for $HOST (curl exit $STATIONS_RC, HTTP ${HTTP_STATUS:-unknown})" >&2
    printf '%s\t%s\t%s\n' "$MIRROR" "${HTTP_STATUS:-000}" "STATIONS_REQUEST_FAILED" >> "$SUMMARY"
    continue
  fi

  set +e
  curl --silent --show-error --fail --location \
    --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" \
    -A "$USER_AGENT" -D "$PREFIX.stats.headers.txt" -o "$STATS" \
    "$BASE/json/stats" 2>"$PREFIX.stats.stderr"
  STATS_RC=$?
  set -e
  if [[ "$STATS_RC" -ne 0 || ! -s "$STATS" ]]; then
    echo "WARNING: stats request failed for $HOST"
    STATS_STATIONS="NA"
  else
    STATS_STATIONS="$(jq -r '.stations // "NA"' "$STATS" 2>/dev/null || echo NA)"
  fi

  if ! jq -e 'type == "array"' "$STATIONS" >/dev/null 2>&1; then
    echo "ERROR: $HOST returned a non-array stations payload. Inspect $STATIONS" >&2
    printf '%s\t%s\t%s\n' "$MIRROR" "$HTTP_STATUS" "NON_ARRAY_RESPONSE" >> "$SUMMARY"
    continue
  fi

  RAW_ROWS="$(jq 'length' "$STATIONS")"
  NORMALIZABLE_ROWS="$(jq '[.[] | select((.url_resolved // .url // "") != "" and (.name // "") != "")] | length' "$STATIONS")"
  DROPPED_ROWS=$((RAW_ROWS - NORMALIZABLE_ROWS))
  DISTINCT_RESOLVED="$(jq '[.[].url_resolved | select(. != null and . != "")] | unique | length' "$STATIONS")"
  DISTINCT_ORIGINAL="$(jq '[.[].url | select(. != null and . != "")] | unique | length' "$STATIONS")"
  STATIONS_BYTES="$(wc -c < "$STATIONS" | tr -d ' ')"

  CONTENT_LENGTH="$(awk 'BEGIN{IGNORECASE=1} /^Content-Length:/ {sub(/\r$/, "", $0); sub(/^[^:]*:[[:space:]]*/, "", $0); v=$0} END{print v}' "$HEADERS")"
  CONTENT_ENCODING="$(awk 'BEGIN{IGNORECASE=1} /^Content-Encoding:/ {sub(/\r$/, "", $0); sub(/^[^:]*:[[:space:]]*/, "", $0); v=$0} END{print v}' "$HEADERS")"
  ETAG="$(awk 'BEGIN{IGNORECASE=1} /^ETag:/ {sub(/\r$/, "", $0); sub(/^[^:]*:[[:space:]]*/, "", $0); v=$0} END{print v}' "$HEADERS")"
  LAST_MODIFIED="$(awk 'BEGIN{IGNORECASE=1} /^Last-Modified:/ {sub(/\r$/, "", $0); sub(/^[^:]*:[[:space:]]*/, "", $0); v=$0} END{print v}' "$HEADERS")"
  LINK="$(awk 'BEGIN{IGNORECASE=1} /^Link:/ {sub(/\r$/, "", $0); sub(/^[^:]*:[[:space:]]*/, "", $0); if(v!="") v=v " | "; v=v $0} END{print v}' "$HEADERS")"

  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$MIRROR" "$HTTP_STATUS" "$STATS_STATIONS" "$RAW_ROWS" "$NORMALIZABLE_ROWS" \
    "$DROPPED_ROWS" "$DISTINCT_RESOLVED" "$DISTINCT_ORIGINAL" "$STATIONS_BYTES" \
    "${CONTENT_LENGTH:-NA}" "${CONTENT_ENCODING:-NA}" "${ETAG:-NA}" \
    "${LAST_MODIFIED:-NA}" "${LINK:-NA}" >> "$SUMMARY"

  cat > "$PREFIX.curl-meta.txt" <<EOF
mirror=$MIRROR
host=$HOST
request_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)
http_status=$HTTP_STATUS
curl_exit=$STATIONS_RC
stats_stations=$STATS_STATIONS
raw_rows=$RAW_ROWS
normalizable_rows=$NORMALIZABLE_ROWS
dropped_rows=$DROPPED_ROWS
distinct_resolved_urls=$DISTINCT_RESOLVED
distinct_original_urls=$DISTINCT_ORIGINAL
stations_file_bytes=$STATIONS_BYTES
content_length=${CONTENT_LENGTH:-NA}
content_encoding=${CONTENT_ENCODING:-NA}
etag=${ETAG:-NA}
last_modified=${LAST_MODIFIED:-NA}
link=${LINK:-NA}
EOF

  echo "HTTP status: $HTTP_STATUS"
  echo "Stats stations: $STATS_STATIONS"
  echo "Raw rows: $RAW_ROWS"
  echo "Normalizable rows: $NORMALIZABLE_ROWS"
  echo "Dropped by jq predicate: $DROPPED_ROWS"
  echo "Distinct resolved URLs: $DISTINCT_RESOLVED"
  echo "Distinct original URLs: $DISTINCT_ORIGINAL"
  echo "Response bytes: $STATIONS_BYTES"
  echo
done

echo "===== SUMMARY ====="
if command -v column >/dev/null 2>&1; then column -t -s $'\t' "$SUMMARY"; else cat "$SUMMARY"; fi
echo "Audit files saved in: $OUTPUT_DIR"
