"""Public reading-source adapters and resumable catalog, chapter and reader passes."""
import argparse
import json
import re
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urljoin, urlsplit

from bs4 import BeautifulSoup

from http_client import NETWORK_ERRORS, stage_exit_code
from providers import Api, names
from scrape import read_json, write_json
from weebcentral import WeebCentral, site_link
import dot_hub

# Comix and ComicK adapters remain available for future use, but are not active crawl targets.
SOURCES = ("mangadex", "manganato", "weebcentral", *dot_hub.SOURCES)
MD = "https://api.mangadex.org"
COMICK = "https://api.comick.dev"
NATO = "https://www.manganato.gg"
SITEMAPS = {
    "comix": "https://comix.li/sitemap/index.xml",
    "comick": "https://comick.dev/sitemap.xml",
    "manganato": NATO + "/sitemap.xml",
}
TITLE_ROUTES = {"comix": "/title/", "comick": "/comic/", "manganato": "/manga/"}
RATINGS = [("contentRating[]", rating) for rating in ("safe", "suggestive", "erotica", "pornographic")]
MANGADEX_WINDOW = 5000
MANGADEX_MAX_WINDOW = 9500
COUNTRIES = {"japan": "manga", "jp": "manga", "ja": "manga", "kr": "manhwa", "ko": "manhwa",
             "cn": "manhua", "zh": "manhua", "hk": "manhua"}
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
SAFE_ID = re.compile(r"[A-Za-z0-9_.-]+")


def checked_id(value):
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value) or value in {".", ".."}:
        raise ValueError(f"Invalid source identifier {value!r}")
    return value


def title_file(data, source, identifier):
    return data / source / "titles" / checked_id(identifier)[:2] / f"{identifier}.json"


def reader_file(data, source, identifier):
    return data / source / "readers" / checked_id(identifier)[:2] / f"{identifier}.json"


def page_text(api, url):
    return api.request(url, accept="text/html")


def xml_locs(api, url):
    root = ET.fromstring(page_text(api, url))
    return [node.text for node in root.findall(".//{*}loc") if node.text]


def title_path(source, url):
    parsed = urlsplit(url)
    base_host = urlsplit(SITEMAPS[source]).hostname
    if parsed.scheme != "https" or parsed.hostname != base_host:
        return None
    match = re.fullmatch(re.escape(TITLE_ROUTES[source]) + r"([^/]+)/?", parsed.path)
    if match and source == "manganato" and match[1] == "home-sections":
        return None
    return match[1] if match else None


def localized(values):
    return list(dict.fromkeys(names(values)))


def preferred(values):
    if isinstance(values, dict):
        return values.get("en") or values.get("ja-ro") or next(iter(values.values()), None)
    return values


def links_from(values):
    if isinstance(values, str):
        return [values] if values.startswith(("https://", "http://")) else []
    if isinstance(values, dict):
        return [link for value in values.values() for link in links_from(value)]
    if isinstance(values, list):
        return [link for value in values for link in links_from(value)]
    return []


def provider_ids(links):
    """Only explicitly published IDs. Legacy all-digit MangaUpdates IDs are retained in raw data."""
    result = {}
    links = links or {}
    for key, provider in (("al", "anilist"), ("mal", "myanimelist"), ("mb", "mangabaka"), ("kt", "kitsu")):
        value = str(links.get(key) or "")
        if value.isascii() and value.isdecimal():
            result[provider] = value
    value = str(links.get("mu") or "")
    if re.fullmatch(r"[a-z0-9]+", value, re.I) and not value.isdecimal():
        result["mangaupdates"] = str(int(value, 36))
    value = str(links.get("md") or "")
    if UUID.fullmatch(value):
        result["mangadex"] = value.lower()
    return result


def source_record(identifier, title, url, *, details, aliases=(), kind=None, year=None,
                  author=None, links=None, **fields):
    return dict(id=checked_id(identifier), title=title, url=url, alternateTitles=localized(list(aliases)),
                type=kind, year=year, author=author, externalLinks=links_from(links),
                providerIds=provider_ids(links), details=details, **fields)


def decoded_names(value):
    if isinstance(value, str) and value.startswith("["):
        try:
            value = json.loads(value)
        except ValueError:
            pass
    return value


def dot_record(raw):
    identifier = dot_hub.native_id(raw["id"])
    links = {key: raw.get(field) for key, field in (("al", "anilist_id"), ("mal", "mal_id"), ("mb", "mangabaka_id"),
             ("kt", "kitsu_id"), ("mu", "mangaupdates_id"), ("md", "mangadex_id"))}
    row = source_record(identifier, raw.get("title"), f"{dot_hub.DOT}/manga/{identifier}", details=raw,
                        aliases=[raw.get("title_romanized"), raw.get("title_native"), raw.get("alt_titles")],
                        kind=COUNTRIES.get(str(raw.get("country_of_origin") or "").lower()), year=raw.get("year"),
                        author=decoded_names(raw.get("authors")), links=links, synopsis=raw.get("description"),
                        artist=decoded_names(raw.get("artists")), status=raw.get("status"), genres=raw.get("genres"),
                        coverNormal=raw.get("photo"))
    row["externalLinks"] = links_from(raw.get("source_url"))
    return row


def hub_record(raw):
    identifier = dot_hub.native_id(raw["id"])
    name = dot_hub.slug(raw["slug"])
    record = source_record(identifier, raw.get("title"), f"{dot_hub.HUB}/manga/{name}", details=raw,
                           aliases=[raw.get("alternativeTitle")], author=decoded_names(raw.get("author")),
                           artist=decoded_names(raw.get("artist")), genres=raw.get("genres"),
                           synopsis=raw.get("description"), status=raw.get("status"), coverNormal=raw.get("image"))
    if isinstance(raw.get("chapters"), list):
        record["chapters"] = hub_chapters(raw, record)
        record["chapterScan"] = {"cursor": None, "complete": True}
        record["chapterCoverage"] = "api"
    return record


