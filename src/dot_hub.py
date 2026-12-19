"""Public MangaDot and MangaHub catalog and reader API adapters."""
import json
import re
from urllib.parse import quote, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

DOT = "https://mangadot.net"
HUB = "https://mangahub.io"
SOURCES = ("mangadot", "mangahub")


def native_id(value):
    value = str(value)
    if not value.isascii() or not value.isdecimal() or int(value) <= 0:
        raise ValueError(f"Invalid native numeric ID: {value!r}")
    return value


def slug(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", value):
        raise ValueError(f"Invalid MangaHub slug: {value!r}")
    return value


def graphql(api, query, field):
    result = api.request(HUB + "/graphql", payload={"query": query})
    if result.get("errors") or not isinstance(result.get("data"), dict):
        raise RuntimeError(f"MangaHub GraphQL {field} failed: {str(result.get('errors'))[:300]}")
    if field not in result["data"]:
        raise RuntimeError(f"MangaHub GraphQL omitted {field}")
    return result["data"][field]


def catalog_page(api, source, cursor):
    if source == "mangadot":
        order = cursor.get("order", "desc")
        if order not in {"asc", "desc"}:
            raise ValueError("Invalid MangaDot catalog order")
        params = {"sortBy": "latest", "sortOrder": order, "limit": 100}
        if cursor.get("token"):
            params["cursor"] = cursor["token"]
        result = api.request(DOT + "/api/search", params=params)
        rows, pagination = result["manga_list"], result["pagination"]
        token = pagination.get("next_cursor")
        if token and token == cursor.get("token"):
            raise RuntimeError("MangaDot repeated the search cursor")
        if token is not None and not isinstance(token, str):
            raise RuntimeError("Invalid MangaDot search cursor")
        total = pagination["total_results"]
        next_cursor = {"token": token, "page": cursor.get("page", 1) + 1, "order": order} if token else None
    else:
        offset = cursor.get("offset", 0)
        mode = cursor.get("mode", "ALPHABET")
        if mode not in {"ALPHABET", "POPULAR", "LATEST", "NEW"}:
            raise ValueError("Invalid MangaHub catalog sort")
        query = ('{search(x:m01,q:"",alt:true,mod:' + mode + ',genre:"all",hideNSFW:false,hideYaoi:false,hideLicensed:false,'
                 f'count:true,offset:{offset},limit:50)'
                 '{rows{id,title,slug,author,genres,status,image,latestChapter,isLicensed,createdDate}count}}')
        result = graphql(api, query, "search")
        rows, total = result["rows"], result["count"]
        next_cursor = {"offset": offset + max(1, len(rows) - 5), "mode": mode} if rows and offset + len(rows) < total else None
        if not rows and offset < total:
            raise RuntimeError("MangaHub returned an empty nonterminal catalog page")
    if not isinstance(rows, list) or not isinstance(total, int) or total < 0:
        raise RuntimeError(f"Invalid {source} catalog response")
    if not rows and next_cursor is not None:
        raise RuntimeError(f"Empty {source} catalog page")
    return rows, next_cursor, total


def hub_lookup_ids(api, identifiers):
    """Resolve a bounded list of missing native IDs using the public GraphQL list query."""
    identifiers = [native_id(value) for value in identifiers]
    if not identifiers or len(identifiers) > 50:
        raise ValueError("MangaHub ID lookups require 1–50 IDs")
    query = ('{userManga(x:m01,ids:' + json.dumps(",".join(identifiers)) + ',limit:50,offset:0)'
             '{id,title,slug,author,genres,status,image,latestChapter,isLicensed,createdDate}}')
    rows = graphql(api, query, "userManga")
    if not isinstance(rows, list) or any(native_id(row["id"]) not in identifiers for row in rows):
        raise ValueError("MangaHub returned unexpected IDs from bulk lookup")
    return rows


def hub_licensed_ids(api):
    rows = graphql(api, "{licensedManga{id}}", "licensedManga")
    if not isinstance(rows, list):
        raise ValueError("Invalid MangaHub licensed-ID list")
    return {native_id(row["id"]) for row in rows}


def decode_route(text, route, fields=()):
    """Decode React Router's indexed JSON loader response without executing scripts."""
    values = json.JSONDecoder().raw_decode(text.lstrip())[0]
    if not isinstance(values, list):
        raise ValueError("Unexpected MangaDot loader stream")
    memo = {}
    active = set()

    def resolve(index):
        if not isinstance(index, int) or isinstance(index, bool):
            return index
        if index < 0:
            return None
        if index in memo:
            return memo[index]
        if index in active or index >= len(values):
            raise ValueError("Invalid MangaDot loader reference")
        active.add(index)
        value = values[index]
        if isinstance(value, dict):
            decoded = {values[int(key[1:])] if re.fullmatch(r"_\d+", key) else key: resolve(item)
                       for key, item in value.items()}
        elif isinstance(value, list):
            decoded = [resolve(item) for item in value]
        else:
            decoded = value
        active.remove(index)
        memo[index] = decoded
        return decoded

    # Resolve only the requested loader subtree. Other route fields may contain deferred or cyclic references.
    index = 0
    for field in (route, "data", *fields):
        if not isinstance(index, int) or index < 0 or index >= len(values) or not isinstance(values[index], dict):
            raise ValueError("Invalid MangaDot loader field")
        pairs = values[index]
        index = next((item for key, item in pairs.items()
                      if (values[int(key[1:])] if re.fullmatch(r"_\d+", key) else key) == field), None)
        if index is None:
            raise KeyError(field)
    return resolve(index)


def dot_detail(api, identifier):
    url = f"{DOT}/manga/{native_id(identifier)}"
    text = api.request(url + ".data", params={"_routes": "pages/MangaDetailPage"}, accept="text/html")
    result = decode_route(text, "pages/MangaDetailPage", ("mangaData", "manga"))
    if native_id(result["id"]) != identifier:
        raise ValueError("MangaDot title ID mismatch")
    return result


def hub_detail(api, identifier, url):
    name = slug(urlsplit(url).path.rsplit("/", 1)[-1])
    query = ('{manga(x:m01,slug:' + json.dumps(name) + '){id,rank,title,slug,status,image,latestChapter,author,artist,'
             'genres,description,alternativeTitle,mainSlug,isYaoi,isPorn,isSoftPorn,isLicensed,noCoverAd,createdDate,'
             'updatedDate,chapters{id,number,title,slug,date}}}')
    result = graphql(api, query, "manga")
    if not isinstance(result, dict) or native_id(result["id"]) != identifier:
        raise ValueError("MangaHub title ID mismatch")
    return result


def dot_chapters(api, identifier):
    rows = api.request(f"{DOT}/api/manga/{native_id(identifier)}/chapters/list", referer=f"{DOT}/manga/{identifier}")
    if not isinstance(rows, list):
        raise ValueError("Invalid MangaDot chapter list")
    return rows


def dot_reader(api, chapter):
    raw = chapter["details"]
    identifier = native_id(raw["id"])
    source = raw["source"]
    if source == "user":
        response = api.request(f"{DOT}/api/uploads/{identifier}/images", referer=chapter["url"])
    else:
        text = api.request(f"{DOT}/chapter/{identifier}.data", params={"source": source, "_routes": "pages/ChapterReaderPage"},
                           accept="text/html", referer=chapter["url"])
        response = decode_route(text, "pages/ChapterReaderPage", ("chapter",))
    if native_id(response["chapter"]["id"]) != identifier:
        raise ValueError("MangaDot reader chapter ID mismatch")
    if native_id(response["chapter"]["manga_id"]) != raw["manga_id"]:
        raise ValueError("MangaDot reader title ID mismatch")
    images = response["images"]
    if not isinstance(images, list) or any(not isinstance(item, dict) or not isinstance(item.get("url"), str) or not item["url"].strip() for item in images):
        raise ValueError("Invalid MangaDot image manifest")
    resolved = [{**item, "url": urljoin(chapter["url"], item["url"])} for item in images]
    if any(not item["url"] or not valid_url(item["url"]) for item in resolved):
        raise ValueError("Invalid MangaDot reader URL")
    return {"status": "available" if resolved else "unavailable", "pages": [item["url"] for item in resolved],
            "pageSources": resolved, "sources": [chapter["url"]], "referer": chapter["url"]}


def valid_url(value):
    return isinstance(value, str) and urlsplit(value).scheme in {"http", "https"} and bool(urlsplit(value).hostname)


def hub_reader(api, chapter):
    details = chapter["details"]
    name = slug(details["manga_slug"])
    number = str(chapter["chapterNumber"])
    if not re.fullmatch(r"-?\d+(?:\.\d+)?", number):
        raise ValueError("Invalid MangaHub chapter number")
    result = graphql(api, '{chapter(x:m01,slug:' + json.dumps(name) + ',number:' + number +
                     '){id,mangaID,number,slug,pages,s}}', "chapter")
    if native_id(result["id"]) != chapter["id"] or native_id(result["mangaID"]) != details["manga_id"]:
        raise ValueError("MangaHub reader identity mismatch")
    manifest = json.loads(result["pages"])
    if isinstance(manifest, list):
        directory, filenames = "", manifest
    elif isinstance(manifest, dict):
        directory = manifest.get("p", "")
        filenames = manifest.get("i")
        if filenames is None and all(key.isdecimal() for key in manifest):
            filenames = [manifest[key] for key in sorted(manifest, key=int)]
    else:
        raise ValueError("Invalid MangaHub page manifest")
    if not isinstance(directory, str) or not isinstance(filenames, list) or any(
            not isinstance(name, str) or not name or ".." in name.split("/") for name in filenames):
        raise ValueError("Invalid MangaHub page manifest")
    if not filenames:
        return {"status": "unavailable", "pages": [], "sources": [chapter["url"]]}
    paths = [directory + name for name in filenames]
    if all(valid_url(path) for path in paths):
        return {"status": "available", "pages": paths, "sources": [chapter["url"]], "referer": chapter["url"]}
    if any(path.startswith(("/", "//")) or ".." in path.split("/") or urlsplit(path).scheme for path in paths):
        raise ValueError("Unexpected MangaHub reader path")
    html = api.request(chapter["url"], accept="text/html")
    soup = BeautifulSoup(html, "html.parser")
    base = None
    for image in soup.select("img[src]"):
        url = image["src"]
        if not valid_url(url):
            continue
        for path in paths:
            if url.endswith("/" + path):
                base = url[:-len(path)]
                break
        if base:
            break
    if not base:
        raise ValueError("MangaHub reader CDN prefix was not exposed on the public chapter page")
    return {"status": "available", "pages": [urljoin(base, quote(path, safe="/")) for path in paths],
            "sources": [chapter["url"]], "referer": chapter["url"], "resolver": HUB + "/graphql"}
