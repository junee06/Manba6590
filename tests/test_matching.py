import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from enrich import MATCH_VERSION, Enrichment, external_ids, link_catalogs, mapping_path, select
from scrape import read_json, write_json


class MatchTests(unittest.TestCase):
    title = {"names": ["Orange"], "type": "manga", "year": 2012, "authors": "TAKANO Ichigo"}
    record = {"id": "1", "title": "Orange", "aliases": [], "type": "manga",
              "year": 2012, "authors": ["Ichigo Takano"]}

    def test_exact_title_without_corroboration_requires_review(self):
        for key in ("year", "type", "authors"):
            with self.subTest(key=key):
                self.assertEqual(select(self.title, [{**self.record, key: None}])["status"], "review")

    def test_similar_names_and_formats(self):
        for fields in ({"title": "Orange: Future"}, {"title": "Orange (Colored)"},
                       {"type": "manhua"}, {"type": "novel"}, {"type": "doujinshi"}, {"year": 2020}):
            with self.subTest(fields=fields):
                self.assertEqual(select(self.title, [{**self.record, **fields}])["status"], "unmatched")
        self.assertEqual(select(self.title, [self.record])["id"], "1")

    def test_same_name_and_year_requires_review_when_distinct_candidates_remain(self):
        other = {**self.record, "id": "2", "authors": ["Another Creator"]}
        self.assertEqual(select(self.title, [self.record, other])["status"], "ambiguous")

    def test_reverse_ids_cannot_overrule_each_other(self):
        class Api:
            def baka_crosswalk(self, provider, identifier):
                return {"anilist": "11", "kitsu": "22"}[provider]

        class Mapper(Enrichment):
            def search(self, provider, title):
                return {"status": "unmatched"}

            def detail(self, provider, identifier):
                return None

        mapper = Mapper(Api(), Path("."), {})
        result = mapper.map({**self.title, "source": "weebcentral", "id": "test", "url": "",
                             "links": {"anilist": "1", "kitsu": "2"}})
        self.assertEqual(result["providers"]["mangabaka"]["status"], "conflict")
        self.assertEqual(result["conflicts"][0]["reverse_ids"], {"anilist": "11", "kitsu": "22"})

    def test_conflicting_forward_ids_do_not_add_derived_links(self):
        class Mapper(Enrichment):
            def search(self, provider, title):
                return {"status": "unmatched"}

            def detail(self, provider, identifier):
                if provider == "mangabaka":
                    return {**MatchTests.record, "source": {"anilist": {"id": 123}, "kitsu": {"id": 2}}}
                return None

        mapper = Mapper(None, Path("."), {})
        result = mapper.map({**self.title, "source": "mangaball", "id": "test", "url": "",
                             "links": {"mangabaka": "1", "kitsu": "3"}})
        self.assertEqual(result["providers"]["mangabaka"]["status"], "conflict")
        self.assertEqual(result["providers"]["anilist"]["status"], "unmatched")

    def test_do_not_join_titles_with_disagreeing_provider_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            for source, identifier, kitsu in (("mangaball", "ball", "12"), ("weebcentral", "weeb", "34")):
                write_json(mapping_path(data, source, identifier), {
                    "match_version": MATCH_VERSION,
                    "title": {"id": identifier},
                    "providers": {"mangabaka": {"status": "matched", "id": "1"},
                                  "kitsu": {"status": "matched", "id": kitsu}},
                })
            link_catalogs(data)
            self.assertEqual(read_json(data / "metadata/crosslinks.json", None), {})

    def test_weebcentral_id_case_does_not_block_a_cross_catalog_link(self):
        native_id = "01J76XY7E9FNDZ1DBBM6PBJPFK"
        self.assertEqual(external_ids([
            f"https://weebcentral.com/series/{native_id.lower()}",
            f"https://weebcentral.com/series/{native_id}",
        ]), {"weebcentral": native_id})
        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            title = {"names": ["One Piece"]}
            for source, identifier, crosswalk in (
                ("mangaball", "ball", native_id.lower()),
                ("weebcentral", native_id, native_id),
            ):
                write_json(mapping_path(data, source, identifier), {
                    "match_version": MATCH_VERSION,
                    "title": {**title, "id": identifier},
                    "providers": {"anilist": {"status": "linked", "id": "30013"},
                                  "weebcentral": {"status": "linked", "id": crosswalk}},
                })
            link_catalogs(data)
            links = read_json(data / "metadata/crosslinks.json", {})
            self.assertEqual(links["anilist:30013"]["weebcentral"], [native_id])


if __name__ == "__main__":
    unittest.main()
