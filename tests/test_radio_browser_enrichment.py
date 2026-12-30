import copy
import re
import unittest

from sources import radio_browser_enrichment as rbe


def normalize_name(value):
    return re.sub(r"\s+", " ", re.sub(r"[^\w]+", " ", str(value or "").casefold())).strip()


def group_slug(value):
    return re.sub(r"[^\w]+", "-", str(value or "").casefold()).strip("-") or "x"


def rb_row(uuid, name, link, **extra):
    row = {"stationuuid": uuid, "name": name, "url": link, "url_resolved": link, "lastcheckok": 1}
    row.update(extra)
    return row


def station(name, url, **extra):
    data = {
        "name": name, "country": "", "countryCode": "", "language": "", "region": "",
        "tags": [], "artworkUrl": "", "stationUuid": "uuid-" + name.replace(" ", "-"),
        "streams": [{"url": url, "source": "iprd", "codec": "", "bitrate": 0,
                     "sourceRecords": [{"rawExtinf": "x"}]}],
        "_identityEvidence": [{"source": "iprd"}],
    }
    data.update(extra)
    return data


def run(stations, rows, **kwargs):
    plans, stats = rbe.plan_enrichment(stations, rows, normalize_name=normalize_name, group_slug=group_slug, **kwargs)
    rbe.apply_plans(stations, plans)
    return stats


class UrlNormalizationTests(unittest.TestCase):
    def test_rules(self):
        cases = {
            "HTTP://Host.COM:80/Stream#frag": "http://host.com/Stream",
            "https://host.com:443/a?b=1&a=2": "https://host.com/a?b=1&a=2",
            "http://host.com:443/a": "http://host.com:443/a",
            "https://host.com:8443/a/": "https://host.com:8443/a/",
            "http://host.com": "http://host.com",
            "ftp://host.com/x": None,
            "": None,
            "http:///nohost": None,
        }
        for raw, expected in cases.items():
            self.assertEqual(rbe.normalize_stream_url(raw), expected, raw)

    def test_query_string_is_preserved_verbatim(self):
        self.assertEqual(rbe.normalize_stream_url("http://h.com/s?b=2&a=1"), "http://h.com/s?b=2&a=1")


class FlagAndFailClosedTests(unittest.TestCase):
    def kwargs(self, **extra):
        return dict(normalize_name=normalize_name, group_slug=group_slug, **extra)

    def test_default_off_never_fetches(self):
        def boom(*args, **kwargs):
            raise AssertionError("must not fetch when disabled")
        stations = [station("A", "http://a.com/s")]
        before = copy.deepcopy(stations)
        report = rbe.apply_radio_browser_enrichment(stations, env={}, fetch_json=boom, **self.kwargs())
        self.assertEqual(report, {"status": "disabled"})
        self.assertEqual(stations, before)

    def test_all_mirrors_failing_skips_without_touching_stations(self):
        def fail(url, timeout):
            raise OSError("down")
        stations = [station("A", "http://a.com/s")]
        before = copy.deepcopy(stations)
        report = rbe.apply_radio_browser_enrichment(
            stations, env={rbe.ENV_FLAG: "1"}, fetch_json=fail, **self.kwargs())
        self.assertEqual(report["status"], "skipped")
        self.assertEqual(stations, before)

    def test_mirror_order_floor_and_discovery(self):
        calls = []
        good = [rb_row(f"u{i}", f"N{i}", f"http://x{i}.com/s") for i in range(5)]

        def fetch(url, timeout):
            calls.append(url)
            if url == rbe.DISCOVERY_URL:
                return [{"name": "zz9.api.radio-browser.info"}, {"name": "at1.api.radio-browser.info"},
                        {"name": "evil.example.com"}, {"name": "de1.api.radio-browser.info"}]
            if "de1." in url:
                return good[:2]
            if "fi1." in url:
                raise OSError("down")
            if "at1." in url:
                return good
            raise AssertionError(url)

        rows, mirror, errors = rbe.fetch_radio_browser_rows(fetch, min_rows=5)
        self.assertEqual(mirror, "at1.api.radio-browser.info")
        self.assertEqual(len(rows), 5)
        self.assertTrue(calls[0].startswith("https://de1.api.radio-browser.info/"))
        self.assertTrue(calls[1].startswith("https://fi1.api.radio-browser.info/"))
        self.assertEqual(calls[2], rbe.DISCOVERY_URL)
        self.assertNotIn("evil.example.com", " ".join(calls))
        self.assertEqual(len(errors), 2)

    def test_applied_report(self):
        stations = [station("A", "http://a.com/s")]
        rows = [rb_row("u1", "A", "http://a.com/s", favicon="https://i.com/a.png")]
        report = rbe.apply_radio_browser_enrichment(
            stations, env={rbe.ENV_FLAG: "true"}, fetch_json=lambda url, timeout: rows,
            min_rows=1, **self.kwargs())
        self.assertEqual(report["status"], "applied")
        self.assertEqual(report["mirror"], "de1.api.radio-browser.info")
        self.assertEqual(stations[0]["artworkUrl"], "https://i.com/a.png")