def hub_chapters(raw, record):
    name = dot_hub.slug(raw["slug"])
    rows = []
    for chapter in raw["chapters"]:
        number = chapter["number"]
        chapter_slug = chapter.get("slug") or f"chapter-{number}"
        if not isinstance(chapter_slug, str) or not re.fullmatch(r"chapter--?\d+(?:\.\d+)?", chapter_slug):
            chapter_slug = f"chapter-{number}"
        if not re.fullmatch(r"chapter--?\d+(?:\.\d+)?", chapter_slug):
            raise ValueError("Invalid MangaHub chapter route")
        url = f"{dot_hub.HUB}/chapter/{name}/{chapter_slug}"
        details = {**chapter, "manga_id": record["id"], "manga_slug": name}
        rows.append(chapter_row(dot_hub.native_id(chapter["id"]), url, details, number, chapter.get("title"), chapter.get("date")))
    return rows


def catalog_dot_hub(api, source, data, deadline, limit, refresh):
    path = data / source / "catalog.json"
    state = read_json(path, {"titles": {}, "cursor": {}, "complete": False})
    if refresh:
        state.update(cursor={}, complete=False)
        state.pop("last_error", None)
        write_json(path, state)
    count = 0
    while not state["complete"] and time.monotonic() < deadline and (not limit or count < limit):
        cursor = state["cursor"] or {}
        try:
            rows, next_cursor, total = dot_hub.catalog_page(api, source, cursor)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            state["last_error"] = str(error)
            write_json(path, state)
            raise
        rejected = []
        for index, raw in enumerate(rows):
            try:
                row = dot_record(raw) if source == "mangadot" else hub_record(raw)
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                rejected.append({"index": index, "error": str(error), "row": raw})
                continue
            identifier = row["id"]
            state["titles"][identifier] = row["url"]
            target = title_file(data, source, identifier)
            previous = read_json(target, {})
            if previous.get("detailGeneration", -1) >= 0:
                previous["catalogDetails"] = raw
                write_json(target, previous)
            elif row.get("title"):
                row["detailGeneration"] = -1
                save_title(data, source, row)
            else:
                write_json(target, {**previous, **row, "detailGeneration": -1, "availability": "retry"})
        if rejected:
            index = cursor.get("page", cursor.get("offset", 0))
            write_json(data / source / "rejected" / f"{index}.json", rejected)
            print(f"{source}: {len(rejected)} malformed catalog rows retained for review", flush=True)
        if source == "mangahub" and next_cursor is None and len(state["titles"]) < total and cursor.get("mode", "ALPHABET") == "ALPHABET":
            next_cursor = {"offset": 0, "mode": "POPULAR"}
            print("MangaHub: reconciling missing catalog IDs in popularity order", flush=True)
        state.update(cursor=next_cursor, complete=next_cursor is None, reported_total=total,
                     coverage_gap=max(0, total - len(state["titles"])))
        state.pop("last_error", None)
        write_json(path, state)
        count += 1
        print(f"{source} catalog: {len(state['titles'])} unique title IDs; next {next_cursor}", flush=True)


def reconcile_catalog(api, source, data, deadline, limit, refresh=False):
    if source not in dot_hub.SOURCES:
        raise ValueError("Catalog reconciliation supports MangaDot and MangaHub")
    catalog_path = data / source / "catalog.json"
    catalog = read_json(catalog_path, {})
    if not catalog.get("complete"):
        raise RuntimeError(f"Finish the {source} catalog scan before reconciliation")
    path = data / source / "reconcile.json"
    state = read_json(path, {})
    if refresh:
        state = {}
    if state.get("complete"):
        return
    if not state:
        state = {"complete": False, "processed": 0, "recovered": 0,
                 "initial_count": len(catalog["titles"]), "cursor": {"order": "asc", "page": 1} if source == "mangadot" else {"last_id": 0}}
        write_json(path, state)

    def add_records(rows):
        recovered = 0
        rejected = []
        for raw in rows:
            try:
                row = dot_record(raw) if source == "mangadot" else hub_record(raw)
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                rejected.append({"row": raw, "error": str(error)})
                continue
            identifier = row["id"]
            if identifier in catalog["titles"]:
                continue
            row["detailGeneration"] = -1
            if row.get("title"):
                save_title(data, source, row)
            else:
                write_json(title_file(data, source, identifier), {**row, "availability": "retry"})
            catalog["titles"][identifier] = row["url"]
            recovered += 1
        if rejected:
            write_json(data / source / "reconcile-rejected" / f"{state['processed']}.json", rejected)
            print(f"{source} reconciliation: retained {len(rejected)} invalid rows for review", flush=True)
        return recovered

    try:
        if source == "mangahub" and "maximum_id" not in state:
            latest, _, total = dot_hub.catalog_page(api, source, {"mode": "LATEST", "offset": 0})
            newest, _, _ = dot_hub.catalog_page(api, source, {"mode": "NEW", "offset": 0})
            state["recovered"] += add_records(latest + newest)
            licensed = dot_hub.hub_licensed_ids(api)
            state["licensed_unindexed"] = sorted(licensed - catalog["titles"].keys(), key=int)
            state["maximum_id"] = max(int(identifier) for identifier in catalog["titles"].keys() | licensed)
            catalog["reported_total"] = total
            catalog["coverage_gap"] = max(0, total - len(catalog["titles"]))
            write_json(catalog_path, catalog)
            write_json(path, state)
        count = 0
        while time.monotonic() < deadline and (not limit or count < limit) and not state["complete"]:
            if source == "mangadot":
                rows, cursor, total = dot_hub.catalog_page(api, source, state["cursor"])
                catalog["reported_total"] = total
                checked = len(rows)
            else:
                start = state["cursor"]["last_id"] + 1
                maximum = state["maximum_id"]
                candidates = []
                for identifier in range(start, maximum + 1):
                    if str(identifier) not in catalog["titles"]:
                        candidates.append(identifier)
                        if len(candidates) == 50:
                            break
                if not candidates:
                    state["complete"] = True
                    state["cursor"] = None
                    state.pop("last_error", None)
                    write_json(path, state)
                    break
                rows = dot_hub.hub_lookup_ids(api, candidates)
                checked = len(candidates)
                cursor = {"last_id": candidates[-1]} if candidates[-1] < maximum else None
                returned = {dot_hub.native_id(row["id"]) for row in rows}
                unresolved = [str(identifier) for identifier in candidates if str(identifier) not in returned]
                state.setdefault("unresolved", []).extend(unresolved)
                state["unresolved_ids"] = len(state["unresolved"])
            added = add_records(rows)
            if source == "mangahub":
                state["licensed_unindexed"] = [identifier for identifier in state.get("licensed_unindexed", []) if identifier not in catalog["titles"]]
            state.update(cursor=cursor, complete=cursor is None, processed=state["processed"] + checked,
                         recovered=state["recovered"] + added)
            state.pop("last_error", None)
            catalog["coverage_gap"] = max(0, (catalog.get("reported_total") or 0) - len(catalog["titles"]))
            write_json(catalog_path, catalog)
            write_json(path, state)
            count += 1
            print(f"{source} reconciliation: {state['processed']} checked, {state['recovered']} recovered, "
                  f"{len(catalog['titles'])} indexed, reported gap {catalog['coverage_gap']}", flush=True)
    except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
        state["last_error"] = str(error)
        write_json(path, state)
        raise


