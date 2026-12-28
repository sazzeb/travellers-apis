import base64
import re
from collections.abc import Iterable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from itertools import islice

import httpx
from pydantic import BaseModel

from travel.planning.listing_html import key

from .fetch import PublicFetcher
from .money import Price, PriceFilter, price_ranges
from .pages import page_images
from .price_pages import page_prices
from .prices import dataset_prices, listing_available
from .quality import (
    MAX_BYTES,
    ImagePolicy,
    ImageRejectedError,
    Quality,
    VerifiedImage,
    analyze_image,
)
from .sources import commons_file, dataset_sources, decorative, normalized_fields, source_record

MAX_CANDIDATES = 10
MAX_PAGES = 4
FETCH_ERRORS = (ValueError, OSError, httpx.HTTPError, httpx.InvalidURL, RecursionError)


@dataclass(frozen=True)
class Rejection:
    url: str | None
    reason: str
    quality: Quality | None = None


@dataclass(frozen=True)
class Resolution:
    image: VerifiedImage | None
    origin: str | None
    image_url: str | None
    page_url: str | None
    rejections: tuple[Rejection, ...]
    prices: tuple[Price, ...] = ()

    @property
    def price_ranges(self):
        return price_ranges(self.prices)

    @property
    def option_ranges(self):
        return price_ranges(self.prices, by_option=True)


