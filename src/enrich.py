import argparse
import hashlib
import itertools
import json
import re
import sys
import threading
import time
import unicodedata
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin

from http_client import NETWORK_ERRORS, stage_exit_code
from providers import ATTRIBUTION, Api, anilist_lookup, names, summary
from scrape import read_json, write_json
from work_budget import WorkBudget, process_titles

PROVIDERS = ("mangabaka", "kitsu", "mangaupdates")
# This exact Kitsu search repeatedly returns HTTP 403 in GitHub Actions.
KITSU_FORBIDDEN_QUERY = "Система Бакэнэко; 化け猫システム; Cat Monster System"
READING_SOURCES = ("mangadot", "mangahub", "weebcentral", "mangadex", "manganato")
MATCH_VERSION = 4
FORMAT = {"manga", "manhwa", "manhua", "novel", "oneshot", "doujinshi", "oel", "comic"}
COUNTRY_FORMAT = {"japan": "manga", "south korea": "manhwa", "china": "manhua"}
LANGUAGE_FORMAT = {"ja": "manga", "ko": "manhwa", "zh": "manhua"}


def clean_title(value):
    text = unicodedata.normalize("NFKC", value).strip()
    text = re.sub(r"^\[(?:a|18\+|adult)\]\s*", "", text, flags=re.I)
    return re.sub(r"\s*\((?:18\+|adult)\)\s*$", "", text, flags=re.I)


def normal(value):
    return " ".join(re.findall(r"[^\W_]+", clean_title(value).casefold()))


def year(value):
    match = re.match(r"(\d{4})", str(value))
    return int(match[1]) if match else None


def author_keys(value):
    if isinstance(value, dict):
        return author_keys(value.get("name") or value.get("title"))
    if isinstance(value, list):
        return set().union(*(author_keys(item) for item in value))
    if not isinstance(value, str):
        return set()
    return {
        " ".join(sorted(normal(item).split()))
        for item in re.split(r"\s*[,;]\s*", value)
        if normal(item)
    }


def signals(title, item):
    query = {normal(name) for name in title["names"]} - {""}
    source_type = normal(title.get("type") or "")
    source_year = year(title.get("year"))
    candidate_names = {normal(name) for name in names(item.get("title")) + item["aliases"]}
    kind = normal(item.get("type") or "")
    candidate_year = year(item.get("year"))
    return {
        "title": bool(query & candidate_names),
        "format": bool(source_type in FORMAT and kind == source_type),
        "format_conflict": source_type in FORMAT and kind in FORMAT and source_type != kind,
        "year": bool(source_year and source_year == candidate_year),
        "year_conflict": bool(source_year and candidate_year and abs(source_year - candidate_year) > 1),
        "author": bool(author_keys(title.get("authors")) & author_keys(item.get("authors"))),
    }


def select(title, candidates):
    exact = {}
    for item in candidates:
        evidence = signals(title, item)
        if not evidence["title"] or evidence["format_conflict"] or evidence["year_conflict"]:
            continue
        exact[item["id"]] = {**item, "evidence": evidence}
    if len(exact) == 1:
        identifier, item = next(iter(exact.items()))
        evidence = item["evidence"]
        if evidence["author"] and evidence["year"] and evidence["format"]:
            return {"status": "matched", "id": identifier, "method": "corroborated_title", "evidence": evidence}
        return {"status": "review", "reason": "insufficient_title_evidence", "candidates": [item]}
    return {"status": "ambiguous" if exact else "unmatched", "candidates": list(exact.values())}


def urls_in(value):
    if isinstance(value, str) and value.startswith(("https://", "http://")):
        yield value
    elif isinstance(value, dict):
        for child in value.values():
            yield from urls_in(child)
    elif isinstance(value, list):
        for child in value:
            yield from urls_in(child)


def canonical_id(provider, value):
    value = str(value)
    if provider == "weebcentral":
        return value.upper()
    if provider == "mangadex":
        return value.lower()
    return value


