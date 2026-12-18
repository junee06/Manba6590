"""Public reading-source adapters and resumable catalog, chapter and reader passes."""
import argparse
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urljoin, urlsplit

from bs4 import BeautifulSoup

from providers import Api, names
from scrape import read_json, write_json
from weebcentral import WeebCentral

SOURCES = ("mangadex", "comix", "comick", "manganato", "weebcentral")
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
    soup = BeautifulSoup(page_text(api, url), "html.parser")
    heading = soup.select_one("h1")
    marker = soup.select_one("#chapter-list-container[data-comic-slug]")
    if not heading or not marker or marker["data-comic-slug"] != slug:
        raise RuntimeError(f"MangaNato title data unavailable at {url}")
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
        raise RuntimeError("Source returned a title without its name")
    path = title_file(data, source, row["id"])
    previous = read_json(path, {})
    chapters = {ch["id"]: ch for ch in previous.get("chapters", [])}
    chapters.update((ch["id"], ch) for ch in row.get("chapters", []))
    if chapters:
        row["chapters"] = list(chapters.values())
    write_json(path, {**previous, **row})


def advance_time(cursor, rows, limit, total, *, key="createdAt"):
    """Overlap the MangaDex time windows by one second to retain timestamp ties."""
    offset = cursor.get("offset", 0)
    if offset + len(rows) >= total:
        return None
    if not rows:
        raise RuntimeError("MangaDex returned an empty nonterminal page")
    if offset + limit < 9500:
        return {**cursor, "offset": offset + len(rows)}
    last = datetime.fromisoformat(rows[-1]["attributes"][key].replace("Z", "+00:00"))
    since = (last - timedelta(seconds=1)).replace(tzinfo=None).isoformat(timespec="seconds")
    if cursor.get("since") and since <= cursor["since"]:
        raise RuntimeError("MangaDex time window cannot advance safely")
    return {"since": since, "offset": 0}


def mangadex_page(api, endpoint, cursor, limit, includes):
    params = [("limit", limit), ("offset", cursor.get("offset", 0)), ("order[createdAt]", "asc")]
    params += RATINGS + [("includes[]", item) for item in includes]
    if cursor.get("since"):
        params.append(("createdAtSince", cursor["since"]))
    payload = api.request(MD + endpoint, params=params)
    if payload.get("result") != "ok" or not isinstance(payload.get("data"), list):
        raise RuntimeError("Unexpected MangaDex collection")
    return payload["data"], advance_time(cursor, payload["data"], limit, payload["total"])


def catalog_dex(api, data, deadline, limit):
    path = data / "mangadex" / "catalog.json"
    state = read_json(path, {"cursor": {"offset": 0}, "complete": False})
    count = 0
    while not state["complete"] and time.monotonic() < deadline and (not limit or count < limit):
        rows, cursor = mangadex_page(api, "/manga", state["cursor"], 100, ["author", "artist", "cover_art"])
        for row in rows:
            save_title(data, "mangadex", mangadex_record(row))
        state.update(cursor=cursor, complete=cursor is None)
        write_json(path, state)
        count += 1
        print(f"MangaDex catalog: {len(rows)} title records; next {cursor}", flush=True)


def catalog_sitemap(api, source, data, deadline, limit):
    path = data / source / "catalog.json"
    state = read_json(path, None)
    if state is None:
        origin = urlsplit(SITEMAPS[source]).hostname
        shards = [url for url in xml_locs(api, SITEMAPS[source]) if urlsplit(url).hostname == origin]
        if not shards:
            raise RuntimeError(f"No {source} sitemap shards")
        state = {"shards": shards, "shard": 0, "position": 0, "complete": False}
        write_json(path, state)
    parser = {"comix": comix_record, "comick": comick_record, "manganato": manganato_record}[source]
    count = 0
    while not state["complete"] and time.monotonic() < deadline and (not limit or count < limit):
        shard = state["shard"]
        if shard >= len(state["shards"]):
            state["complete"] = True
            write_json(path, state)
            return
        shard_file = data / source / "sitemaps" / f"{shard}.json"
        urls = read_json(shard_file, None)
        if urls is None:
            urls = [url for url in xml_locs(api, state["shards"][shard]) if title_path(source, url)]
            write_json(shard_file, urls)
        index = state["position"]
        if index >= len(urls):
            state.update(shard=shard + 1, position=0)
            write_json(path, state)
            continue
        url = urls[index]
        try:
            save_title(data, source, parser(api, url, title_path(source, url)))
        except HTTPError as error:
            if error.code not in {404, 410}:
                raise
            print(f"{source} title unavailable: {url}", flush=True)
        state["position"] += 1
        write_json(path, state)
        count += 1
        print(f"{source} catalog shard {shard}, title {index + 1}/{len(urls)}", flush=True)


