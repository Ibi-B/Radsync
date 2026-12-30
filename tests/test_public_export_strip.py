import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path

import scripts.build_radio_catalog as build
from sources.external_state import _station_provenance_status

strip = build._strip_public_raw_record_fields


def record(source, extinf="#EXTINF:-1,Title", metadata=None):
    return {
        "source": source,
        "sourceUrl": "https://example.test/playlists/x.m3u",
        "playlistRepository": "example/playlists",
        "playlistPath": "stations/x.m3u",
        "entryIndex": 3,
        "rawName": "Title",
        "rawExtinf": extinf,
        "rawMetadata": metadata if metadata is not None else {"tvg-id": "x"},
        "originalTitle": "Title",
        "originalUrl": "https://radio.example/live",
        "streamUrl": "https://radio.example/live",
        "ingestedAt": "2026-12-30T00:00:00Z",
    }


def station(uuid, name, sources=("iprd",)):
    return {
        "stationUuid": uuid,
        "name": name,
        "countryCode": "SE",
        "tags": [],
        "streams": [
            {
                "source": sources[0],
                "url": "https://radio.example/live",
                "codec": "mp3",
                "bitrate": 128,
                "sourceRecords": [record(s) for s in sources],
            },
            {"source": sources[0], "url": "https://radio.example/alt", "sourceRecords": []},
        ],
    }


def run_strip(stations):
    with contextlib.redirect_stdout(io.StringIO()) as out:
        result = strip(stations)
    return result, out.getvalue()


class InMemoryStore:
    """Holds references like a naive in-memory SnapshotStore."""

    def __init__(self):
        self.saved = {}

    def save_snapshot(self, source_id, stations):
        self.saved[source_id] = stations

    def load_snapshot(self, source_id):
        return self.saved[source_id]


class PublicExportStripTests(unittest.TestCase):
    def test_no_raw_fields_in_serialized_output(self):
        stations = [station("u1", "A", ("iprd", "alon-drilich")), station("u2", "B")]
        result, _ = run_strip(stations)
        text = json.dumps(result)
        self.assertNotIn("rawExtinf", text)
        self.assertNotIn("rawMetadata", text)

    def test_other_fields_remain_intact(self):
        stations = [station("u1", "A", ("iprd", "alon-drilich"))]
        original = copy.deepcopy(stations)
        result, _ = run_strip(stations)
        for before, after in zip(original[0]["streams"][0]["sourceRecords"],
                                 result[0]["streams"][0]["sourceRecords"]):
            expected = {k: v for k, v in before.items() if k not in ("rawExtinf", "rawMetadata")}
            self.assertEqual(expected, after)
        self.assertEqual(2, len(result[0]["streams"][0]["sourceRecords"]))
        self.assertEqual(original[0]["streams"][1], result[0]["streams"][1])
        for key in ("stationUuid", "name", "countryCode", "tags"):
            self.assertEqual(original[0][key], result[0][key])
        self.assertEqual("mp3", result[0]["streams"][0]["codec"])
        self.assertEqual(128, result[0]["streams"][0]["bitrate"])

    def test_inputs_are_never_mutated_and_nothing_is_shared(self):
        stations = [station("u1", "A")]
        original = copy.deepcopy(stations)
        result, _ = run_strip(stations)
        self.assertEqual(original, stations)
        self.assertIsNot(result[0], stations[0])
        self.assertIsNot(result[0]["streams"][0], stations[0]["streams"][0])
        self.assertIsNot(
            result[0]["streams"][0]["sourceRecords"][0],
            stations[0]["streams"][0]["sourceRecords"][0],
        )
        result[0]["streams"][0]["sourceRecords"][0]["source"] = "changed"
        self.assertEqual("iprd", stations[0]["streams"][0]["sourceRecords"][0]["source"])

    def test_stream_order_and_station_order_unchanged(self):
        stations = [station("u2", "B"), station("u1", "A")]
        result, _ = run_strip(stations)
        self.assertEqual(["u2", "u1"], [s["stationUuid"] for s in result])
        self.assertEqual(
            [s["url"] for s in stations[0]["streams"]],
            [s["url"] for s in result[0]["streams"]],
        )

    def test_stations_without_streams_or_records_pass_through(self):
        stations = [{"stationUuid": "e", "name": "E", "streams": []}, {"stationUuid": "f", "name": "F"}]
        result, _ = run_strip(stations)
        self.assertEqual(stations, result)

    def test_non_dict_records_are_preserved(self):
        stations = [{"stationUuid": "g", "streams": [{"url": "u", "sourceRecords": ["odd"]}]}]
        result, _ = run_strip(stations)
        self.assertEqual(["odd"], result[0]["streams"][0]["sourceRecords"])

    def test_counts_line(self):
        stations = [station("u1", "A"), station("u2", "B")]
        stations[1]["streams"][0]["sourceRecords"][0].pop("rawMetadata")
        _, out = run_strip(stations)
        self.assertEqual(
            "public-export-strip: stations=2 streams=4 "
            "streams_with_rawExtinf=2 streams_with_rawMetadata=1\n",
            out,
        )

    def test_snapshot_store_retains_raw_fields_after_export_strip(self):
        stations = [station("u1", "A", ("iprd",)), station("u2", "B", ("alon-drilich",))]
        store = InMemoryStore()
        store.save_snapshot("iprd", stations)
        result, _ = run_strip(stations)
        restored = store.load_snapshot("iprd")
        for item in restored:
            for rec in item["streams"][0]["sourceRecords"]:
                self.assertTrue(rec["rawExtinf"])
                self.assertIn("rawMetadata", rec)
        self.assertNotIn("rawExtinf", json.dumps(result))

    def test_provenance_status_unchanged_after_strip(self):
        stations = [station("u1", "A", ("iprd",)), station("u2", "B", ("alon-drilich",))]

        def statuses(items):
            return [
                _station_provenance_status(copy.deepcopy(item), item["streams"][0]["source"])
                for item in items
            ]

        before = statuses(stations)
        result, _ = run_strip(stations)
        self.assertEqual(before, statuses(stations))
        self.assertNotEqual(before, statuses(result))

    def test_station_uuids_identical_with_and_without_strip(self):
        def build_inputs():
            return [
                build.make_station("Radio One", country_code="SE",
                                   streams=[build.make_stream("iprd", "https://radio.example/one")]),
                build.make_station("Radio Two", country_code="NO",
                                   streams=[build.make_stream("alon-drilich", "https://radio.example/two")]),
            ]

        def uuids(stations):
            with tempfile.TemporaryDirectory() as tmp:
                build.assign_canonical_station_ids(
                    stations, diagnostic_path=Path(tmp) / "diag.json", catalog_version="test"
                )
            return [s["stationUuid"] for s in stations]

        inputs = build_inputs()
        for st in inputs:
            for stream in st["streams"]:
                stream["sourceRecords"] = [record("iprd")]
        before = uuids(inputs)
        after, _ = run_strip(inputs)
        self.assertEqual(before, [s["stationUuid"] for s in after])
        self.assertTrue(all(s["stationUuid"] for s in after))


if __name__ == "__main__":
    unittest.main()
