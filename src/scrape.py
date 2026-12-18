import argparse
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, quote, urlencode, urljoin, urlsplit
from urllib.request import Request

from http_client import download

BASE = "https://mangaball.net"
API = "https://api.mangaball.net/api/v1"
API_PAGE_SIZE = 100
HOSTS = {"mangaball.net", "mangaball.com"}
AGENT = "MangaCatalogProbe/1.0"
FLIGHT = re.compile(r'self\.__next_f\.push\(\[1,\s*("(?:\\.|[^"\\])*")\s*\]\)')
ID = re.compile(r"[0-9a-f]{24}")
DECODER = json.JSONDecoder()


def route(url, kind):
    parsed = urlsplit(urljoin(BASE, url))
    if parsed.scheme != "https" or parsed.netloc not in HOSTS:
        return None
    match = re.fullmatch(rf"/{kind}-detail/([0-9a-f]{{24}})(?:-[^/]+)?/?", parsed.path)
    return (match[1], BASE + parsed.path.rstrip("/")) if match else None


def web_url(value, base=BASE):
    if not isinstance(value, str) or not value.strip() or value.startswith(("$", "#")):
        return None
    url = urljoin(base, value)
    parsed = urlsplit(url)
    return url if parsed.scheme in {"https", "http"} and parsed.hostname else None


class Client:
    def __init__(self, delay):
        self.delay = delay
        self.next_request = 0
        self.api_disabled = False

    def get(self, url, payload=None, hostnames=HOSTS):
        time.sleep(max(0, self.next_request - time.monotonic()))
        try:
            headers = {"User-Agent": AGENT}
            if payload is not None:
                headers["Content-Type"] = "application/json"
            body, _, final_url = download(Request(url, data=None if payload is None else json.dumps(payload).encode(),
                                                  headers=headers))
            if urlsplit(final_url).netloc not in hostnames:
                raise RuntimeError(f"Unexpected redirect from {url}")
            return body
        finally:
            self.next_request = time.monotonic() + self.delay

    def api(self, endpoint, params=None, payload=None):
        if self.api_disabled:
            raise RuntimeError("MangaBall API is unavailable for this run")
        url = API + endpoint + ("?" + urlencode(params) if params else "")
        try:
            response = json.loads(self.get(url, payload, {"api.mangaball.net"}))
        except HTTPError as error:
            if error.code in {403, 429}:
                self.api_disabled = True
            raise
        if not isinstance(response, dict) or response.get("status") != "success" or "data" not in response:
            raise RuntimeError(f"Unexpected API response at {endpoint}")
        return response


class Page(HTMLParser):
    def __init__(self, body):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.next_links = []
        self.images = []
        self.structured = []
        self.in_json = False
        self.feed(body)
        self.flight = "".join(json.loads(match[1]) for match in FLIGHT.finditer(body))

    def handle_starttag(self, tag, attributes):
        attrs = dict(attributes)
        if tag == "a" and attrs.get("href"):
            self.links.append(attrs["href"])
            if attrs.get("title") == "Next Page" or "next" in (attrs.get("rel") or "").split():
                self.next_links.append(attrs["href"])
        elif tag == "img":
            self.images.append(attrs)
        elif tag == "script":
            self.in_json = attrs.get("type") == "application/ld+json"

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_json = False

    def handle_data(self, data):
        if self.in_json:
            try:
                self.structured.append(json.loads(data))
            except ValueError:
                pass

    def fields(self, key):
        for match in re.finditer(rf'"{re.escape(key)}"\s*:\s*', self.flight):
            try:
                yield DECODER.raw_decode(self.flight, match.end())[0]
            except ValueError:
                continue

    def chapters(self):
        for link in self.links:
            result = route(link, "chapter")
            if result:
                yield result


def read_json(path, default):
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return default


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def title_catalog(client):
    index = ET.fromstring(client.get(BASE + "/sitemap.xml"))
    shards = [
        node.text for node in index.findall("./{*}sitemap/{*}loc")
        if node.text and re.fullmatch(r"https://mangaball\.(?:net|com)/sitemap/titles-\d+\.xml", node.text)
    ]
    if not shards:
        raise RuntimeError("Sitemap index has no title sitemaps")
    titles = {}
    for shard in shards:
        root = ET.fromstring(client.get(shard))
        entries = [
            route(node.text, "title") for node in root.findall("./{*}url/{*}loc") if node.text
        ]
        if not entries or any(entry is None for entry in entries):
            raise RuntimeError(f"Unexpected title sitemap format at {shard}")
        titles.update(entries)
        print(f"Indexed {len(entries)} URLs from {shard}", flush=True)
    return titles


