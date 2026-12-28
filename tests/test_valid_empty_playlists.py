import tempfile
import unittest

import aiohttp

from scripts.build_radio_catalog import load_source
from sources.github_playlists import (
    VALID_EMPTY_PLAYLIST_ALLOWLIST,
    _is_header_only_m3u,
    fetch_repository_playlists,
)
from sources.state import save_snapshot


API_URL = "https://api.github.example/tree"
IPRD_RAW = "https://raw.githubusercontent.com/iprd-org/IPRD/main/"
OTHER_RAW = "https://raw.githubusercontent.com/other-org/other-repo/main/"
ALLOWED = ("streams/aq/aq.m3u", "streams/io/io.m3u", "streams/kp/kp.m3u")
HEADER = "#EXTM3U\n"


def real_files(count):
    return {
        f"streams/r{index}/r{index}.m3u": (
            f"#EXTM3U\n#EXTINF:-1,Fresh {index}\nhttps://fresh.example/{index}\n"
        )
        for index in range(count)
    }


class FakeResponse:
    def __init__(self, payload=None, body=""):
        self.payload = payload
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def raise_for_status(self):
        return None

    async def json(self, content_type=None):
        return self.payload

    async def text(self):
        return self.body


class FakeSession:
    def __init__(self, files, raw_base, failing=()):
        self.files = files
        self.raw_base = raw_base.rstrip("/") + "/"
        self.failing = set(failing)

    def get(self, url, headers=None):
        if url == API_URL:
            return FakeResponse(payload={
                "tree": [{"path": path, "type": "blob"} for path in self.files]
            })
        path = url[len(self.raw_base):]
        if path in self.failing:
            raise aiohttp.ClientError("fixture retrieval failure")
        return FakeResponse(body=self.files[path])


async def fetch(files, raw_base=IPRD_RAW, failing=()):
    report = {}
    records = await fetch_repository_playlists(
        FakeSession(files, raw_base, failing), API_URL, raw_base, report=report,
    )
    return records, report


class HeaderOnlyCheckTests(unittest.TestCase):
    def test_accepts_only_the_bare_header(self):
        for body in ("#EXTM3U", "#EXTM3U\n", "#EXTM3U\r\n", "\ufeff#EXTM3U\n", "#EXTM3U\n\n  \n"):
            self.assertTrue(_is_header_only_m3u(body), repr(body))

    def test_rejects_anything_else(self):
        for body in (
            "",
            "\n",
            "# comment\n",
            "#EXTM3U\n# comment\n",
            "#EXTM3U\n#EXTINF:-1,Name\n",
            "#EXTM3U\nhttps://example.test/live\n",
            "#EXTM3U\n#EXTINF:-1,Name\nhttps://example.test/live\n",
            "#EXTM3U x-tvg-url=\"https://example.test/guide.xml\"\n",
            "#extm3u\n",
            "https://example.test/live\n",
        ):
            self.assertFalse(_is_header_only_m3u(body), repr(body))

    def test_allowlist_is_exactly_the_three_reviewed_iprd_paths(self):
        self.assertEqual({"iprd-org/IPRD": frozenset(ALLOWED)}, VALID_EMPTY_PLAYLIST_ALLOWLIST)


