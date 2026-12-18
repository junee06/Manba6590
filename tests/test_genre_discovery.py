import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from scrape import BASE, discover_genres, read_json


class GenreDiscoveryTests(unittest.TestCase):
    def test_resumes_at_next_page_and_deduplicates_series(self):
        first = "a" * 24
        second = "b" * 24

        class Client:
            def __init__(self):
                self.requests = []

            def get(self, url):
                self.requests.append(url)
                return {
                    BASE + "/genres": '<a href="/genre/action">Action</a>',
                    BASE + "/genre/action?page=1":
                        f'<a href="/title-detail/{first}-first">First</a>'
                        '<a href="/genre/action?page=2" title="Next Page">Next</a>',
                    BASE + "/genre/action?page=2":
                        f'<a href="/title-detail/{first}-first">First</a>'
                        f'<a href="/title-detail/{second}-second">Second</a>',
                }[url].encode()

        with tempfile.TemporaryDirectory() as directory:
            data = Path(directory)
            client = Client()
            discover_genres(client, data, float("inf"), 1)
            self.assertEqual(read_json(data / "genre-catalog.json", {})["page"], 2)
            discover_genres(client, data, float("inf"), 1)
            state = read_json(data / "genre-catalog.json", {})
            self.assertEqual(set(state["titles"]), {first, second})
            self.assertEqual(state["genre_index"], 1)
            self.assertEqual(client.requests, [BASE + "/genres", BASE + "/genre/action?page=1",
                                               BASE + "/genre/action?page=2"])


if __name__ == "__main__":
    unittest.main()
