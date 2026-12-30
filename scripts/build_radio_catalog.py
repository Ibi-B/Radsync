#!/usr/bin/env python3
"""Builds a versioned, atomic multi-source radio catalog.

Duplicate stations are retained as multiple selectable stream variants.
The highest-quality available stream is selected as the default.
"""
import argparse
import asyncio
import hashlib
import json
import re
import unicodedata
import uuid
from urllib.parse import parse_qsl, urlencode, urlsplit
from datetime import datetime, timezone
from pathlib import Path

import aiohttp

from sources.radio_browser import fetch_stations
from sources.airwavedb import fetch_catalog
from sources.icecast import fetch_directory, parse_directory
from sources.iptv_org_streams import fetch_streams
from sources.somafm import fetch_channels
from sources.github_playlists import fetch_repository_playlists
from sources.m3u import parse_m3u
from sources.normalize import as_records, get_value, as_text, as_tags, normalize_record
from sources.state import validate_provider_anomaly_bounds
from sources.snapshot_store import LocalFileSnapshotStore, SnapshotStore
from sources.radio_browser_enrichment import apply_radio_browser_enrichment


OUTPUT = Path("output")
RADSYNC_NAMESPACE = uuid.UUID("5d0f2f8e-3c52-5c7f-9b4f-6fbb3c7c1a42")


def slug(value: str):
    value = unicodedata.normalize("NFKD", value or "")
    value = re.sub(r"[^\w]+", "-", value.lower()).strip("-")
    return value or "station"



def group_slug(value: str, max_length: int = 96):
    """Create a filesystem-safe, bounded group filename without truncation collisions."""
    base = slug(value)
    if len(base) <= max_length:
        return base
    digest = hashlib.sha256(str(value).encode("utf-8")).hexdigest()[:12]
    prefix_length = max_length - len(digest) - 1
    return f"{base[:prefix_length].rstrip('-')}-{digest}"

def normalize_name(value: str):
    value = unicodedata.normalize("NFKD", value or "")
    value = re.sub(r"[^\w]+", " ", value.lower())
    return " ".join(value.split())


def valid_stream_url(value):
    try:
        parsed = urlsplit(str(value or "").strip())
        return parsed.scheme in ("http", "https") and bool(parsed.netloc)
    except ValueError:
        return False


def stream_sort_key(stream):
    return (float(stream.get("qualityScore", 0)), int(stream.get("priority", 0)),
            int(stream.get("bitrate", 0) or 0), str(stream.get("url", "")))


def refresh_station_sources(station):
    station["streams"].sort(key=stream_sort_key, reverse=True)
    station["defaultStreamIndex"] = 0 if station["streams"] else None
    station["defaultSource"] = station["streams"][0]["source"] if station["streams"] else None

    # A stream may be observed by several providers. Keep all of those sources
    # on the stream and station, but assign each stream index to exactly one
    # source group: its selected/primary stream source. This preserves a true
    # partition of stream indexes for the published catalogue validator.
    grouped = {}
    all_sources = set()
    for index, stream in enumerate(station["streams"]):
        sources = stream.get("sources") or [stream.get("source")]
        all_sources.update(source for source in sources if source)
        primary_source = stream.get("source") or next(
            (source for source in sources if source), None
        )
        if primary_source:
            grouped.setdefault(primary_source, []).append(index)

    station["sources"] = sorted(all_sources)
    station["sourceGroups"] = [
        {"source": source, "streamIndexes": indexes}
        for source, indexes in sorted(grouped.items())
    ]


def normalize_tags(tags):
    if isinstance(tags, str):
        tags = tags.split(",")
    if not isinstance(tags, (list, tuple, set)):
        return []
    normalized = {}
    for tag in tags:
        value = str(tag).strip()
        if value:
            normalized.setdefault(value.casefold(), value)
    return list(normalized.values())


def make_stream(source, url, codec="", bitrate=0, priority=50, source_station_id=None):
    try:
        bitrate = max(0, int(bitrate or 0))
    except (TypeError, ValueError):
        bitrate = 0
    quality = priority + min(bitrate / 10.0, 20.0)
    return {
        "source": source,
        "sources": [source],
        "sourceStationId": source_station_id,
        "sourceStationIds": [str(source_station_id)] if source_station_id not in (None, "") else [],
        "providerSources": (
            {str(source): [str(source_station_id)]}
            if source not in (None, "") and source_station_id not in (None, "") else {}
        ),
        "sourceRecords": [],
        "url": str(url or "").strip(),
        "codec": codec,
        "bitrate": bitrate,
        "priority": priority,
        "qualityScore": round(quality, 2),
        "status": "unknown",
    }


def _metadata_key(value):
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _metadata_value(record, aliases):
    """Find a selected station metadata field in provider or playlist metadata."""
    wanted = {_metadata_key(alias) for alias in aliases}
    containers = [record]
    for field in ("raw_metadata", "rawMetadata", "attributes", "metadata"):
        value = record.get(field)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        for key, value in container.items():
            if _metadata_key(key) in wanted and value not in (None, ""):
                if isinstance(value, (list, tuple, set)):
                    value = next((item for item in value if item not in (None, "")), "")
                if isinstance(value, (str, int, float)):
                    return str(value).strip()
    return ""


def _normalize_identity_label(value):
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))


def _normalize_call_sign(value):
    # Call signs are identifiers; punctuation and spacing are formatting only.
    return re.sub(r"[^a-z0-9]", "", str(value or "").casefold())


def _normalize_identity_website(value):
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    try:
        parsed = urlsplit(raw)
        if parsed.scheme.casefold() not in ("http", "https") or not parsed.hostname:
            return ""
        host = parsed.hostname.casefold().removeprefix("www.")
        port = parsed.port
        if port and not (
            (parsed.scheme.casefold() == "http" and port == 80)
            or (parsed.scheme.casefold() == "https" and port == 443)
        ):
            host = f"{host}:{port}"
        path = re.sub(r"/+$", "", parsed.path or "")
        return f"{host}{path}".casefold()
    except ValueError:
        return ""


def make_identity_evidence(source, record=None, provider_record_id=None, source_url=None,
                           playlist_path=None, entry_index=None, raw_extinf=None,
                           stream_url=None, codec=None, bitrate=None):
    """Keep private, selected identity evidence for reconciliation and diagnostics."""
    record = record if isinstance(record, dict) else {}
    raw_name = get_value(record, "name")
    provider_uuid = (
        record.get("stationuuid") or record.get("stationUuid")
        or record.get("station_uuid") or record.get("uuid")
    )
    tags = get_value(record, "tags")
    if isinstance(tags, str):
        tags = [part.strip() for part in tags.replace(";", ",").split(",") if part.strip()]
    elif isinstance(tags, (list, tuple, set)):
        tags = [as_text(tag) for tag in tags if as_text(tag)]
    else:
        tags = []

    def safe_url(value):
        try:
            parsed = urlsplit(str(value or "").strip())
            if not parsed.scheme or not parsed.netloc:
                return str(value or "")[:500]
            return parsed._replace(query="", fragment="").geturl()[:500]
        except ValueError:
            return str(value or "")[:500]

    raw_metadata = (
        record.get("raw_metadata") if isinstance(record.get("raw_metadata"), dict)
        else record.get("attributes") if isinstance(record.get("attributes"), dict)
        else {}
    )
    website = _metadata_value(record, (
        "homepage", "home_page", "website", "web_site", "official_website",
        "station_website", "site_url",
    ))
    call_sign = _metadata_value(record, (
        "callsign", "call_sign", "call sign", "station_callsign",
        "station_call_sign", "broadcast_call_sign",
    ))
    city = _metadata_value(record, ("city", "town", "municipality", "locality"))
    region = _metadata_value(record, ("region", "state", "province", "administrative_area"))
    return {
        "source": str(source or ""),
        "providerStationUuid": str(provider_uuid or ""),
        "providerRecordId": str(provider_record_id or get_value(record, "id") or ""),
        "sourceUrl": safe_url(source_url),
        "playlistPath": safe_url(playlist_path) if str(playlist_path or "").startswith(("http://", "https://")) else str(playlist_path or "")[:500],
        "entryIndex": entry_index,
        "rawName": str(raw_name or "")[:300],
        "rawExtinf": str(raw_extinf or "")[:500],
        "tags": tags[:50],
        "codec": str(codec or get_value(record, "codec") or "")[:80],
        "bitrate": bitrate if bitrate is not None else get_value(record, "bitrate", 0),
        "streamUrl": safe_url(stream_url or get_value(record, "url")),
        "originalTitle": str(record.get("original_title") or raw_name or "")[:300],
        "originalUrl": safe_url(record.get("original_url") or stream_url or get_value(record, "url")),
        "playlistRepository": str(record.get("playlist_repository") or "")[:200],
        "website": _normalize_identity_website(website),
        "callSign": _normalize_call_sign(call_sign),
        "city": _normalize_identity_label(city),
        "region": _normalize_identity_label(region),
        "rawMetadata": raw_metadata,
        "ingestedAt": datetime.now(timezone.utc).isoformat(),
    }