def mangadex_record(row):
    a = row["attributes"]
    identifier = row["id"]
    authors = [rel["attributes"]["name"] for rel in row.get("relationships", [])
               if rel["type"] == "author" and rel.get("attributes", {}).get("name")]
    aliases = localized(a.get("title")) + localized(a.get("altTitles"))
    metadata = source_record(identifier, preferred(a["title"]), "https://mangadex.org/title/" + identifier,
                             details=row, aliases=aliases, kind=COUNTRIES.get(a.get("originalLanguage")),
                             year=a.get("year"), author=authors, links=a.get("links"),
                             synopsis=preferred(a.get("description")), status=a.get("status"),
                             genres=[preferred(tag["attributes"]["name"]) for tag in a.get("tags", [])])
    cover = next((rel.get("attributes", {}).get("fileName") for rel in row.get("relationships", [])
                  if rel["type"] == "cover_art"), None)
    if cover:
        metadata["coverNormal"] = f"https://uploads.mangadex.org/covers/{identifier}/{cover}"
    return metadata


def comick_record(api, url, slug):
    body = api.request(COMICK + "/comic/" + quote(slug, safe=""))
    comic = body["comic"]
    links = comic.get("links") or {}
    return source_record(comic["hid"], comic["title"], url, details=body,
                         aliases=[item.get("title") for item in comic.get("md_titles") or []],
                         kind=COUNTRIES.get(comic.get("country")), year=comic.get("year"),
                         author=body.get("authors"), links=links, synopsis=comic.get("desc"),
                         status=comic.get("status"))


def comix_record(api, url, slug):
    soup = BeautifulSoup(page_text(api, url), "html.parser")
    script = soup.select_one('script#initial-data[type="application/json"]')
    if script is None:
        raise RuntimeError(f"Comix title data unavailable at {url}")
    state = json.loads(script.string or script.get_text())
    hid = slug.split("-", 1)[0]
    raw = state["queries"][json.dumps(["manga", "detail", hid], separators=(",", ":"))]
    if raw.get("hid") != hid:
        raise RuntimeError("Comix title ID mismatch")
    chapters = {}
    for key in ("firstChapterUrl", "latestChapterUrl"):
        link = raw.get(key)
        match = re.search(r"/([0-9]+)-(?:chapter|ch)-([^/?]+)", link or "")
        if match:
            chapters[match[1]] = {"id": match[1], "name": f"Chapter {match[2]}",
                                  "chapterNumber": match[2], "url": urljoin(url, link)}
    return source_record(hid, raw["title"], url, details=raw, aliases=raw.get("altTitles") or [],
                         kind=raw.get("type"), year=raw.get("year"), author=raw.get("authors"),
                         links=raw.get("links"), synopsis=raw.get("synopsis"), status=raw.get("status"),
                         chapters=list(chapters.values()), chapterCoverage="partial_public_links")


def manganato_record(api, url, slug):
    soup = BeautifulSoup(api.request(url, accept="text/html", pause_on_forbidden=False), "html.parser")
    heading = soup.select_one("h1")
    marker = soup.select_one("#chapter-list-container[data-comic-slug]")
    if not heading or not marker or marker["data-comic-slug"] != slug:
        raise RuntimeError(f"MangaNato title data unavailable at {url}")
    if not heading.get_text(" ", strip=True):
        raise ValueError(f"MangaNato returned an empty title at {url}")
    values = {}
    for label in soup.select("p"):
        key = label.get_text(" ", strip=True).rstrip(":").lower()
        if key in {"author(s)", "status", "alternative", "alternative name", "alternative names", "released", "year"}:
            text = label.parent.get_text(" ", strip=True)
            values.setdefault(key, text.removeprefix(label.get_text(" ", strip=True)).strip())
    desc = soup.select_one('meta[property="og:description"]')
    synopsis = soup.select_one("#contentBox")
    if synopsis:
        for synopsis_heading in synopsis.select("h2"):
            synopsis_heading.decompose()
    cover = soup.select_one('meta[property="og:image"]')
    genres = [item.get_text(" ", strip=True) for item in soup.select(".genre-list a")]
    return source_record(slug, heading.get_text(" ", strip=True), url, details=values,
                         aliases=[values.get("alternative") or values.get("alternative name") or
                                  values.get("alternative names")], author=values.get("author(s)"),
                         year=values.get("released") or values.get("year"), status=values.get("status"),
                         synopsis=synopsis.get_text(" ", strip=True) if synopsis else desc.get("content") if desc else None,
                         genres=genres, coverNormal=cover.get("content") if cover else None)


