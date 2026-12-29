#!/usr/bin/env bash
# Read-only Radio Browser mirror audit. Requires bash, curl, jq.
set -Eeuo pipefail

USER_AGENT="\${USER_AGENT:-Radsync/1.0}"
OUTPUT_DIR="\${OUTPUT_DIR:-radio-browser-audit-$(date -u +%Y%m%dT%H%M%SZ)}"
REQUEST_TIMEOUT="\${REQUEST_TIMEOUT:-300}"
CONNECT_TIMEOUT="\${CONNECT_TIMEOUT:-20}"
FULL_LIMIT="\${FULL_LIMIT:-100000}"

command -v curl >/dev/null 2>&1 || { echo "ERROR: curl is required" >&2; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "ERROR: jq is required" >&2; exit 1; }
mkdir -p "$OUTPUT_DIR"
SUMMARY="$OUTPUT_DIR/summary.tsv"
printf 'mirror\thttp_status\tstats_stations\tdefault_rows\texplicit_limit_rows\tnormalizable_rows\tdropped_rows\tdistinct_resolved_urls\tdistinct_original_urls\tstations_bytes\tcontent_length\tcontent_encoding\tetag\tlast_modified\tlink\n' > "$SUMMARY"

SERVERS="$OUTPUT_DIR/servers.json"
echo "Discovering Radio Browser mirrors..."
curl --fail --silent --show-error --location --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" -A "$USER_AGENT" "https://all.api.radio-browser.info/json/servers" -o "$SERVERS"

DE1_HOST="$(jq -r '[.[]? | .name // empty] | map(select(startswith("de1.api.radio-browser.info"))) | .[0] // empty' "$SERVERS")"
OTHER_HOST="$(jq -r '[.[]? | .name // empty] | map(select(endswith(".api.radio-browser.info") and (startswith("de1.api.radio-browser.info") | not))) | .[0] // empty' "$SERVERS")"
if [[ -z "$DE1_HOST" ]]; then DE1_HOST="de1.api.radio-browser.info"; fi
if [[ -z "$OTHER_HOST" ]]; then
  echo "ERROR: Mirror discovery did not return a second distinct host. See $SERVERS" >&2
  exit 1
fi