class MatchingTests(unittest.TestCase):
    def test_tier1_beats_tier2_and_url_without_tier1_uses_tier2(self):
        stations = [station("A", "http://a.com/s"), station("B", "http://b.com/s")]
        rows = [
            rb_row("u1", "A", "http://a.com/s", favicon="https://i.com/1.png"),
            rb_row("u2", "Other", "http://a.com/s", favicon="https://i.com/2.png", url_resolved=""),
            rb_row("u3", "B", "http://b.com/s", url_resolved="http://elsewhere.com/x", favicon="https://i.com/3.png"),
        ]
        stats = run(stations, rows)
        self.assertEqual(stations[0]["artworkUrl"], "https://i.com/1.png")
        self.assertEqual(stations[1]["artworkUrl"], "https://i.com/3.png")
        self.assertEqual(stats["tier1_single"], 1)
        self.assertEqual(stats["tier2_single"], 1)

    def test_single_hit_accepted_even_when_names_differ(self):
        stations = [station("Alpha", "http://a.com/s")]
        run(stations, [rb_row("u1", "Completely Different", "http://a.com/s", favicon="https://i.com/1.png")])
        self.assertEqual(stations[0]["artworkUrl"], "https://i.com/1.png")

    def test_single_hit_name_mismatch_is_counted(self):
        stations = [station("Alpha", "http://a.com/s"), station("Beta", "http://b.com/s")]
        stats = run(stations, [rb_row("u1", "Other", "http://a.com/s"), rb_row("u2", "Beta", "http://b.com/s")])
        self.assertEqual(stats["tier1_single_name_mismatch"], 1)

    def test_duplicate_key_name_match_or_skip(self):
        stations = [station("Alpha", "http://a.com/s"), station("Gamma", "http://a.com/s")]
        rows = [
            rb_row("u1", "Alpha", "http://a.com/s", favicon="https://i.com/alpha.png"),
            rb_row("u2", "Beta", "http://a.com/s", favicon="https://i.com/beta.png"),
        ]
        stats = run(stations, rows)
        self.assertEqual(stations[0]["artworkUrl"], "https://i.com/alpha.png")
        self.assertEqual(stations[1]["artworkUrl"], "")
        self.assertEqual(stats["tier1_name_skip"], 1)
        self.assertEqual(stats["tier1_name_pick"], 1)

    def test_name_skip_does_not_fall_through_to_tier2(self):
        stations = [station("Gamma", "http://a.com/s")]
        rows = [
            rb_row("u1", "Alpha", "http://a.com/s"),
            rb_row("u2", "Beta", "http://a.com/s"),
            rb_row("u3", "Gamma", "http://z.com/s", url="http://a.com/s", favicon="https://i.com/g.png"),
        ]
        run(stations, rows)
        self.assertEqual(stations[0]["artworkUrl"], "")

    def test_duplicate_name_tiebreak_votes_clicks_uuid(self):
        stations = [station("Alpha", "http://a.com/s")]
        rows = [
            rb_row("u3", "Alpha", "http://a.com/s", votes=5, clickcount=1, favicon="https://i.com/u3.png"),
            rb_row("u1", "Alpha", "http://a.com/s", votes=5, clickcount=9, favicon="https://i.com/u1.png"),
            rb_row("u2", "Alpha", "http://a.com/s", votes=1, clickcount=99, favicon="https://i.com/u2.png"),
        ]
        run(stations, rows)
        self.assertEqual(stations[0]["artworkUrl"], "https://i.com/u1.png")

    def test_duplicate_stationuuid_rows_are_deduped(self):
        stations = [station("A", "http://a.com/s")]
        rows = [rb_row("u1", "A", "http://a.com/s", favicon="https://i.com/first.png"),
                rb_row("u1", "A", "http://a.com/s", favicon="https://i.com/second.png")]
        stats = run(stations, rows)
        self.assertEqual(stats["rb_duplicate_uuid_rows"], 1)
        self.assertEqual(stations[0]["artworkUrl"], "https://i.com/first.png")


