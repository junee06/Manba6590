import sys
import tempfile
import unittest
from email.message import Message
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from reader_sources import catalog_details, catalog_dot_hub, chapter_page, dot_record, hub_record, page_manifest, reconcile_catalog, title_file
from providers import Api
from scrape import read_json, write_json


class DotHubTests(unittest.TestCase):
    def test_hub_reconcile_looks_up_only_missing_ids_and_resumes(self):
        class Api:
            def request(self, url, *, payload, **kwargs):
                if "userManga" in payload["query"]:
                    self.assert_missing = payload["query"]
                    return {"data": {"userManga": [{"id": 2, "slug": "two", "title": "Two"}]}}
                if "licensedManga" in payload["query"]:
                    return {"data": {"licensedManga": [{"id": 4}]}}
                return {"data": {"search": {"rows": [{"id": 5, "slug": "five", "title": "Five"}], "count": 4}}}

        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            path = data / "mangahub/catalog.json"
            write_json(path, {"titles": {str(i): f"https://mangahub.io/manga/{i}" for i in (1, 3, 5)},
                              "complete": True, "reported_total": 4})
            current = {"id": "5", "title": "Already detailed", "detailGeneration": 0}
            write_json(title_file(data, "mangahub", "5"), current)
            api = Api()
            reconcile_catalog(api, "mangahub", data, float("inf"), 1)
            self.assertIn('ids:"2,4"', api.assert_missing)
            self.assertEqual(read_json(data / "mangahub/reconcile.json", {})["cursor"]["last_id"], 4)
            reconcile_catalog(api, "mangahub", data, float("inf"), 1)
            self.assertTrue(read_json(data / "mangahub/reconcile.json", {})["complete"])
            self.assertEqual(read_json(data / "mangahub/reconcile.json", {})["unresolved"], ["4"])
            self.assertEqual(read_json(path, {})["coverage_gap"], 0)
            self.assertEqual(read_json(title_file(data, "mangahub", "5"), {}), current)

    def test_dot_reconcile_uses_reverse_cursor(self):
        class Api:
            def request(self, url, *, params, **kwargs):
                self.order = params["sortOrder"]
                return {"manga_list": [{"id": 1, "title": "Existing"}, {"id": 2, "title": "Missing"}],
                        "pagination": {"total_results": 2, "next_cursor": None}}

        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            path = data / "mangadot/catalog.json"
            write_json(path, {"titles": {"1": "https://mangadot.net/manga/1"}, "complete": True, "reported_total": 2})
            api = Api()
            reconcile_catalog(api, "mangadot", data, float("inf"), 1)
            self.assertEqual(api.order, "asc")
            self.assertTrue(read_json(data / "mangadot/reconcile.json", {})["complete"])
            self.assertEqual(set(read_json(path, {})["titles"]), {"1", "2"})

    def test_manganato_placeholder_does_not_stop_title_details(self):
        class Api:
            def request(self, url, **kwargs):
                identifier = url.rsplit("/", 1)[-1]
                name = "" if identifier == "empty" else "Valid title"
                return f'<h1>{name}</h1><div id="chapter-list-container" data-comic-slug="{identifier}"></div>'

        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            path = data / "manganato/catalog.json"
            write_json(path, {"titles": {i: f"https://www.manganato.gg/manga/{i}" for i in ("home-sections", "empty", "valid")}, "complete": True})
            catalog_details(Api(), "manganato", data, float("inf"), 0, None)
            self.assertIn("home-sections", read_json(path, {})["excluded"])
            self.assertEqual(read_json(title_file(data, "manganato", "empty"), {})["availability"], "retry")
            self.assertEqual(read_json(title_file(data, "manganato", "valid"), {})["title"], "Valid title")

    def test_manganato_confirms_an_isolated_forbidden_title_before_deferring(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            identifiers = ("blocked", "next", "later")
            urls = {identifier: f"https://www.manganato.gg/manga/{identifier}" for identifier in identifiers}
            write_json(data / "manganato/catalog.json", {"titles": urls, "complete": True})

            def fetch(request, before_attempt, on_retry):
                before_attempt()
                identifier = request.full_url.rsplit("/", 1)[-1]
                if identifier == "blocked":
                    raise HTTPError(request.full_url, 403, "Forbidden", {}, None)
                html = f'<h1>{identifier}</h1><div id="chapter-list-container" data-comic-slug="{identifier}"></div>'
                return html.encode(), Message(), request.full_url

            with patch("providers.download", side_effect=fetch) as download:
                catalog_details(Api(request_interval=0.001), "manganato", data, float("inf"), 0, None, workers=3)
            blocked = read_json(title_file(data, "manganato", "blocked"), {})
            self.assertEqual(blocked["availability"], "retry")
            self.assertEqual(blocked["detailAttempts"], 1)
            self.assertEqual(download.call_count, 3)
            self.assertEqual(read_json(title_file(data, "manganato", "later"), {})["title"], "later")
            for attempts in (2, 3):
                with patch("providers.download", side_effect=fetch) as download:
                    catalog_details(Api(request_interval=0.001), "manganato", data, float("inf"), 0, None)
                blocked = read_json(title_file(data, "manganato", "blocked"), {})
                self.assertEqual(blocked["detailAttempts"], attempts)
                self.assertEqual(download.call_count, 2)
            self.assertEqual(blocked["availability"], "unresolved")

    def test_manganato_stops_when_access_check_is_also_forbidden_or_rate_limited(self):
        for code in (403, 429):
            with self.subTest(code=code), tempfile.TemporaryDirectory() as directory:
                data = Path(directory)
                urls = {identifier: f"https://www.manganato.gg/manga/{identifier}" for identifier in ("blocked", "next", "later")}
                write_json(data / "manganato/catalog.json", {"titles": urls, "complete": True})
                errors = [HTTPError(urls["blocked"], 403, "Forbidden", {}, None),
                          HTTPError(urls["next"], code, "Unavailable", {}, None)]
                with patch("providers.download", side_effect=errors) as download:
                    with self.assertRaises(RuntimeError):
                        catalog_details(Api(request_interval=0.001), "manganato", data, float("inf"), 0, None, workers=3)
                self.assertEqual(download.call_count, 2)
                self.assertFalse(title_file(data, "manganato", "blocked").exists())
                self.assertFalse(title_file(data, "manganato", "next").exists())

    def test_manganato_checks_saved_title_when_consecutive_titles_are_forbidden(self):
        for control_available in (True, False):
            with self.subTest(control_available=control_available), tempfile.TemporaryDirectory() as directory:
                data = Path(directory)
                identifiers = ("saved", "blocked-one", "blocked-two", "later")
                urls = {identifier: f"https://www.manganato.gg/manga/{identifier}" for identifier in identifiers}
                write_json(data / "manganato/catalog.json", {"titles": urls, "complete": True})
                saved = {"id": "saved", "title": "Saved", "availability": "available"}
                write_json(title_file(data, "manganato", "saved"), saved)

                def fetch(request, before_attempt, on_retry):
                    before_attempt()
                    identifier = request.full_url.rsplit("/", 1)[-1]
                    if identifier.startswith("blocked-") or (identifier == "saved" and not control_available):
                        raise HTTPError(request.full_url, 403, "Forbidden", {}, None)
                    html = f'<h1>{identifier}</h1><div id="chapter-list-container" data-comic-slug="{identifier}"></div>'
                    return html.encode(), Message(), request.full_url

                with patch("providers.download", side_effect=fetch) as download:
                    if control_available:
                        catalog_details(Api(request_interval=0.001), "manganato", data, float("inf"), 0, None)
                        for identifier in ("blocked-one", "blocked-two"):
                            self.assertEqual(read_json(title_file(data, "manganato", identifier), {})["availability"], "retry")
                        self.assertEqual(read_json(title_file(data, "manganato", "later"), {})["title"], "later")
                        self.assertEqual(download.call_count, 5)
                    else:
                        with self.assertRaises(HTTPError):
                            catalog_details(Api(request_interval=0.001), "manganato", data, float("inf"), 0, None)
                        self.assertEqual(download.call_count, 2)
                        self.assertFalse(title_file(data, "manganato", "blocked-one").exists())
                        self.assertFalse(title_file(data, "manganato", "later").exists())
                self.assertEqual(read_json(title_file(data, "manganato", "saved"), {}), saved)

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