for HOST in "$DE1_HOST" "$OTHER_HOST"; do
  MIRROR="\${HOST%%.*}"
  BASE="https://$HOST"
  PREFIX="$OUTPUT_DIR/$MIRROR"
  DEFAULT_JSON="$PREFIX.default.stations.json"
  FULL_JSON="$PREFIX.limit\${FULL_LIMIT}.stations.json"
  DEFAULT_HEADERS="$PREFIX.default.headers.txt"
  FULL_HEADERS="$PREFIX.full.headers.txt"
  STATS="$PREFIX.stats.json"

  echo "===== $HOST ====="
  set +e
  DEFAULT_STATUS="$(curl --silent --show-error --location --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" -A "$USER_AGENT" -D "$DEFAULT_HEADERS" -o "$DEFAULT_JSON" -w '%{http_code}' "$BASE/json/stations" 2>"$PREFIX.default.stderr")"
  DEFAULT_RC=$?
  set -e

  set +e
  FULL_STATUS="$(curl --silent --show-error --location --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" -A "$USER_AGENT" -D "$FULL_HEADERS" -o "$FULL_JSON" -w '%{http_code}' "$BASE/json/stations?limit=$FULL_LIMIT&offset=0" 2>"$PREFIX.full.stderr")"
  FULL_RC=$?
  set -e

  set +e
  curl --silent --show-error --fail --location --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" -A "$USER_AGENT" -D "$PREFIX.stats.headers.txt" -o "$STATS" "$BASE/json/stats" 2>"$PREFIX.stats.stderr"
  STATS_RC=$?
  set -e

  STATS_STATIONS="NA"
  if [[ "$STATS_RC" -eq 0 && -s "$STATS" ]]; then
    STATS_STATIONS="$(jq -r '.stations // "NA"' "$STATS" 2>/dev/null || echo NA)"
  fi

  DEFAULT_ROWS="NA"
  if [[ "$DEFAULT_RC" -eq 0 ]] && jq -e 'type == "array"' "$DEFAULT_JSON" >/dev/null 2>&1; then
    DEFAULT_ROWS="$(jq 'length' "$DEFAULT_JSON")"
  fi

  if [[ "$FULL_RC" -ne 0 || ! -s "$FULL_JSON" ]] || ! jq -e 'type == "array"' "$FULL_JSON" >/dev/null 2>&1; then
    echo "ERROR: explicit limit request failed or returned non-array for $HOST (HTTP \${FULL_STATUS:-000})" >&2
    printf '%s\t%s\t%s\t%s\t%s\n' "$MIRROR" "\${FULL_STATUS:-000}" "$STATS_STATIONS" "$DEFAULT_ROWS" "FULL_REQUEST_FAILED" >> "$SUMMARY"
    continue
  fi

  FULL_ROWS="$(jq 'length' "$FULL_JSON")"
  NORMALIZABLE_ROWS="$(jq '[.[] | select((.url_resolved // .url // "") != "" and (.name // "") != "")] | length' "$FULL_JSON")"
  DROPPED_ROWS=$((FULL_ROWS - NORMALIZABLE_ROWS))
  DISTINCT_RESOLVED="$(jq '[.[].url_resolved | select(. != null and . != "")] | unique | length' "$FULL_JSON")"
  DISTINCT_ORIGINAL="$(jq '[.[].url | select(. != null and . != "")] | unique | length' "$FULL_JSON")"
  STATIONS_BYTES="$(wc -c < "$FULL_JSON" | tr -d ' ')"

  header_value() {
    local header="$1" file="$2"
    awk -v key="$header" 'BEGIN{IGNORECASE=1} tolower($0) ~ "^" tolower(key) ":" {sub(/\r$/, ""); sub(/^[^:]*:[[:space:]]*/, ""); value=$0} END{print value}' "$file"
  }
  CONTENT_LENGTH="$(header_value 'Content-Length' "$FULL_HEADERS")"
  CONTENT_ENCODING="$(header_value 'Content-Encoding' "$FULL_HEADERS")"
  ETAG="$(header_value 'ETag' "$FULL_HEADERS")"
  LAST_MODIFIED="$(header_value 'Last-Modified' "$FULL_HEADERS")"
  LINK="$(header_value 'Link' "$FULL_HEADERS")"

  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$MIRROR" "$FULL_STATUS" "$STATS_STATIONS" "$DEFAULT_ROWS" "$FULL_ROWS" \
    "$NORMALIZABLE_ROWS" "$DROPPED_ROWS" "$DISTINCT_RESOLVED" "$DISTINCT_ORIGINAL" \
    "$STATIONS_BYTES" "\${CONTENT_LENGTH:-NA}" "\${CONTENT_ENCODING:-NA}" \
    "\${ETAG:-NA}" "\${LAST_MODIFIED:-NA}" "\${LINK:-NA}" >> "$SUMMARY"

  cat > "$PREFIX.results.txt" <<EOF
host=$HOST
request_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)
default_http_status=\${DEFAULT_STATUS:-000}
default_curl_exit=$DEFAULT_RC
default_rows=$DEFAULT_ROWS
explicit_limit=$FULL_LIMIT
explicit_limit_http_status=\${FULL_STATUS:-000}
explicit_limit_curl_exit=$FULL_RC
stats_stations=$STATS_STATIONS
explicit_limit_rows=$FULL_ROWS
normalizable_rows=$NORMALIZABLE_ROWS
dropped_rows=$DROPPED_ROWS
distinct_resolved_urls=$DISTINCT_RESOLVED
distinct_original_urls=$DISTINCT_ORIGINAL
explicit_response_bytes=$STATIONS_BYTES
content_length=\${CONTENT_LENGTH:-NA}
content_encoding=\${CONTENT_ENCODING:-NA}
etag=\${ETAG:-NA}
last_modified=\${LAST_MODIFIED:-NA}
link=\${LINK:-NA}
EOF

  echo "Default endpoint rows: $DEFAULT_ROWS (HTTP \${DEFAULT_STATUS:-000})"
  echo "Explicit limit rows:   $FULL_ROWS (HTTP $FULL_STATUS; limit=$FULL_LIMIT)"
  echo "Stats stations:        $STATS_STATIONS"
  echo "Normalizable rows:     $NORMALIZABLE_ROWS"
  echo "Dropped rows:          $DROPPED_ROWS"
  echo "Distinct resolved:     $DISTINCT_RESOLVED"
  echo "Distinct original:     $DISTINCT_ORIGINAL"
  echo "Response bytes:        $STATIONS_BYTES"
  echo "Headers:               $FULL_HEADERS"
  echo
done

echo "===== SUMMARY ====="
if command -v column >/dev/null 2>&1; then column -t -s $'\t' "$SUMMARY"; else cat "$SUMMARY"; fi
echo "Audit files saved in: $OUTPUT_DIR"
