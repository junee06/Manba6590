import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

BASE = "https://weebcentral.com"
COVERS = "https://temp.compsci88.com/cover"
PAGE_SIZE = 32
SERIES_ID = re.compile(r"[A-Z0-9]{26}", re.I)


def site_link(value, route):
    url = urljoin(BASE, value or "")
    parsed = urlsplit(url)
    match = re.fullmatch(rf"/{route}/([A-Z0-9]{{26}})(?:/[^/]+)?/?", parsed.path, re.I)
    if parsed.scheme == "https" and parsed.netloc == "weebcentral.com" and match:
        return match[1].upper(), url
    return None


def page(html):
    return BeautifulSoup(html, "html.parser")


def parse_catalog(html, *, latest=False):
    soup = page(html)
    titles = {}
    for article in soup.select("article"):
        for link in article.select("a[href]"):
            result = site_link(link["href"], "series")
            if result:
                break
        else:
            continue
        identifier, url = result
        heading = article.select_one("a.line-clamp-1, a.link-hover[href*='/series/']")
        image = article.select_one("img[alt]")
        name = (heading.get_text(" ", strip=True) if heading else "") or (
            article.get("data-tip", "") if latest else ""
        ) or (re.sub(r"\s+cover$", "", image["alt"], flags=re.I) if image else "")
        name = re.sub(r"^Official\s+", "", name or link.get_text(" ", strip=True), flags=re.I)
        kind = next((tip["data-tip"] for tip in article.select("[data-tip]")
                     if tip["data-tip"] in {"Manga", "Manhwa", "Manhua", "OEL"}), None)
        row = titles.setdefault(identifier, {
            "id": identifier, "title": name, "url": url,
            "coverSmall": f"{COVERS}/small/{identifier}.webp",
            "coverNormal": f"{COVERS}/normal/{identifier}.webp",
        })
        if kind:
            row["type"] = kind
    if not titles and "no results found" not in soup.get_text(" ", strip=True).casefold():
        raise RuntimeError("Unexpected WeebCentral catalog response without any series")
    return list(titles.values())


def parse_details(html, identifier):
    soup = page(html)
    heading = soup.select_one("main h1, h1")
    title = re.sub(r"^Official\s+", "", heading.get_text(" ", strip=True), flags=re.I) if heading else ""
    if not title:
        raise RuntimeError(f"WeebCentral response has no title for {identifier}")
    canonical = soup.select_one('link[rel="canonical"][href]')
    url = canonical["href"] if canonical and site_link(canonical["href"], "series") else f"{BASE}/series/{identifier}"
    details = {}
    external = []
    related = []
    for label in soup.select("main li > strong"):
        key = re.sub(r"\(s\)", "", label.get_text(" ", strip=True), flags=re.I).rstrip(":").strip().lower()
        item = label.parent
        links = item.select("a[href]")
        if key == "track":
            external.extend(link["href"] for link in links if link["href"].startswith(("https://", "http://")))
        if key == "related series":
            for link in links:
                result = site_link(link["href"], "series")
                if result:
                    relation = link.find_next_sibling("span")
                    related.append({"title": link.get_text(" ", strip=True), "url": result[1],
                                    "relation": relation.get_text(" ", strip=True).strip("()") if relation else ""})
        values = [link.get_text(" ", strip=True) for link in links]
        if not any(values):
            values = [item.get_text(" ", strip=True).removeprefix(label.get_text(" ", strip=True)).strip()]
        details.setdefault(key, [value for value in values if value])

    def first(*labels):
        return next((details[key][0] for key in labels if details.get(key)), None)

    description = soup.select_one("main p.whitespace-pre-wrap, main p.whitespace-pre-line")
    meta = soup.select_one('meta[property="og:description"]')
    row = {
        "id": identifier, "title": title, "url": url,
        "coverSmall": f"{COVERS}/small/{identifier}.webp",
        "coverNormal": f"{COVERS}/normal/{identifier}.webp",
        "type": first("type"), "status": first("status"), "year": first("released", "release year", "year"),
        "author": ", ".join(details.get("author", [])) or None,
        "genres": details.get("tags") or details.get("tag") or details.get("genres"),
        "synopsis": (description.get_text(" ", strip=True) if description else None)
        or first("description") or (meta.get("content") if meta else None),
        "alternateTitles": details.get("alternative titles") or details.get("alternate titles") or details.get("other names"),
        "externalLinks": list(dict.fromkeys(external)), "relatedSeries": related,
    }
    for field, label in (("adultContent", "adult content"), ("officialTranslation", "official translation")):
        flag = (first(label) or "").lower()
        if flag in {"yes", "no"}:
            row[field] = flag == "yes"
    return {key: value for key, value in row.items() if value is not None}


def parse_chapters(html):
    soup = page(html)
    chapters = {}
    for link in soup.select("a[href]"):
        result = site_link(link["href"], "chapters")
        if not result:
            continue
        identifier, url = result
        label = link.select_one(".grow > span:first-child")
        name = label.get_text(" ", strip=True) if label else link.get_text(" ", strip=True)
        row = {"id": identifier, "name": name, "url": url}
        number = re.search(r"chapter\s*(\d+(?:\.\d+)?)", name, re.I)
        if number:
            row["chapterNumber"] = float(number[1])
        date = link.select_one("time[datetime]")
        if date:
            row["date"] = date["datetime"]
        chapters.setdefault(identifier, row)
    if not chapters and not re.search(r"no chapters|chapters (?:are )?unavailable", soup.get_text(" ", strip=True), re.I):
        raise RuntimeError("Unexpected WeebCentral chapter response without any chapter links")
    return list(chapters.values())


class WeebCentral:
    def __init__(self, api):
        self.api = api

    def browse(self, offset, *, sort="Best Match", order="Descending"):
        html = self.api.request(BASE + "/search/data", params={
            "limit": PAGE_SIZE, "offset": offset, "display_mode": "Full Display",
            "sort": sort, "order": order, "official": "Any",
            "anime": "Any", "adult": "Any",
        }, accept="text/html")
        return parse_catalog(html)

    def latest(self, offset):
        html = self.api.request(f"{BASE}/latest-updates/{offset}", accept="text/html")
        return parse_catalog(html, latest=True)

    def detail(self, identifier):
        return parse_details(self.api.request(f"{BASE}/series/{identifier}", accept="text/html"), identifier)

    def chapters(self, identifier):
        return parse_chapters(self.api.request(f"{BASE}/series/{identifier}/full-chapter-list", accept="text/html"))
