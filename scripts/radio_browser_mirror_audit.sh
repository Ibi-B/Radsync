#!/usr/bin/env bash
# Read-only Radio Browser mirror audit. Requires bash, curl, jq, sha256sum.
set -Eeuo pipefail

USER_AGENT="${USER_AGENT:-Radsync/1.0}"
OUTPUT_DIR="${OUTPUT_DIR:-radio-browser-audit-$(date -u +%Y%m%dT%H%M%SZ)}"
REQUEST_TIMEOUT="${REQUEST_TIMEOUT:-300}"
CONNECT_TIMEOUT="${CONNECT_TIMEOUT:-20}"
FULL_LIMIT="${FULL_LIMIT:-100000}"
PAGE_SIZE="${PAGE_SIZE:-1000}"
PAGE_DELAY="${PAGE_DELAY:-0.25}"

command -v curl >/dev/null 2>&1 || { echo "ERROR: curl is required" >&2; exit 1; }
command -v jq >/dev/null 2>&1 || { echo "ERROR: jq is required" >&2; exit 1; }
command -v sha256sum >/dev/null 2>&1 || { echo "ERROR: sha256sum is required" >&2; exit 1; }
mkdir -p "$OUTPUT_DIR"
SUMMARY="$OUTPUT_DIR/summary.tsv"
printf 'mirror\thttp_status\tstats_stations\tdefault_rows\tdefault_repeat_rows\tdefault_identical\tlimit_rows\tpage_rows\tpage_count\tpage_complete\tnormalizable_rows\tdropped_rows\tcontent_length\tcontent_encoding\tetag\tlast_modified\tlink\n' > "$SUMMARY"

SERVERS="$OUTPUT_DIR/servers.json"
echo "Discovering Radio Browser mirrors..."
curl --fail --silent --show-error --location --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" -A "$USER_AGENT" "https://all.api.radio-browser.info/json/servers" -o "$SERVERS"

# .name is already a fully-qualified hostname; never append the API suffix.
mapfile -t HOSTS < <(jq -r '[.[]? | .name // empty] | unique | .[]' "$SERVERS")
SELECTED=()
for CANDIDATE in "de1.api.radio-browser.info" "${HOSTS[@]}"; do
  [[ -n "$CANDIDATE" ]] || continue
  FOUND=0
  for EXISTING in "${SELECTED[@]}"; do [[ "$EXISTING" == "$CANDIDATE" ]] && FOUND=1; done
  if [[ "$FOUND" -eq 0 ]]; then
    SELECTED+=("$CANDIDATE")
  fi
  [[ "${#SELECTED[@]}" -ge 3 ]] && break
done
if [[ "${#SELECTED[@]}" -lt 3 ]]; then
  echo "WARN: only ${#SELECTED[@]} distinct mirror(s) discovered: ${SELECTED[*]}" >&2
  exit 1
fi

header_value() {
  local key="$1" file="$2"
  [[ -s "$file" ]] || { echo ""; return; }
  awk -v wanted="$(printf '%s' "$key" | tr '[:upper:]' '[:lower:]')" '
    {
      line=$0
      sub(/\r$/, "", line)
      colon=index(line, ":")
      if (colon > 0) {
        name=substr(line, 1, colon-1)
        if (tolower(name) == wanted) {
          value=substr(line, colon+1)
          sub(/^[[:space:]]+/, "", value)
          found=value
        }
      }
    }
    END { if (found != "") print found }
  ' "$file"
}

