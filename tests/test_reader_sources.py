import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from enrich import MATCH_VERSION, link_catalogs, malsync_candidates, mapping_path
from reader_sources import advance_time, catalog_sitemap, catalog_weeb, page_manifest, provider_ids
from scrape import read_json, write_json


class ReaderSourceTests(unittest.TestCase):
    def test_manganato_catalog_only_indexes_sitemaps(self):
        host = "https://www.manganato.gg"
        first, second = host + "/sitemap-comic-1.xml", host + "/sitemap-comic-2.xml"

        class Api:
            def request(self, url, **kwargs):
                locations = {
                    host + "/sitemap.xml": [first, second],
                    first: [host + "/manga/a", host + "/manga/b"],
                    second: [host + "/manga/b", host + "/manga/c"],
                }[url]
                return "<urlset>" + "".join(f"<url><loc>{item}</loc></url>" for item in locations) + "</urlset>"

        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            catalog_sitemap(Api(), "manganato", data, float("inf"), 1)
            state = read_json(data / "manganato/catalog.json", {})
            self.assertFalse(state["complete"])
            self.assertEqual(state["shard"], 1)
            catalog_sitemap(Api(), "manganato", data, float("inf"), 1)
            state = read_json(data / "manganato/catalog.json", {})
            self.assertTrue(state["complete"])
            self.assertEqual(set(state["titles"]), {"a", "b", "c"})
            self.assertFalse((data / "manganato/titles").exists())

    def test_weebcentral_sitemap_and_search_are_resumable(self):
        first, second = "A" * 26, "B" * 26
        host = "https://weebcentral.com"

        class Api:
            def request(self, url, **kwargs):
                if url.endswith("/sitemap.xml"):
                    return f"<urlset><url><loc>{host}/series/{first}/First</loc></url></urlset>"
                params = kwargs["params"]
                self.assert_sort(params)
                if params["offset"] == 0:
                    return (f'<article><a class="line-clamp-1" href="/series/{first}/First">First</a></article>'
                            f'<article><a class="line-clamp-1" href="/series/{second}/Second">Second</a></article>')
                return "<div>No results found</div>"

            @staticmethod
            def assert_sort(params):
                assert params["sort"] == "Alphabet" and params["order"] == "Ascending"

        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            catalog_weeb(Api(), data, float("inf"), 1)
            state = read_json(data / "weebcentral/catalog.json", {})
            self.assertEqual(state["sitemap_total"], 1)
            self.assertFalse(state["complete"])
            catalog_weeb(Api(), data, float("inf"), 1)
            state = read_json(data / "weebcentral/catalog.json", {})
            self.assertEqual(state["offset"], 32)
            self.assertEqual(len(state["titles"]), 2)
            catalog_weeb(Api(), data, float("inf"), 1)
            state = read_json(data / "weebcentral/catalog.json", {})
            self.assertTrue(state["complete"])
            self.assertEqual(state["search_unique"], 2)
            self.assertFalse((data / "weebcentral/titles").exists())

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
            for source, identifier in (("mangaball", "a"), ("manganato", "b"), ("mangadex", "c")):
                write_json(mapping_path(data, source, identifier), {
                    "match_version": MATCH_VERSION, "title": {"id": identifier, "names": ["Example"]},
                    "providers": {"anilist": {"status": "linked", "id": "123"}},
                })
            link_catalogs(data)
            self.assertEqual(read_json(data / "metadata/crosslinks.json", {}),
                             {"anilist:123": {"mangaball": ["a"], "manganato": ["b"], "mangadex": ["c"]}})