class FillRuleTests(unittest.TestCase):
    def test_no_clobber(self):
        stations = [station("A", "http://a.com/s", artworkUrl="https://mine/a.png", country="Mine",
                            countryCode="MM", language="mine", region="Mine", tags=["mine"],
                            geo={"lat": 1.0, "lon": 2.0}, popularity={"votes": 1})]
        stations[0]["streams"][0].update(codec="aac", bitrate=64)
        before = copy.deepcopy(stations)
        run(stations, [rb_row("u1", "A", "http://a.com/s", favicon="https://i.com/a.png", country="Other",
                              countrycode="OT", language="other", state="Other", tags="rock", codec="MP3",
                              bitrate=128, geo_lat=10, geo_long=10, votes=9, clickcount=9)])
        self.assertEqual(stations, before)

    def test_one_sided_country_rules(self):
        row = rb_row("u1", "A", "http://a.com/s", country="United Kingdom", countrycode="GB")
        cases = [
            ({}, {"country": "United Kingdom", "countryCode": "GB"}),
            ({"country": "united kingdom"}, {"country": "united kingdom", "countryCode": "GB"}),
            ({"country": "France"}, {"country": "France", "countryCode": ""}),
            ({"countryCode": "gb"}, {"country": "United Kingdom", "countryCode": "gb"}),
            ({"countryCode": "FR"}, {"country": "", "countryCode": "FR"}),
        ]
        for given, expected in cases:
            stations = [station("A", "http://a.com/s", **given)]
            run(stations, [row])
            self.assertEqual({k: stations[0][k] for k in expected}, expected, given)

    def test_invalid_country_code_not_used(self):
        stations = [station("A", "http://a.com/s")]
        run(stations, [rb_row("u1", "A", "http://a.com/s", country="X", countrycode="XYZ")])
        self.assertEqual(stations[0]["countryCode"], "")

    def test_codec_and_bitrate_per_matched_stream_only(self):
        stations = [station("A", "http://a.com/s")]
        stations[0]["streams"].append({"url": "http://other.com/s", "source": "iprd", "codec": "", "bitrate": 0})
        run(stations, [rb_row("u1", "A", "http://a.com/s", codec="AAC+", bitrate=96)])
        self.assertEqual(stations[0]["streams"][0]["codec"], "aac+")
        self.assertEqual(stations[0]["streams"][0]["bitrate"], 96)
        self.assertEqual(stations[0]["streams"][1]["codec"], "")
        self.assertEqual(stations[0]["streams"][1]["bitrate"], 0)

    def test_codec_rejections_and_bitrate_must_be_positive_int(self):
        for codec in ("", "UNKNOWN", "unknown,h.264", "UNKNOWN,H.264", "  "):
            stations = [station("A", "http://a.com/s")]
            run(stations, [rb_row("u1", "A", "http://a.com/s", codec=codec, bitrate=0)])
            self.assertEqual(stations[0]["streams"][0]["codec"], "", codec)
            self.assertEqual(stations[0]["streams"][0]["bitrate"], 0)
        stations = [station("A", "http://a.com/s")]
        run(stations, [rb_row("u1", "A", "http://a.com/s", codec="AAC,H.264", bitrate="128")])
        self.assertEqual(stations[0]["streams"][0]["codec"], "aac,h.264")
        self.assertEqual(stations[0]["streams"][0]["bitrate"], 128)

    def test_codec_bitrate_skipped_when_lastcheck_not_ok(self):
        stations = [station("A", "http://a.com/s")]
        run(stations, [rb_row("u1", "A", "http://a.com/s", codec="MP3", bitrate=128, lastcheckok=0)])
        self.assertEqual(stations[0]["streams"][0]["codec"], "")

    def test_artwork_must_be_http_url(self):
        for bad in ("ftp://x/a.png", "not a url", "javascript:alert(1)", "http://" + "a" * 2100):
            stations = [station("A", "http://a.com/s")]
            run(stations, [rb_row("u1", "A", "http://a.com/s", favicon=bad)])
            self.assertEqual(stations[0]["artworkUrl"], "", bad)

    def test_region_is_plain_text(self):
        stations = [station("A", "http://a.com/s")]
        run(stations, [rb_row("u1", "A", "http://a.com/s", state="ftp://not-validated")])
        self.assertEqual(stations[0]["region"], "ftp://not-validated")

    def test_geo_and_popularity_rules(self):
        cases = [
            (dict(geo_lat=0, geo_long=0), None), (dict(geo_lat=91, geo_long=0), None),
            (dict(geo_lat=0, geo_long=181), None), (dict(geo_lat="x", geo_long=1), None),
            (dict(geo_lat=51.123456, geo_long=-0.987654), {"lat": 51.1235, "lon": -0.9877}),
        ]
        for geo, expected in cases:
            stations = [station("A", "http://a.com/s")]
            run(stations, [rb_row("u1", "A", "http://a.com/s", **geo)])
            self.assertEqual(stations[0].get("geo"), expected, geo)
        stations = [station("A", "http://a.com/s")]
        run(stations, [rb_row("u1", "A", "http://a.com/s", votes=0, clickcount=None)])
        self.assertNotIn("popularity", stations[0])
        stations = [station("A", "http://a.com/s")]
        run(stations, [rb_row("u1", "A", "http://a.com/s", votes=None, clickcount=7)])
        self.assertEqual(stations[0]["popularity"], {"clicks": 7})

    def test_language_first_clean_token_in_existing_keys(self):
        stations = [station("A", "http://a.com/s"), station("B", "http://b.com/s", language="English"),
                    station("C", "http://c.com/s"), station("D", "http://d.com/s")]
        rows = [rb_row("u1", "A", "http://a.com/s", language=" English ,spanish"),
                rb_row("u2", "C", "http://c.com/s", language="klingon"),
                rb_row("u3", "D", "http://d.com/s", language="unknown")]
        run(stations, rows)
        self.assertEqual(stations[0]["language"], "english")
        self.assertEqual(stations[2]["language"], "")
        self.assertEqual(stations[3]["language"], "")


