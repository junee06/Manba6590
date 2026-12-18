# MangaDB GHA

Place this directory's contents at the root of a GitHub repository, as with the other standalone GHA scrapers. Run **MangaDB Catalog Builder** from the Actions tab. The default branch resumes MangaBall daily. Other sources and metadata mapping are available through workflow dispatch. The workflow commits resumable JSON data and needs write access to the branch.

## Reading providers

| Provider | Catalog | Chapter and reader coverage |
| --- | --- | --- |
| MangaBall | Recently-updated API; sitemap and genre fallbacks | All-language chapter API and page manifests; public HTML fallback |
| MangaDex | Documented public API, chronological pagination | All-language feeds; at-home page resolution on demand |
| WeebCentral | Public search HTML | Chapter lists and ordered reader image URLs |
| MangaNato | Public sitemap on manganato.gg | Offset-paginated chapter API and public reader images |
| ComicK | Public sitemap and api.comick.dev | Chapter API; reader manifests or external URLs where provided. The sampled manifests were empty. |
| Comix | Public sitemap and title-page JSON | Public first/latest chapter links. Protected chapter APIs are unavailable to direct requests; chapter coverage is partial. |

The MangaNato and ComicK endpoints in the reference project were outdated. Their currently accessible domains are used here. Comix records preserve public metadata without requiring its signing protocol.

## Collection stages

For providers other than MangaBall, install the HTML parser and run each stage independently. All catalog and chapter stages retain resume checkpoints.

```powershell
python -m pip install -r requirements.txt
python src/reader_sources.py --source mangadex --stage catalog --limit 2
python src/reader_sources.py --source mangadex --stage chapters --limit 10
python src/reader_sources.py --source weebcentral --stage pages --limit 10
python src/reader_sources.py --source mangadex --stage pages --chapter-id <chapter-uuid>
```

In Actions select `source_catalog`, then choose `reading_source` and `source_stage` (catalog, chapters or pages). MangaDex page-stage records keep the official resolver, since at-home image servers provide temporary delivery locations. A specific chapter resolution prints current URLs on demand. No image files are downloaded. Comix page-stage records indicate link-only coverage and ComicK records flag absent manifests.

## MangaBall collection

Python 3.12 and its standard library are enough for the MangaBall catalog crawl.

```powershell
python src/scrape.py --limit 25
python src/scrape.py --titles-only --max-minutes 30
python src/scrape.py --chapters-only --max-minutes 30
python src/scrape.py --discover-genres --limit 25
python src/scrape.py --refresh
```

Use `--title <title-url>` for a focused run and `--data <directory>` to isolate its output. The first catalog run pages through MangaBall's recently-updated API at 100 titles per request and stores title metadata as it goes. The scraper then enumerates complete chapter lists across the catalog and collects reader manifests. Later runs reuse the index and resume pending work. Refresh starts a new API scan, retaining existing reader results and queuing newly discovered chapters. API errors trigger fallback discovery through public sitemap and genre routes.

- `data/catalog.json` maps title IDs to public URLs and checkpoints API pagination.
- `data/genre-catalog.json` adds IDs from public genre pages and checkpoints the next page to scan. Select `genre_discovery` in GitHub Actions or run `--discover-genres` locally. The title crawl deduplicates the two indexes by ID. The sitemap is a subset of the site catalog, and genre discovery can still miss titles without a public tag.
- `data/titles/<id-prefix>/<id>.json` stores title metadata, structured title details, and chapters keyed by MangaBall chapter ID. Separate releases of a chapter number retain separate IDs.
- Chapter `pages` lists ordered image URLs from the reader manifest. Chapter `sources` lists external source URLs explicitly exposed by MangaBall. The scraper stores URLs and metadata without downloading image files or crawling external hosts.

Chapter discovery uses the chapter-listing API without a language filter and keeps separate IDs for each available translation and release. The chapter-detail API supplies ordered image URLs, with public reader HTML as a fallback. Public title HTML supplements chapter source links where exposed. Catalog IDs are deduplicated. New updates can move titles between pages during a long scan, so a later refresh can discover missed titles. Reader records track empty, partial, and unavailable manifests.

## Map manga metadata

Collect source title records with the catalog stages first. From this directory, run the metadata command with a small limit to check the mappings before continuing through the catalog.

```powershell
python src/enrich.py --source mangaball --limit 10
python -m pip install -r requirements.txt
python src/enrich.py --source weebcentral --limit 10
python src/enrich.py --source both --limit 20
python src/enrich.py --source all --limit 20
python src/enrich.py --source mangadex --limit 10
python src/enrich.py --malsync-id 13
python src/enrich.py --source weebcentral --weeb-start-offset 64 --limit 5
python src/enrich.py --source weebcentral --weeb-latest-offset 242 --limit 5
```

For GitHub Actions, select `metadata` mode and select one reading source or `all` for saved catalogs. The existing `weebcentral` or `both` mode also supports live WeebCentral discovery. Set `weeb_latest_offset` to refresh titles from one `/latest-updates/{offset}` fragment.

The mapping prefers provider IDs published by the catalog or by MangaBaka and flags disagreements between those IDs. A search can auto-match only when one exact title or alias candidate also agrees on author, format, and publication year. MALSync maps known MyAnimeList IDs to candidate reading sources; saved title and author metadata must corroborate a candidate before linking it. Weak matches remain in review, and multiple plausible candidates remain ambiguous. Cross-catalog joins require agreement on shared provider IDs. Existing mappings are rechecked when the matching rules change.

For reviewed exceptions, put IDs in `mapping-overrides.json` and run metadata mode with refresh enabled. For example, a key can be `"weebcentral:<series-id>"` and its value can be `{"mangabaka":"1995","kitsu":"56355","anilist":"118586"}`.

- `data/metadata/titles/` contains per-catalog mappings and normalized provider metadata, including available titles, dates, publication details, descriptions, genres, creators, ratings, and cover references.
- `data/metadata/providers/` contains the original responses for mapped MangaBaka, Kitsu, and MangaUpdates records. `data/metadata/search/` caches candidate summaries to reuse searches across both catalogs.
- `data/metadata/crosslinks.json` joins corroborated title IDs across the reading providers.
- `data/<source>/catalog.json`, `titles/` and `readers/` store the source's progress, title and chapter metadata, and reading references. MangaBall retains its original `data/catalog.json` and `data/titles/` format.
- `data/metadata/malsync/` caches candidate source URLs, including ambiguous variants.

Batch mappings include AniList IDs and links when available from the catalog or MangaBaka. For a direct lookup, `python src/enrich.py --anilist-id 118586` prints one record without storing it. AniList prohibits bulk collection through its API. The data keeps provider attribution and MangaDex chapter records retain scanlation-group relationships. MangaBaka and MangaDex have non-commercial-use terms. [AniList terms](https://docs.anilist.co/guide/terms-of-use) · [MangaBaka developer docs](https://mangabaka.org/developers) · [MangaUpdates acceptable use](https://mangaupdates.apidocumentation.com/) · [MangaDex acceptable use](https://gitlab.com/mangadex-pub/mangadex-api-docs/-/blob/main/index.md)
