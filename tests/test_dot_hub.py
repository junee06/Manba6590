import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from reader_sources import catalog_dot_hub, chapter_page, dot_record, hub_record, page_manifest
from scrape import read_json


class DotHubTests(unittest.TestCase):
    def test_dot_catalog_resume_and_provider_ids(self):
        class Api:
            def request(self, url, *, params=None, **kwargs):
                second = params.get("cursor") == "next"
                return {"manga_list": [{"id": 2 if second else 1, "title": "Title"}],
                        "pagination": {"total_results": 2, "next_cursor": None if second else "next"}}

        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            catalog_dot_hub(Api(), "mangadot", data, float("inf"), 1, False)
            catalog = data / "mangadot/catalog.json"
            self.assertEqual(read_json(catalog, {})["cursor"]["token"], "next")
            catalog_dot_hub(Api(), "mangadot", data, float("inf"), 1, False)
            state = read_json(catalog, {})
            self.assertEqual(set(state["titles"]), {"1", "2"})
            self.assertTrue(state["complete"])
        row = dot_record({"id": 504, "title": "Title", "country_of_origin": "JP", "authors": '["Pt"]',
                          "anilist_id": 192691, "mangaupdates_id": "wsleb3w", "mangabaka_id": 111565})
        self.assertEqual(row["author"], ["Pt"])
        self.assertEqual(row["providerIds"], {"anilist": "192691", "mangabaka": "111565", "mangaupdates": "71386027196"})

    def test_dot_chapter_source_and_relative_image_url(self):
        class Api:
            def request(self, url, **kwargs):
                if url.endswith("/chapters/list"):
                    return [{"id": 42, "source": "user", "chapter_number": 1}]
                self.referer = kwargs["referer"]
                return {"chapter": {"id": 42, "manga_id": 504}, "images": [{"url": "/chapters/page.webp", "w": 100}]}

        api = Api()
        rows, cursor, _ = chapter_page(api, "mangadot", {"id": "504"}, {})
        self.assertIsNone(cursor)
        self.assertEqual(rows[0]["id"], "user--42")
        reader = page_manifest(api, "mangadot", rows[0])
        self.assertEqual(reader["pages"], ["https://mangadot.net/chapters/page.webp"])
        self.assertEqual(api.referer, rows[0]["url"])

    def test_hub_reader_uses_verified_public_cdn_prefix(self):
        title = hub_record({"id": 10, "slug": "example", "title": "Title", "chapters": [
            {"id": 20, "number": 1, "slug": "chapter-1"}]})

        class Api:
            def request(self, url, **kwargs):
                if url.endswith("/graphql"):
                    return {"data": {"chapter": {"id": 20, "mangaID": 10, "pages": '{"p":"example/1/","i":["1.png","2.png"]}'}}}
                return '<img src="https://example.com/example/1/1.png">'

        chapter = title["chapters"][0]
        reader = page_manifest(Api(), "mangahub", chapter)
        self.assertEqual(reader["pages"], ["https://example.com/example/1/1.png", "https://example.com/example/1/2.png"])
