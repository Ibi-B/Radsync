"""Post-identity Radio Browser enrichment (fill-only, fail-closed, default off).

Runs after assign_canonical_station_ids() so it can never change a stationUuid,
and only fills fields that are empty. Radio Browser rows are matched to catalogue
streams by exact normalized full stream URL (url_resolved first, then url).
Nothing here touches radsync-state snapshots, _identityEvidence or sourceRecords.
"""
import collections
import gzip
import json
import math
import os
import re
import urllib.request
from urllib.parse import urlsplit

ENV_FLAG = "RADSYNC_RADIO_BROWSER_ENRICHMENT"
PREFERRED_MIRRORS = ("de1.api.radio-browser.info", "fi1.api.radio-browser.info")
DISCOVERY_URL = "https://all.api.radio-browser.info/json/servers"
MIRROR_SUFFIX = ".radio-browser.info"
STATION_LIMIT = 100000
MIN_ROWS = 50000
TAG_MIN_COUNT = 10
TAG_CAP = 5
USER_AGENT = "Radsync/1.0"
TRUTHY = {"1", "true", "yes", "on"}


def normalize_stream_url(value):
    """Lowercase scheme/host, drop default port and fragment; keep path and query verbatim."""
    value = str(value or "").strip()
    if not value:
        return None
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = parts.hostname or ""
    if scheme not in ("http", "https") or not host:
        return None
    userinfo = parts.netloc.rsplit("@", 1)[0] + "@" if "@" in parts.netloc else ""
    hostpart = f"[{host}]" if ":" in host else host
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        hostpart += f":{port}"
    query = f"?{parts.query}" if parts.query else ""
    return f"{scheme}://{userinfo}{hostpart}{parts.path}{query}"


def _fetch_json(url, timeout=300):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read()
        if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
            body = gzip.decompress(body)
    return json.loads(body)


def fetch_radio_browser_rows(fetch_json=_fetch_json, min_rows=MIN_ROWS, limit=STATION_LIMIT):
    """Try de1, fi1, then sorted HTTPS mirrors from the discovery endpoint."""
    errors = []
    tried = set()

    def attempt(host):
        tried.add(host)
        try:
            rows = fetch_json(f"https://{host}/json/stations?limit={limit}", 300)
        except Exception as error:
            errors.append(f"{host}: {type(error).__name__}")
            return None
        if not isinstance(rows, list) or len(rows) < min_rows:
            errors.append(f"{host}: fewer than {min_rows} rows")
            return None
        return rows

    for host in PREFERRED_MIRRORS:
        rows = attempt(host)
        if rows is not None:
            return rows, host, errors
    try:
        servers = fetch_json(DISCOVERY_URL, 60)
        names = sorted({str(item.get("name") or "").strip().lower() for item in servers if isinstance(item, dict)})
    except Exception as error:
        errors.append(f"discovery: {type(error).__name__}")
        names = []
    for host in names:
        if host.endswith(MIRROR_SUFFIX) and re.fullmatch(r"[a-z0-9.-]+", host) and host not in tried:
            rows = attempt(host)
            if rows is not None:
                return rows, host, errors
    return None, None, errors


def _blank(value):
    return not str(value or "").strip()


