import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from scrape import chapter_entry, discover_api, read_json, title_path, write_json


class ApiCatalogTests(unittest.TestCase):
    def test_resume_deduplicates_and_preserves_reader_and_sources(self):
        identifier = "a" * 24
        existing, added = "b" * 24, "c" * 24
        row = {"id": identifier, "name": "Title", "description": ["Synopsis"],
               "recent_chapters": [{"id": added, "title_id": identifier, "lang": "en"}]}

        class Client:
            def api(self, endpoint, params):
                return {"pagination": {"page": params["page"], "total_pages": 2, "total": 1},
                        "data": [row]}

        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            record = {"id": identifier, "chapters": {}, "generation": 0}
            chapter_entry(record, existing).update(status="done", pages=["https://example.com/page"],
                                                   sources=["https://example.com/source"])
            record["chapters_scanned_generation"] = 0
            path = title_path(data, identifier)
            write_json(path, record)
            catalog = {"generation": 0, "titles": {}}
            checkpoint = data / "catalog.json"
            discover_api(Client(), data, catalog, checkpoint, float("inf"), 1)
            catalog = read_json(checkpoint, {})
            self.assertEqual(catalog["api_scan"]["next_page"], 2)
            discover_api(Client(), data, catalog, checkpoint, float("inf"), 1)
            self.assertEqual(len(catalog["titles"]), 1)
            self.assertTrue(catalog["api_scan"]["complete"])
            record = read_json(path, {})
            self.assertNotIn("chapters_scanned_generation", record)
            self.assertEqual(record["chapters"][existing]["pages"], ["https://example.com/page"])
            self.assertEqual(record["chapters"][existing]["sources"], ["https://example.com/source"])
            self.assertEqual(record["chapters"][added]["details"]["lang"], "en")
