"""Inspect persisted records and choose the next resumable database stage."""
import argparse
import hashlib
import json
import time
from pathlib import Path

from catalog_status import SOURCES, catalog_status
from enrich import MATCH_VERSION, mapping_path
from scrape import read_json, write_json

STAGES = ("catalog", "reconcile", "details", "metadata", "chapters", "pages")
RECONCILE = {"mangadot", "mangahub"}
VERSION = 1


def progress_path(data, source):
    return data / source / "pipeline-progress.json"


def catalog_signature(catalog):
    ids = "\n".join(catalog.get("titles", {}))
    return hashlib.sha256(f"{catalog.get('detail_generation', 0)}\n{ids}".encode()).hexdigest()


def empty_counts():
    return {"total": 0, "collected": 0, "unavailable": 0, "unresolved": 0, "pending": 0, "complete": False}


def saved_record(path):
    try:
        value = read_json(path, {})
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def source_progress(data, source, refresh=False, stage=None, exit_code=0):
    root = data / source
    catalog = read_json(root / "catalog.json", {"titles": {}})
    signature = catalog_signature(catalog)
    previous = read_json(progress_path(data, source), {})
    errors = dict(previous.get("errors", {}))
    attempted = dict(previous.get("last_attempt", {}))
    if stage:
        attempted[stage] = int(time.time())
        if exit_code:
            errors[stage] = f"Stage exited with code {exit_code}; saved checkpoint retained"
        else:
            errors.pop(stage, None)
    if refresh or previous.get("version") != VERSION or previous.get("signature") != signature:
        details, chapters, metadata, pages = (empty_counts() for _ in range(4))
        ids = catalog.get("titles", {})
        details["total"] = len(ids)
        chapters["total"] = len(ids)
        generation = catalog.get("detail_generation", 0)
        titles_root = root / "titles"
        mappings = (data / "metadata" / "titles" / source).is_dir()
        failures = (data / "metadata" / "failures" / source).is_dir()
        title_records = 0
        deferred_candidates = 0
        pages.update(page_urls=0, on_demand=0, external=0, available=0)
        for identifier in ids:
            path = titles_root / identifier[:2] / f"{identifier}.json"
            record = saved_record(path)
            if not record:
                continue
            title_records += 1
            availability = record.get("availability")
            if record.get("detailGeneration", 0) == generation:
                if availability in {"unavailable", "unresolved"}:
                    details[availability] += 1
                elif record.get("title") and availability != "retry":
                    details["collected"] += 1
            if record.get("title"):
                metadata["total"] += 1
                mapping = saved_record(mapping_path(data, source, identifier)) if mappings else {}
                failure = saved_record(data / "metadata" / "failures" / source / identifier[:2] / f"{identifier}.json") if failures else {}
                current = mapping.get("match_version") == MATCH_VERSION
                if failure.get("attempts", 0) >= 3:
                    metadata["unresolved"] += 1
                elif current and not failure:
                    if not mapping.get("reading_candidates_error") or mapping.get("reading_candidates_attempts", 0) >= 3:
                        metadata["collected"] += 1
                        if mapping.get("reading_candidates_error"):
                            deferred_candidates += 1
            if availability == "unavailable":
                chapters["unavailable"] += 1
            elif (record.get("chapterScan") or {}).get("complete"):
                coverage = record.get("chapterCoverage")
                chapters[coverage if coverage in {"unavailable", "unresolved"} else "collected"] += 1
            releases = record.get("chapters", [])
            pages["total"] += len(releases)
            scan = record.get("readerScan") or {}
            if scan.get("chapter_count") == len(releases):
                pages["collected"] += min(scan.get("checked", 0), len(releases))
                for key in ("available", "on_demand", "external", "unavailable", "unresolved", "page_urls"):
                    pages[key] += scan.get(key, 0)
        for counts in (details, metadata, chapters):
            counts["pending"] = max(0, counts["total"] - counts["collected"] - counts["unavailable"] - counts["unresolved"])
            counts["complete"] = counts["pending"] == 0
        metadata["optional_candidate_errors"] = deferred_candidates
        pages["pending"] = max(0, pages["total"] - pages["collected"])
        pages["complete"] = chapters["complete"] and pages["pending"] == 0
        result = {"version": VERSION, "signature": signature, "source": source, "title_records": title_records,
                  "details": details, "metadata": metadata, "chapters": chapters, "pages": pages}
    else:
        result = previous
    result["catalog"] = catalog_status(data, source)
    if source in RECONCILE:
        result["reconcile"] = catalog_status(data, source, "reconcile")
    else:
        result["reconcile"] = {"complete": True, "paused": False}
    result["errors"] = errors
    result["last_attempt"] = attempted
    for name in STAGES:
        progress = result[name]
        if name in errors:
            progress["error"] = errors[name]
            progress["complete"] = False
        elif name not in {"catalog", "reconcile"}:
            progress.pop("error", None)
        progress["paused"] = bool(progress.get("error") and not progress.get("complete"))
    write_json(progress_path(data, source), result)
    return result