def save_title(data, source, row):
    if not row.get("title"):
        raise ValueError("Source returned a title without its name")
    path = title_file(data, source, row["id"])
    previous = read_json(path, {})
    chapters = {ch["id"]: ch for ch in previous.get("chapters", [])}
    chapters.update((ch["id"], ch) for ch in row.get("chapters", []))
    if chapters:
        row["chapters"] = list(chapters.values())
    write_json(path, {**previous, **row})


def next_time_window(cursor):
    timestamp = cursor.get("last_created_at")
    if not timestamp:
        return None
    last = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    since = (last - timedelta(seconds=1)).replace(tzinfo=None).isoformat(timespec="seconds")
    if cursor.get("since") and since <= cursor["since"]:
        return None
    return {"since": since, "offset": 0}


def advance_time(cursor, rows, total, *, key="createdAt"):
    """Overlap the MangaDex time windows by one second to retain timestamp ties."""
    offset = cursor.get("offset", 0)
    if offset + len(rows) >= total:
        return None
    if not rows:
        raise RuntimeError("MangaDex returned an empty nonterminal page")
    updated = {**cursor, "offset": offset + len(rows), "last_created_at": rows[-1]["attributes"][key]}
    if updated["offset"] < MANGADEX_WINDOW:
        return updated
    rollover = next_time_window(updated)
    if rollover:
        return rollover
    if updated["offset"] < MANGADEX_MAX_WINDOW:
        return updated
    raise RuntimeError("MangaDex time window cannot advance safely")


class MangaDexBadRequest(RuntimeError):
    pass


def mangadex_page(api, endpoint, cursor, limit, includes):
    params = [("limit", limit), ("offset", cursor.get("offset", 0)), ("order[createdAt]", "asc")]
    params += RATINGS + [("includes[]", item) for item in includes]
    if cursor.get("since"):
        params.append(("createdAtSince", cursor["since"]))
    for attempt in range(3):
        try:
            payload = api.request(MD + endpoint, params=params)
            break
        except HTTPError as error:
            if error.code != 400:
                raise
            try:
                body = json.loads(error.read(2000))
                reason = "; ".join(str(item.get("detail") or item.get("title") or "")
                                   for item in body.get("errors", []) if isinstance(item, dict))
            except (ValueError, AttributeError):
                reason = ""
            print(f"MangaDex HTTP 400 at {cursor}: {reason[:400] or 'Bad Request'}", flush=True)
            if attempt == 2:
                raise MangaDexBadRequest(f"MangaDex HTTP 400 at {cursor}") from error
            error.close()
            time.sleep((attempt + 1) * 5)
    if payload.get("result") != "ok" or not isinstance(payload.get("data"), list):
        raise RuntimeError("Unexpected MangaDex collection")
    return payload["data"], advance_time(cursor, payload["data"], payload["total"]), payload["total"]


def catalog_dex(api, data, deadline, limit, refresh=False):
    path = data / "mangadex" / "catalog.json"
    state = read_json(path, {"cursor": {"offset": 0}, "complete": False, "titles": {}})
    state.setdefault("titles", {})
    if refresh:
        state.update(cursor={"offset": 0}, complete=False)
        write_json(path, state)
    count = 0
    while not state["complete"] and time.monotonic() < deadline and (not limit or count < limit):
        try:
            rows, cursor, total = mangadex_page(api, "/manga", state["cursor"], 100, ["author", "artist", "cover_art"])
        except MangaDexBadRequest as error:
            rollover = next_time_window(state["cursor"])
            if not rollover:
                state["last_error"] = str(error)
                write_json(path, state)
                raise
            state["cursor"] = rollover
            write_json(path, state)
            print(f"Resuming MangaDex from the last saved timestamp: {rollover}", flush=True)
            continue
        except (OSError, RuntimeError) as error:
            state["last_error"] = str(error)
            write_json(path, state)
            raise
        if not state["cursor"].get("since"):
            state["reported_total"] = total
        for row in rows:
            record = mangadex_record(row)
            record["detailGeneration"] = state.get("detail_generation", 0)
            save_title(data, "mangadex", record)
            state["titles"][record["id"]] = record["url"]
        state.update(cursor=cursor, complete=cursor is None)
        state.pop("last_error", None)
        write_json(path, state)
        count += 1
        print(f"MangaDex catalog: {len(state['titles'])} unique title IDs; next {cursor}", flush=True)


def catalog_sitemap(api, source, data, deadline, limit, refresh=False):
    path = data / source / "catalog.json"
    state = read_json(path, None)
    if state is None or refresh:
        origin = urlsplit(SITEMAPS[source]).hostname
        shards = [url for url in xml_locs(api, SITEMAPS[source]) if urlsplit(url).hostname == origin]
        if source == "manganato":
            shards = [url for url in shards if re.fullmatch(r"/sitemap-comic-\d+\.xml", urlsplit(url).path)]
        if not shards:
            raise RuntimeError(f"No {source} sitemap shards")
        state = {"shards": shards, "shard": 0, "complete": False,
                 "titles": (state or {}).get("titles", {}),
                 "detail_generation": (state or {}).get("detail_generation", 0)}
        write_json(path, state)
    count = 0
    while not state["complete"] and time.monotonic() < deadline and (not limit or count < limit):
        shard = state["shard"]
        if shard >= len(state["shards"]):
            state["complete"] = True
            write_json(path, state)
            return
        urls = xml_locs(api, state["shards"][shard])
        entries = {identifier: url for url in urls if (identifier := title_path(source, url))}
        if source == "manganato" and not entries:
            raise RuntimeError(f"Empty MangaNato title sitemap: {state['shards'][shard]}")
        state.setdefault("titles", {}).update(entries)
        state.update(shard=shard + 1, complete=shard + 1 >= len(state["shards"]))
        write_json(path, state)
        count += 1
        print(f"{source} sitemap {shard + 1}/{len(state['shards'])}: {len(state['titles'])} unique IDs", flush=True)