def catalog_weeb(api, data, deadline, limit):
    source = "weebcentral"
    weeb = WeebCentral(api)
    path = data / source / "catalog.json"
    state = read_json(path, {"offset": 0, "position": 0, "complete": False})
    count = 0
    while not state["complete"] and time.monotonic() < deadline and (not limit or count < limit):
        offset = state["offset"]
        cache = data / source / "search-data" / f"{offset}.json"
        rows = read_json(cache, None)
        if rows is None:
            rows = weeb.browse(offset)
            write_json(cache, rows)
        if offset and rows:
            previous = read_json(data / source / "search-data" / f"{offset - 32}.json", [])
            if {row["id"] for row in rows} == {row["id"] for row in previous}:
                raise RuntimeError(f"WeebCentral repeated catalog results at offset {offset}")
        if not rows:
            state["complete"] = True
        elif state["position"] >= len(rows):
            state.update(offset=offset + 32, position=0)
        else:
            row = rows[state["position"]]
            save_title(data, source, {**row, **weeb.detail(row["id"])})
            state["position"] += 1
            count += 1
            print(f"WeebCentral title {row['id']}", flush=True)
        write_json(path, state)


def chapter_row(identifier, url, details, number=None, name=None, date=None, language=None):
    return dict(id=checked_id(identifier), url=url, chapterNumber=number, name=name,
                date=date, language=language, details=details)


def chapter_page(api, source, record, cursor):
    identifier = record["id"]
    if source == "mangadex":
        rows, next_cursor = mangadex_page(api, f"/manga/{identifier}/feed", cursor, 500, ["scanlation_group"])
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


def catalog_chapters(api, source, data, deadline, limit, wanted):
    count = 0
    for path in sorted((data / source / "titles").glob("*/*.json")):
        if wanted and path.stem != wanted:
            continue
        record = read_json(path, {})
        state = record.get("chapterScan") or {"cursor": {}, "complete": False}
        if state["complete"]:
            continue
        chapters = {row["id"]: row for row in record.get("chapters", [])}
        while not state["complete"]:
            if time.monotonic() >= deadline or (limit and count >= limit):
                return
            rows, cursor, coverage = chapter_page(api, source, record, state["cursor"])
            chapters.update((row["id"], row) for row in rows)
            state.update(cursor=cursor, complete=cursor is None)
            record.update(chapters=list(chapters.values()), chapterScan=state, chapterCoverage=coverage)
            write_json(path, record)
            count += 1
            print(f"{source} chapters {record['id']}: {len(chapters)} releases, {coverage}", flush=True)


def page_manifest(api, source, chapter, *, resolve_dex=False):
    identifier = chapter["id"]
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


def catalog_readers(api, source, data, deadline, limit, wanted, chapter_id):
    count = 0
    if source == "mangadex" and chapter_id:
        if not UUID.fullmatch(chapter_id):
            raise ValueError("Use a MangaDex chapter UUID")
        print(json.dumps(page_manifest(api, source, {"id": chapter_id}, resolve_dex=True)))
        return
    for path in sorted((data / source / "titles").glob("*/*.json")):
        if wanted and path.stem != wanted:
            continue
        record = read_json(path, {})
        for chapter in record.get("chapters", []):
            identifier = chapter["id"]
            if chapter_id and identifier != chapter_id:
                continue
            target = reader_file(data, source, identifier)
            if target.exists() and not chapter_id:
                continue
            if time.monotonic() >= deadline or (limit and count >= limit):
                return
            manifest = page_manifest(api, source, chapter)
            write_json(target, {"source": source, "chapterId": identifier, "titleId": record["id"],
                                "url": chapter.get("url"), **manifest})
            count += 1
            print(f"{source} reader {identifier}: {manifest['status']}, {len(manifest['pages'])} pages", flush=True)
            if chapter_id:
                return
    if chapter_id and not count:
        raise RuntimeError("Chapter was not found in saved title records")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", choices=SOURCES, required=True)
    parser.add_argument("--stage", choices=("catalog", "chapters", "pages"), default="catalog")
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--max-minutes", type=int, default=90)
    parser.add_argument("--title-id")
    parser.add_argument("--chapter-id")
    args = parser.parse_args()
    if args.limit < 0 or args.max_minutes <= 0:
        parser.error("Limit and time budget must be nonnegative and positive respectively.")
    if args.chapter_id and args.stage != "pages":
        parser.error("--chapter-id requires --stage pages.")
    api = Api()
    deadline = time.monotonic() + args.max_minutes * 60
    try:
        if args.stage == "catalog":
            if args.source == "mangadex":
                catalog_dex(api, args.data, deadline, args.limit)
            elif args.source == "weebcentral":
                catalog_weeb(api, args.data, deadline, args.limit)
            else:
                catalog_sitemap(api, args.source, args.data, deadline, args.limit)
        elif args.stage == "chapters":
            catalog_chapters(api, args.source, args.data, deadline, args.limit, args.title_id)
        else:
            catalog_readers(api, args.source, args.data, deadline, args.limit, args.title_id, args.chapter_id)
    except (OSError, ValueError, KeyError, RuntimeError, ET.ParseError) as error:
        print(f"Stopped: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