def select_plan(statuses, mode, selected, include_paused=False, refresh=False):
    def eligible(source, stage):
        item = statuses[source][stage]
        return (refresh or not item["complete"]) and (include_paused or refresh or not item.get("paused"))

    if mode == "status":
        return {"mode": mode, "sources": [], "metadata_sources": [], "has_work": False}
    if mode == "probe":
        stages = {source: mode for source in selected if source in RECONCILE}
    elif mode == "pipeline" and not refresh:
        stages = {}
        for source in selected:
            pending = next((stage for stage in STAGES if not statuses[source][stage]["complete"]), None)
            if pending and eligible(source, pending):
                stages[source] = pending
    else:
        stage = "catalog" if mode == "pipeline" else mode
        stages = {source: stage for source in selected if (stage != "reconcile" or source in RECONCILE) and eligible(source, stage)}
    if not stages:
        return {"mode": mode, "sources": [], "metadata_sources": [], "has_work": False}
    stage = "probe" if mode == "probe" else min(stages.values(), key=STAGES.index)
    sources = [source for source, item in stages.items() if item == stage]
    if mode == "pipeline" and stage != "metadata" and not refresh:
        sources.sort(key=lambda source: statuses[source].get("last_attempt", {}).get(stage, 0))
        sources = sources[:4]
    metadata_sources = sources if stage == "metadata" else []
    if stage == "metadata" and len(sources) > 1:
        sources = ["all"]
    return {"mode": stage, "sources": sources, "metadata_sources": metadata_sources, "has_work": bool(sources)}


def report(data, refresh=False):
    statuses = {source: source_progress(data, source, refresh=refresh) for source in SOURCES}
    summary = {source: {key: value for key, value in status.items() if key in (*STAGES, "title_records", "errors")}
               for source, status in statuses.items()}
    write_json(data / "database-status.json", summary)
    return statuses, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--action", choices=("plan", "checkpoint", "check", "report"), default="report")
    parser.add_argument("--mode", choices=("pipeline", "status", "probe", *STAGES), default="pipeline")
    parser.add_argument("--source", choices=("all", *SOURCES), default="all")
    parser.add_argument("--selected-sources", nargs="+", choices=SOURCES)
    parser.add_argument("--stage", choices=STAGES)
    parser.add_argument("--exit-code", type=int, default=0)
    parser.add_argument("--include-paused", action="store_true")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--rescan", action="store_true", help="Recompute counts from persisted records.")
    args = parser.parse_args()
    selected = args.selected_sources or (SOURCES if args.source == "all" else (args.source,))
    if args.action in {"checkpoint", "check"}:
        if not args.stage:
            parser.error("--stage is required")
        statuses = {source: source_progress(args.data, source, refresh=args.action == "checkpoint", stage=args.stage if args.action == "checkpoint" else None, exit_code=args.exit_code) for source in selected}
        print(json.dumps({source: status[args.stage] for source, status in statuses.items()}, indent=2))
        return int(args.action == "check" and not all(status[args.stage]["complete"] for status in statuses.values()))
    statuses, summary = report(args.data, args.rescan)
    if args.action == "plan":
        plan = select_plan(statuses, args.mode, selected, args.include_paused, args.refresh)
        print(json.dumps({**plan, "status": summary}))
    else:
        print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