echo "Mirrors selected: ${SELECTED[*]}"
for HOST in "${SELECTED[@]}"; do
  MIRROR="${HOST%%.*}"
  BASE="https://$HOST"
  PREFIX="$OUTPUT_DIR/$MIRROR"
  mkdir -p "$PREFIX"
  echo "===== $HOST ====="

  # Plain endpoint, repeated byte-for-byte to test count and ordering stability.
  for RUN in 1 2; do
    set +e
    curl --silent --show-error --location --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" \
      -A "$USER_AGENT" -D "$PREFIX.default$RUN.headers.txt" -o "$PREFIX.default$RUN.json" \
      -w '%{http_code}' "$BASE/json/stations" > "$PREFIX.default$RUN.status" 2> "$PREFIX.default$RUN.stderr"
    RC=$?
    set -e
    echo "$RC" > "$PREFIX.default$RUN.curl_exit"
  done
  DEFAULT_STATUS="$(cat "$PREFIX.default1.status" 2>/dev/null || echo 000)"
  DEFAULT_ROWS="NA"
  REPEAT_ROWS="NA"
  IDENTICAL="false"
  if jq -e 'type == "array"' "$PREFIX.default1.json" >/dev/null 2>&1; then
    DEFAULT_ROWS="$(jq 'length' "$PREFIX.default1.json")"
  fi
  if jq -e 'type == "array"' "$PREFIX.default2.json" >/dev/null 2>&1; then
    REPEAT_ROWS="$(jq 'length' "$PREFIX.default2.json")"
  fi
  if [[ "$DEFAULT_ROWS" != "NA" && "$REPEAT_ROWS" != "NA" ]] &&
     cmp -s "$PREFIX.default1.json" "$PREFIX.default2.json"; then
    IDENTICAL="true"
  fi
  sha256sum "$PREFIX.default1.json" "$PREFIX.default2.json" > "$PREFIX.default.sha256" 2>/dev/null || true

  # Explicit large limit tests whether the mirror honours or clamps limit=100000.
  set +e
  curl --silent --show-error --location --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" \
    -A "$USER_AGENT" -D "$PREFIX.limit.headers.txt" -o "$PREFIX.limit.json" \
    -w '%{http_code}' "$BASE/json/stations?limit=$FULL_LIMIT&offset=0" > "$PREFIX.limit.status" 2> "$PREFIX.limit.stderr"
  LIMIT_RC=$?
  set -e
  LIMIT_STATUS="$(cat "$PREFIX.limit.status" 2>/dev/null || echo 000)"
  LIMIT_ROWS="NA"
  NORMALIZABLE="NA"
  DROPPED="NA"
  if [[ "$LIMIT_RC" -eq 0 ]] && jq -e 'type == "array"' "$PREFIX.limit.json" >/dev/null 2>&1; then
    LIMIT_ROWS="$(jq 'length' "$PREFIX.limit.json")"
    LOADER='(if ((.url_resolved // "") | gsub("^\\s+|\\s+$";"")) != "" then .url_resolved else (.url // "") end)'
    NORMALIZABLE="$(jq "def trim: gsub(\"^\\\\s+|\\\\s+$\"; \"\"); def loader_url: $LOADER; [.[] | select(((.name // \"\") | trim) != \"\" and ((loader_url | trim) != \"\"))] | length" "$PREFIX.limit.json")"
    DROPPED=$((LIMIT_ROWS - NORMALIZABLE))
  fi

  # Exhaustive offset paging, ordered by stationuuid, until a short/empty page.
  PAGE_DIR="$PREFIX/pages"
  mkdir -p "$PAGE_DIR"
  OFFSET=0
  PAGE_COUNT=0
  PAGE_ROWS=0
  PAGE_COMPLETE="false"
  MAX_PAGES="${MAX_PAGES:-400}"
  while [[ "$PAGE_COUNT" -lt "$MAX_PAGES" ]]; do
    PAGE_FILE="$PAGE_DIR/offset-$OFFSET.json"
    OK=0
    for ATTEMPT in 1 2 3; do
      set +e
      curl --silent --show-error --location --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" \
        -A "$USER_AGENT" -o "$PAGE_FILE" -w '%{http_code}' \
        "$BASE/json/stations?limit=$PAGE_SIZE&offset=$OFFSET&order=stationuuid&reverse=false" \
        > "$PAGE_DIR/offset-$OFFSET.status" 2> "$PAGE_DIR/offset-$OFFSET.stderr"
      PAGE_RC=$?
      set -e
      PAGE_STATUS="$(cat "$PAGE_DIR/offset-$OFFSET.status" 2>/dev/null || echo 000)"
      if [[ "$PAGE_RC" -eq 0 && "$PAGE_STATUS" == "200" ]] && jq -e 'type == "array"' "$PAGE_FILE" >/dev/null 2>&1; then
        OK=1
        break
      fi
      sleep $((ATTEMPT * 2))
    done
    if [[ "$OK" -ne 1 ]]; then
      echo "ERROR: paging stopped at offset=$OFFSET (curl=$PAGE_RC HTTP=$PAGE_STATUS)" | tee "$PREFIX.paging-error.txt" >&2
      break
    fi
    N="$(jq 'length' "$PAGE_FILE")"
    PAGE_COUNT=$((PAGE_COUNT + 1))
    PAGE_ROWS=$((PAGE_ROWS + N))
    if [[ "$N" -eq 0 ]]; then
      PAGE_COMPLETE="true"
      break
    fi
    OFFSET=$((OFFSET + N))
    sleep "$PAGE_DELAY"
  done
  printf 'page_size=%s\npage_count=%s\npage_rows=%s\npage_complete=%s\n' "$PAGE_SIZE" "$PAGE_COUNT" "$PAGE_ROWS" "$PAGE_COMPLETE" > "$PREFIX.paging-results.txt"

  STATS="$PREFIX.stats.json"
  set +e
  curl --silent --show-error --fail --location --connect-timeout "$CONNECT_TIMEOUT" --max-time "$REQUEST_TIMEOUT" \
    -A "$USER_AGENT" -D "$PREFIX.stats.headers.txt" -o "$STATS" "$BASE/json/stats" 2> "$PREFIX.stats.stderr"
  STATS_RC=$?
  set -e
  STATS_STATIONS="NA"
  STATS_BROKEN="NA"
  if [[ "$STATS_RC" -eq 0 && -s "$STATS" ]]; then
    STATS_STATIONS="$(jq -r '.stations // "NA"' "$STATS" 2>/dev/null || echo NA)"
    STATS_BROKEN="$(jq -r '.stations_broken // "NA"' "$STATS" 2>/dev/null || echo NA)"
  fi

  if [[ "$PAGE_COMPLETE" == "true" ]]; then
    jq -s '
      def trim: gsub("^\\s+|\\s+$"; "");
      add as $r | {
        rows: ($r | length),
        distinct_uuids: ([$r[].stationuuid] | unique | length),
        loader_normalizable: ([$r[] | select(((.name // "") | trim) != "" and (((if ((.url_resolved // "") | trim) != "" then .url_resolved else (.url // "") end) | trim) != ""))] | length),
        distinct_resolved: ([$r[] | select(((.url_resolved // "") | trim) != "") | .url_resolved] | unique | length),
        resolved_keys_with_dups: ([$r[] | select(((.url_resolved // "") | trim) != "") | .url_resolved] | group_by(.) | map(select(length > 1)) | length),
        distinct_original: ([$r[] | select(((.url // "") | trim) != "") | .url] | unique | length),
        lastcheckok: ([$r[] | select(.lastcheckok == 1)] | length),
        favicon: ([$r[] | select(((.favicon // "") | trim) != "")] | length),
        codec: ([$r[] | select(((.codec // "") | trim) != "")] | length),
        bitrate_pos: ([$r[] | select((.bitrate // 0) > 0)] | length),
        tags: ([$r[] | select(((.tags // "") | trim) != "")] | length),
        countrycode: ([$r[] | select(((.countrycode // "") | trim) != "")] | length),
        language: ([$r[] | select(((.language // "") | trim) != "")] | length),
        geo: ([$r[] | select(((.geo_lat // 0) != 0) or ((.geo_long // 0) != 0))] | length),
        votes_pos: ([$r[] | select((.votes // 0) > 0)] | length),
        clicks_pos: ([$r[] | select((.clickcount // 0) > 0)] | length)
      }
    ' "$PAGE_DIR"/offset-*.json > "$PREFIX.analysis.json"
    jq -s -r 'add | [.[].stationuuid] | sort | .[]' "$PAGE_DIR"/offset-*.json | sha256sum > "$PREFIX.uuid-set.sha256"
  fi

  CONTENT_LENGTH="$(header_value 'Content-Length' "$PREFIX.limit.headers.txt")"
  CONTENT_ENCODING="$(header_value 'Content-Encoding' "$PREFIX.limit.headers.txt")"
  ETAG="$(header_value 'ETag' "$PREFIX.limit.headers.txt")"
  LAST_MODIFIED="$(header_value 'Last-Modified' "$PREFIX.limit.headers.txt")"
  LINK="$(header_value 'Link' "$PREFIX.limit.headers.txt")"
  HEADER_LINES=0
  [[ -f "$PREFIX.limit.headers.txt" ]] && HEADER_LINES="$(wc -l < "$PREFIX.limit.headers.txt" | tr -d ' ')"

  printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
    "$MIRROR" "$LIMIT_STATUS" "$STATS_STATIONS" "$DEFAULT_ROWS" "$REPEAT_ROWS" "$IDENTICAL" \
    "$LIMIT_ROWS" "$PAGE_ROWS" "$PAGE_COUNT" "$PAGE_COMPLETE" "$NORMALIZABLE" "$DROPPED" \
    "${CONTENT_LENGTH:-NA}" "${CONTENT_ENCODING:-NA}" "${ETAG:-NA}" "${LAST_MODIFIED:-NA}" "${LINK:-NA}" >> "$SUMMARY"

  cat > "$PREFIX.results.txt" <<EOF
host=$HOST
default_http_status=$DEFAULT_STATUS
default_rows=$DEFAULT_ROWS
repeat_http_status=$(cat "$PREFIX.default2.status" 2>/dev/null || echo 000)
repeat_rows=$REPEAT_ROWS
default_responses_byte_identical=$IDENTICAL
default_response_sha256:
$(cat "$PREFIX.default.sha256" 2>/dev/null || true)
explicit_limit=$FULL_LIMIT
explicit_limit_http_status=$LIMIT_STATUS
explicit_limit_rows=$LIMIT_ROWS
stats_stations=$STATS_STATIONS
stats_broken=$STATS_BROKEN
page_size=$PAGE_SIZE
page_count=$PAGE_COUNT
page_rows=$PAGE_ROWS
page_complete=$PAGE_COMPLETE
normalizable_rows=$NORMALIZABLE
dropped_rows=$DROPPED
limit_header_file=$PREFIX.limit.headers.txt
captured_header_lines=$HEADER_LINES
content_length=${CONTENT_LENGTH:-NA}
content_encoding=${CONTENT_ENCODING:-NA}
etag=${ETAG:-NA}
last_modified=${LAST_MODIFIED:-NA}
link=${LINK:-NA}
EOF

  echo "Default rows: $DEFAULT_ROWS; repeat rows: $REPEAT_ROWS; byte-identical: $IDENTICAL"
  echo "limit=$FULL_LIMIT rows: $LIMIT_ROWS; paged rows: $PAGE_ROWS in $PAGE_COUNT pages (complete=$PAGE_COMPLETE)"
  echo "stats stations: $STATS_STATIONS; captured header lines: $HEADER_LINES"
done

echo "===== SUMMARY ====="
if command -v column >/dev/null 2>&1; then column -t -s $'\t' "$SUMMARY"; else cat "$SUMMARY"; fi
echo "Audit files saved in: $OUTPUT_DIR"