def _to_int(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0
    return 0 if math.isnan(number) or math.isinf(number) else int(number)


def _valid_artwork(value):
    value = str(value or "").strip()
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    ok = parts.scheme.lower() in ("http", "https") and bool(parts.netloc) and len(value) <= 2048
    return value if ok else None


def _valid_geo(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if any(math.isnan(x) or math.isinf(x) for x in (lat, lon)):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return {"lat": round(lat, 4), "lon": round(lon, 4)}


def _usable_codec(value):
    codec = str(value or "").strip().lower()
    return None if not codec or codec.startswith("unknown") else codec


def _station_tag_keys(station):
    return [str(tag).strip().casefold() for tag in (station.get("tags") or []) if str(tag).strip()]


def plan_enrichment(stations, rows, *, normalize_name, group_slug,
                    min_tag_count=TAG_MIN_COUNT, tag_cap=TAG_CAP):
    """Compute fill plans without mutating anything. Returns (plans, stats)."""
    stats = collections.Counter()
    rb = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        uuid = str(row.get("stationuuid") or "").strip()
        if not uuid:
            continue
        if uuid in rb:
            stats["rb_duplicate_uuid_rows"] += 1
            continue
        rb[uuid] = row
    stats["rb_unique_rows"] = len(rb)
    rb_name = {u: normalize_name(r.get("name")) for u, r in rb.items()}
    votes = {u: max(0, _to_int(r.get("votes"))) for u, r in rb.items()}
    clicks = {u: max(0, _to_int(r.get("clickcount"))) for u, r in rb.items()}
    resolved, original = collections.defaultdict(list), collections.defaultdict(list)
    for uuid in sorted(rb):
        row = rb[uuid]
        key = normalize_stream_url(row.get("url_resolved")) if not _blank(row.get("url_resolved")) else None
        if key:
            resolved[key].append(uuid)
        key = normalize_stream_url(row.get("url")) if not _blank(row.get("url")) else None
        if key:
            original[key].append(uuid)

    tag_counts = collections.Counter()
    language_keys = set()
    for station in stations:
        for tag in set(_station_tag_keys(station)):
            tag_counts[tag] += 1
        language_keys.add((station.get("language") or "unknown").lower())
    language_keys.discard("unknown")
    eligible = {t for t, c in tag_counts.items() if c >= min_tag_count and t != "uncategorized"}
    by_slug = collections.defaultdict(list)
    for tag in eligible:
        by_slug[group_slug(tag)].append(tag)
    allowlist = {tags[0] for tags in by_slug.values() if len(tags) == 1}
    stats["tag_allowlist_size"] = len(allowlist)
    stats["tag_slug_collisions_excluded"] = len(eligible) - len(allowlist)

    def pick(candidates, station_name):
        if len(candidates) == 1:
            return candidates[0], "single"
        named = [u for u in candidates if rb_name[u] and rb_name[u] == station_name]
        if not named:
            return None, "name_skip"
        named.sort(key=lambda u: (-votes[u], -clicks[u], u))
        return named[0], "name_pick" if len(named) == 1 else "name_tiebreak"

    plans = {}
    for index, station in enumerate(stations):
        station_name = normalize_name(station.get("name"))
        streams = station.get("streams") or []
        matched = []
        for stream_index, stream in enumerate(streams):
            key = normalize_stream_url(stream.get("url"))
            if not key:
                continue
            for tier, lookup in ((1, resolved), (2, original)):
                candidates = lookup.get(key)
                if not candidates:
                    continue
                uuid, status = pick(candidates, station_name)
                stats[f"tier{tier}_{status}"] += 1
                if status == "single" and rb_name[uuid] != station_name:
                    stats[f"tier{tier}_single_name_mismatch"] += 1
                if uuid is not None:
                    matched.append((tier, stream_index, uuid))
                break
        if not matched:
            continue
        stats["stations_matched"] += 1
        matched.sort(key=lambda m: (m[0], m[1], -votes[m[2]], -clicks[m[2]], m[2]))
        ordered = []
        for _, _, uuid in matched:
            if uuid not in ordered:
                ordered.append(uuid)
        records = [rb[u] for u in ordered]
        plan = {}

        for row in records:
            art = _valid_artwork(row.get("favicon"))
            if art:
                if _blank(station.get("artworkUrl")):
                    plan["artworkUrl"] = art
                break

        country_blank, code_blank = _blank(station.get("country")), _blank(station.get("countryCode"))
        if country_blank or code_blank:
            for row in records:
                rb_code = str(row.get("countrycode") or "").strip().upper()
                rb_country = str(row.get("country") or "").strip()
                if not re.fullmatch(r"[A-Z]{2}", rb_code) or not rb_country:
                    continue
                if country_blank and code_blank:
                    plan["country"], plan["countryCode"] = rb_country, rb_code
                elif code_blank and str(station.get("country")).strip().casefold() == rb_country.casefold():
                    plan["countryCode"] = rb_code
                elif country_blank and str(station.get("countryCode")).strip().upper() == rb_code:
                    plan["country"] = rb_country
                else:
                    continue
                break

        if _blank(station.get("language")):
            for row in records:
                token = str(row.get("language") or "").split(",")[0].strip().lower()
                if token and token != "unknown" and token in language_keys:
                    plan["language"] = token
                    break

        if _blank(station.get("region")):
            for row in records:
                if not _blank(row.get("state")):
                    plan["region"] = str(row.get("state")).strip()
                    break

        if not station.get("geo"):
            for row in records:
                geo = _valid_geo(row.get("geo_lat"), row.get("geo_long"))
                if geo:
                    plan["geo"] = geo
                    break

        if not station.get("popularity"):
            for uuid in ordered:
                popularity = {k: v for k, v in (("votes", votes[uuid]), ("clicks", clicks[uuid])) if v}
                if popularity:
                    plan["popularity"] = popularity
                    break

        existing = _station_tag_keys(station)
        room = max(0, tag_cap - len(station.get("tags") or []))
        if room:
            existing_keys = set(existing)
            for row in records:
                added, seen = [], set()
                for raw in str(row.get("tags") or "").replace(";", ",").split(","):
                    tag = raw.strip().casefold()
                    if tag and tag in allowlist and tag not in existing_keys and tag not in seen:
                        seen.add(tag)
                        added.append(tag)
                if added:
                    plan["tags"] = added[:room]
                    break

        stream_updates = {}
        for _, stream_index, uuid in matched:
            row, stream = rb[uuid], streams[stream_index]
            if _to_int(row.get("lastcheckok")) != 1:
                continue
            update = {}
            codec = _usable_codec(row.get("codec"))
            if codec and _blank(stream.get("codec")):
                update["codec"] = codec
            bitrate = _to_int(row.get("bitrate"))
            if bitrate > 0 and _to_int(stream.get("bitrate")) <= 0:
                update["bitrate"] = bitrate
            if update:
                stream_updates[stream_index] = update
        if stream_updates:
            plan["streams"] = stream_updates
        if plan:
            plans[index] = plan
            for field in plan:
                stats[f"filled_{field}"] += 1
    stats["stations_with_fill"] = len(plans)
    return plans, stats


def apply_plans(stations, plans):
    """Apply fill plans copy-on-write for nested values (never mutate shared dicts/lists)."""
    for index, plan in plans.items():
        station = stations[index]
        for key in ("artworkUrl", "country", "countryCode", "language", "region", "geo", "popularity"):
            if key in plan:
                station[key] = plan[key]
        if "tags" in plan:
            station["tags"] = list(station.get("tags") or []) + plan["tags"]
        if "streams" in plan:
            streams = list(station["streams"])
            for stream_index, update in plan["streams"].items():
                streams[stream_index] = {**streams[stream_index], **update}
            station["streams"] = streams


def apply_radio_browser_enrichment(stations, *, normalize_name, group_slug, env=None,
                                   fetch_json=None, min_rows=MIN_ROWS):
    """Build hook. Returns a report dict; fetch/planning failures never affect the build."""
    env = os.environ if env is None else env
    if str(env.get(ENV_FLAG, "")).strip().lower() not in TRUTHY:
        return {"status": "disabled"}
    try:
        rows, mirror, errors = fetch_radio_browser_rows(fetch_json or _fetch_json, min_rows=min_rows)
        if rows is None:
            return {"status": "skipped", "reason": "no usable Radio Browser mirror", "errors": errors}
        plans, stats = plan_enrichment(stations, rows, normalize_name=normalize_name, group_slug=group_slug)
    except Exception as error:
        return {"status": "skipped", "reason": f"{type(error).__name__}: {error}"[:300]}
    apply_plans(stations, plans)
    return {
        "status": "applied",
        "mirror": mirror,
        "rowsFetched": len(rows),
        "possibleTruncation": len(rows) >= STATION_LIMIT,
        "mirrorErrors": errors,
        **dict(sorted(stats.items())),
    }