def catalog_weeb(api, data, deadline, limit, refresh=False):
    source = "weebcentral"
    weeb = WeebCentral(api)
    path = data / source / "catalog.json"
    state = read_json(path, {"offset": 0, "sitemap_attempted": False, "complete": False, "titles": {}})
    state.setdefault("titles", {})
    if refresh:
        state.update(offset=0, sitemap_attempted=False, complete=False, search_ids=[])
        state.pop("previous_page_ids", None)
        write_json(path, state)
    count = 0
    if not state.get("sitemap_attempted") and time.monotonic() < deadline and (not limit or count < limit):
        try:
            entries = dict(link for url in xml_locs(api, "https://weebcentral.com/sitemap.xml")
                           if (link := site_link(url, "series")))
            if not entries:
                raise RuntimeError("WeebCentral sitemap contains no series IDs")
            state["titles"].update(entries)
            state["sitemap_total"] = len(entries)
            state.pop("sitemap_error", None)
            print(f"WeebCentral sitemap: {len(entries)} unique series IDs", flush=True)
        except (OSError, ValueError, RuntimeError, ET.ParseError) as error:
            state["sitemap_error"] = str(error)
            print(f"WeebCentral sitemap unavailable; using alphabetical search: {error}", flush=True)
        state["sitemap_attempted"] = True
        write_json(path, state)
        count += 1
    while not state["complete"] and time.monotonic() < deadline and (not limit or count < limit):
        offset = state["offset"]
        rows = weeb.browse(offset, sort="Alphabet", order="Ascending")
        page_ids = sorted({row["id"] for row in rows})
        if rows and page_ids == state.get("previous_page_ids"):
            raise RuntimeError(f"WeebCentral repeated catalog results at offset {offset}")
        write_json(data / source / "alphabetical-search" / f"{offset}.json", rows)
        if not rows:
            state["complete"] = True
            state["search_unique"] = len(state.get("search_ids", []))
        else:
            state["titles"].update((row["id"], row["url"]) for row in rows)
            state["search_ids"] = sorted(set(state.get("search_ids", [])) | set(page_ids))
            state.update(offset=offset + 32, previous_page_ids=page_ids)
        write_json(path, state)
        count += 1
        print(f"WeebCentral search offset {offset}: {len(rows)} rows, {len(state['titles'])} unique IDs", flush=True)


class WorkBudget:
    def __init__(self, deadline, limit):
        self.deadline = deadline
        self.limit = limit
        self.count = 0
        self.stopped = False
        self.lock = threading.Lock()

    def available(self):
        with self.lock:
            return not self.stopped and time.monotonic() < self.deadline and (not self.limit or self.count < self.limit)

    def reserve(self):
        with self.lock:
            if self.stopped or time.monotonic() >= self.deadline or (self.limit and self.count >= self.limit):
                return False
            self.count += 1
            return True

    def stop(self):
        with self.lock:
            self.stopped = True


def process_titles(items, process, budget, workers):
    """Keep only a bounded number of independent title operations in flight."""
    if workers == 1:
        for item in items:
            if not budget.available():
                break
            process(item)
        return
    items = iter(items)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = set()

        def submit_next():
            if budget.available():
                try:
                    item = next(items)
                except StopIteration:
                    return
                pending.add(pool.submit(process, item))

        for _ in range(workers):
            submit_next()
        try:
            while pending:
                completed, pending = wait(pending, return_when=FIRST_COMPLETED)
                for future in completed:
                    future.result()
                for _ in completed:
                    submit_next()
        except BaseException:
            budget.stop()
            for future in pending:
                future.cancel()
            raise


