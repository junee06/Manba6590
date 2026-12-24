import io
import sys
import tempfile
import unittest
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from catalog_status import catalog_status
from http_client import TEMPORARY_FAILURE, download, stage_exit_code
from providers import Api
from scrape import write_json


class Response(io.BytesIO):
    headers = {}
    url = "https://example.com/catalog"


class RecoveryTests(unittest.TestCase):
    request = Request("https://example.com/catalog")

    def test_only_temporary_upstream_failures_are_eligible_for_stage_retry(self):
        for code in (500, 522):
            self.assertEqual(stage_exit_code(HTTPError(self.request.full_url, code, "Error", {}, None)), TEMPORARY_FAILURE)
        self.assertEqual(stage_exit_code(URLError("temporary DNS error")), TEMPORARY_FAILURE)
        for code in (400, 403, 429):
            self.assertEqual(stage_exit_code(HTTPError(self.request.full_url, code, "Error", {}, None)), 1)
        self.assertEqual(stage_exit_code(PermissionError("checkpoint write failed")), 1)

    def test_transient_http_and_network_errors_retry_same_request(self):
        error = HTTPError(self.request.full_url, 503, "Unavailable", {}, io.BytesIO())
        with patch("http_client.urlopen", side_effect=[error, URLError("temporary DNS error"), Response(b"ok")]) as opener:
            with patch("http_client.time.sleep") as wait:
                body, _, _ = download(self.request)
        self.assertEqual(body, b"ok")
        self.assertEqual(opener.call_count, 3)
        self.assertEqual([call.args[0] for call in wait.call_args_list], [5, 10])

    def test_gateway_errors_retry_with_bounded_backoff(self):
        for code in (520, 521, 522, 523, 524):
            with self.subTest(code=code):
                def gateway_error():
                    return HTTPError(self.request.full_url, code, "Gateway error", {}, io.BytesIO())

                with patch("http_client.urlopen", side_effect=[gateway_error(), gateway_error(), Response(b"ok")]) as opener:
                    with patch("http_client.time.sleep") as wait:
                        body, _, _ = download(self.request)
                self.assertEqual(body, b"ok")
                self.assertEqual(opener.call_count, 3)
                self.assertEqual([call.args[0] for call in wait.call_args_list], [5, 10])

                with patch("http_client.urlopen", side_effect=[gateway_error() for _ in range(3)]) as opener:
                    with patch("http_client.time.sleep"):
                        with self.assertRaises(HTTPError):
                            download(self.request)
                self.assertEqual(opener.call_count, 3)

    def test_long_rate_limit_and_forbidden_are_not_retried(self):
        for code, headers in ((429, {"Retry-After": "120"}), (403, {})):
            with self.subTest(code=code):
                error = HTTPError(self.request.full_url, code, "Unavailable", headers, io.BytesIO())
                with patch("http_client.urlopen", side_effect=error) as opener:
                    with patch("http_client.time.sleep") as wait:
                        with self.assertRaises(HTTPError):
                            download(self.request)
                self.assertEqual(opener.call_count, 1)
                wait.assert_not_called()

    def test_parallel_requests_share_a_start_interval(self):
        api = Api(request_interval=0.025)
        starts = []

        def fake_download(request, before_attempt, on_retry):
            before_attempt()
            starts.append(time.monotonic())
            return b"{}", {}, request.full_url

        with patch("providers.download", side_effect=fake_download):
            with ThreadPoolExecutor(max_workers=3) as pool:
                list(pool.map(api.request, [self.request.full_url] * 4))
        starts.sort()
        self.assertTrue(all(b - a >= 0.020 for a, b in zip(starts, starts[1:])))

    def test_failed_catalog_is_paused_without_being_marked_complete(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            write_json(data / "catalog.json", {
                "titles": {"one": "url"},
                "api_scan": {"complete": False, "reported_total": 100, "next_page": 2,
                             "last_error": "HTTP 429"},
            })
            status = catalog_status(data, "mangaball")
            self.assertFalse(status["complete"])
            self.assertTrue(status["paused"])
            self.assertEqual(status["next_page"], 2)

    def test_failed_fallback_keeps_an_incomplete_catalog_paused(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            write_json(data / "catalog.json", {
                "titles": {"one": "url"},
                "api_scan": {"complete": True, "reported_total": 2, "next_page": 2,
                             "fallback_error": "HTTP 403"},
            })
            status = catalog_status(data, "mangaball")
            self.assertFalse(status["complete"])
            self.assertTrue(status["paused"])
            self.assertEqual(status["coverage_gap"], 1)