def _embedded(value: bytes | str) -> bytes:
    if isinstance(value, bytes):
        return value
    header, _, encoded = value.partition(",")
    if not re.fullmatch(r"data:image/[\w.+-]+;base64", header, re.I):
        raise ImageRejectedError("invalid_data_uri")
    if len(encoded) > 4 * ((MAX_BYTES + 2) // 3):
        raise ImageRejectedError("empty_or_oversized")
    try:
        return base64.b64decode(encoded, validate=True)
    except ValueError as exc:
        raise ImageRejectedError("invalid_base64") from exc


def _failure(url, exc):
    if isinstance(exc, ImageRejectedError):
        return Rejection(url, str(exc), exc.quality)
    if isinstance(exc, (httpx.HTTPError, OSError)):
        return Rejection(url, type(exc).__name__)
    return Rejection(url, str(exc)[:100])


def resolve_image(record: Mapping | BaseModel, policy: ImagePolicy = ImagePolicy()) -> Resolution:
    """Image-only check. Use resolve_listing for records intended for display."""
    with closing(PublicFetcher()) as fetcher:
        return _resolve_image(dataset_sources(record), policy, fetcher, {}, [])


def _resolve_image(sources, policy, fetcher, pages, failures):
    failed = {r.url for r in failures if r.url and r.url not in pages}
    seen = set(failed)

    def fetch(url):
        seen.add(url)
        result = pages.get(url) or fetcher.get(url)
        seen.add(result.url)
        return result

    def check(data, url, page=None):
        if url and decorative(url):
            raise ImageRejectedError("decorative")
        image = analyze_image(data, policy)
        origin = "source" if page and not commons_file(page) else "dataset"
        return Resolution(image, origin, url, page, tuple(failures))

    def try_images(candidates, page=None):
        tried = 0
        for candidate in candidates:
            if tried >= MAX_CANDIDATES:
                break
            url = None
            try:
                if isinstance(candidate, bytes) or candidate[:5].lower() == "data:":
                    tried += 1
                    return check(_embedded(candidate), None, page)
                url = candidate
                if url in seen:
                    continue
                tried += 1
                resource = fetch(url)
                if resource.html or resource.structured:
                    if not page and commons_file(resource.url):
                        previews = page_images(resource.data, resource.url, sources)
                        if result := try_images(previews, resource.url):
                            return result
                        raise ImageRejectedError("no_usable_file")
                    raise ImageRejectedError("not_image")
                return check(resource.data, resource.url, page)
            except FETCH_ERRORS as exc:
                failures.append(_failure(url, exc))
        return None

    # A stale gallery must not use the entire record budget before the official site.
    fetcher.reserve_for_pages = bool(sources.pages) and not pages
    if result := try_images(sources.images):
        return result
    fetcher.reserve_for_pages = False
    for url in dict.fromkeys([*sources.pages[:MAX_PAGES], *pages]):
        if url in failed:
            continue
        try:
            page = fetch(url)
            if page.structured:
                row = source_record(page.data, sources)
                candidates = dataset_sources({**row, "url": page.url}).images if row else ()
            elif page.html:
                candidates = page_images(page.data, page.url, sources)
            else:
                return check(page.data, page.url, page.url)
            before = len(failures)
            if result := try_images(candidates, page.url):
                return result
            if len(failures) == before:
                failures.append(Rejection(page.url, "no_relevant_images"))
        except FETCH_ERRORS as exc:
            failures.append(_failure(url, exc))
    return Resolution(None, None, None, None, tuple(failures or [Rejection(None, "no_source")]))


def _source_prices(page, sources, ctx):
    if page.html:
        return page_prices(page.data, page.url, sources, ctx)
    if not page.structured:
        return (), ()
    matched = source_record(page.data, sources)
    if not matched:
        return (), ()
    row = normalized_fields(matched)
    if ctx.kind:
        row["kind"] = ctx.kind
    row.setdefault("country", ctx.country)
    if ctx.code and not any(k in row for k in ("pricecurrency", "currency", "currencycode")):
        row["currency"] = ctx.code
    if not listing_available(row):
        return (), ()
    _, prices, _ = dataset_prices(row, dataset_sources(row))
    return tuple(replace(p, origin="source", source_url=page.url) for p in prices), ()


def _find_prices(sources, ctx, fetcher, pages, failures, prices, missing):
    queue = list(sources.pages[:MAX_PAGES])
    seen = set()
    while queue and len(seen) < MAX_PAGES + 3:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        try:
            page = fetcher.get(url)
            pages[url] = page
            found, links = _source_prices(page, sources, ctx)
            if prices and missing:
                found = tuple(p for p in found if p.label and key(p.label) in missing)
            elif prices:
                found = tuple(p for p in found if p.label and p.category in ("ticket", "room"))
            if found:
                missing.difference_update(key(p.label) for p in found if p.label)
                prices += found
                if not missing:
                    # A property's landing page may only advertise a starting price.
                    if (
                        links
                        and url in sources.pages
                        and ctx.kind in ("event", "stay")
                        and not any(p.label and p.category in ("ticket", "room") for p in prices)
                    ):
                        queue = list(links)
                        continue
                    return prices
            if url in sources.pages:
                queue[:0] = links
        except FETCH_ERRORS as exc:
            failures.append(_failure(url, exc))
    return prices


def resolve_listing(
    record: Mapping | BaseModel,
    policy: ImagePolicy = ImagePolicy(),
    *,
    price_filter: PriceFilter = PriceFilter(),
) -> Resolution:
    """A listing is atomic: an unusable price or image discards both."""
    row = record.model_dump() if isinstance(record, BaseModel) else record
    fields = normalized_fields(row)
    if not listing_available(fields) or not listing_available(
        normalized_fields(fields.get("details"))
    ):
        return Resolution(None, None, None, None, (Rejection(None, "unavailable"),))
    sources = dataset_sources(row)
    ctx, prices, missing = dataset_prices(fields, sources)
    if price_filter.option:
        wanted = key(price_filter.option)
        missing = {wanted} if not any(p.label and key(p.label) == wanted for p in prices) else set()
    failures = []
    pages = {}
    with closing(PublicFetcher()) as fetcher:
        if not prices or missing:
            prices = _find_prices(sources, ctx, fetcher, pages, failures, prices, missing)
        selected = tuple(price for price in prices if price_filter.matches(price))
        if not selected:
            failures.append(Rejection(None, "price_filtered" if prices else "no_price"))
            return Resolution(None, None, None, None, tuple(failures))
        result = _resolve_image(sources, policy, fetcher, pages, failures)
        return replace(result, prices=selected) if result.image else result


def verified_listings(
    records: Iterable[Mapping | BaseModel],
    policy: ImagePolicy = ImagePolicy(),
    *,
    price_filter: PriceFilter = PriceFilter(),
    limit: int | None = None,
):
    """Consume candidates lazily. Rejections never count towards the requested result count."""

    def accepted():
        for record in records:
            result = resolve_listing(record, policy, price_filter=price_filter)
            if result.image:
                yield record, result

    yield from islice(accepted(), limit)