def _provider_ids_for_stream(stream):
    """Return stream IDs keyed by their original provider, never by the ranked stream source."""
    values = {}
    raw_mapping = stream.get("providerSources")
    if isinstance(raw_mapping, dict):
        for source, raw_ids in raw_mapping.items():
            ids = raw_ids if isinstance(raw_ids, (list, tuple, set)) else [raw_ids]
            for value in ids:
                if value not in (None, ""):
                    values.setdefault(str(source), set()).add(str(value))

    # Source records are independently provider-attributed and can repair or
    # enrich the explicit mapping without relying on the stream's display source.
    for record in stream.get("sourceRecords", []):
        source = str(record.get("source") or "")
        if not source:
            continue
        for field in ("providerRecordId", "providerStationUuid"):
            value = record.get(field)
            if value not in (None, ""):
                values.setdefault(source, set()).add(str(value))

    if not values:
        # Backward compatibility for old, single-provider stream snapshots.
        # A legacy flattened ID list on a multi-provider stream is ambiguous;
        # do not attribute it to whichever provider happens to rank highest.
        sources = set(stream.get("sources") or [stream.get("source")])
        sources.discard(None)
        if len(sources) <= 1:
            source = str(stream.get("source") or next(iter(sources), ""))
            raw_ids = stream.get("sourceStationIds") or (
                [stream.get("sourceStationId")] if stream.get("sourceStationId") else []
            )
            for value in raw_ids:
                if value not in (None, ""):
                    values.setdefault(source, set()).add(str(value))
    return {source: sorted(ids) for source, ids in sorted(values.items())}


def _source_ids_for_station(station):
    """Return every provider-qualified ID, accepting legacy scalar sourceIds values."""
    values = {}
    for source, raw_ids in (station.get("sourceIds") or {}).items():
        ids = raw_ids if isinstance(raw_ids, (list, tuple, set)) else [raw_ids]
        for value in ids:
            if value not in (None, ""):
                values.setdefault(str(source), set()).add(str(value))
    for stream in station.get("streams", []):
        for source, ids in _provider_ids_for_stream(stream).items():
            values.setdefault(source, set()).update(ids)
    return {source: sorted(ids) for source, ids in sorted(values.items())}


def make_station(name, country="", country_code="", language="", tags=None, streams=None,
                 identity_evidence=None, artwork_url="", website_url="", description="",
                 call_sign="", city="", region=""):
    streams = [stream for stream in (streams or []) if valid_stream_url(stream.get("url"))]
    streams.sort(key=stream_sort_key, reverse=True)
    evidence = list(identity_evidence or [
        make_identity_evidence(
            stream.get("source"), provider_record_id=stream.get("sourceStationId"),
            stream_url=stream.get("url"), codec=stream.get("codec"),
            bitrate=stream.get("bitrate"),
        )
        for stream in streams
    ])
    for stream in streams:
        safe_stream_url = make_identity_evidence(
            stream.get("source"), stream_url=stream.get("url")
        )["streamUrl"]
        matching = [
            item for item in evidence
            if item.get("source") == stream.get("source")
            and (not item.get("streamUrl") or item.get("streamUrl") == safe_stream_url)
        ]
        stream["sourceRecords"] = matching or stream.get("sourceRecords", [])
        provider_ids = _provider_ids_for_stream(stream)
        for item in stream["sourceRecords"]:
            provider = str(item.get("source") or "")
            if not provider:
                continue
            for field in ("providerRecordId", "providerStationUuid"):
                value = item.get(field)
                if value not in (None, ""):
                    provider_ids.setdefault(provider, [])
                    provider_ids[provider] = sorted(set(provider_ids[provider] + [str(value)]))
        stream["providerSources"] = {
            provider: sorted(set(ids)) for provider, ids in sorted(provider_ids.items())
        }
        # Legacy compatibility field: intentionally flattened, never used for
        # identity matching when providerSources is available.
        stream["sourceStationIds"] = sorted({
            value for ids in stream["providerSources"].values() for value in ids
        })
    # Compute the station compatibility view after source-record evidence has
    # enriched each stream's provider-attributed identity map.
    source_ids = _source_ids_for_station({"streams": streams})
    station = {
        # Assigned after reconciliation, once canonical groups are known.
        "stationUuid": None,
        "sourceIds": source_ids,
        "name": str(name or "").strip(),
        "normalizedName": normalize_name(name),
        "country": country,
        "countryCode": country_code,
        "language": language,
        "tags": normalize_tags(tags),
        "artworkUrl": str(artwork_url or "").strip(),
        "websiteUrl": str(website_url or "").strip(),
        "description": str(description or "").strip(),
        "callSign": str(call_sign or "").strip(),
        "city": str(city or "").strip(),
        "region": str(region or "").strip(),
        "streams": streams,
        "defaultStreamIndex": 0,
        "defaultSource": streams[0]["source"] if streams else None,
        "sources": [],
        "sourceGroups": [],
        "status": "unknown",
        "lastCheckedAt": None,
        "failureCount": 0,
        "_identityEvidence": evidence,
    }
    refresh_station_sources(station)
    return station


def merge_station(target, incoming):
    existing_urls = {stream["url"] for stream in target["streams"]}
    evidence = target.setdefault("_identityEvidence", [])
    known_evidence = {json.dumps(item, sort_keys=True, ensure_ascii=False) for item in evidence}
    for item in incoming.get("_identityEvidence", []):
        marker = json.dumps(item, sort_keys=True, ensure_ascii=False)
        if marker not in known_evidence:
            evidence.append(item)
            known_evidence.add(marker)

    existing_by_url = {stream["url"]: stream for stream in target["streams"]}
    for stream in incoming["streams"]:
        existing = existing_by_url.get(stream["url"])
        if existing is None:
            target["streams"].append(stream)
            existing_urls.add(stream["url"])
            existing_by_url[stream["url"]] = stream
        else:
            existing["sources"] = sorted(set(existing.get("sources", [existing["source"]]) + stream.get("sources", [stream["source"]])))
            provider_ids = _provider_ids_for_stream(existing)
            for provider, ids in _provider_ids_for_stream(stream).items():
                provider_ids.setdefault(provider, [])
                provider_ids[provider] = sorted(set(provider_ids[provider] + ids))
            existing["providerSources"] = {
                provider: sorted(ids) for provider, ids in sorted(provider_ids.items())
            }
            # Retain the historical flattened field only as a compatibility view.
            existing["sourceStationIds"] = sorted({
                value for ids in existing["providerSources"].values() for value in ids
            })
            known_records = {json.dumps(item, sort_keys=True, ensure_ascii=False) for item in existing.get("sourceRecords", [])}
            for item in stream.get("sourceRecords", []):
                marker = json.dumps(item, sort_keys=True, ensure_ascii=False)
                if marker not in known_records:
                    existing.setdefault("sourceRecords", []).append(item)
                    known_records.add(marker)
            if stream_sort_key(stream) > stream_sort_key(existing):
                for field in ("source", "sourceStationId", "priority", "qualityScore", "codec", "bitrate"):
                    existing[field] = stream.get(field)

    merged_ids = _source_ids_for_station(target)
    incoming_ids = _source_ids_for_station(incoming)
    for source, ids in incoming_ids.items():
        merged_ids[source] = sorted(set(merged_ids.get(source, []) + ids))
    target["sourceIds"] = merged_ids
    target["country"] = target["country"] or incoming["country"]
    target["countryCode"] = target["countryCode"] or incoming["countryCode"]
    target["language"] = target["language"] or incoming["language"]
    for field in ("artworkUrl", "websiteUrl", "description", "callSign", "city", "region"):
        target[field] = target.get(field) or incoming.get(field, "")

    for tag in incoming["tags"]:
        if tag not in target["tags"]:
            target["tags"].append(tag)

    _merge_station_provenance_status(target, incoming)
    refresh_station_sources(target)


