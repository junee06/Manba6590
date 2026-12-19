"""Read committed catalog checkpoints without contacting a source."""
import argparse
import json
from pathlib import Path

from scrape import read_json

SOURCES = ("mangadot", "mangahub", "weebcentral", "mangadex", "manganato")


def catalog_status(data, source, stage="catalog"):
    if stage == "reconcile":
        state = read_json(data / source / "reconcile.json", {})
        catalog = read_json(data / source / "catalog.json", {})
        return {"count": len(catalog.get("titles", {})), "expected": catalog.get("reported_total"),
                "complete": bool(state.get("complete")), "paused": bool(state.get("last_error")) and not state.get("complete"),
                "error": state.get("last_error"), "cursor": state.get("cursor"), "processed": state.get("processed", 0),
                "recovered": state.get("recovered", 0), "coverage_gap": catalog.get("coverage_gap")}
    if source == "mangaball":
        state = read_json(data / "catalog.json", {"titles": {}})
        api = state.get("api_scan", {})
        genres = read_json(data / "genre-catalog.json", {"titles": {}})
        count = len(state.get("titles", {}).keys() | genres.get("titles", {}).keys())
        expected = api.get("reported_total") or 0
        fallback_done = bool(genres.get("genres")) and genres.get("genre_index", 0) >= len(genres["genres"])
        complete = bool(api.get("complete") and (count >= expected or fallback_done))
        problem = api.get("last_error") or api.get("fallback_error")
        paused = bool(problem) and not complete
        return {"count": count, "expected": expected, "complete": complete, "paused": paused,
                "coverage_gap": max(0, expected - count), "next_page": api.get("next_page", 1),
                "error": problem}
    state = read_json(data / source / "catalog.json", {"titles": {}})
    return {"count": len(state.get("titles", {})), "expected": state.get("reported_total") or state.get("sitemap_total"),
            "complete": bool(state.get("complete")), "paused": bool(state.get("last_error")) and not state.get("complete"),
            "error": state.get("last_error"),
            "coverage_gap": state.get("coverage_gap"),
            "cursor": state.get("cursor", state.get("offset", state.get("shard")))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--source", choices=("all", *SOURCES), default="all")
    parser.add_argument("--stage", choices=("catalog", "reconcile"), default="catalog")
    parser.add_argument("--pending", action="store_true", help="Print sources eligible for immediate continuation.")
    parser.add_argument("--include-paused", action="store_true", help="Include paused sources for scheduled retry.")
    args = parser.parse_args()
    selected = ("mangadot", "mangahub") if args.stage == "reconcile" and args.source == "all" else (SOURCES if args.source == "all" else (args.source,))
    statuses = {source: catalog_status(args.data, source, args.stage) for source in selected}
    if args.pending:
        print(" ".join(source for source, state in statuses.items()
                       if not state["complete"] and (args.include_paused or not state["paused"])))
        return 0
    print(json.dumps(statuses, indent=2))
    return 0 if all(state["complete"] or state["paused"] for state in statuses.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