def external_ids(values):
    patterns = {
        "anilist": r"https?://(?:www\.)?anilist\.co/manga/(\d+)(?=[/?#]|$)",
        "kitsu": r"https?://(?:www\.)?kitsu\.(?:app|io)/manga/(\d+)(?=[/?#]|$)",
        "mangabaka": r"https?://(?:www\.)?mangabaka\.org/(\d+)(?=[/?#]|$)",
        "mangaupdates": r"https?://(?:www\.)?mangaupdates\.com/series/([a-z0-9]+)(?=[/?#]|$)",
        "myanimelist": r"https?://(?:www\.)?myanimelist\.net/manga/(\d+)(?=[/?#]|$)",
        "mangadex": r"https?://(?:www\.)?mangadex\.org/title/([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})(?=[/?#]|$)",
        "comix": r"https?://(?:www\.)?comix\.(?:li|st|ws)/title/([a-z0-9]+)(?=[-/?#]|$)",
        "manganato": r"https?://(?:www\.)?manganato\.gg/manga/([a-z0-9-]+)(?=[/?#]|$)",
        "weebcentral": r"https?://(?:www\.)?weebcentral\.com/series/([a-z0-9]{26})(?=[/?#]|$)",
        "mangadot": r"https?://(?:www\.)?mangadot\.net/manga/(\d+)(?=[/?#]|$)",
    }
    found = {}
    for provider, pattern in patterns.items():
        ids = {canonical_id(provider, match[1]) for url in values if (match := re.match(pattern, url, re.I))}
        if len(ids) == 1:
            value = ids.pop()
            if provider == "mangaupdates":
                value = str(int(value, 36))
            found[provider] = value
    return found


def mangaball_titles(data, wanted):
    for path in sorted((data / "titles").glob("*/*.json")):
        if wanted and path.stem not in wanted:
            continue
        row = read_json(path, {})
        meta = row.get("metadata") or {}
        details = row.get("details") or {}
        title_names = names(meta.get("name")) + names(meta.get("alternateName")) + names(details.get("alternateName"))
        if not title_names or row.get("status") == "unavailable":
            continue
        source_links = details.get("links") or {}
        links = external_ids(list(urls_in(source_links)))
        if isinstance(source_links, dict):
            for key, provider in (("kitsu", "kitsu"), ("anilist", "anilist"), ("mangabaka", "mangabaka"),
                                  ("myanimelist", "myanimelist")):
                identifier = str(source_links.get(key) or "")
                if identifier.isascii() and identifier.isdecimal():
                    links.setdefault(provider, identifier)
            dex = str(source_links.get("mangadex") or "")
            if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", dex, re.I):
                links.setdefault("mangadex", dex.lower())
        country = meta.get("countryOfOrigin")
        language = str(details.get("originalLanguage") or "").lower().split("-")[0]
        regional_type = LANGUAGE_FORMAT.get(language)
        if not regional_type and isinstance(country, dict):
            regional_type = COUNTRY_FORMAT.get(normal(country.get("name") or ""))
        yield dict(id=row["id"], source="mangaball", url=row["url"], names=list(dict.fromkeys(title_names)),
                   type=details.get("type") or regional_type,
                   year=details.get("date_published") or details.get("year") or meta.get("datePublished"), metadata=meta,
                   details=details, authors=details.get("author") or meta.get("author"), links=links)


def weeb_titles(weeb, data, wanted, deadline, start_offset, latest_offset):
    from weebcentral import PAGE_SIZE

    if wanted:
        yield from ({"id": identifier} for identifier in sorted(wanted))
        return
    if latest_offset is not None:
        yield from weeb.latest(latest_offset)
        return
    seen = set()
    for offset in itertools.count(start_offset, PAGE_SIZE):
        if time.monotonic() >= deadline:
            return
        path = data / "weebcentral" / "search-data" / f"{offset}.json"
        rows = read_json(path, None)
        cached = rows is not None
        if rows is None:
            rows = weeb.browse(offset)
        if rows and all(row["id"] in seen for row in rows):
            raise RuntimeError(f"WeebCentral repeated catalog results at offset {offset}")
        if not cached:
            write_json(path, rows)
        if not rows:
            return
        for row in rows:
            if row["id"] not in seen:
                seen.add(row["id"])
                yield row