def catalog_details(api, source, data, deadline, limit, wanted, refresh=False, workers=1):
    catalog_path = data / source / "catalog.json"
    state = read_json(catalog_path, {"titles": {}})
    if not state.get("complete"):
        raise RuntimeError(f"{source} catalog discovery is incomplete; finish the catalog stage first")
    if source == "manganato" and "home-sections" in state["titles"]:
        url = state["titles"].pop("home-sections")
        state.setdefault("excluded", {})["home-sections"] = {"url": url, "reason": "Site homepage fragment with empty title"}
        write_json(catalog_path, state)
    if refresh:
        state["detail_generation"] = state.get("detail_generation", 0) + 1
        write_json(catalog_path, state)
    generation = state.get("detail_generation", 0)
    budget = WorkBudget(deadline, limit)
    forbidden = None
    confirmation = None
    if source == "manganato":
        # A known accessible title can confirm whether a 403 is record-specific.
        # Keep the requests serial so the confirmation cannot race other titles.
        workers = 1

    def defer_title(path, existing, identifier, url, error):
        attempts = (existing.get("detailAttempts", 0) if existing.get("detailGeneration") == generation else 0) + 1
        write_json(path, {**existing, "id": identifier, "url": url, "availability": "unresolved" if attempts >= 3 else "retry",
                          "detailError": str(error), "detailAttempts": attempts, "detailGeneration": generation})
        print(f"{source} title {identifier} deferred: {error}", flush=True)

    def confirm_access(rejected):
        if confirmation is None or not budget.reserve():
            raise rejected[-1]
        identifier, url = confirmation
        print(f"MangaNato HTTP 403 at {rejected[3]}; checking saved title {url}", flush=True)
        manganato_record(api, url, identifier)
        defer_title(*rejected)

    def collect(item):
        nonlocal forbidden, confirmation
        identifier, url = item
        path = title_file(data, source, identifier)
        existing = read_json(path, {})
        if (existing.get("title") or existing.get("availability") in {"unavailable", "unresolved"}) and existing.get("detailGeneration", 0) == generation and existing.get("availability") != "retry":
            if source == "manganato" and existing.get("title") and existing.get("availability") not in {"unavailable", "unresolved"}:
                confirmation = (identifier, url)
            return
        if not budget.reserve():
            return
        try:
            if source == "mangadex":
                response = api.request(f"{MD}/manga/{identifier}", params=[("includes[]", item) for item in
                                                                         ("author", "artist", "cover_art")])
                row = mangadex_record(response["data"])
            elif source == "weebcentral":
                row = WeebCentral(api).detail(identifier)
            elif source == "mangadot":
                row = dot_record(dot_hub.dot_detail(api, identifier))
            elif source == "mangahub":
                row = hub_record(dot_hub.hub_detail(api, identifier, url))
            else:
                row = manganato_record(api, url, identifier)
            row.update(detailGeneration=generation, availability="available", detailAttempts=0)
            row["detailError"] = None
            save_title(data, source, row)
            if source == "manganato":
                confirmation = (identifier, url)
            if forbidden is not None:
                defer_title(*forbidden)
                forbidden = None
        except HTTPError as error:
            if forbidden is not None:
                raise RuntimeError(f"MangaNato access check also failed at {url}: {error}") from error
            if source == "manganato" and error.code == 403 and not wanted:
                rejected = (path, existing, identifier, url, error)
                if confirmation is not None:
                    confirm_access(rejected)
                else:
                    forbidden = rejected
                    print(f"MangaNato HTTP 403 at {url}; checking the next pending title", flush=True)
                return
            if error.code not in {404, 410}:
                raise
            write_json(path, {**existing, "id": identifier, "url": url, "availability": "unavailable",
                              "detailGeneration": generation})
        except (KeyError, TypeError, ValueError) as error:
            if forbidden is not None:
                raise RuntimeError(f"MangaNato access check returned invalid title data at {url}: {error}") from error
            defer_title(path, existing, identifier, url, error)
        print(f"{source} title details {identifier}", flush=True)

    items = ((identifier, url) for identifier, url in state["titles"].items() if not wanted or identifier == wanted)
    process_titles(items, collect, budget, workers)
    if forbidden is not None:
        # When only rejected records remain, confirm access with a saved title.
        confirm_access(forbidden)


def chapter_row(identifier, url, details, number=None, name=None, date=None, language=None):
    return dict(id=checked_id(identifier), url=url, chapterNumber=number, name=name,
                date=date, language=language, details=details)


def chapter_page(api, source, record, cursor):
    identifier = record["id"]
    if source == "mangadot":
        rows = []
        for raw in dot_hub.dot_chapters(api, identifier):
            native = dot_hub.native_id(raw["id"])
            kind = checked_id(raw["source"])
            url = f"{dot_hub.DOT}/chapter/{native}?source={quote(kind, safe='')}"
            rows.append(chapter_row(f"{kind}--{native}", url, {**raw, "manga_id": identifier},
                                    raw.get("chapter_number"), raw.get("chapter_title"), raw.get("date_added"), raw.get("language")))
        return rows, None, "api"
    if source == "mangahub":
        raw = dot_hub.hub_detail(api, identifier, record["url"])
        return hub_chapters(raw, record), None, "api"
    if source == "mangadex":
        try:
            rows, next_cursor, _ = mangadex_page(api, f"/manga/{identifier}/feed", cursor, 500, ["scanlation_group"])
        except MangaDexBadRequest:
            rollover = next_time_window(cursor)
            if not rollover:
                raise
            return [], rollover, "api"
        return [chapter_row(row["id"], "https://mangadex.org/chapter/" + row["id"], row,
                            row["attributes"].get("chapter"), row["attributes"].get("title"),
                            row["attributes"].get("publishAt"), row["attributes"].get("translatedLanguage"))
                for row in rows], next_cursor, "api"
    if source == "comick":
        page = cursor.get("page", 1)
        result = api.request(f"{COMICK}/comic/{identifier}/chapters", params={"limit": 100, "page": page})
        rows = result["chapters"]
        actual_limit = result["limit"]
        more = page * actual_limit < result["total"]
        if more and not rows:
            raise RuntimeError("ComicK returned an empty nonterminal chapter page")
        return [chapter_row(row["hid"], record["url"] + "/" + row["hid"], row, row.get("chap"),
                            row.get("title"), row.get("publish_at"), row.get("lang")) for row in rows], (
            {"page": page + 1} if more else None), "api"
    if source == "manganato":
        offset = cursor.get("offset", 0)
        result = api.request(f"{NATO}/api/manga/{identifier}/chapters", params={"offset": offset, "limit": 50})["data"]
        rows, pagination = result["chapters"], result["pagination"]
        if pagination["has_more"] and not rows:
            raise RuntimeError("MangaNato returned an empty nonterminal chapter page")
        return [chapter_row(identifier + "--" + row["chapter_slug"],
                            f"{NATO}/manga/{identifier}/{row['chapter_slug']}", row,
                            row.get("chapter_num"), row.get("chapter_name"), row.get("updated_at")) for row in rows], (
            {"offset": offset + len(rows)} if pagination["has_more"] else None), "api"
    if source == "weebcentral":
        return WeebCentral(api).chapters(identifier), None, "public_html"
    return record.get("chapters", []), None, "partial_public_links"