class TagTests(unittest.TestCase):
    def catalogue(self):
        stations = []
        for i in range(10):
            stations.append(station(f"S{i}", f"http://s{i}.com/s", tags=["rock", "pop"]))
        for i in range(10, 12):
            stations.append(station(f"S{i}", f"http://s{i}.com/s", tags=["rare"]))
        for i in range(12, 22):
            stations.append(station(f"S{i}", f"http://s{i}.com/s", tags=["uncategorized"]))
        for i in range(22, 32):
            stations.append(station(f"S{i}", f"http://s{i}.com/s", tags=["R&B", "R B"]))
        return stations

    def test_allowlist_min_count_uncategorized_and_slug_collisions(self):
        stations = self.catalogue() + [station("T", "http://t.com/s")]
        rows = [rb_row("t1", "T", "http://t.com/s",
                       tags="rock,rare,uncategorized,r&b,newtag,POP,rock")]
        run(stations, rows)
        self.assertEqual(stations[-1]["tags"], ["rock", "pop"])

    def test_cap_of_five_and_never_truncates_existing(self):
        stations = self.catalogue() + [
            station("T", "http://t.com/s", tags=["x1", "x2", "x3"]),
            station("U", "http://u.com/s", tags=["y1", "y2", "y3", "y4", "y5", "y6", "y7"]),
        ]
        rows = [rb_row("t1", "T", "http://t.com/s", tags="rock,pop"),
                rb_row("u1", "U", "http://u.com/s", tags="rock,pop")]
        run(stations, rows)
        self.assertEqual(stations[-2]["tags"], ["x1", "x2", "x3", "rock", "pop"])
        self.assertEqual(stations[-1]["tags"], ["y1", "y2", "y3", "y4", "y5", "y6", "y7"])
        extra = self.catalogue() + [station("V", "http://v.com/s", tags=["x1", "x2", "x3", "x4"])]
        run(extra, [rb_row("v1", "V", "http://v.com/s", tags="rock,pop")])
        self.assertEqual(extra[-1]["tags"], ["x1", "x2", "x3", "x4", "rock"])

    def test_existing_tags_are_not_duplicated_case_insensitively(self):
        stations = self.catalogue() + [station("T", "http://t.com/s", tags=["ROCK"])]
        run(stations, [rb_row("t1", "T", "http://t.com/s", tags="rock,pop")])
        self.assertEqual(stations[-1]["tags"], ["ROCK", "pop"])