def weeb_title(weeb, data, row, refresh):
    identifier = row["id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
        raise ValueError(f"Invalid WeebCentral ID {identifier}")
    path = data / "weebcentral" / "titles" / identifier[:2] / f"{identifier}.json"
    record = read_json(path, None) if not refresh else None
    if record is None:
        details = weeb.detail(identifier)
        chapters = weeb.chapters(identifier)
        record = {**row, **details, "chapters": chapters}
        write_json(path, record)
    title_names = names(record["title"]) + names(record.get("alternateTitles"))
    return dict(id=identifier, source="weebcentral", url=urljoin("https://weebcentral.com", record.get("url") or ""),
                names=title_names, year=record.get("year"), type=record.get("type"), authors=record.get("author"),
                links=external_ids(record.get("externalLinks") or []), details=record)


def saved_source_titles(data, source, wanted):
    for path in sorted((data / source / "titles").glob("*/*.json")):
        if wanted and path.stem not in wanted:
            continue
        record = read_json(path, {})
        if not record.get("title"):
            continue
        links = external_ids(record.get("externalLinks") or [])
        links.update(record.get("providerIds") or {})
        yield dict(id=record["id"], source=source, url=record["url"],
                   names=names(record["title"]) + names(record.get("alternateTitles")),
                   year=record.get("year"), type=record.get("type"), authors=record.get("author"),
                   links=links, details=record)


def malsync_candidates(payload):
    source_names = {"mangadex": "mangadex", "manganato": "manganato", "weebcentral": "weebcentral",
                    "comick": "comick", "comix": "comix"}
    result = {}
    for name, entries in (payload.get("Sites") or {}).items():
        source = source_names.get(name.lower())
        if not source or not isinstance(entries, dict):
            continue
        result[source] = [{"id": str(identifier), "url": row.get("url")} for identifier, row in entries.items()
                          if isinstance(row, dict)]
    return result


class Enrichment:
    def __init__(self, api, data, overrides):
        self.api, self.data, self.overrides = api, data, overrides
        self.malsync_error = None
        self.cache_locks = [threading.Lock() for _ in range(64)]

    def cache_lock(self, path):
        return self.cache_locks[hash(path) % len(self.cache_locks)]

    def detail(self, provider, identifier):
        if not re.fullmatch(r"[A-Za-z0-9]+", identifier):
            raise ValueError(f"Invalid {provider} ID: {identifier}")
        path = self.data / "metadata" / "providers" / provider / f"{identifier}.json"
        with self.cache_lock(path):
            record = read_json(path, None)
            if record is None:
                record = self.api.record(provider, identifier)
                if record:
                    write_json(path, record)
        return record

    def search(self, provider, title):
        # Cache candidate summaries separately from full records and share them across both catalogs.
        result = {}
        queries = {normal(name): clean_title(name) for name in reversed(title["names"])}
        selected_queries = list(reversed(queries.values()))[:3]
        if provider == "kitsu" and KITSU_FORBIDDEN_QUERY in selected_queries:
            return {"status": "deferred", "reason": "search_forbidden"}
        for query in selected_queries:
            if not query:
                continue
            key = hashlib.sha256(query.encode()).hexdigest()
            path = self.data / "metadata" / "search" / provider / key[:2] / f"{key}.json"
            with self.cache_lock(path):
                items = read_json(path, None)
                if items is None:
                    items = [summary(provider, row) for row in self.api.search(provider, query)]
                    write_json(path, items)
            result.update((item["id"], item) for item in items)
        return select(title, result.values())

    def reading_candidates(self, title, result, mal):
        if not mal or not str(mal).isdecimal():
            return {}, None
        path = self.data / "metadata" / "malsync" / f"{mal}.json"
        with self.cache_lock(path):
            candidates = read_json(path, None)
            if candidates is None:
                if self.malsync_error:
                    return {}, self.malsync_error
                try:
                    payload = self.api.request(f"https://api.malsync.moe/mal/manga/{mal}", missing=True,
                                               pause_on_forbidden=False, pause_on_rate_limit=False)
                except (OSError, ValueError, RuntimeError) as error:
                    self.malsync_error = str(error)
                    print(f"MALSync unavailable for this run: {error}", flush=True)
                    return {}, self.malsync_error
                candidates = malsync_candidates(payload or {})
                write_json(path, candidates)
        authors = [title.get("authors")] + [
            provider["metadata"].get("authors") for provider in result.values() if provider.get("metadata")
        ]
        evidence_title = {**title, "authors": authors}
        for source, options in candidates.items():
            if source in result or source not in READING_SOURCES:
                continue
            corroborated = set()
            for option in options:
                identifier = option["id"]
                if not re.fullmatch(r"[A-Za-z0-9_.-]+", identifier) or identifier in {".", ".."}:
                    continue
                identifier = canonical_id(source, identifier)
                target = read_json(self.data / source / "titles" / identifier[:2] / f"{identifier}.json", {})
                if not target.get("title"):
                    continue
                evidence = signals(evidence_title, {"id": identifier, "title": target["title"],
                                   "aliases": names(target.get("alternateTitles")), "type": target.get("type"),
                                   "year": target.get("year"), "authors": target.get("author")})
                if evidence["title"] and evidence["author"] and not evidence["format_conflict"] and not evidence["year_conflict"]:
                    corroborated.add(target["id"])
            if len(corroborated) == 1:
                result[source] = {"status": "linked", "id": corroborated.pop(), "method": "malsync_corroborated"}
        return candidates, None

    def map(self, title):
        local_key = f"{title['source']}:{title['id']}"
        links = {key: (canonical_id(key, value), "catalog_link") for key, value in title["links"].items()}
        links.update({key: (canonical_id(key, value), "override") for key, value in self.overrides.get(local_key, {}).items()})
        conflicts = []
        if "mangabaka" not in links:
            reverse = {}
            for provider in ("anilist", "kitsu", "mangaupdates"):
                if provider in links and (identifier := self.api.baka_crosswalk(provider, links[provider][0])):
                    reverse[provider] = identifier
            if len(set(reverse.values())) > 1:
                conflicts.append({"provider": "mangabaka", "reverse_ids": reverse})
            elif reverse:
                provider, identifier = next(iter(reverse.items()))
                links["mangabaka"] = (identifier, f"{provider}_crosswalk")
        result = {}
        for provider in PROVIDERS:
            if provider == "mangabaka" and conflicts:
                result[provider] = {"status": "conflict", "reason": "provider_ids_disagree"}
                continue
            known = links.get(provider)
            match = ({"status": "matched", "id": known[0], "method": known[1]}
                     if known else self.search(provider, title))
            result[provider] = match
            if match["status"] != "matched":
                continue
            record = self.detail(provider, match["id"])
            if record is None:
                match["status"] = "unavailable"
                continue
            metadata = summary(provider, record)
            evidence = signals(title, metadata)
            if match["method"] != "override" and (
                evidence["format_conflict"] or evidence["year_conflict"] or
                not (evidence["title"] or evidence["author"])
            ):
                match.update(status="review", reason="provider_record_differs", evidence=evidence,
                             candidate=metadata)
                continue
            match["metadata"] = metadata
            if provider != "mangabaka":
                continue
            projected = {}
            for key, source_key in (("anilist", "anilist"), ("kitsu", "kitsu"), ("mangaupdates", "manga_updates"),
                                    ("myanimelist", "my_anime_list")):
                identifier = ((record.get("source") or {}).get(source_key) or {}).get("id")
                if identifier is not None:
                    if key == "mangaupdates" and isinstance(identifier, str):
                        identifier = int(identifier, 36)
                    projected[key] = str(identifier)
            differences = [
                {"provider": key, "catalog_id": links[key][0], "mangabaka_id": identifier}
                for key, identifier in projected.items() if key in links and links[key][0] != identifier
            ]
            if differences:
                conflicts.extend(differences)
                match.update(status="conflict", reason="provider_ids_disagree")
                continue
            for key, identifier in projected.items():
                links.setdefault(key, (identifier, "mangabaka_crosswalk"))
        ani = links.get("anilist")
        result["anilist"] = ({"status": "linked", "id": ani[0], "method": ani[1],
                              "url": f"https://anilist.co/manga/{ani[0]}"} if ani else {"status": "unmatched"})
        links.setdefault(title["source"], (canonical_id(title["source"], title["id"]), "native_source"))
        for provider in ("myanimelist", *READING_SOURCES):
            if provider in links:
                identifier, method = links[provider]
                result[provider] = {"status": "linked", "id": identifier, "method": method}
        candidates, candidate_error = self.reading_candidates(title, result, links.get("myanimelist", (None,))[0]) if not conflicts else ({}, None)
        return {"match_version": MATCH_VERSION,
                "title": {key: title[key] for key in ("source", "id", "url", "names", "type", "year")},
                "providers": result, "reading_candidates": candidates, "reading_candidates_error": candidate_error,
                "conflicts": conflicts, "attribution": ATTRIBUTION}


def mapping_path(data, source, identifier):
    return data / "metadata" / "titles" / source / identifier[:2] / f"{identifier}.json"


def link_catalogs(data):
    links = {}
    provider_ids = {}
    title_names = {}
    for source in READING_SOURCES:
        for path in (data / "metadata" / "titles" / source).glob("*/*.json"):
            mapping = read_json(path, {})
            if mapping.get("match_version") != MATCH_VERSION or mapping.get("conflicts"):
                continue
            identifier = mapping["title"]["id"]
            title_names[source, identifier] = {normal(name) for name in mapping["title"].get("names", [])}
            ids = {}
            for provider, match in mapping["providers"].items():
                if match["status"] in {"matched", "linked"}:
                    identifier_value = canonical_id(provider, match["id"])
                    key = f"{provider}:{identifier_value}"
                    if provider != "myanimelist":
                        links.setdefault(key, {}).setdefault(source, []).append(identifier)
                    ids[provider] = identifier_value
            provider_ids[source, identifier] = ids
    joined = {}
    for key, values in sorted(links.items()):
        if len(values) < 2 or any(len(ids) != 1 for ids in values.values()):
            continue
        records = [provider_ids[source, ids[0]] for source, ids in values.items()]
        if all(all(left[provider] == right[provider] for provider in left.keys() & right.keys())
               for left, right in itertools.combinations(records, 2)):
            pairs = list(values.items())
            if all(
                title_names[left, left_ids[0]] & title_names[right, right_ids[0]]
                or len(provider_ids[left, left_ids[0]].keys() & provider_ids[right, right_ids[0]].keys()) >= 2
                or key.split(":", 1)[0] in READING_SOURCES
                for (left, left_ids), (right, right_ids) in itertools.combinations(pairs, 2)
            ):
                joined[key] = values
    write_json(data / "metadata" / "crosslinks.json", joined)


def enrich(args):
    deadline = time.monotonic() + args.max_minutes * 60
    workers = getattr(args, "workers", 1)
    api = Api(request_interval=getattr(args, "request_interval", 2.0))
    data = args.data
    wanted = set(args.id)
    overrides = read_json(args.overrides, {}) if args.overrides else {}
    enrichment = Enrichment(api, data, overrides)
    weeb = None
    selected = tuple(args.selected_sources) if getattr(args, "selected_sources", None) else (READING_SOURCES if args.source == "all" else (args.source,))
    live_weeb = "weebcentral" in selected and (args.weeb_latest_offset is not None or args.weeb_start_offset is not None)
    if live_weeb:
        try:
            from weebcentral import WeebCentral
        except ModuleNotFoundError as error:
            if error.name != "bs4":
                raise
            raise RuntimeError("Install the WeebCentral HTML parser with python -m pip install -r requirements.txt") from error
        weeb = WeebCentral(api)
    streams = []
    for source in selected:
        if source == "weebcentral" and weeb:
            streams.append(weeb_titles(weeb, data, wanted, deadline, args.weeb_start_offset or 0, args.weeb_latest_offset))
        else:
            streams.append(saved_source_titles(data, source, wanted))
    budget = WorkBudget(deadline, args.limit)
    seen = set()

    def pending_titles():
        for items in itertools.zip_longest(*streams):
            for source, item in zip(selected, items):
                if item is not None:
                    seen.add(item["id"])
                    yield source, item

    def collect(entry):
        source, item = entry
        identifier = item["id"]
        path = mapping_path(data, source, identifier)
        failure = data / "metadata" / "failures" / source / identifier[:2] / f"{identifier}.json"
        refresh = args.refresh or (source == "weebcentral" and args.weeb_latest_offset is not None)
        existing = read_json(path, {})
        previous_failure = read_json(failure, {})
        if not refresh:
            if previous_failure.get("attempts", 0) >= 3:
                return
            if existing.get("match_version") == MATCH_VERSION and not previous_failure and (
                    not existing.get("reading_candidates_error") or existing.get("reading_candidates_attempts", 0) >= 3):
                return
        if not budget.reserve():
            return
        try:
            title = weeb_title(weeb, data, item, refresh) if source == "weebcentral" and weeb else item
            mapping = enrichment.map(title)
            if mapping.get("reading_candidates_error"):
                mapping["reading_candidates_attempts"] = existing.get("reading_candidates_attempts", 0) + 1
            write_json(path, mapping)
            failure.unlink(missing_ok=True)
            statuses = ", ".join(f"{name}={value['status']}" for name, value in mapping["providers"].items())
            print(f"{source}:{identifier} {statuses}", flush=True)
        except (ValueError, KeyError, TypeError, HTTPError) as error:
            if isinstance(error, HTTPError) and error.code != 400:
                raise
            message = str(error)
            if isinstance(error, HTTPError):
                message = f"{message} at {error.geturl()}"
            write_json(failure, {"source": source, "id": identifier, "error": message,
                                 "attempts": (0 if refresh else previous_failure.get("attempts", 0)) + 1})
            print(f"Metadata record {source}:{identifier} deferred: {message}", flush=True)

    try:
        process_titles(pending_titles(), collect, budget, 1 if live_weeb else workers)
    finally:
        link_catalogs(data)
    if budget.available() and wanted - seen:
        raise RuntimeError(f"Requested title IDs are missing from the selected catalog: {', '.join(sorted(wanted - seen))}")


def main():
    parser = argparse.ArgumentParser(description="Map all reading-source catalogs to manga metadata providers.")
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--source", choices=("all", *READING_SOURCES), default="all")
    parser.add_argument("--selected-sources", nargs="+", choices=READING_SOURCES,
                        help="Limit an all-source metadata worker to the currently eligible sources.")
    discovery = parser.add_mutually_exclusive_group()
    discovery.add_argument("--weeb-start-offset", type=int, help="Discover titles from this WeebCentral search offset.")
    discovery.add_argument("--weeb-latest-offset", type=int, help="Refresh titles from one latest-updates fragment.")
    parser.add_argument("--id", action="append", default=[])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--max-minutes", type=int, default=90)
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=1)
    parser.add_argument("--request-interval", type=float, default=2.0)
    parser.add_argument("--refresh", action="store_true", help="Reprocess existing title mappings.")
    parser.add_argument("--overrides", type=Path)
    parser.add_argument("--anilist-id", type=int, help="Print one AniList record without writing it to the dataset.")
    parser.add_argument("--malsync-id", type=int, help="Display MALSync reading-source candidates for a MyAnimeList manga ID.")
    args = parser.parse_args()
    if args.limit < 0 or args.max_minutes <= 0 or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", identifier) or identifier in {".", ".."} for identifier in args.id):
        parser.error("Use valid title IDs, a nonnegative limit, and a positive time budget.")
    if not 0.5 <= args.request_interval <= 10:
        parser.error("Request interval must be between 0.5 and 10 seconds.")
    if args.id and args.source == "all":
        parser.error("--id requires a single --source.")
    if args.selected_sources and (args.source != "all" or args.id):
        parser.error("--selected-sources requires --source all without --id.")
    if (args.weeb_start_offset is not None and args.weeb_start_offset < 0) or (args.weeb_latest_offset is not None and args.weeb_latest_offset < 0):
        parser.error("WeebCentral offsets must be nonnegative.")
    if (args.weeb_start_offset is not None or args.weeb_latest_offset is not None) and (args.id or args.source not in {"weebcentral", "all"}):
        parser.error("WeebCentral offsets require WeebCentral discovery without --id.")
    try:
        if args.anilist_id is not None:
            print(json.dumps(anilist_lookup(Api(), args.anilist_id), ensure_ascii=True))
        elif args.malsync_id is not None:
            result = Api().request(f"https://api.malsync.moe/mal/manga/{args.malsync_id}", missing=True)
            print(json.dumps(result, ensure_ascii=True))
        else:
            enrich(args)
    except (*NETWORK_ERRORS, OSError, ValueError, KeyError, RuntimeError) as error:
        print(f"Stopped: {error}", file=sys.stderr)
        return stage_exit_code(error)
    return 0


if __name__ == "__main__":
    sys.exit(main())