def genre_path(url):
    parsed = urlsplit(urljoin(BASE, url))
    if parsed.scheme == "https" and parsed.netloc in HOSTS and re.fullmatch(r"/genre/[^/]+/?", parsed.path):
        return parsed.path.rstrip("/")
    return None


def discover_genres(client, data, deadline, limit):
    state_path = data / "genre-catalog.json"
    state = read_json(state_path, None)
    if state is None:
        directory = Page(client.get(BASE + "/genres").decode("utf-8"))
        genres = sorted({path for link in directory.links if (path := genre_path(link))})
        if not genres:
            raise RuntimeError("No genre links found in the MangaBall directory")
        state = {"genres": genres, "genre_index": 0, "page": 1, "titles": {}}
    count = 0
    dirty = False
    try:
        while state["genre_index"] < len(state["genres"]):
            if time.monotonic() >= deadline or (limit and count >= limit):
                break
            genre = state["genres"][state["genre_index"]]
            number = state["page"]
            url = f"{BASE}{genre}?page={number}"
            page = Page(client.get(url).decode("utf-8"))
            titles = dict(title for link in page.links if (title := route(link, "title")))
            next_page = any(
                genre_path(link) == genre and
                parse_qs(urlsplit(link).query).get("page") == [str(number + 1)]
                for link in page.next_links
            )
            if not titles and next_page:
                raise RuntimeError(f"Unexpected empty genre page with a next link at {url}")
            added = len(titles.keys() - state["titles"].keys())
            state["titles"].update(titles)
            if next_page:
                state["page"] += 1
            else:
                state["genre_index"] += 1
                state["page"] = 1
            count += 1
            dirty = True
            if count % 25 == 0:
                write_json(state_path, state)
                dirty = False
            print(f"Genre {genre} page {number}: {len(titles)} titles, {added} new to genre index", flush=True)
    finally:
        if dirty or not state_path.exists():
            write_json(state_path, state)
    print(f"Scanned {count} genre pages. Genre index has {len(state['titles'])} unique titles.", flush=True)
    return count


def chapter_entry(record, chapter_id, url=None):
    if chapter_id not in record["chapters"]:
        record.pop("chapters_scanned_generation", None)
    return record["chapters"].setdefault(chapter_id, {
        "url": url or f"{BASE}/chapter-detail/{chapter_id}",
        "details": {},
        "sources": [],
        "pages": [],
        "status": "pending",
    })


def append_unique(items, value):
    if value and value not in items:
        items.append(value)


def title_path(data, identifier):
    return data / "titles" / identifier[:2] / f"{identifier}.json"


def merge_chapter_rows(record, title_id, rows):
    for row in rows:
        if not isinstance(row, dict) or row.get("title_id") != title_id:
            continue
        chapter_id = row.get("id") or row.get("_id")
        if not isinstance(chapter_id, str) or not ID.fullmatch(chapter_id):
            continue
        chapter = chapter_entry(record, chapter_id)
        chapter["details"].update({key: value for key, value in row.items() if key not in {"pages", "url"}})
        append_unique(chapter["sources"], web_url(row.get("url")))


def api_title(data, generation, row):
    identifier = row.get("id") or row.get("_id")
    if not isinstance(identifier, str) or not ID.fullmatch(identifier) or not row.get("name"):
        raise RuntimeError("Invalid title record in catalog API")
    slug = row.get("slug")
    url = f"{BASE}/title-detail/{identifier}" + ("-" + quote(slug, safe="-") if isinstance(slug, str) and slug else "")
    path = title_path(data, identifier)
    record = read_json(path, {"id": identifier, "chapters": {}})
    metadata = record.get("metadata", {})
    metadata.setdefault("@type", ["Book", "ComicSeries"])
    metadata.update({"name": row["name"], "url": url, "alternateName": row.get("alternateName") or []})
    if row.get("date_published"):
        metadata["datePublished"] = row["date_published"]
    descriptions = row.get("description")
    if isinstance(descriptions, list):
        descriptions = next((value for value in descriptions if isinstance(value, str) and value.strip()), None)
    if isinstance(descriptions, str) and descriptions.strip():
        metadata["description"] = descriptions
    if not metadata.get("image") and isinstance(row.get("image"), dict):
        image = next((value for key in ("file", "cdn_mangadex", "cdn_mangaupdates", "cdn_mangaupdate")
                      if isinstance(value := row["image"].get(key), str) and value.startswith(("https://", "http://"))), None)
        if image:
            metadata["image"] = image
    record.update(url=url, metadata=metadata, details={**record.get("details", {}), **row},
                  generation=generation, status="available")
    merge_chapter_rows(record, identifier, row.get("recent_chapters") or [])
    write_json(path, record)
    return identifier, url