class ValidEmptyClassificationTests(unittest.IsolatedAsyncioTestCase):
    async def test_allowlisted_header_only_files_are_valid_empty_and_not_skipped(self):
        files = {**real_files(9), **{path: HEADER for path in ALLOWED}}
        records, report = await fetch(files)

        self.assertEqual(9, len(records))
        self.assertEqual(3, report["validEmpty"])
        self.assertEqual(set(ALLOWED), {item["path"] for item in report["validEmptyPlaylists"]})
        self.assertEqual({"valid-empty"}, {item["classification"] for item in report["validEmptyPlaylists"]})
        self.assertEqual([], report["skippedPlaylists"])
        self.assertEqual(0, report["skipped"])
        self.assertEqual(0, report["parsedWithoutUsableRecords"])
        self.assertEqual(0, report["unparseable"])
        self.assertEqual([], report["failedPlaylists"])

    async def test_header_only_file_outside_the_allowlist_is_still_skipped(self):
        files = {**real_files(9), "streams/xx/xx.m3u": HEADER}
        _, report = await fetch(files)

        self.assertEqual(0, report["validEmpty"])
        self.assertEqual(["streams/xx/xx.m3u"], [item["path"] for item in report["skippedPlaylists"]])
        self.assertEqual("no-usable-records", report["skippedPlaylists"][0]["classification"])

    async def test_allowlisted_path_in_another_repository_is_not_exempt(self):
        files = {**real_files(9), ALLOWED[0]: HEADER}
        _, report = await fetch(files, raw_base=OTHER_RAW)

        self.assertEqual(0, report["validEmpty"])
        self.assertEqual("no-usable-records", report["skippedPlaylists"][0]["classification"])

    async def test_allowlisted_path_with_a_comment_is_not_exempt(self):
        files = {**real_files(9), ALLOWED[0]: "#EXTM3U\n# note\n"}
        _, report = await fetch(files)

        self.assertEqual(0, report["validEmpty"])
        self.assertEqual([ALLOWED[0]], [item["path"] for item in report["skippedPlaylists"]])

    async def test_allowlisted_path_with_real_content_is_parsed_normally(self):
        files = {**real_files(9), ALLOWED[0]: "#EXTM3U\n#EXTINF:-1,Now Populated\nhttps://populated.example/live\n"}
        records, report = await fetch(files)

        self.assertEqual(0, report["validEmpty"])
        self.assertEqual(10, len(records))
        self.assertIn("Now Populated", {record["name"] for record in records})

    async def test_allowlisted_path_with_malformed_entry_is_not_exempt(self):
        files = {**real_files(9), ALLOWED[0]: "#EXTM3U\n#EXTINF:-1,Name With No Stream\n"}
        _, report = await fetch(files)

        self.assertEqual(0, report["validEmpty"])
        self.assertEqual([ALLOWED[0]], [item["path"] for item in report["skippedPlaylists"]])

    async def test_retrieval_failure_of_an_allowlisted_path_stays_a_failure(self):
        files = {**real_files(9), ALLOWED[0]: HEADER}
        _, report = await fetch(files, failing={ALLOWED[0]})

        self.assertEqual(0, report["validEmpty"])
        self.assertEqual([ALLOWED[0]], [item["path"] for item in report["failedPlaylists"]])
        self.assertEqual(1, report["retrievalFailed"])


def make_loader(files, raw_base=IPRD_RAW):
    async def loader(session, config, priority):
        report = {}
        records = await fetch_repository_playlists(
            FakeSession(files, raw_base), API_URL, raw_base, report=report,
        )
        config["_playlistRefresh"] = report
        return [
            {"name": record["name"], "streams": [{"source": "iprd", "url": record["stream_url"]}]}
            for record in records
        ]
    return loader


LEGACY_STATION = {
    "name": "Legacy Station",
    "streams": [{"source": "iprd", "url": "https://legacy.example/live"}],
}


class LoadSourceValidEmptyTests(unittest.IsolatedAsyncioTestCase):
    async def test_allowlisted_empty_files_do_not_force_last_good_retention(self):
        files = {**real_files(9), **{path: HEADER for path in ALLOWED}}
        with tempfile.TemporaryDirectory() as directory:
            save_snapshot(directory, "iprd", [LEGACY_STATION])
            stations, report = await load_source(
                None, "iprd", {"enabled": True, "priority": 80}, make_loader(files), directory,
            )

        self.assertEqual("ok", report["status"])
        self.assertEqual("refreshed", report["snapshot"])
        self.assertEqual({f"Fresh {index}" for index in range(9)}, {station["name"] for station in stations})
        self.assertEqual(3, report["playlistRefresh"]["validEmpty"])

    async def test_header_only_file_outside_the_allowlist_still_restores_last_good(self):
        files = {**real_files(9), "streams/xx/xx.m3u": HEADER}
        with tempfile.TemporaryDirectory() as directory:
            save_snapshot(directory, "iprd", [LEGACY_STATION])
            stations, report = await load_source(
                None, "iprd", {"enabled": True, "priority": 80}, make_loader(files), directory,
            )

        self.assertEqual("stale", report["status"])
        self.assertIn("streams/xx/xx.m3u", report["error"])
        self.assertEqual(["Legacy Station"], [station["name"] for station in stations])


if __name__ == "__main__":
    unittest.main()