class MultiStreamTests(unittest.TestCase):
    def test_first_non_empty_in_tier_stream_votes_order(self):
        stations = [station("A", "http://a.com/1")]
        stations[0]["streams"].append({"url": "http://a.com/2", "source": "airwavedb", "codec": "", "bitrate": 0})
        rows = [
            rb_row("u1", "A", "http://a.com/1", favicon="", votes=1),
            rb_row("u2", "A", "http://a.com/2", favicon="https://i.com/2.png", votes=50, country="France",
                   countrycode="FR"),
        ]
        run(stations, rows)
        self.assertEqual(stations[0]["artworkUrl"], "https://i.com/2.png")
        self.assertEqual(stations[0]["popularity"], {"votes": 1})
        self.assertEqual(stations[0]["countryCode"], "FR")

    def test_tier1_record_outranks_earlier_stream_tier2_record(self):
        stations = [station("A", "http://a.com/1")]
        stations[0]["streams"].append({"url": "http://a.com/2", "source": "airwavedb", "codec": "", "bitrate": 0})
        rows = [
            rb_row("u1", "A", "http://a.com/1", url_resolved="", favicon="https://i.com/tier2.png"),
            rb_row("u2", "A", "http://a.com/2", favicon="https://i.com/tier1.png"),
        ]
        run(stations, rows)
        self.assertEqual(stations[0]["artworkUrl"], "https://i.com/tier1.png")


class InvariantTests(unittest.TestCase):
    def test_identity_provenance_and_inputs_untouched_and_copy_on_write(self):
        stations = [station("A", "http://a.com/s")]
        original_stream = stations[0]["streams"][0]
        original_tags = stations[0]["tags"]
        rows = [rb_row("u1", "A", "http://a.com/s", favicon="https://i.com/a.png", codec="MP3", bitrate=128,
                       geo_lat=1, geo_long=2, votes=3)]
        rows_before = copy.deepcopy(rows)
        protected = {k: copy.deepcopy(stations[0][k]) for k in ("name", "stationUuid", "_identityEvidence")}
        source_records = copy.deepcopy(original_stream["sourceRecords"])
        run(stations, rows)
        for key, value in protected.items():
            self.assertEqual(stations[0][key], value)
        self.assertEqual(stations[0]["streams"][0]["sourceRecords"], source_records)
        self.assertEqual(original_stream["codec"], "")
        self.assertEqual(original_stream["bitrate"], 0)
        self.assertEqual(original_tags, [])
        self.assertEqual(rows, rows_before)

    def test_idempotent(self):
        stations = TagTests().catalogue() + [station("T", "http://t.com/s")]
        rows = [rb_row("t1", "T", "http://t.com/s", favicon="https://i.com/t.png", country="France",
                       countrycode="FR", language="english", state="Paris", tags="rock,pop", codec="MP3",
                       bitrate=128, geo_lat=1, geo_long=2, votes=3, clickcount=4)]
        run(stations, rows)
        once = copy.deepcopy(stations)
        stats = run(stations, rows)
        self.assertEqual(stations, once)
        self.assertEqual(stats["stations_with_fill"], 0)


class UuidDriftTests(unittest.TestCase):
    """Uses the real build functions; skipped where their dependencies are not installed."""

    def test_enrichment_never_changes_station_uuids(self):
        try:
            from scripts import build_radio_catalog as build
        except ImportError as error:
            self.skipTest(f"build script not importable: {error}")

        def make(name, url, source, extra):
            record = {"name": name, "url": url, "country": "", "countrycode": "", "tags": ""}
            return build.make_station(
                name, "", "", "", [],
                [build.make_stream(source, url, "", 0, 50, f"{source}-{name}")],
                identity_evidence=[build.make_identity_evidence(
                    source, record, f"{source}-{name}", "https://example.test/", stream_url=url,
                    codec="", bitrate=0)],
            )

        def build_all():
            return [make("Alpha FM", "http://a.example/s", "radio-browser", {}),
                    make("Alpha FM", "http://b.example/s", "icecast", {}),
                    make("Solo Radio", "http://c.example/s", "icecast", {})]

        enriched = build_all()
        untouched = build_all()
        build.assign_canonical_station_ids(enriched)
        build.assign_canonical_station_ids(untouched)
        before = [s["stationUuid"] for s in enriched]
        rows = [rb_row("u1", "Alpha FM", "http://a.example/s", country="France", countrycode="FR",
                       language="english", tags="rock", favicon="https://i.com/a.png", codec="MP3", bitrate=128)]
        stats = run(enriched, rows)
        self.assertGreaterEqual(stats["stations_with_fill"], 1)
        self.assertEqual([s["stationUuid"] for s in enriched], before)
        self.assertEqual(before, [s["stationUuid"] for s in untouched])
        again = build_all()
        build.assign_canonical_station_ids(again)
        self.assertEqual([s["stationUuid"] for s in again], before)


if __name__ == "__main__":
    unittest.main()
