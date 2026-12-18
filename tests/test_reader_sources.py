import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from enrich import MATCH_VERSION, link_catalogs, malsync_candidates, mapping_path
from reader_sources import advance_time, page_manifest, provider_ids
from scrape import read_json, write_json


class ReaderSourceTests(unittest.TestCase):
    def test_mangadex_window_overlaps_boundary(self):
        rows = [{"attributes": {"createdAt": "2020-03-01T00:00:00+00:00"}}]
        cursor = advance_time({"offset": 9400}, rows, 100, 30000)
        self.assertEqual(cursor, {"offset": 0, "since": "2020-02-29T23:59:59"})
        with self.assertRaises(RuntimeError):
            advance_time({"offset": 9400, "since": cursor["since"]}, rows, 100, 30000)

    def test_mangadex_resolver_is_not_a_permanent_image_url(self):
        manifest = page_manifest(None, "mangadex", {"id": "chapter"})
        self.assertEqual(manifest["status"], "on_demand")
        self.assertEqual(manifest["pages"], [])
        self.assertTrue(manifest["resolver"].endswith("/at-home/server/chapter"))

    def test_malsync_multiple_editions_remain_candidates(self):
        candidates = malsync_candidates({"Sites": {"Mangadex": {
            "first": {"url": "https://mangadex.org/title/first"},
            "second": {"url": "https://mangadex.org/title/second"},
        }}})
        self.assertEqual({item["id"] for item in candidates["mangadex"]}, {"first", "second"})
        self.assertEqual(provider_ids({"al": "1", "mu": "33", "mal": "13"}),
                         {"anilist": "1", "myanimelist": "13"})

    def test_crosslinks_across_three_catalogs(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            for source, identifier in (("mangaball", "a"), ("comick", "b"), ("mangadex", "c")):
                write_json(mapping_path(data, source, identifier), {
                    "match_version": MATCH_VERSION, "title": {"id": identifier, "names": ["Example"]},
                    "providers": {"anilist": {"status": "linked", "id": "123"}},
                })
            link_catalogs(data)
            self.assertEqual(read_json(data / "metadata/crosslinks.json", {}),
                             {"anilist:123": {"mangaball": ["a"], "comick": ["b"], "mangadex": ["c"]}})