def discover_api(client, data, catalog, catalog_path, deadline, limit):
    state = catalog.setdefault("api_scan", {"next_page": 1, "complete": False})
    count = 0
    while not state["complete"] and time.monotonic() < deadline and (not limit or count < limit):
        number = state["next_page"]
        try:
            response = client.api("/title/recently-updated", {
                "page": number, "limit": API_PAGE_SIZE, "adult_mode": "all"
            })
            rows, pagination = response["data"], response["pagination"]
            if not isinstance(rows, list) or pagination.get("page") != number or not isinstance(pagination.get("total_pages"), int):
                raise RuntimeError("Unexpected catalog pagination")
            if not rows and number <= pagination["total_pages"]:
                raise RuntimeError("Catalog API returned an empty nonterminal page")
        except (OSError, ValueError, RuntimeError, KeyError) as error:
            state["last_error"] = str(error)
            write_json(catalog_path, catalog)
            print(f"API catalog paused at page {number}: {error}; using public discovery fallbacks", flush=True)
            return count, False
        for row in rows:
            identifier, url = api_title(data, catalog["generation"], row)
            catalog["titles"][identifier] = url
        state.update(next_page=number + 1, complete=number >= pagination["total_pages"],
                     reported_total=pagination.get("total"), total_pages=pagination["total_pages"])
        state.pop("last_error", None)
        write_json(catalog_path, catalog)
        count += 1
        print(f"API catalog page {number}/{pagination['total_pages']}: {len(rows)} titles; {len(catalog['titles'])} indexed", flush=True)
    return count, True


def parse_title(record, title_id, url, page):
    metadata = next((
        node for node in page.structured
        if isinstance(node, dict)
        and {"Book", "ComicSeries"}.intersection([node["@type"]] if isinstance(node.get("@type"), str) else node.get("@type") or [])
        and node.get("name")
    ), None)
    details = next((value for value in page.fields("initialTitleData")
                    if isinstance(value, dict) and title_id in (value.get("id"), value.get("_id"))), {})
    if metadata is None:
        raise RuntimeError(f"Missing title metadata at {url}")
    record.update(url=url, metadata=metadata, details={**record.get("details", {}), **details})
    for chapter_id, chapter_url in page.chapters():
        chapter_entry(record, chapter_id, chapter_url)
    for batch in page.fields("initialChapters"):
        if not isinstance(batch, list):
            continue
        merge_chapter_rows(record, title_id, batch)


def parse_chapter(record, title_id, chapter_id, chapter, page):
    details = next((
        value["chapter"] for value in page.fields("initialData")
        if isinstance(value, dict) and isinstance(value.get("chapter"), dict)
        and value["chapter"].get("id") == chapter_id
    ), None)
    apply_chapter_details(record, title_id, chapter_id, chapter, details, page.images)


def apply_chapter_details(record, title_id, chapter_id, chapter, details, images=()):
    if not isinstance(details, dict) or details.get("id") != chapter_id or details.get("title_id") != title_id:
        raise RuntimeError(f"Missing or mismatched reader data at {chapter['url']}")
    manifest = details.get("pages")
    if isinstance(manifest, list):
        pages = [web_url(value, chapter["url"]) for value in manifest]
        if any(value is None for value in pages):
            raise RuntimeError(f"Unexpected page manifest at {chapter['url']}")
        chapter["pages"] = pages
        chapter["status"] = "done" if pages else "empty"
    else:
        visible = [
            (int(match[1]), web_url(image.get("src"), chapter["url"]))
            for image in images
            if (match := re.search(r"\bPage (\d+)\b", image.get("alt") or "", re.I))
        ]
        chapter["pages"] = [url for _, url in sorted(visible) if url]
        chapter["status"] = "partial"
    chapter["details"].update({key: value for key, value in details.items() if key not in {"pages", "url"}})
    append_unique(chapter["sources"], web_url(details.get("url")))
    for key in ("prev_chapter", "next_chapter"):
        neighbor = details.get(key)
        neighbor_id = neighbor.get("id") if isinstance(neighbor, dict) else None
        if isinstance(neighbor_id, str) and ID.fullmatch(neighbor_id):
            chapter_entry(record, neighbor_id)


