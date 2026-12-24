import json
import re
import threading
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request

from http_client import download

BAKA = "https://api.mangabaka.org"
KITSU = "https://kitsu.app/api/edge"
UPDATES = "https://api.mangaupdates.com/v1"
ANILIST = "https://graphql.anilist.co"
ATTRIBUTION = {
    "mangabaka": "https://mangabaka.org/developers",
    "kitsu": "https://kitsu.app",
    "mangaupdates": "https://www.mangaupdates.com",
    "anilist": "https://anilist.co",
    "mangadex": "https://mangadex.org",
    "mangaball": "https://mangaball.net",
    "mangadot": "https://mangadot.net",
    "mangahub": "https://mangahub.io",
    "weebcentral": "https://weebcentral.com",
    "comix": "https://comix.li",
    "comick": "https://comick.dev",
    "manganato": "https://www.manganato.gg",
    "malsync": "https://malsync.moe",
}


def base36(value):
    number = int(value)
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    result = ""
    while number > 0:
        number, remainder = divmod(number, 36)
        result = digits[remainder] + result
    return result or "0"


class Api:
    def __init__(self, request_interval=None):
        self.next_request = 0
        self.request_interval = request_interval
        self._gate = threading.Lock()
        self._paused = threading.Event()

    def wait_for_request(self):
        """Reserve a start time shared across all threads and retry attempts."""
        while not self._paused.is_set():
            with self._gate:
                now = time.monotonic()
                wait = self.next_request - now
                if wait <= 0:
                    self.next_request = now + self.request_interval
                    return
            self._paused.wait(wait)
        raise RuntimeError("Source requests paused following an access or rate-limit failure")

    def defer_requests(self, delay):
        with self._gate:
            self.next_request = max(self.next_request, time.monotonic() + delay)

    def request(self, url, *, params=None, payload=None, accept="application/json", missing=False, referer=None,
                pause_on_forbidden=True, pause_on_rate_limit=True):
        if params:
            url += "?" + urlencode(params)
        headers = {"Accept": accept, "User-Agent": "NekoMangaMetadata/1.0"}
        if referer:
            headers["Referer"] = referer
        if payload is not None:
            headers["Content-Type"] = "application/json"
        if self.request_interval is None:
            time.sleep(max(0, self.next_request - time.monotonic()))
        try:
            options = {} if self.request_interval is None else {"before_attempt": self.wait_for_request,
                                                                  "on_retry": self.defer_requests}
            body, response_headers, _ = download(
                Request(url, None if payload is None else json.dumps(payload).encode(), headers), **options)
            if accept == "text/html":
                return body.decode(response_headers.get_content_charset() or "utf-8")
            try:
                return json.loads(body)
            except (ValueError, UnicodeError) as error:
                raise RuntimeError(f"Unexpected non-JSON response from {url}") from error
        except HTTPError as error:
            if self.request_interval is not None and (
                    (error.code == 429 and pause_on_rate_limit) or (error.code == 403 and pause_on_forbidden)):
                print(f"Source requests paused: HTTP {error.code} at {error.geturl()}", flush=True)
                self._paused.set()
            if missing and error.code == 404:
                return None
            if error.code == 429:
                retry = error.headers.get("Retry-After", "unspecified")
                raise RuntimeError(f"Provider rate limited {url}. Retry-After: {retry}") from error
            raise
        finally:
            if self.request_interval is None:
                self.next_request = time.monotonic() + 2

    def search(self, provider, title):
        if provider == "mangabaka":
            matches = self.request(BAKA + "/v2/series/match", params={"q": title})["data"]
            return matches or self.request(BAKA + "/v2/series/search", params={"q": title, "limit": 10})["data"]
        if provider == "kitsu":
            return self.request(KITSU + "/manga", params={"filter[text]": title, "page[limit]": 10},
                                accept="application/vnd.api+json")["data"]
        data = self.request(UPDATES + "/series/search",
                            payload={"search": title, "stype": "title", "page": 1, "perpage": 10})
        return [item["record"] for item in data["results"]]

    def record(self, provider, identifier):
        identifier = str(identifier)
        if not re.fullmatch(r"[A-Za-z0-9]+", identifier):
            raise ValueError(f"Invalid {provider} ID: {identifier}")
        if provider == "mangabaka":
            response = self.request(f"{BAKA}/v1/series/{identifier}", missing=True)
            return response["data"] if response else None
        if provider == "kitsu":
            response = self.request(f"{KITSU}/manga/{identifier}", params={"include": "genres,categories,mappings"},
                                    accept="application/vnd.api+json", missing=True)
            return {"resource": response["data"], "included": response.get("included", [])} if response else None
        return self.request(f"{UPDATES}/series/{identifier}", missing=True)

    def baka_crosswalk(self, provider, identifier):
        source = "manga-updates" if provider == "mangaupdates" else provider
        external_id = base36(identifier) if provider == "mangaupdates" else str(int(identifier))
        response = self.request(f"{BAKA}/v1/source/{source}/{external_id}", missing=True)
        if not response:
            return None
        matches = response["data"]["series"]
        ids = {str(item["id"]) for item in matches}
        return ids.pop() if len(ids) == 1 else None