def catalog_chapters(api, source, data, deadline, limit, wanted, workers=1):
    budget = WorkBudget(deadline, limit)

    def collect(path):
        record = read_json(path, {})
        if record.get("availability") == "unavailable":
            return
        state = record.get("chapterScan") or {"cursor": {}, "complete": False}
        if state["complete"]:
            return
        chapters = {row["id"]: row for row in record.get("chapters", [])}
        while not state["complete"]:
            if not budget.reserve():
                return
            try:
                rows, cursor, coverage = chapter_page(api, source, record, state["cursor"])
            except HTTPError as error:
                if error.code not in {404, 410}:
                    raise
                state["complete"] = True
                record.update(chapterScan=state, chapterCoverage="unavailable")
                write_json(path, record)
                break
            except (KeyError, TypeError, ValueError) as error:
                attempts = state.get("attempts", 0) + 1
                state.update(attempts=attempts, complete=attempts >= 3)
                record["chapterError"] = str(error)
                record["chapterScan"] = state
                if state["complete"]:
                    record["chapterCoverage"] = "unresolved"
                write_json(path, record)
                print(f"{source} chapters {record['id']} deferred: {error}", flush=True)
                break
            chapters.update((row["id"], row) for row in rows)
            state.update(cursor=cursor, complete=cursor is None, attempts=0)
            record.update(chapters=list(chapters.values()), chapterScan=state, chapterCoverage=coverage,
                          chapterError=None)
            write_json(path, record)
            print(f"{source} chapters {record['id']}: {len(chapters)} releases, {coverage}", flush=True)

    paths = (path for path in sorted((data / source / "titles").glob("*/*.json")) if not wanted or path.stem == wanted)
    process_titles(paths, collect, budget, workers)


def page_manifest(api, source, chapter, *, resolve_dex=False):
    identifier = chapter["id"]
    if source == "mangadot":
        return dot_hub.dot_reader(api, chapter)
    if source == "mangahub":
        return dot_hub.hub_reader(api, chapter)
    if source == "mangadex":
        resolver = f"{MD}/at-home/server/{identifier}"
        external = chapter.get("details", {}).get("attributes", {}).get("externalUrl")
        if external:
            return {"status": "external", "sources": [external], "pages": []}
        if not resolve_dex:
            return {"status": "on_demand", "resolver": resolver, "pages": []}
        result = api.request(resolver)
        if result.get("result") != "ok":
            raise RuntimeError("MangaDex at-home response unavailable")
        manifest = result["chapter"]
        base = result["baseUrl"].rstrip("/")
        return {"status": "temporary", "resolver": resolver, "resolvedAt": datetime.now().isoformat(),
                "pages": [f"{base}/data/{manifest['hash']}/{name}" for name in manifest["data"]],
                "dataSaverPages": [f"{base}/data-saver/{manifest['hash']}/{name}" for name in manifest.get("dataSaver", [])]}
    if source == "comick":
        result = api.request(f"{COMICK}/chapter/{identifier}")
        raw = result["chapter"]
        pages = ["https://meo.comick.pictures/" + item["b2key"].lstrip("/") for item in raw.get("md_images") or []
                 if item.get("b2key")]
        external = result.get("externalUrl")
        return {"status": "available" if pages else "external" if external else "unavailable",
                "pages": pages, "sources": [external] if external else []}
    if source == "manganato":
        url = chapter["url"]
        if urlsplit(url).hostname != urlsplit(NATO).hostname:
            raise RuntimeError("Unexpected MangaNato reader host")
        soup = BeautifulSoup(page_text(api, url), "html.parser")
        images = soup.select(".container-chapter-reader img[src]")
        pages = [image["src"] for image in images]
        sources = [{"primary": image["src"],
                    "alternates": [link for link in dict.fromkeys(re.findall(r"https?://[^\s'\";]+", image.get("onerror", "")))
                                   if link != image["src"]]} for image in images]
        return {"status": "available" if pages else "unavailable", "pages": pages, "pageSources": sources}
    if source == "weebcentral":
        url = f"https://weebcentral.com/chapters/{identifier}/images?is_prev=False&current_page=1&reading_style=long_strip"
        soup = BeautifulSoup(page_text(api, url), "html.parser")
        pages = [image["src"] for image in soup.select("img[src]") if re.fullmatch(r"Page \d+", image.get("alt", ""), re.I)]
        return {"status": "available" if pages else "unavailable", "pages": pages}
    return {"status": "public_link_only", "pages": []}


def catalog_readers(api, source, data, deadline, limit, wanted, chapter_id, workers=1):
    budget = WorkBudget(deadline, limit)
    if source == "mangadex" and chapter_id:
        if not UUID.fullmatch(chapter_id):
            raise ValueError("Use a MangaDex chapter UUID")
        print(json.dumps(page_manifest(api, source, {"id": chapter_id}, resolve_dex=True)))
        return
    def collect(path):
        record = read_json(path, {})
        chapters = record.get("chapters", [])
        if not chapters:
            return
        saved_scan = record.get("readerScan", {})
        if not chapter_id and saved_scan.get("complete") and saved_scan.get("chapter_count") == len(chapters):
            return
        stats = {"chapter_count": len(chapters), "checked": 0, "available": 0, "on_demand": 0,
                 "external": 0, "unavailable": 0, "unresolved": 0, "page_urls": 0, "complete": False}

        def save_scan():
            if not chapter_id:
                stats["complete"] = stats["checked"] == len(chapters)
                record["readerScan"] = stats
                write_json(path, record)

        def tally(manifest):
            status = manifest.get("status")
            if status and status != "retry":
                stats["checked"] += 1
                key = {"available": "available", "temporary": "available", "on_demand": "on_demand",
                       "external": "external", "public_link_only": "external", "unavailable": "unavailable",
                       "unresolved": "unresolved"}.get(status)
                if key:
                    stats[key] += 1
                stats["page_urls"] += len(manifest.get("pages") or [])

        for chapter in chapters:
            identifier = chapter["id"]
            if chapter_id and identifier != chapter_id:
                continue
            target = reader_file(data, source, identifier)
            existing = read_json(target, {})
            if existing.get("status") and existing.get("status") != "retry" and not chapter_id:
                tally(existing)
                continue
            if not budget.reserve():
                save_scan()
                return
            try:
                manifest = page_manifest(api, source, chapter)
            except HTTPError as error:
                if error.code not in {404, 410}:
                    save_scan()
                    raise
                manifest = {"status": "unavailable", "pages": [], "error": str(error)}
            except (KeyError, TypeError, ValueError) as error:
                attempts = existing.get("attempts", 0) + 1
                manifest = {"status": "unresolved" if attempts >= 3 else "retry", "pages": [], "error": str(error), "attempts": attempts}
            except (OSError, RuntimeError):
                save_scan()
                raise
            write_json(target, {"source": source, "chapterId": identifier, "titleId": record["id"],
                                "url": chapter.get("url"), **manifest})
            tally(manifest)
            print(f"{source} reader {identifier}: {manifest['status']}, {len(manifest['pages'])} pages", flush=True)
            if chapter_id:
                budget.stop()
                return
        save_scan()
    paths = (path for path in sorted((data / source / "titles").glob("*/*.json")) if not wanted or path.stem == wanted)
    process_titles(paths, collect, budget, 1 if chapter_id else workers)
    if chapter_id and not budget.count:
        raise RuntimeError("Chapter was not found in saved title records")


