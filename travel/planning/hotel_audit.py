"""Bulk evaluation, not an HTTP endpoint.

python -m travel.planning.hotel_audit request.json --count 120 --output data/search-runs/audit

Plans using the normal filters and inventory. Samples ranked distinct contact domains
before any network calls, including failures in all denominators. No booking actions.
"""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
from time import monotonic

from travel.search.intent import SearchRequest
from .hotel_http import domain
from .hotel_sites import inspect_one, merge
from .responses import DetailedResult
from .service import _plan
from .stay_details import enrich_photos


def sample(request, count):
    if not 100 <= count <= 1000:
        raise ValueError("Choose 100–1000 properties")
    offline = request.model_copy(update={"live_data": False})
    result = DetailedResult.model_validate(
        _plan(offline, audit_limit=min(1000, count + count // 2))
    )
    selected = {}
    for rank, plan in enumerate(result.recommendations or result.alternatives, 1):
        hotel = plan.accommodation
        if not hotel.website:
            continue
        try:
            host = domain(hotel.website)
        except ValueError:
            continue
        if host:
            selected.setdefault(host, (rank, hotel))
        if len(selected) == count:
            break
    return result, list(selected.values())


def coverage(stay):
    site = stay.details.get("official_site", {})
    rooms = site.get("rooms", [])
    rates = [r["rate"] for r in rooms if r.get("rate")]
    services = site.get("services", [])
    rating = site.get("rating") or {}
    return {
        "multiple_gallery_images": len(set(stay.photos)) >= 2,
        "different_room_categories": len({r["name"].casefold() for r in rooms}) >= 2,
        "individual_room_images": bool(rooms) and all(r.get("image") for r in rooms),
        "room_descriptions": bool(rooms) and all(r.get("description") for r in rooms),
        "published_room_prices": bool(rates),
        "explicit_nightly_rates": any(r.get("per_night") for r in rates),
        "amenities_or_services": bool(stay.amenities or services),
        "activities_with_images": any(
            s.get("name") and s.get("image") for s in services
        ),
        "rating_and_review_count": bool(
            rating.get("score")
            and rating.get("count")
            and rating.get("kind") == "reviews"
        ),
        "booking_and_offers": bool(stay.booking_url and site.get("offers")),
    }


def report(selected, evidence, directory):
    """Merge only the matching property's evidence. Audit photos separately from rates."""
    properties = []
    for rank, stay in selected:
        enriched = merge(stay, evidence[stay.id])
        properties.append(enriched)
    # Same media fallback as the live ten-result flow, in the same batch sizes.
    final = []
    for offset in range(0, len(properties), 10):
        final.extend(enrich_photos(properties[offset : offset + 10]))
    rows = []
    for (rank, original), hotel in zip(selected, final, strict=True):
        if original.id != hotel.id:
            raise ValueError("Mismatched hotel in enrichment")
        data = evidence[hotel.id]
        site = hotel.details.get("official_site", {})
        rooms = site.get("rooms", [])
        flags = coverage(hotel)
        rows.append(
            {
                "rank": rank,
                "id": hotel.id,
                "name": hotel.name,
                "country": hotel.country,
                "website": hotel.website,
                "status": hotel.details.get("website_status", "timed_out"),
                "issues": data.get("issues", []),
                "checks": flags,
                "all_ten": all(flags.values()),
                "photos": len(hotel.photos),
                "rooms": len(rooms),
                "room_images": sum(bool(r.get("image")) for r in rooms),
                "room_descriptions": sum(bool(r.get("description")) for r in rooms),
                "published_prices": sum(bool(r.get("rate")) for r in rooms),
                "nightly_rates": sum(
                    bool((r.get("rate") or {}).get("per_night")) for r in rooms
                ),
                "booking_link": bool(hotel.booking_url),
                "offers": len(site.get("offers", [])),
                "sources": site.get("sources", []),
            }
        )
    summary = {
        "sample_size": len(rows),
        "countries": dict(Counter(r["country"] for r in rows)),
        "status": dict(Counter(r["status"] for r in rows)),
        "checks": {
            key: sum(row["checks"][key] for row in rows) for key in rows[0]["checks"]
        }
        if rows
        else {},
        "all_ten": sum(r["all_ten"] for r in rows),
        "booking_links": sum(r["booking_link"] for r in rows),
        "offers": sum(bool(r["offers"]) for r in rows),
        "priced_rooms": sum(r["published_prices"] for r in rows),
        "nightly_rates": sum(r["nightly_rates"] for r in rows),
    }
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "coverage.json").write_text(
        json.dumps({"summary": summary, "hotels": rows}, indent=2, ensure_ascii=False)
        + "\n"
    )
    return final, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("request", type=Path)
    parser.add_argument("--count", type=int, default=100)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    request = SearchRequest.model_validate_json(args.request.read_bytes())
    _, selected = sample(request, args.count)
    if not selected:
        parser.error(
            "The supplied filters did not yield any reviewable hotels with contact URLs"
        )
    args.output.mkdir(parents=True, exist_ok=True)
    print(
        f"Selected {len(selected)} of {args.count} requested distinct sites", flush=True
    )
    evidence = {}

    def inspect(stay):
        return inspect_one(stay, monotonic() + 22)

    with ThreadPoolExecutor(max_workers=10) as pool:
        jobs = {pool.submit(inspect, stay): stay.id for _, stay in selected}
        for i, job in enumerate(as_completed(jobs), 1):
            evidence[jobs[job]] = job.result() or {"issues": ["Site deadline"]}
            if i % 10 == 0:
                print(f"Checked {i}/{len(jobs)}", flush=True)
    properties, summary = report(selected, evidence, args.output)
    # Re-score and rebuild each trip with its actual enriched stay, so fit and
    # missing fields cannot disagree with the recommendation payload.
    enriched = DetailedResult.model_validate(
        _plan(
            request.model_copy(update={"live_data": False}),
            audit_limit=args.count,
            audit_stays={s.id: s for s in properties},
        )
    )
    # Use the HTTP response names (e.g. routes[].from), not Python field names.
    payload = enriched.model_dump_json(indent=2, by_alias=True)
    DetailedResult.model_validate_json(payload)
    (args.output / "results.json").write_text(payload)
    print(json.dumps(summary, indent=2))
    print(
        f"Exact: {len(enriched.recommendations)}; alternatives: {len(enriched.alternatives)}"
    )


if __name__ == "__main__":
    main()