def scrape(args):
    client = Client(args.delay)
    catalog_path = args.data / "catalog.json"
    deadline = time.monotonic() + args.max_minutes * 60
    if args.discover_genres:
        discover_genres(client, args.data, deadline, args.limit)
        return
    catalog = read_json(catalog_path, {"generation": 0, "titles": {}})
    processed = 0

    def exhausted():
        return time.monotonic() >= deadline or (args.limit and processed >= args.limit)

    if args.title:
        titles = dict(route(url, "title") for url in args.title)
    else:
        if args.refresh:
            catalog["generation"] += 1
            catalog.pop("api_scan", None)
            catalog.pop("sitemap_generation", None)
            write_json(catalog_path, catalog)
        processed, api_ok = discover_api(client, args.data, catalog, catalog_path, deadline, args.limit)
        if api_ok and not catalog.get("api_scan", {}).get("complete"):
            return
        genres = read_json(args.data / "genre-catalog.json", {"titles": {}})
        reported_total = catalog.get("api_scan", {}).get("reported_total") or 0
        incomplete = len(catalog["titles"].keys() | genres["titles"].keys()) < reported_total
        if not api_ok or incomplete:
            if incomplete and api_ok:
                print(f"API scan discovered fewer unique IDs than the reported {reported_total}; checking fallbacks", flush=True)
            if not exhausted() and catalog.get("sitemap_generation") != catalog["generation"]:
                try:
                    catalog["titles"].update(title_catalog(client))
                    catalog["sitemap_generation"] = catalog["generation"]
                    write_json(catalog_path, catalog)
                except (OSError, ValueError, RuntimeError, ET.ParseError) as error:
                    print(f"Sitemap fallback unavailable: {error}", flush=True)
            if not exhausted():
                try:
                    processed += discover_genres(client, args.data, deadline,
                                                 args.limit - processed if args.limit else 0)
                    catalog["api_scan"].pop("fallback_error", None)
                except (OSError, ValueError, RuntimeError, ET.ParseError) as error:
                    catalog["api_scan"]["fallback_error"] = str(error)
                    print(f"Public discovery fallback paused: {error}", flush=True)
                    write_json(catalog_path, catalog)
                    return
                write_json(catalog_path, catalog)
        genres = read_json(args.data / "genre-catalog.json", {"titles": {}})
        titles = catalog["titles"] | genres["titles"]
    generation = catalog["generation"]
    if args.catalog_only:
        print(f"Catalog contains {len(titles)} unique title URLs", flush=True)
        return
    for title_id, url in titles.items():
        path = title_path(args.data, title_id)
        record = read_json(path, {"id": title_id, "chapters": {}, "generation": -1})
        if record["generation"] != generation:
            if exhausted():
                print(f"Paused after {processed} title/reader requests", flush=True)
                return
            try:
                parse_title(record, title_id, url, Page(client.get(url).decode("utf-8")))
                record["status"] = "available"
                record["html_generation"] = generation
            except HTTPError as error:
                if error.code not in {404, 410}:
                    raise
                record.update(url=url, status="unavailable")
            record["generation"] = generation
            write_json(path, record)
            processed += 1
            print(f"Title {title_id}: {record['status']}, {len(record['chapters'])} known chapters", flush=True)
    if args.titles_only:
        print(f"Processed {processed} title requests", flush=True)
        return

    # Enumerate every title's language releases before starting the reader pass.
    for title_id, url in titles.items():
        path = title_path(args.data, title_id)
        record = read_json(path, None)
        if record["status"] == "unavailable":
            continue
        retry_listing = record.get("chapter_listing_source") == "html_fallback" and not client.api_disabled
        if record.get("chapter_listing_generation") != generation or retry_listing:
            if exhausted():
                return
            try:
                response = client.api("/chapter/chapter-listing-by-title-id", payload={
                    "title_id": title_id, "user_id": "demo_user",
                })
                rows = response["data"]
                if not isinstance(rows, list) or any(not isinstance(row, dict) or row.get("title_id") != title_id for row in rows):
                    raise RuntimeError("Unexpected chapter-list response")
                merge_chapter_rows(record, title_id, rows)
                record["chapter_listing_source"] = "api"
                record.pop("chapters_scanned_generation", None)
            except (OSError, ValueError, RuntimeError, KeyError) as error:
                print(f"Chapter-list API unavailable for {title_id}: {error}; using HTML links", flush=True)
                record["chapter_listing_source"] = "html_fallback"
            record["chapter_listing_generation"] = generation
            write_json(path, record)
            processed += 1
            print(f"Chapter list {title_id}: {len(record['chapters'])} known chapters", flush=True)
        if record.get("html_generation") != generation:
            if exhausted():
                return
            try:
                parse_title(record, title_id, url, Page(client.get(url).decode("utf-8")))
            except (OSError, ValueError, RuntimeError) as error:
                print(f"Supplemental title HTML unavailable for {title_id}: {error}", flush=True)
            record["html_generation"] = generation
            write_json(path, record)
            processed += 1
    if args.chapters_only:
        print(f"Processed {processed} catalog and chapter-list requests", flush=True)
        return
    for title_id in titles:
        path = title_path(args.data, title_id)
        record = read_json(path, None)
        if record["status"] == "unavailable":
            continue
        if record.get("chapters_scanned_generation") == generation:
            continue
        queue = list(record["chapters"])
        for chapter_id in queue:
            chapter = record["chapters"][chapter_id]
            if chapter["status"] == "done" or chapter.get("checked_generation") == generation:
                continue
            if exhausted():
                print(f"Paused after {processed} title/reader requests", flush=True)
                return
            count = len(record["chapters"])
            try:
                try:
                    response = client.api("/chapter-detail", {
                        "chapter_id": chapter_id, "user_id": "demo_user", "chapter": 0,
                    })
                    details = response["data"]["chapter"]
                    if not isinstance(details.get("pages"), list):
                        raise RuntimeError("Missing API page manifest")
                    apply_chapter_details(record, title_id, chapter_id, chapter, details)
                except (OSError, ValueError, RuntimeError, KeyError) as error:
                    print(f"Reader API unavailable for {chapter_id}: {error}; trying reader HTML", flush=True)
                    parse_chapter(record, title_id, chapter_id, chapter, Page(client.get(chapter["url"]).decode("utf-8")))
            except HTTPError as error:
                if error.code not in {404, 410}:
                    raise
                chapter["status"] = "unavailable"
            chapter["checked_generation"] = generation
            if len(record["chapters"]) > count:
                queue.extend(list(record["chapters"])[count:])
            write_json(path, record)
            processed += 1
            print(f"Chapter {chapter_id}: {chapter['status']}, {len(chapter['pages'])} page URLs", flush=True)
        record["chapters_scanned_generation"] = generation
        write_json(path, record)
    print(f"Processed {processed} title/reader requests", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Build a resumable MangaBall catalog from public API and HTML.")
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--title", action="append", help="Process only this title URL. Repeat for multiple titles.")
    stage = parser.add_mutually_exclusive_group()
    stage.add_argument("--titles-only", action="store_true")
    stage.add_argument("--chapters-only", action="store_true")
    stage.add_argument("--catalog-only", action="store_true", help="Collect title IDs and available catalog metadata only.")
    parser.add_argument("--discover-genres", action="store_true", help="Resume collecting public genre title URLs.")
    parser.add_argument("--refresh", action="store_true", help="Start a new API catalog scan and revisit title pages.")
    parser.add_argument("--limit", type=int, default=0, help="Maximum title, reader, or genre-page requests, or zero for unlimited.")
    parser.add_argument("--max-minutes", type=int, default=270)
    parser.add_argument("--delay", type=float, default=1)
    args = parser.parse_args()
    if args.limit < 0 or args.max_minutes <= 0 or not 0.5 <= args.delay < float("inf"):
        parser.error("Use a nonnegative limit, positive time budget, and delay of at least 0.5 seconds.")
    if args.title and (args.refresh or any(not route(url, "title") for url in args.title)):
        parser.error("--title requires MangaBall title URLs and cannot be combined with --refresh.")
    if args.discover_genres and (args.title or args.refresh or args.titles_only or args.chapters_only or args.catalog_only):
        parser.error("--discover-genres is a separate catalog discovery pass.")
    try:
        scrape(args)
    except (OSError, ValueError, RuntimeError, ET.ParseError) as error:
        print(f"Stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