def stations_compatible(existing, incoming):
    """Reject contradictory country/language fields without over-trusting labels."""
    for field in ("countryCode", "language"):
        left = str(existing.get(field) or "").strip().casefold()
        right = str(incoming.get(field) or "").strip().casefold()
        if left and right and left != right:
            return False

    left_code = str(existing.get("countryCode") or "").strip().casefold()
    right_code = str(incoming.get("countryCode") or "").strip().casefold()
    left_country = str(existing.get("country") or "").strip().casefold()
    right_country = str(incoming.get("country") or "").strip().casefold()
    # A matching country code is more reliable than inconsistent display labels.
    if not (left_code and right_code and left_code == right_code):
        if left_country and right_country and left_country != right_country:
            return False
    return True


def _identity_endpoint_key(value):
    """Normalize a stream endpoint without erasing station/channel query identity."""
    volatile_query_keys = {
        "token", "access_token", "auth", "authorization", "key", "api_key",
        "apikey", "provider_token", "provider-token", "signature", "sig",
        "expires", "expiry", "session", "sessionid", "hdnea", "policy",
        "bitrate", "br", "codec", "format", "quality", "audio", "profile",
    }
    try:
        parsed = urlsplit(str(value or "").strip())
        if parsed.scheme.casefold() not in ("http", "https") or not parsed.hostname:
            return ""
        host = parsed.hostname.casefold()
        port = parsed.port
        if port and not (
            (parsed.scheme.casefold() == "http" and port == 80)
            or (parsed.scheme.casefold() == "https" and port == 443)
        ):
            host = f"{host}:{port}"
        path = re.sub(r"/+$", "", parsed.path or "") or "/"
        # Credential, tracking, and stream-variant query values may differ
        # between provider observations of the same feed. Keep meaningful
        # station/channel selectors such as id=, mount=, and channel=.
        query = sorted(
            (key.casefold(), item)
            for key, item in parse_qsl(parsed.query, keep_blank_values=True)
            if key.casefold() not in volatile_query_keys
        )
        query_string = urlencode(query, doseq=True)
        endpoint = f"{parsed.scheme.casefold()}://{host}{path}"
        return f"{endpoint}?{query_string}" if query_string else endpoint
    except ValueError:
        return ""


def _station_identity_facts(station):
    evidence = list(station.get("_identityEvidence") or [])
    evidence.extend(
        record
        for stream in station.get("streams", [])
        for record in stream.get("sourceRecords", [])
        if isinstance(record, dict)
    )
    # Use original playback URLs here. The diagnostic/provenance URL fields
    # intentionally strip query data, which can include meaningful station IDs.
    endpoints = {
        key for key in (
            _identity_endpoint_key(stream.get("url"))
            for stream in station.get("streams", [])
        ) if key
    }
    websites = {
        value for value in (
            _normalize_identity_website(item.get("website"))
            for item in evidence if isinstance(item, dict)
        ) if value
    }
    call_signs = {
        value for value in (
            _normalize_call_sign(item.get("callSign"))
            for item in evidence if isinstance(item, dict)
        ) if value
    }
    cities = {
        value for value in (
            _normalize_identity_label(item.get("city"))
            for item in evidence if isinstance(item, dict)
        ) if value
    }
    regions = {
        value for value in (
            _normalize_identity_label(item.get("region"))
            for item in evidence if isinstance(item, dict)
        ) if value
    }
    tags = {
        value for value in (
            _normalize_identity_label(tag)
            for tag in list(station.get("tags") or []) + [
                tag for item in evidence if isinstance(item, dict)
                for tag in (item.get("tags") or [])
            ]
        ) if value
    }
    return {
        "endpoints": endpoints,
        "websites": websites,
        "callSigns": call_signs,
        "cities": cities,
        "regions": regions,
        "tags": tags,
    }


def _cross_provider_identity_score(existing, incoming):
    """Score strong cross-provider evidence; names alone never authorize a merge."""
    if normalize_name(existing.get("name", "")) != normalize_name(incoming.get("name", "")):
        return None
    if not stations_compatible(existing, incoming):
        return None

    left = _station_identity_facts(existing)
    right = _station_identity_facts(incoming)

    shared_endpoints = left["endpoints"] & right["endpoints"]
    shared_websites = left["websites"] & right["websites"]
    shared_call_signs = left["callSigns"] & right["callSigns"]

    # A conflict in both known call signs is a strong indication of different
    # stations, even when a provider has reused a relay endpoint.
    if left["callSigns"] and right["callSigns"] and not shared_call_signs:
        return None

    score = 3  # Exact normalized station name is a necessary baseline.
    has_anchor = False
    if shared_endpoints:
        score += 6
        has_anchor = True
    if shared_call_signs:
        score += 6
        has_anchor = True
    if shared_websites:
        score += 5
        has_anchor = True

    country_code_left = str(existing.get("countryCode") or "").strip().casefold()
    country_code_right = str(incoming.get("countryCode") or "").strip().casefold()
    country_left = str(existing.get("country") or "").strip().casefold()
    country_right = str(incoming.get("country") or "").strip().casefold()
    language_left = str(existing.get("language") or "").strip().casefold()
    language_right = str(incoming.get("language") or "").strip().casefold()

    matched_context = False
    if country_code_left and country_code_right and country_code_left == country_code_right:
        score += 3
        matched_context = True
    elif country_left and country_right and country_left == country_right:
        score += 2
        matched_context = True
    if language_left and language_right and language_left == language_right:
        score += 1
        matched_context = True
    if left["cities"] & right["cities"]:
        score += 1
    if left["regions"] & right["regions"]:
        score += 1
    if left["tags"] & right["tags"]:
        score += 1

    # A shared endpoint, official website, or call sign is required. Require
    # matching geography/language too, unless two independent station anchors
    # (website + call sign) agree. Generic names and broad genre tags alone
    # must never combine different stations.
    independent_anchors = bool(shared_websites and shared_call_signs)
    if not has_anchor or not (matched_context or independent_anchors):
        return None
    return score if score >= 9 else None


def find_station_match(candidates, incoming):
    """Prefer exact provider IDs, then sufficiently strong cross-provider evidence.

    Provider IDs are local to each source. When they differ, matching exact
    normalized station names plus shared endpoint/site/call-sign evidence and
    compatible geography can still identify one canonical station. Codec,
    bitrate, and URL differences are stream variants, not evidence of different
    stations. Ambiguous or weak matches remain separate.
    """
    incoming_name = normalize_name(incoming.get("name", ""))
    candidates = [
        station for station in candidates
        if normalize_name(station.get("name", "")) == incoming_name
        and stations_compatible(station, incoming)
    ]
    if not candidates:
        return None

    incoming_ids = {
        (source, source_id)
        for source, ids in _source_ids_for_station(incoming).items()
        for source_id in ids
    }
    if incoming_ids:
        exact_matches = [
            station for station in candidates
            if incoming_ids.intersection(
                (source, source_id)
                for source, ids in _source_ids_for_station(station).items()
                for source_id in ids
            )
        ]
        if len(exact_matches) == 1:
            return exact_matches[0]
        if len(exact_matches) > 1:
            return None

    scored = [
        (score, station)
        for station in candidates
        if (score := _cross_provider_identity_score(station, incoming)) is not None
    ]
    if not scored:
        return None
    scored.sort(key=lambda item: item[0], reverse=True)
    if len(scored) > 1 and scored[0][0] - scored[1][0] < 2:
        return None
    return scored[0][1]


def _canonical_identity_base(station):
    values = (
        normalize_name(station.get("name", "")),
        str(station.get("countryCode") or "").strip().casefold(),
        str(station.get("country") or "").strip().casefold(),
        str(station.get("language") or "").strip().casefold(),
    )
    return json.dumps(values, ensure_ascii=False, separators=(",", ":"))