def probe_new_source(api, source, data):
    """Check each public endpoint from the current worker with no catalog reset."""
    if source not in dot_hub.SOURCES:
        raise ValueError("The connectivity probe supports MangaDot and MangaHub")
    results = {}

    def check(name, action):
        try:
            result = action()
            if result.get("rows", 1) <= 0 or result.get("pages", 1) <= 0:
                raise RuntimeError("Probe returned no rows or page references")
            results[name] = {"ok": True, **result}
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as error:
            results[name] = {"ok": False, "error": str(error), "http_status": getattr(error, "code", None)}
        print(f"{source} probe {name}: {results[name]}", flush=True)

    check("catalog", lambda: {"rows": len(dot_hub.catalog_page(api, source, {})[0])})
    if source == "mangadot":
        identifier = "504"
        url = f"{dot_hub.DOT}/manga/{identifier}"
        chapter = chapter_row("user--3583947", f"{dot_hub.DOT}/chapter/3583947?source=user",
                              {"id": 3583947, "source": "user", "manga_id": identifier})
        check("details", lambda: {"title_id": dot_record(dot_hub.dot_detail(api, identifier))["id"]})
    else:
        identifier = "81200"
        name = "i-the-horse-keeper-of-the-heavenly-horses"
        url = f"{dot_hub.HUB}/manga/{name}"
        chapter = chapter_row("2674963", f"{dot_hub.HUB}/chapter/{name}/chapter-15",
                              {"manga_id": identifier, "manga_slug": name}, 15)
        check("details", lambda: {"title_id": hub_record(dot_hub.hub_detail(api, identifier, url))["id"]})
    check("chapters", lambda: {"rows": len(chapter_page(api, source, {"id": identifier, "url": url}, {})[0])})
    check("reader", lambda: {"pages": len(page_manifest(api, source, chapter)["pages"])})
    write_json(data / source / "probe.json", {"source": source, "results": results,
                                             "all_ok": all(result["ok"] for result in results.values())})
    if not all(result["ok"] for result in results.values()):
        raise RuntimeError(f"{source} hosted connectivity probe had failures")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=SOURCES, required=True)
    parser.add_argument("--stage", choices=("catalog", "reconcile", "details", "chapters", "pages", "probe"), default="catalog")
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--max-minutes", type=int, default=90)
    parser.add_argument("--title-id")
    parser.add_argument("--chapter-id")
    parser.add_argument("--refresh", action="store_true", help="Restart catalog discovery or revisit title details.")
    parser.add_argument("--workers", type=int, default=3, help="Parallel independent titles (1?4).")
    parser.add_argument("--request-interval", type=float, default=0.75, help="Shared minimum seconds between request starts.")
    args = parser.parse_args()
    if args.limit < 0 or args.max_minutes <= 0:
        parser.error("Limit and time budget must be nonnegative and positive respectively.")
    if args.chapter_id and args.stage != "pages":
        parser.error("--chapter-id requires --stage pages.")
    if not 1 <= args.workers <= 4 or not 0.5 <= args.request_interval <= 10:
        parser.error("Workers must be 1?4 and request interval must be 0.5?10 seconds.")
    api = Api(request_interval=args.request_interval if args.stage in {"details", "chapters", "pages"} else None)
    deadline = time.monotonic() + args.max_minutes * 60
    try:
        if args.stage == "probe":
            probe_new_source(api, args.source, args.data)
        elif args.stage == "reconcile":
            reconcile_catalog(api, args.source, args.data, deadline, args.limit, args.refresh)
        elif args.stage == "catalog":
            if args.source == "mangadex":
                catalog_dex(api, args.data, deadline, args.limit, args.refresh)
            elif args.source == "weebcentral":
                catalog_weeb(api, args.data, deadline, args.limit, args.refresh)
            elif args.source in dot_hub.SOURCES:
                catalog_dot_hub(api, args.source, args.data, deadline, args.limit, args.refresh)
            else:
                catalog_sitemap(api, args.source, args.data, deadline, args.limit, args.refresh)
        elif args.stage == "details":
            catalog_details(api, args.source, args.data, deadline, args.limit, args.title_id, args.refresh, workers=args.workers)
        elif args.stage == "chapters":
            catalog_chapters(api, args.source, args.data, deadline, args.limit, args.title_id, workers=args.workers)
        else:
            catalog_readers(api, args.source, args.data, deadline, args.limit, args.title_id, args.chapter_id, workers=args.workers)
    except (*NETWORK_ERRORS, OSError, ValueError, KeyError, RuntimeError, ET.ParseError) as error:
        print(f"Stopped: {error}", file=sys.stderr)
        return stage_exit_code(error)
    return 0


if __name__ == "__main__":
    sys.exit(main())
