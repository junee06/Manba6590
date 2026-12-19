import sys
import tempfile
import unittest
import time
from unittest.mock import patch
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dot_hub import decode_route
from enrich import MATCH_VERSION, mapping_path
from pipeline_status import RECONCILE, SOURCES, STAGES, select_plan, source_progress
from reader_sources import catalog_details, catalog_readers, reader_file, title_file
from scrape import read_json, write_json


def states(source, pending):
    return {stage: {"complete": stage not in pending, "paused": False} for stage in STAGES}


class PipelineTests(unittest.TestCase):
    def test_pipeline_continues_pending_stage_and_keeps_parallel_limit(self):
        statuses = {source: states(source, {"details", "metadata", "chapters", "pages"}) for source in SOURCES}
        plan = select_plan(statuses, "pipeline", SOURCES)
        self.assertEqual(plan["mode"], "details")
        self.assertEqual(len(plan["sources"]), 4)
        for source in plan["sources"]:
            statuses[source]["last_attempt"] = {"details": 1}
        self.assertIn(next(source for source in SOURCES if source not in plan["sources"]),
                      select_plan(statuses, "pipeline", SOURCES)["sources"])
        for status in statuses.values():
            status["details"]["complete"] = True
        plan = select_plan(statuses, "pipeline", SOURCES)
        self.assertEqual(plan["mode"], "metadata")
        self.assertEqual(plan["sources"], ["all"])
        self.assertEqual(set(plan["metadata_sources"]), set(SOURCES))

    def test_paused_source_does_not_block_other_sources(self):
        statuses = {source: states(source, {"pages"}) for source in SOURCES}
        statuses["mangadot"]["details"] = {"complete": False, "paused": True}
        plan = select_plan(statuses, "pipeline", SOURCES)
        self.assertEqual(plan["mode"], "pages")
        self.assertNotIn("mangadot", plan["sources"])
        plan = select_plan(statuses, "pipeline", SOURCES, include_paused=True)
        self.assertEqual(plan["mode"], "details")
        self.assertEqual(plan["sources"], ["mangadot"])

    def test_status_tracks_saved_details_chapters_mapping_and_readers(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            source, identifier = "mangahub", "1"
            write_json(data / source / "catalog.json", {"titles": {identifier: "url"}, "complete": True})
            write_json(data / source / "reconcile.json", {"complete": True})
            path = title_file(data, source, identifier)
            record = {"id": identifier, "url": "url", "title": "Title", "detailGeneration": 0,
                      "chapters": [{"id": "2", "url": "reader"}], "chapterScan": {"complete": True}}
            write_json(path, record)
            state = source_progress(data, source, refresh=True)
            self.assertTrue(state["details"]["complete"])
            self.assertTrue(state["chapters"]["complete"])
            self.assertEqual(state["metadata"]["pending"], 1)
            self.assertEqual(state["pages"]["pending"], 1)
            write_json(mapping_path(data, source, identifier), {"match_version": MATCH_VERSION})
            write_json(reader_file(data, source, "2"), {"status": "available", "pages": ["https://example.com/page"]})
            # A pre-existing manifest is reused by the reader stage and counted in its durable title checkpoint.
            catalog_readers(None, source, data, float("inf"), 0, None, None)
            state = source_progress(data, source, refresh=True)
            self.assertTrue(state["metadata"]["complete"])
            self.assertTrue(state["pages"]["complete"])
            self.assertEqual(state["pages"]["page_urls"], 1)
            self.assertEqual(read_json(path, {})["readerScan"]["checked"], 1)

    def test_parallel_details_respect_limit_and_resume(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            source = "mangadot"
            titles = {str(i): f"https://example.com/{i}" for i in range(6)}
            write_json(data / source / "catalog.json", {"titles": titles, "complete": True})
            with patch("reader_sources.dot_hub.dot_detail", side_effect=lambda api, identifier: identifier) as fetch:
                with patch("reader_sources.dot_record", side_effect=lambda identifier: {"id": identifier, "title": identifier}):
                    catalog_details(None, source, data, time.monotonic() + 10, 3, None, workers=3)
                    self.assertEqual(fetch.call_count, 3)
                    first = {path.stem for path in (data / source / "titles").glob("*/*.json")}
                    self.assertEqual(len(first), 3)
                    fetch.reset_mock()
                    catalog_details(None, source, data, time.monotonic() + 10, 0, None, workers=3)
                    self.assertEqual({call.args[1] for call in fetch.call_args_list}, set(titles) - first)
                    self.assertEqual(len(list((data / source / "titles").glob("*/*.json"))), 6)

    def test_completed_pipeline_has_no_next_work(self):
        statuses = {source: states(source, set()) for source in SOURCES}
        self.assertFalse(select_plan(statuses, "pipeline", SOURCES)["has_work"])

    def test_dot_loader_ignores_unrelated_cyclic_reference(self):
        # The manga field is valid, while an unrelated field references itself.
        data = [{"_1": 2}, "route", {"_3": 4}, "data", {"_5": 6, "_7": 8}, "manga", {"_9": 10}, "other", [8], "id", 504]
        import json
        self.assertEqual(decode_route(json.dumps(data), "route", ("manga",)), {"id": 504})