def _stable_identity_url(value):
    """Strip volatile query/fragment data before using a URL as identity evidence."""
    try:
        parsed = urlsplit(str(value or "").strip())
        if not parsed.scheme or not parsed.netloc:
            return str(value or "")[:500]
        return parsed._replace(query="", fragment="").geturl()[:500]
    except ValueError:
        return str(value or "")[:500]


def _canonical_identity_disambiguator(station):
    """Build a stable tie-breaker from provider IDs, streams, and source-entry provenance.

    Ingestion timestamps and other run-specific fields are deliberately excluded.
    Playlist path and entry index distinguish separate upstream observations without
    claiming that they are alternate streams of the same canonical station.
    """
    provider_ids = sorted(
        f"{source}:{source_id}"
        for source, ids in _source_ids_for_station(station).items()
        for source_id in ids
    )
    stream_provenance = sorted(
        "|".join((
            str(stream.get("source") or ""),
            _stable_identity_url(stream.get("url")),
            str(stream.get("codec") or "").strip().casefold(),
            str(stream.get("bitrate") or 0),
        ))
        for stream in station.get("streams", [])
    )

    source_records = []
    for item in station.get("_identityEvidence", []):
        if not isinstance(item, dict):
            continue
        stable_record = {
            "source": str(item.get("source") or ""),
            "providerStationUuid": str(item.get("providerStationUuid") or ""),
            "providerRecordId": str(item.get("providerRecordId") or ""),
            "sourceUrl": _stable_identity_url(item.get("sourceUrl")),
            "playlistRepository": str(item.get("playlistRepository") or ""),
            "playlistPath": str(item.get("playlistPath") or ""),
            "entryIndex": item.get("entryIndex"),
            "rawName": str(item.get("rawName") or ""),
            "tags": sorted({
                str(tag).strip().casefold()
                for tag in item.get("tags", [])
                if str(tag).strip()
            }) if isinstance(item.get("tags"), (list, tuple, set)) else [],
            "originalTitle": str(item.get("originalTitle") or ""),
            "originalUrl": _stable_identity_url(item.get("originalUrl")),
            "streamUrl": _stable_identity_url(item.get("streamUrl")),
            "website": _normalize_identity_website(item.get("website")),
            "callSign": _normalize_identity_label(item.get("callSign")),
            "city": _normalize_identity_label(item.get("city")),
            "region": _normalize_identity_label(item.get("region")),
            "codec": str(item.get("codec") or "").strip().casefold(),
            "bitrate": str(item.get("bitrate") or 0),
        }
        if any(value not in ("", None, []) for value in stable_record.values()):
            source_records.append(stable_record)
    source_records.sort(
        key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    )

    tags = sorted({
        str(tag).strip().casefold()
        for tag in station.get("tags", [])
        if str(tag).strip()
    })
    return json.dumps(
        {
            "providerIds": provider_ids,
            "streams": stream_provenance,
            "sourceRecords": source_records,
            "tags": tags,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _identity_diagnostic_record(station):
    evidence = station.get("_identityEvidence") or []
    if not evidence:
        evidence = [
            make_identity_evidence(
                stream.get("source"), provider_record_id=stream.get("sourceStationId"),
                stream_url=stream.get("url"), codec=stream.get("codec"),
                bitrate=stream.get("bitrate"),
            )
            for stream in station.get("streams", [])
        ]
    return {
        "stationName": station.get("name", ""),
        "normalizedName": normalize_name(station.get("name", "")),
        "identityInputs": {
            "normalizedName": normalize_name(station.get("name", "")),
            "countryCode": str(station.get("countryCode") or "").strip().casefold(),
            "country": str(station.get("country") or "").strip().casefold(),
            "language": str(station.get("language") or "").strip().casefold(),
        },
        "country": station.get("country", ""),
        "countryCode": station.get("countryCode", ""),
        "language": station.get("language", ""),
        "providerIdentities": sorted({
            f"{item.get('source', '')}:{item.get('providerStationUuid') or item.get('providerRecordId')}"
            for item in evidence
            if item.get("providerStationUuid") or item.get("providerRecordId")
        }),
        "records": evidence,
        "streams": [
            {
                "source": stream.get("source", ""),
                "sources": stream.get("sources", [stream.get("source", "")]),
                "sourceStationIds": stream.get("sourceStationIds", []),
                "providerSources": stream.get("providerSources", {}),
                "codec": stream.get("codec", ""),
                "bitrate": stream.get("bitrate", 0),
                "streamUrl": make_identity_evidence(
                    stream.get("source"), stream_url=stream.get("url")
                )["streamUrl"],
            }
            for stream in station.get("streams", [])
        ],
    }


def assign_canonical_station_ids(stations, diagnostic_path=None, catalog_version=None):
    """Assign every aggregate a deterministic ID without dropping ambiguous stations.

    Distinct provider IDs or playlist-entry provenance produce distinct stable IDs.
    When two aggregates are otherwise indistinguishable, an occurrence-qualified
    UUIDv5 preserves both records. The ordinal is intentionally not treated as proof
    that either aggregate is the same station or an alternate stream of the other.
    """
    by_base = {}
    for station in stations:
        by_base.setdefault(_canonical_identity_base(station), []).append(station)

    ambiguous_groups = []
    for base, collisions in by_base.items():
        if len(collisions) == 1:
            collisions[0]["stationUuid"] = str(uuid.uuid5(RADSYNC_NAMESPACE, base))
            continue

        fingerprint_groups = {}
        for station in sorted(collisions, key=_canonical_identity_disambiguator):
            fingerprint = _canonical_identity_disambiguator(station)
            fingerprint_groups.setdefault(fingerprint, []).append(station)

        for fingerprint, matches in sorted(fingerprint_groups.items()):
            for occurrence, station in enumerate(matches):
                identity_key = f"{base}|{fingerprint}"
                if len(matches) > 1:
                    identity_key += f"|occurrence:{occurrence:06d}"
                station["stationUuid"] = str(uuid.uuid5(RADSYNC_NAMESPACE, identity_key))

        indistinguishable = [
            group for group in fingerprint_groups.values() if len(group) > 1
        ]
        if indistinguishable:
            records = []
            for station in collisions:
                record = _identity_diagnostic_record(station)
                record["assignedStationUuid"] = station["stationUuid"]
                records.append(record)
            identities = [
                set(record["providerIdentities"]) for record in records
            ]
            repeated_provider_identity = any(
                left.intersection(right)
                for index, left in enumerate(identities)
                for right in identities[index + 1:]
            )
            ambiguous_groups.append({
                "groupFingerprint": hashlib.sha256(base.encode("utf-8")).hexdigest(),
                "canonicalIdentity": json.loads(base),
                "classification": "preserved_separately",
                "reason": (
                    "Separate aggregates have indistinguishable available identity evidence. "
                    "Each is retained with an occurrence-qualified station ID; no merge or "
                    "record deletion is performed."
                ),
                "repeatedProviderIdentity": repeated_provider_identity,
                "duplicateFingerprintCount": len(indistinguishable),
                "records": records,
            })

    if ambiguous_groups:
        report = {
            "generatedAt": datetime.now(timezone.utc).isoformat(),
            "catalogVersion": catalog_version,
            "policy": (
                "When canonical identity cannot be proven, retain each aggregate as a "
                "separate station with a unique ID. Do not merge based on name or stream URL alone."
            ),
            "ambiguousGroups": ambiguous_groups,
        }
        if diagnostic_path is not None:
            path = Path(diagnostic_path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    elif diagnostic_path is not None:
        Path(diagnostic_path).unlink(missing_ok=True)

    identities = [station.get("stationUuid") for station in stations]
    if any(not identity for identity in identities) or len(identities) != len(set(identities)):
        raise ValueError("Canonical station identity assignment produced a missing or duplicate ID")
    return stations



PLAYLIST_PROVENANCE_SOURCES = {"iprd", "alon-drilich"}
PROVENANCE_STATUSES = (
    "fresh",
    "restored-last-good",
    "legacy-incomplete-provenance",
)


def _atomic_write_json(path, payload):
    """Atomically persist a diagnostic report without exposing a partial JSON file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    temporary.replace(path)


def _station_provenance_records(station, source_id):
    """Collect de-duplicated evidence for one provider from a station snapshot."""
    candidates = list(station.get("_identityEvidence") or [])
    candidates.extend(
        record
        for stream in station.get("streams", [])
        for record in stream.get("sourceRecords", [])
    )
    records = []
    seen = set()
    for record in candidates:
        if not isinstance(record, dict) or str(record.get("source") or "") != source_id:
            continue
        marker = json.dumps(record, sort_keys=True, ensure_ascii=False)
        if marker not in seen:
            seen.add(marker)
            records.append(record)
    return records


def _has_complete_provenance(station, source_id):
    """Check the evidence actually present; never synthesize missing provenance."""
    records = _station_provenance_records(station, source_id)
    if not records:
        return False

    if source_id in PLAYLIST_PROVENANCE_SOURCES:
        required = (
            "source",
            "sourceUrl",
            "playlistRepository",
            "playlistPath",
            "rawExtinf",
            "originalTitle",
            "originalUrl",
            "streamUrl",
            "ingestedAt",
        )
        for record in records:
            if any(record.get(field) in (None, "") for field in required):
                return False
            if record.get("entryIndex") is None:
                return False
        return True

    required = ("source", "streamUrl", "originalUrl", "ingestedAt")
    return all(
        not any(record.get(field) in (None, "") for field in required)
        for record in records
    )


def _snapshot_provenance_status(station, source_id):
    return (
        "restored-last-good"
        if _has_complete_provenance(station, source_id)
        else "legacy-incomplete-provenance"
    )


def _refresh_station_provenance_status(station):
    statuses = station.get("_provenanceStatusBySource") or {}
    rank = {
        "fresh": 0,
        "restored-last-good": 1,
        "legacy-incomplete-provenance": 2,
    }
    station["_provenanceStatus"] = max(
        statuses.values(),
        key=lambda status: rank.get(status, 2),
        default="legacy-incomplete-provenance",
    )


def _set_station_provenance_status(station, source_id, status):
    statuses = station.setdefault("_provenanceStatusBySource", {})
    statuses[source_id] = status
    _refresh_station_provenance_status(station)


def _merge_station_provenance_status(target, incoming):
    statuses = target.setdefault("_provenanceStatusBySource", {})
    incoming_statuses = incoming.get("_provenanceStatusBySource") or {}
    rank = {
        "fresh": 0,
        "restored-last-good": 1,
        "legacy-incomplete-provenance": 2,
    }
    for source_id, status in incoming_statuses.items():
        current = statuses.get(source_id)
        if current is None or rank.get(status, 2) > rank.get(current, 2):
            statuses[source_id] = status
    _refresh_station_provenance_status(target)


def _source_station_provenance_report(station, source_id):
    records = _station_provenance_records(station, source_id)
    source_ids = (station.get("sourceIds") or {}).get(source_id, [])
    return {
        "stationName": station.get("name", ""),
        "provenanceStatus": (station.get("_provenanceStatusBySource") or {}).get(
            source_id, "legacy-incomplete-provenance"
        ),
        "streamCount": len(station.get("streams", [])),
        "providerStationIds": source_ids if isinstance(source_ids, list) else [source_ids],
        "sourceRecords": [
            {
                field: record.get(field)
                for field in (
                    "source",
                    "providerRecordId",
                    "providerStationUuid",
                    "sourceUrl",
                    "playlistRepository",
                    "playlistPath",
                    "entryIndex",
                    "rawExtinf",
                    "originalTitle",
                    "originalUrl",
                    "streamUrl",
                    "rawMetadata",
                    "ingestedAt",
                )
                if field in record
            }
            for record in records
        ],
        "ingestionTimestamps": sorted({
            record.get("ingestedAt")
            for record in records
            if record.get("ingestedAt")
        }),
    }


def _enrich_source_report(report, stations):
    source_id = report.get("source", "")
    counts = {status: 0 for status in PROVENANCE_STATUSES}
    station_reports = []
    for station in stations:
        status = (station.get("_provenanceStatusBySource") or {}).get(
            source_id, "legacy-incomplete-provenance"
        )
        if status not in counts:
            status = "legacy-incomplete-provenance"
        counts[status] += 1
        station_reports.append(_source_station_provenance_report(station, source_id))
    report["provenanceStatusCounts"] = counts
    report["stationProvenance"] = station_reports
    report["freshStationCount"] = counts["fresh"]
    report["restoredLastGoodStationCount"] = counts["restored-last-good"]
    report["legacyIncompleteProvenanceStationCount"] = counts[
        "legacy-incomplete-provenance"
    ]
    return report


async def load_source(session, source_id, config, loader, state_dir,
                      snapshot_store: SnapshotStore | None = None):
    enabled = config.get("enabled", False)
    priority = config.get("priority", 50)
    ingestion_started_at = datetime.now(timezone.utc).isoformat()

    if not enabled:
        return [], {
            "source": source_id,
            "enabled": False,
            "status": "skipped",
            "stationCount": 0,
            "snapshot": "not-loaded",
            "ingestionStartedAt": ingestion_started_at,
            "ingestionCompletedAt": datetime.now(timezone.utc).isoformat(),
            "error": None,
        }

    playlist_refresh = None
    snapshot_store = snapshot_store or LocalFileSnapshotStore(state_dir)
    try:
        stations = await loader(session, config, priority)
        playlist_refresh = config.pop("_playlistRefresh", None)
        stations = [
            station for station in stations
            if station.get("name") and station.get("streams")
            and any(valid_stream_url(stream.get("url")) for stream in station.get("streams", []))
        ]
        for station in stations:
            _set_station_provenance_status(station, source_id, "fresh")

        previous_snapshot = snapshot_store.verify_snapshot(source_id)
        previous_counts = previous_snapshot
        validate_provider_anomaly_bounds(
            source_id,
            stations,
            config.get("anomalyBounds"),
            previous_counts,
            playlist_refresh,
        )

        if playlist_refresh:
            minimum_coverage = playlist_refresh.get("minimumCoverageRatio", 0.8)
            if playlist_refresh.get("coverageRatio", 1.0) < minimum_coverage:
                raise ValueError("Playlist retrieval coverage below the configured safe threshold")
            minimum_parse_coverage = playlist_refresh.get("minimumParseCoverageRatio", minimum_coverage)
            if playlist_refresh.get("parseCoverageRatio", 1.0) < minimum_parse_coverage:
                raise ValueError("Playlist parse coverage below the configured safe threshold")

            incomplete_paths = set()
            for item in playlist_refresh.get("failedPlaylists", []):
                path = item.get("path")
                if not path:
                    raise ValueError("A failed playlist has no path; cannot safely account for its prior records")
                incomplete_paths.add(path)
            for item in playlist_refresh.get("skippedPlaylists", []):
                if item.get("classification") == "valid-empty" or item.get("validEmpty") is True:
                    continue
                path = item.get("path")
                if not path:
                    raise ValueError("An unparseable skipped playlist has no path; cannot preserve its prior records")
                incomplete_paths.add(path)

            if incomplete_paths:
                previous = snapshot_store.load_snapshot(source_id)
                if not previous:
                    raise ValueError(
                        "Partial playlist refresh has no last-good snapshot to restore incomplete playlists"
                    )

                retained_by_key = {}
                mapped_paths = set()
                for station in previous["stations"]:
                    evidence = list(station.get("_identityEvidence") or [])
                    evidence.extend(
                        item
                        for stream in station.get("streams", [])
                        for item in stream.get("sourceRecords", [])
                    )
                    station_paths = {
                        item.get("playlistPath") for item in evidence
                        if item.get("playlistPath") in incomplete_paths
                    }
                    if station_paths:
                        mapped_paths.update(station_paths)
                        key = station.get("stationUuid") or json.dumps(
                            station, sort_keys=True, ensure_ascii=False
                        )
                        retained_by_key[key] = station

                unmapped_paths = sorted(incomplete_paths - mapped_paths)
                if unmapped_paths:
                    raise ValueError(
                        "cannot map failed files or unparseable playlists to last-good provenance; "
                        f"retaining the full previous provider snapshot. Unmapped paths: {unmapped_paths}"
                    )
                if not retained_by_key:
                    raise ValueError(
                        "No previous records were retained for incomplete playlists; "
                        "retaining the full last-good provider snapshot"
                    )

                for station in retained_by_key.values():
                    _set_station_provenance_status(
                        station, source_id, _snapshot_provenance_status(station, source_id)
                    )
                stations.extend(retained_by_key.values())

        if not stations:
            raise ValueError("Source returned no usable stations; protecting its last-good snapshot")
        snapshot_store.save_snapshot(source_id, stations)
        completed_at = datetime.now(timezone.utc).isoformat()
        partial = bool(playlist_refresh and (
            playlist_refresh.get("failed") or playlist_refresh.get("unparseable")
            or playlist_refresh.get("skippedPlaylists")
        ))
        return stations, {
            "source": source_id,
            "enabled": True,
            "status": "partial" if partial else "ok",
            "stationCount": len(stations),
            "snapshot": "refreshed-with-last-good-playlists" if partial else "refreshed",
            "snapshotStatus": "refreshed-with-last-good-playlists" if partial else "refreshed",
            "playlistRefresh": playlist_refresh,
            "ingestionStartedAt": ingestion_started_at,
            "ingestionCompletedAt": completed_at,
            "error": None,
        }
    except Exception as error:
        playlist_refresh = playlist_refresh or config.pop("_playlistRefresh", None)
        snapshot = snapshot_store.load_snapshot(source_id)
        if snapshot:
            restored_stations = snapshot["stations"]
            for station in restored_stations:
                _set_station_provenance_status(
                    station, source_id, _snapshot_provenance_status(station, source_id)
                )
                for stream in station.get("streams", []):
                    try:
                        bitrate = max(0, int(stream.get("bitrate", 0) or 0))
                    except (TypeError, ValueError):
                        bitrate = 0
                    stream["priority"] = priority
                    stream["qualityScore"] = round(priority + min(bitrate / 10.0, 20.0), 2)
                refresh_station_sources(station)
            return restored_stations, {
                "source": source_id,
                "enabled": True,
                "status": "stale",
                "stationCount": len(snapshot["stations"]),
                "snapshot": "last-good",
                "snapshotStatus": "restored-last-good",
                "snapshotUpdatedAt": snapshot.get("updatedAt"),
                "playlistRefresh": playlist_refresh,
                "ingestionStartedAt": ingestion_started_at,
                "ingestionCompletedAt": datetime.now(timezone.utc).isoformat(),
                "error": str(error),
            }
        return [], {
            "source": source_id,
            "enabled": True,
            "status": "failed",
            "stationCount": 0,
            "snapshot": "unavailable",
            "snapshotStatus": "unavailable",
            "playlistRefresh": playlist_refresh,
            "ingestionStartedAt": ingestion_started_at,
            "ingestionCompletedAt": datetime.now(timezone.utc).isoformat(),
            "error": str(error),
        }

_PUBLIC_STRIPPED_RECORD_FIELDS = ("rawExtinf", "rawMetadata")


def _public_stream(stream):
    records = stream.get("sourceRecords")
    if not records:
        return stream
    return {
        **stream,
        "sourceRecords": [
            {k: v for k, v in record.items() if k not in _PUBLIC_STRIPPED_RECORD_FIELDS}
            if isinstance(record, dict) else record
            for record in records
        ],
    }


def _strip_public_raw_record_fields(stations):
    """Return export copies of stations without rawExtinf/rawMetadata in
    streams[].sourceRecords[]. Inputs are never mutated."""
    counts = {"stations": 0, "streams": 0, "rawExtinf_streams": 0, "rawMetadata_streams": 0}
    public = []
    for station in stations:
        streams = station.get("streams")
        if not streams:
            public.append(station)
            continue
        counts["stations"] += 1
        for stream in streams:
            records = [r for r in (stream.get("sourceRecords") or []) if isinstance(r, dict)]
            counts["streams"] += 1
            counts["rawExtinf_streams"] += any("rawExtinf" in r for r in records)
            counts["rawMetadata_streams"] += any("rawMetadata" in r for r in records)
        public.append({**station, "streams": [_public_stream(s) for s in streams]})
    print(
        "public-export-strip: stations=%(stations)d streams=%(streams)d "
        "streams_with_rawExtinf=%(rawExtinf_streams)d "
        "streams_with_rawMetadata=%(rawMetadata_streams)d" % counts
    )
    return public


async def main(state_dir=Path("state"), snapshot_store: SnapshotStore | None = None):
    version = int(datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S%f"))
    version_dir = OUTPUT / f"v{version}"
    diagnostics_path = Path(state_dir) / "diagnostics" / "identity-ambiguity.json"
    diagnostics_path.unlink(missing_ok=True)
    refresh_report_path = Path(state_dir) / "diagnostics" / "source-report.json"
    _atomic_write_json(refresh_report_path, {
        "schemaVersion": 1,
        "catalogVersion": version,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "buildStatus": "source-refresh-in-progress",
        "sources": [],
    })

    for directory in ("genres", "countries", "languages", "groups"):
        (version_dir / directory).mkdir(parents=True, exist_ok=True)

    config = json.loads(Path("config/sources.json").read_text(encoding="utf-8"))

    async def load_radio_browser(session, source_config, priority):
        raw = as_records(await fetch_stations(session, source_config["url"]))
        result = []
        for item in raw:
            record = dict(item)
            record["url"] = item.get("url_resolved") or item.get("urlResolved") or get_value(item, "url")
            normalized = normalize_record(record)
            if normalized:
                result.append(make_station(
                    normalized["name"], normalized["country"], normalized["countryCode"],
                    normalized["language"], normalized["tags"],
                    [make_stream("radio-browser", normalized["url"], normalized["codec"],
                                 normalized["bitrate"], priority, normalized["sourceStationId"])],
                    identity_evidence=[make_identity_evidence(
                        "radio-browser", item, normalized["sourceStationId"], source_config["url"],
                        stream_url=normalized["url"], codec=normalized["codec"], bitrate=normalized["bitrate"],
                    )],
                    artwork_url=normalized["artworkUrl"], website_url=normalized["websiteUrl"],
                    description=normalized["description"], call_sign=normalized["callSign"],
                    city=normalized["city"], region=normalized["region"],
                ))
        return result

    async def load_airwavedb(session, source_config, priority):
        raw_stations, raw_streams = await fetch_catalog(
            session,
            source_config["stationsUrl"],
            source_config["streamsUrl"],
        )
        raw_stations = as_records(raw_stations, ("stations", "data", "items"))
        raw_streams = as_records(raw_streams, ("streams", "data", "items"))
        streams_by_station = {}
        for stream in raw_streams:
            station_id = (
                stream.get("stationId") or stream.get("station_id")
                or stream.get("stationUuid") or stream.get("station_uuid")
                or stream.get("station")
            )
            if isinstance(station_id, dict):
                station_id = get_value(station_id, "id")
            if station_id:
                streams_by_station.setdefault(str(station_id), []).append(stream)

        result = []
        for station in raw_stations:
            station_id = get_value(station, "id")
            streams = [
                make_stream(
                    "airwavedb",
                    get_value(stream, "url") or "",
                    get_value(stream, "codec") or "",
                    get_value(stream, "bitrate") or 0,
                    priority,
                    station_id,
                )
                for stream in streams_by_station.get(str(station_id), [])
            ]
            if streams:
                streams[0]["stationUuid"] = station_id
                result.append(make_station(
                    as_text(get_value(station, "name", "")),
                    as_text(get_value(station, "country", "")),
                    as_text(get_value(station, "country_code", "")),
                    as_text(get_value(station, "language", "")),
                    as_tags(get_value(station, "tags") or []),
                    streams,
                    identity_evidence=[make_identity_evidence(
                        "airwavedb", station, station_id, source_config["stationsUrl"],
                        stream_url=stream.get("url"), codec=get_value(stream, "codec"),
                        bitrate=get_value(stream, "bitrate", 0),
                    ) for stream in streams_by_station.get(str(station_id), [])],
                    artwork_url=get_value(station, "artwork", ""),
                    website_url=get_value(station, "website", ""),
                    description=get_value(station, "description", ""),
                    call_sign=get_value(station, "call_sign", ""),
                    city=get_value(station, "city", ""),
                    region=get_value(station, "region", ""),
                ))
        return result

    async def load_icecast(session, source_config, priority):
        raw = parse_directory(await fetch_directory(session, source_config["url"]))
        return [
            make_station(
                item["name"],
                country=item.get("country", ""),
                country_code=item.get("country_code", ""),
                language=item.get("language", ""),
                tags=item["genres"],
                streams=[make_stream("icecast", item["stream_url"], item["codec"], item["bitrate"], priority)],
            )
            for item in raw
        ]

    async def load_m3u(session, source_id, url, priority):
        async with session.get(url, headers={"User-Agent": "Radsync/1.0"}) as response:
            response.raise_for_status()
            raw = parse_m3u(await response.text())
        result = []
        for item in raw:
            evidence_record = {
                **item, "id": item.get("station_id"),
                "original_title": item.get("name"),
                "original_url": item.get("stream_url"),
                "raw_metadata": item.get("attributes", {}),
            }
            evidence = make_identity_evidence(
                source_id, evidence_record, item.get("station_id"), url,
                playlist_path=url, entry_index=item.get("entry_index"),
                raw_extinf=item.get("raw_extinf"), stream_url=item.get("stream_url"),
                codec=item.get("attributes", {}).get("tvg-audio"),
            )
            result.append(make_station(
                item["name"], country=item.get("country", ""),
                country_code=item.get("attributes", {}).get("tvg-country-code", item.get("country_code", "")),
                language=item.get("language", ""),
                tags=item.get("genres") or [source_id],
                streams=[make_stream(
                    source_id, item["stream_url"],
                    item.get("attributes", {}).get("tvg-audio", ""),
                    priority=priority, source_station_id=item.get("station_id"),
                )],
                identity_evidence=[evidence],
                artwork_url=item.get("logo", ""),
                website_url=get_value(evidence_record, "website", ""),
                description=get_value(evidence_record, "description", ""),
                call_sign=get_value(evidence_record, "call_sign", ""),
                city=get_value(evidence_record, "city", ""),
                region=get_value(evidence_record, "region", ""),
            ))
        return result

    async def load_iptv_streams(session, source_config, priority):
        raw = await fetch_streams(session, source_config["url"])
        result = []
        for item in as_records(raw, ("streams", "data", "results", "items")):
            normalized = __import__("sources.normalize", fromlist=["normalize_record"]).normalize_record(item)
            if normalized:
                result.append(make_station(
                    normalized["name"], normalized["country"], normalized["countryCode"],
                    normalized["language"], normalized["tags"],
                    [make_stream("iptv-org-streams", normalized["url"], normalized["codec"],
                                 normalized["bitrate"], priority, normalized["sourceStationId"])],
                    identity_evidence=[make_identity_evidence(
                        "iptv-org-streams", item, normalized["sourceStationId"], source_config["url"],
                        stream_url=normalized["url"], codec=normalized["codec"], bitrate=normalized["bitrate"],
                    )],
                    artwork_url=normalized["artworkUrl"], website_url=normalized["websiteUrl"],
                    description=normalized["description"], call_sign=normalized["callSign"],
                    city=normalized["city"], region=normalized["region"],
                ))
        return result

    async def load_somafm(session, source_config, priority):
        raw = await fetch_channels(session, source_config["url"])
        channels = as_records(raw, ("channels", "data", "results", "items"))
        result = []
        for channel in channels:
            playlist_payload = (
                channel.get("playlists") or channel.get("streams")
                or channel.get("urls") or channel.get("playlist") or []
            )
            if isinstance(playlist_payload, dict):
                playlists = [
                    {"format": key, "url": value}
                    for key, value in playlist_payload.items()
                    if isinstance(value, str)
                ] or as_records(playlist_payload)
            elif isinstance(playlist_payload, list) and (
                not playlist_payload or isinstance(playlist_payload[0], str)
            ):
                playlists = [{"url": item} for item in playlist_payload if isinstance(item, str)]
            else:
                playlists = as_records(playlist_payload)
            streams = [
                make_stream("somafm", get_value(item, "url", ""), get_value(item, "codec", ""),
                            get_value(item, "bitrate", 0), priority, get_value(channel, "id"))
                for item in playlists if get_value(item, "url")
            ]
            if streams:
                result.append(make_station(
                    as_text(channel.get("title") or channel.get("name") or ""),
                    tags=as_tags(channel.get("genre", "")),
                    streams=streams,
                ))
        return result

    async def load_repo_playlists(session, source_id, source_config, priority):
        playlist_refresh = {}
        try:
            raw = await fetch_repository_playlists(
                session,
                source_config["repoApiUrl"],
                source_config["rawBaseUrl"],
                report=playlist_refresh,
                category_from_path=source_config.get("categoryFromPath", False),
            )
        finally:
            source_config["_playlistRefresh"] = playlist_refresh
        result = []
        for item in raw:
            evidence_record = {
                **item, "id": item.get("station_id"),
                "original_title": item.get("name"),
                "original_url": item.get("stream_url"),
                "raw_metadata": item.get("attributes", {}),
            }
            evidence = make_identity_evidence(
                source_id, evidence_record, item.get("station_id"),
                item.get("playlist_url"), playlist_path=item.get("playlist_path"),
                entry_index=item.get("entry_index"), raw_extinf=item.get("raw_extinf"),
                stream_url=item.get("stream_url"),
            )
            result.append(make_station(
                item["name"], country=item.get("country", ""),
                country_code=item.get("country_code", ""),
                language=item.get("language", ""),
                tags=(item.get("genres") or []) + (
                    [item["playlist_category"]]
                    if source_id == "curated-radio" and item.get("playlist_category") else []
                ),
                streams=[make_stream(source_id, item["stream_url"], priority=priority,
                                     source_station_id=item.get("station_id"))],
                identity_evidence=[evidence],
                artwork_url=item.get("logo", "") or get_value(evidence_record, "artwork", ""),
                website_url=get_value(evidence_record, "website", ""),
                description=get_value(evidence_record, "description", ""),
                call_sign=get_value(evidence_record, "call_sign", ""),
                city=get_value(evidence_record, "city", ""),
                region=get_value(evidence_record, "region", ""),
            ))
        return result

    snapshot_store = snapshot_store or LocalFileSnapshotStore(state_dir)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=120)) as session:
        results = await asyncio.gather(
            load_source(session, "radio-browser", config["radio_browser"], load_radio_browser, state_dir, snapshot_store),
            load_source(session, "airwavedb", config["airwavedb"], load_airwavedb, state_dir, snapshot_store),
            load_source(session, "icecast", config["icecast"], load_icecast, state_dir, snapshot_store),
            load_source(session, "iptv-org-radio", config["iptv_org_radio"], lambda s, c, p: load_m3u(s, "iptv-org-radio", c["url"], p), state_dir, snapshot_store),
            load_source(session, "iptv-org-streams", config["iptv_org_streams"], load_iptv_streams, state_dir, snapshot_store),
            load_source(session, "pulham-hq", config["pulham_hq"], lambda s, c, p: load_m3u(s, "pulham-hq", c["url"], p), state_dir, snapshot_store),
            load_source(session, "iprd", config["iprd"], lambda s, c, p: load_repo_playlists(s, "iprd", c, p), state_dir, snapshot_store),
            load_source(session, "alon-drilich", config["alon_drilich"], lambda s, c, p: load_repo_playlists(s, "alon-drilich", c, p), state_dir, snapshot_store),
            load_source(session, "somafm", config["somafm"], load_somafm, state_dir, snapshot_store),
            load_source(session, "bbc-radio", config["bbc_radio"], lambda s, c, p: load_m3u(s, "bbc-radio", c["url"], p), state_dir, snapshot_store),
            load_source(session, "curated-radio", config["curated_radio"], lambda s, c, p: load_repo_playlists(s, "curated-radio", c, p), state_dir, snapshot_store),
        )

    stations_by_name = {}
    source_report = []
    refresh_report_path = Path(state_dir) / "diagnostics" / "source-report.json"

    for source_stations, report in results:
        source_report.append(_enrich_source_report(report, source_stations))
        for station in source_stations:
            if not station["name"] or not station["streams"] or not station["normalizedName"]:
                continue
            candidates = stations_by_name.setdefault(station["normalizedName"], [])
            match = find_station_match(candidates, station)
            if match is not None:
                merge_station(match, station)
            else:
                candidates.append(station)

    stations = [station for candidates in stations_by_name.values() for station in candidates]
    refresh_report = {
        "schemaVersion": 1,
        "catalogVersion": version,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "buildStatus": "identity-assignment-pending",
        "providerStationCount": sum(len(source_stations) for source_stations, _ in results),
        "candidateStationCount": len(stations),
        "candidateStreamCount": sum(len(station.get("streams", [])) for station in stations),
        "sources": source_report,
    }
    # Persist source and per-station provenance before canonical identity assignment.
    _atomic_write_json(refresh_report_path, refresh_report)
    try:
        assign_canonical_station_ids(
            stations, diagnostic_path=diagnostics_path, catalog_version=version
        )
    except Exception as error:
        refresh_report["buildStatus"] = "failed"
        refresh_report["failedStage"] = "canonical-identity-assignment"
        refresh_report["failedAt"] = datetime.now(timezone.utc).isoformat()
        refresh_report["error"] = {
            "type": type(error).__name__,
            "message": str(error),
        }
        _atomic_write_json(refresh_report_path, refresh_report)
        raise

    refresh_report["buildStatus"] = "identity-assignment-succeeded"
    refresh_report["identityAssignmentCompletedAt"] = datetime.now(timezone.utc).isoformat()
    _atomic_write_json(refresh_report_path, refresh_report)

    # Diagnostic provenance and reporting-only labels never enter the public station schema.
    for station in stations:
        station.pop("_identityEvidence", None)
        station.pop("_provenanceStatus", None)
        station.pop("_provenanceStatusBySource", None)

    enrichment_report = await asyncio.to_thread(
        apply_radio_browser_enrichment, stations,
        normalize_name=normalize_name, group_slug=group_slug,
    )
    if enrichment_report.get("status") != "disabled":
        refresh_report["enrichment"] = enrichment_report

    stations[:] = _strip_public_raw_record_fields(stations)

    def write_group(directory, groups):
        items = []
        for group_id, group_stations in sorted(groups.items()):
            group_id_slug = group_slug(group_id)
            path = directory / f"{group_id_slug}.json"
            path.write_text(json.dumps({"id": group_id_slug, "version": version, "stations": group_stations}, ensure_ascii=False), encoding="utf-8")
            item = {
                "id": group_id_slug,
                "name": group_id,
                "count": len(group_stations),
                "url": f"{directory.name}/{group_id_slug}.json",
            }

            # Country groups are the app's bounded browsing surface. Keep the
            # original full-group file for compatibility, while publishing
            # small immutable pages so clients never need to download the
            # entire global catalogue (or a very large country group).
            if directory.name == "countries":
                page_size = 100
                ordered_stations = sorted(
                    group_stations,
                    key=lambda station: (
                        str(station.get("name") or "").casefold(),
                        str(station.get("stationUuid") or ""),
                    ),
                )
                pages = []
                page_dir = directory / group_id_slug
                page_dir.mkdir(parents=True, exist_ok=True)
                for page_index, start in enumerate(range(0, len(ordered_stations), page_size)):
                    page_stations = ordered_stations[start:start + page_size]
                    page_name = f"page-{page_index:05d}.json"
                    page_path = page_dir / page_name
                    page_path.write_text(
                        json.dumps({
                            "id": group_id_slug,
                            "version": version,
                            "offset": start,
                            "total": len(ordered_stations),
                            "stations": page_stations,
                        }, ensure_ascii=False),
                        encoding="utf-8",
                    )
                    pages.append({
                        "index": page_index,
                        "count": len(page_stations),
                        "url": f"{directory.name}/{group_id_slug}/{page_name}",
                    })
                display_name = next(
                    (str(station.get("country") or "").strip()
                     for station in ordered_stations
                     if str(station.get("country") or "").strip()),
                    str(group_id),
                )
                item.update({
                    "label": display_name,
                    "pageSize": page_size,
                    "pageCount": len(pages),
                    "pages": pages,
                })

            items.append(item)
        return items

    genre_groups = {}
    country_groups = {}
    language_groups = {}

    for station in stations:
        station_genres = {str(tag).strip().casefold() or "uncategorized" for tag in station["tags"]}
        for tag in station_genres or {"uncategorized"}:
            genre_groups.setdefault(tag, []).append(station)
        country_groups.setdefault((station["countryCode"] or "unknown").lower(), []).append(station)
        language_groups.setdefault((station["language"] or "unknown").lower(), []).append(station)

    genres = write_group(version_dir / "genres", genre_groups)
    countries = write_group(version_dir / "countries", country_groups)
    languages = write_group(version_dir / "languages", language_groups)

    # Publish a bounded global page surface so clients can browse without
    # downloading the complete station index. The legacy stations.json remains
    # available for compatibility and offline export.
    station_page_size = 100
    ordered_stations = sorted(
        stations,
        key=lambda station: (
            str(station.get("name") or "").casefold(),
            str(station.get("stationUuid") or ""),
        ),
    )
    station_page_dir = version_dir / "station-pages"
    station_page_dir.mkdir(parents=True, exist_ok=True)
    station_pages = []
    for page_index, start in enumerate(range(0, len(ordered_stations), station_page_size)):
        page_stations = ordered_stations[start:start + station_page_size]
        page_name = f"page-{page_index:05d}.json"
        page_path = station_page_dir / page_name
        page_path.write_text(
            json.dumps({
                "id": "all",
                "version": version,
                "offset": start,
                "total": len(ordered_stations),
                "stations": page_stations,
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        station_pages.append({
            "index": page_index,
            "count": len(page_stations),
            "url": f"station-pages/{page_name}",
        })

    master = {
        "version": version,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "stationCount": len(stations),
        "streamCount": sum(len(station["streams"]) for station in stations),
        "stationPageSize": station_page_size,
        "stationPageCount": len(station_pages),
        "stationPages": station_pages,
        "groups": {
            "genres": {"url": "groups/genres.json", "items": genres},
            "countries": {"url": "groups/countries.json", "items": countries},
            "languages": {"url": "groups/languages.json", "items": languages},
        },
    }
    (version_dir / "stations.json").write_text(
        json.dumps({"version": version, "stations": stations}, ensure_ascii=False),
        encoding="utf-8",
    )
    master["stationsUrl"] = "stations.json"
    (version_dir / "master-index.json").write_text(json.dumps(master, ensure_ascii=False), encoding="utf-8")

    for group_type, items in (("genres", genres), ("countries", countries), ("languages", languages)):
        (version_dir / "groups" / f"{group_type}.json").write_text(
            json.dumps({"type": group_type, "version": version, "items": items}, ensure_ascii=False),
            encoding="utf-8",
        )

    refresh_report["buildStatus"] = "catalogue-built"
    refresh_report["catalogueBuiltAt"] = datetime.now(timezone.utc).isoformat()
    refresh_report["totalStations"] = len(stations)
    refresh_report["totalStreams"] = master["streamCount"]
    _atomic_write_json(refresh_report_path, refresh_report)

    public_source_report = [
        {key: value for key, value in item.items() if key != "stationProvenance"}
        for item in source_report
    ]
    report = {
        "version": version,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "totalStations": len(stations),
        "totalStreams": master["streamCount"],
        "sources": public_source_report,
    }
    (version_dir / "source-report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if not stations:
        raise RuntimeError("No valid stations were produced; refusing to update current catalog")

    current = OUTPUT / "current"
    current.mkdir(exist_ok=True)
    pointer_tmp = current / "master-index.json.tmp"
    pointer_tmp.write_text(
        json.dumps({"version": version, "masterIndex": f"v{version}/master-index.json"}, ensure_ascii=False),
        encoding="utf-8",
    )
    pointer_tmp.replace(current / "master-index.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Build the Radsync radio catalogue")
    parser.add_argument("--state-dir", type=Path, default=Path("state"))
    args = parser.parse_args()
    asyncio.run(main(state_dir=args.state_dir))