def anilist_lookup(api, identifier):
    response = api.request(ANILIST, payload={
        "query": """query ($id: Int!) {
          Media(id: $id, type: MANGA) {
            id idMal siteUrl title { romaji english native } synonyms
            description(asHtml: false) format status countryOfOrigin
            startDate { year month day } endDate { year month day }
            chapters volumes genres isAdult meanScore averageScore popularity
            coverImage { extraLarge large medium color } bannerImage
            tags { name category rank isAdult }
            staff(perPage: 25) { edges { role node { id name { full native } siteUrl } } }
            relations { edges { relationType node { id type title { romaji english native } siteUrl } } }
            externalLinks { site url }
          }
        }""",
        "variables": {"id": identifier},
    })
    if response.get("errors") or not response.get("data", {}).get("Media"):
        raise RuntimeError("AniList did not return this manga record")
    return response["data"]["Media"]


def names(value):
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, list):
        return [name for item in value for name in names(item)]
    if isinstance(value, dict):
        if "title" in value:
            return names(value["title"])
        return [name for item in value.values() for name in names(item)]
    return []


def summary(provider, record):
    if provider == "kitsu":
        resource = record.get("resource", record)
        a = resource["attributes"]
        included = record.get("included", [])
        return dict(id=str(resource["id"]), title=a.get("canonicalTitle"),
                    aliases=names(a.get("titles")) + names(a.get("abbreviatedTitles")),
                    year=a.get("startDate"), type=a.get("mangaType") or a.get("subtype"),
                    status=a.get("status"), description=a.get("description") or a.get("synopsis"),
                    chapters=a.get("chapterCount"), volumes=a.get("volumeCount"),
                    rating=a.get("averageRating"), cover=a.get("posterImage"),
                    start_date=a.get("startDate"), end_date=a.get("endDate"),
                    genres=[x["attributes"].get("name") for x in included if x["type"] == "genres"],
                    tags=[x["attributes"].get("title") for x in included if x["type"] == "categories"],
                    url="https://kitsu.app/manga/" + quote(a.get("slug") or str(resource["id"])))
    if provider == "mangabaka":
        titles = names(record.get("titles"))
        published = record.get("published") or {}
        return dict(id=str(record["id"]), title=record.get("title") or (titles[0] if titles else None),
                    aliases=titles + names(record.get("native_title")) + names(record.get("romanized_title")),
                    year=record.get("year") or published.get("start_date"), type=record.get("type"),
                    status=record.get("status"), description=record.get("description"),
                    genres=record.get("genres"), tags=record.get("tags"), chapters=record.get("total_chapters"),
                    volumes=record.get("final_volume"), authors=record.get("authors"), artists=record.get("artists"),
                    publishers=record.get("publishers"), rating=record.get("rating"), cover=record.get("cover"),
                    start_date=published.get("start_date"), end_date=published.get("end_date"),
                    url=record.get("canonical_url") or f"https://mangabaka.org/{record['id']}")
    return dict(id=str(record["series_id"]), title=record.get("title"), aliases=names(record.get("associated")),
                year=record.get("year"), type=record.get("type"), status=record.get("status"),
                description=record.get("description"), genres=record.get("genres"), tags=record.get("categories"),
                authors=record.get("authors"), publishers=record.get("publishers"),
                rating=record.get("bayesian_rating"), cover=record.get("image"), url=record.get("url"))
