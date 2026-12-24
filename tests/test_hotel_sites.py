import json
import socket
from time import time

import pytest

from test_accommodation_planning import place
from travel.planning import hotel_http, hotel_sites
from travel.planning.hotel_html import parse_page, rate

URL = "https://hotel.example/"
STAY = place("International Hotel", website=URL)


def test_us_room_prices_are_scoped_and_exclude_credits_and_illustrations():
    html = """
        <img src="/hotel-sketch-exterior?fmt=png"><img src="/real-exterior.jpg">
        <article><h3>Double Room</h3><span class="price">From $175.50 per night</span></article>
        <article><h3>Grand Suite</h3><p>$50 daily food and beverage credit and nightly turndown</p></article>
        <table><tr><th>Room</th><th>Price per night</th></tr>
        <tr><td>Single Room</td><td>$99</td></tr></table>
    """
    hotel = STAY.model_copy(update={"country": "US"})
    page = parse_page(html, URL, hotel)
    rooms = {r["name"]: r.get("rate") for r in page["rooms"]}
    assert rooms["Double Room"] == {
        "currency": "USD", "amount": 175.50, "from_price": True, "per_night": True,
    }
    assert rooms["Single Room"]["amount"] == 99
    assert not rooms.get("Grand Suite")
    assert page["photos"] == [URL + "real-exterior.jpg"]
    assert not any(r.get("rate") for r in parse_page(html, URL, STAY)["rooms"])
    assert rate("$120–180", "$120–180 / night", country="US") is None
    assert rate("$40", "$40 daily credit", country="US") is None
    assert rate("$99", "$99 CAD", country="US") is None
    assert not rate("$150", "$150 per night")
    assert rate("$124", "Starting at $124", country="US")["from_price"]
    assert hotel_sites.clean_rooms({"rooms": [
        {"name": "Room details"}, {"name": "Executive Suite"}
    ]})["rooms"] == [{"name": "Executive Suite"}]


@pytest.mark.parametrize("expiry", ["invalid", "2020-02-29", "2026-02-31"])
def test_unusable_specification_dates_do_not_publish_a_price(expiry):
    from travel.planning.hotel_html import room_offer

    assert not room_offer({"priceSpecification": {
        "price": 140, "priceCurrency": "EUR", "validThrough": expiry}})


def test_split_json_ld_joins_room_evidence_without_borrowing_a_rate():
    nodes = [
        {"@type": "Hotel", "name": STAY.name, "aggregateRating": {"@id": "#score"}},
        {"@type": "AggregateRating", "@id": "#score", "ratingValue": 4.6, "reviewCount": 81},
        {"@type": "HotelRoom", "name": "Garden Queen", "image": {"@id": "#photo"},
         "offers": {"@id": "#offer"}},
        {"@type": "ImageObject", "@id": "#photo", "contentUrl": "/garden.jpg"},
        {"@type": "Offer", "@id": "#offer", "priceSpecification": {"@id": "#spec"}},
        {"@type": "UnitPriceSpecification", "@id": "#spec", "price": 345,
         "priceCurrency": "PLN", "unitText": "per night"},
        {"@type": "HotelRoom", "name": "Single Room", "offers": {
            "price": 120, "priceCurrency": "EUR", "validFrom": "2099-01-01"}},
    ]
    html = "".join(f'<script type="application/ld+json">{json.dumps(n)}</script>' for n in nodes)
    page = parse_page(html, URL, STAY)
    assert page["rating"]["count"] == 81
    queen, single = page["rooms"]
    assert queen["image"] == URL + "garden.jpg"
    assert queen["rate"] == dict(amount=345, currency="PLN", per_night=True, from_price=False)
    assert not single.get("rate")


def test_explicit_nightly_table_and_scoped_suite_not_navigation():
    page = parse_page("""<table><tr><th>Rooms</th><th>PLN / night</th></tr>
        <tr><td>Double Room</td><td>525</td></tr>
        <tr><td>Single Room</td><td>120–190</td></tr></table>
        <article><h3>Suites</h3><img src="/suite.jpg"><p>Separate living and sleeping areas.</p>
        <span class="price">From €725</span><a href="/suites">Details</a></article>
        <article><h3>Rooms and availability</h3><img src="/hall.jpg"></article>""", URL, STAY)
    rooms = {r["name"]: r for r in hotel_sites.merge_pages([page])["rooms"]}
    assert set(rooms) == {"Double Room", "Suites"}
    assert rooms["Double Room"]["rate"]["amount"] == 525
    assert rooms["Suites"]["rate"]["from_price"]
    assert not rooms["Suites"]["rate"]["per_night"]


def test_scoped_metadata_and_dated_search_are_not_property_prices():
    html = """<article><h3>Lake Suite</h3>
      <meta itemprop="price" content="195.50"><meta itemprop="priceCurrency" content="EUR">
      <meta itemprop="unitCode" content="NIU"><img src="lake.jpg"></article>
      <ul><li><h3>Garden Queen</h3><img src="queen.jpg">
      <a href="/rooms/queen">Details</a>
      <a href="https://reserve.example/select?hotelCodes=H&amp;productCode=Q&amp;dateIn=2020-01-01&amp;lengthOfStayValue=2&amp;product%5B0%5D%5BadultNumber%5D=4&amp;token=secret">Check rates</a></li></ul>
      <p>Parking €20 per night</p>"""
    lake, queen = hotel_sites.merge_pages([parse_page(html, URL, STAY)])["rooms"]
    assert lake["rate"] == dict(
        amount=195.5, currency="EUR", per_night=True, from_price=False
    )
    assert queen["image"] == URL + "queen.jpg" and not queen.get("rate")
    assert (
        queen["rate_search"]
        == "https://reserve.example/select?hotelCodes=H&productCode=Q"
    )
    assert queen["link"] == URL + "rooms/queen"


def test_linked_offers_use_only_their_room_and_preserve_qualifiers():
    graph = [
        {
            "@type": "HotelRoom",
            "@id": "#lake",
            "name": "Lake Queen",
            "image": "lake.jpg",
        },
        {
            "@type": "HotelRoom",
            "@id": "#garden",
            "name": "Garden Queen",
            "offers": {"@id": "#g"},
        },
        {
            "@type": "Offer",
            "@id": "#g",
            "price": "95",
            "priceCurrency": "EUR",
            "unitText": "night",
        },
        {
            "@type": "Offer",
            "itemOffered": {"@id": "#lake"},
            "priceSpecification": {
                "minPrice": "120",
                "priceCurrency": "EUR",
                "unitText": "night",
            },
        },
        {
            "@type": "Offer",
            "itemOffered": {"@type": "HotelRoom", "name": "Twin Room"},
            "price": "45",
            "priceCurrency": "EUR",
            "description": "per person",
        },
    ]
    page = parse_page(
        '<script type="application/ld+json">'
        + json.dumps({"@graph": graph})
        + "</script>",
        URL,
        STAY,
    )
    lake, garden, twin = hotel_sites.merge_pages([page])["rooms"]
    assert lake["rate"]["amount"] == 120 and lake["rate"]["from_price"]
    assert garden["rate"]["amount"] == 95 and garden["rate"]["per_night"]
    assert not twin.get("rate")


def test_inventory_and_web_evidence_join_by_room_without_property_fallback():
    stay = STAY.model_copy(
        update={
            "published_price": "From €50; Garden Queen: €135 / night",
            "room_types": ["Garden Queen", "Family Suite", "Single Room"],
            "details": {
                "room_images": {"Family Suite": URL + "family.jpg"},
                "room_rates": {
                    "Family Suite": {
                        "amount": 240,
                        "currency": "EUR",
                        "per_night": True,
                    }
                },
            },
        }
    )
    page = parse_page(
        '<article><h2>Family Suite</h2><a href="/rooms/family">Details</a><p>Spacious bedroom with balcony and shower</p></article><article><h2>Garden Queen</h2><img src="queen.jpg"><a href="/rooms/queen">Details</a></article><article><h2>Single Room</h2><img src="single.jpg"></article>',
        URL,
        stay,
    )
    enriched = hotel_sites.with_room_options(
        hotel_sites.merge(stay, hotel_sites.merge_pages([page]))
    )
    by_name = {r["name"]: r for r in enriched.details["room_options"]}
    assert by_name["Garden Queen"]["rate"]["amount"] == 135
    assert by_name["Garden Queen"]["image"] == URL + "queen.jpg"
    assert by_name["Family Suite"]["rate"]["per_night"]
    assert by_name["Family Suite"]["image"] == URL + "family.jpg"
    assert not by_name["Single Room"].get("rate") and not enriched.quote


def test_room_index_can_lead_to_tariff_page(monkeypatch):
    pages = {
        URL: '<title>International Hotel</title><a href="/rooms">Rooms</a>',
        URL
        + "rooms": '<article><h3>Lake Suite</h3><img src="/lake.jpg"></article><a href="/tariffs">Prices</a>',
        URL
        + "tariffs": "<table><tr><th>Room</th><th>Per night</th></tr><tr><td>Lake Suite</td><td>€155</td></tr></table>",
    }
    monkeypatch.setattr(
        hotel_http.Site, "get", lambda self, url, **kw: (url, pages[url].encode())
    )
    data = hotel_sites.crawl_site(STAY, URL, 5, alternate=False)
    (room,) = data["rooms"]
    assert room["image"] == URL + "lake.jpg" and room["rate"]["amount"] == 155


def test_data_attributes_and_dataset_only_prices():
    (room,) = parse_page(
        '<article data-price="115" data-currency="EUR" data-unit="night"><h2>Lake Suite</h2></article>',
        URL,
        STAY,
    )["rooms"]
    assert room["rate"]["per_night"] and room["rate"]["amount"] == 115
    inventory = STAY.model_copy(
        update={
            "source": "supplier",
            "website": None,
            "details": {
                "rooms": [
                    {
                        "name": "Queen",
                        "image": URL + "bed.jpg",
                        "price": 76,
                        "currency": "EUR",
                        "per_night": True,
                        "guests": 2,
                    }
                ]
            },
        }
    )
    (item,) = hotel_sites.room_options(inventory)
    assert (
        item["image"] == URL + "bed.jpg"
        and item["guests"] == 2
        and item["rate"]["per_night"]
    )


def test_gallery_and_iseo_style_room_cards():
    page = parse_page(
        """
    <title>International Hotel</title><img src="logo.png">
    <div data-bg="/lake.jpg"></div>
    <section><h2>Breakfast</h2><img data-src="/breakfast.jpg"></section>
    <article><div class="post_title_box"><a href="/double">Double room Standard -</a></div>
    <img src="/bed.jpg"><div class="slider_cat_price" title="Starting from">€&nbsp;130,00</div>
    <p>Double bed or twin beds</p></article>
    <article><h3>Triple room Superior</h3><img src="/triple.jpg">
    <div class="slider_cat_price">€ -,--</div></article>
    <article><h3>Are rooms included?</h3><img src="/faq.jpg"></article>
    <a href="/restaurant">Reserve a table</a><a href="/booking/en/">Book now</a>
    <a href="https://elsewhere.example/rooms">Rooms</a>""",
        URL,
        STAY,
        home=True,
    )
    site = hotel_sites.merge_pages([page, page])
    double, triple = site["rooms"]
    assert double["rate"] == dict(
        currency="EUR", amount=130, per_night=False, from_price=True
    )
    assert double["image"] == URL + "bed.jpg" and double["link"] == URL + "double"
    assert not triple.get("rate") and triple["image"] == URL + "triple.jpg"
    assert site["services"][0]["name"] == "Breakfast"
    assert site["photos"][:4] == [
        URL + x + ".jpg" for x in ["lake", "bed", "breakfast", "triple"]
    ]
    assert page["booking"] == URL + "booking/en/"
    assert all("elsewhere" not in href for _, href in page["links"])
    assert not any("logo" in url for url in site["photos"])


def test_nightly_table_and_hotel_microdata():
    page = parse_page(
        """
        <div itemtype="https://schema.org/Hotel">
        <span itemprop="name">International hotel</span>
        <div itemprop="aggregateRating"><meta itemprop="ratingValue" content="4.6">
        <span itemprop="reviewCount">47</span></div></div>
        <table><tr><th>Tipologia</th><th>Per notte</th></tr>
        <tr><td>Camera doppia</td><td>125,50 €</td></tr>
        <tr><td>Suite</td><td>€150 - €200</td></tr></table>
        <img src="intro-2000x1000.jpg"><img src="exterior.jpg">
        """,
        URL,
        STAY,
    )
    assert page["rating"]["score"] == 4.6 and page["rating"]["count"] == 47
    (room,) = page["rooms"]
    assert room["rate"]["amount"] == 125.5 and room["rate"]["per_night"]
    assert page["photos"] == [URL + "exterior.jpg"]


def test_structured_rating_occupancy_and_offer_are_not_a_quote():
    hotel = {
        "@type": "Hotel",
        "name": "International Hotel",
        "image": [{"url": "lobby.jpg"}],
        "amenityFeature": [
            {"name": "Wi-Fi", "value": True},
            {"name": "Pool", "value": False},
        ],
        "aggregateRating": {
            "ratingValue": "8,6",
            "bestRating": 10,
            "ratingCount": "95",
        },
        "containsPlace": {
            "@type": "HotelRoom",
            "name": "Chambre Jardin",
            "occupancy": {"maxValue": 3},
            "offers": {
                "url": "/jardin",
                "priceSpecification": {
                    "price": "1.234,56",
                    "priceCurrency": "EUR",
                    "unitText": "par nuit",
                },
            },
        },
    }
    html = (
        '<script type="application/ld+json">'
        + json.dumps({"@graph": [hotel]})
        + "</script>"
    )
    data = hotel_sites.merge_pages([parse_page(html, URL, STAY)])
    enriched = hotel_sites.merge(STAY, data)
    site = enriched.details["official_site"]
    assert enriched.rating_out_of_five == 4.3 and site["rating"]["count"] == 95
    assert enriched.amenities == ["Wi-Fi"] and not enriched.reviews
    assert enriched.room_types == ["Chambre Jardin"]
    assert site["rooms"][0]["guests"] == 3
    assert site["rooms"][0]["rate"] == dict(
        currency="EUR", amount=1234.56, per_night=True, from_price=False
    )
    assert enriched.published_price is None and enriched.quote is None
    assert "nightly_basis" not in hotel_sites.missing(enriched)
    assert "supplier_quote" in hotel_sites.missing(enriched)
    assert not STAY.photos
    other = place(
        "Other Hotel", website=URL, rating_out_of_five=4.9, booking_url=URL + "supplier"
    )
    assert "rating" not in parse_page(html, URL, other)
    assert not parse_page(html, URL, other)["rooms"]
    merged = hotel_sites.merge(other, data)
    assert merged.rating_out_of_five == 4.9 and merged.booking_url == other.booking_url


@pytest.mark.parametrize(
    "name,price",
    [
        ("Habitación doble", "Desde 95,50 € por noche"),
        ("Doppelzimmer", "ab 95,50 EUR pro Nacht"),
        ("Camera matrimoniale", "€ 95,50 a notte"),
        ("Quarto duplo", "95,50 € por noite"),
        ("Chambre double", "95,50 € par nuit"),
        ("客室A", "每晚 EUR 95.50"),
    ],
)
def test_localized_cards(name, price):
    page = parse_page(
        f'<article><h2>{name}</h2><span class="price">{price}</span></article>',
        URL,
        STAY,
    )
    (room,) = page["rooms"]
    assert room["name"] == name and room["rate"]["per_night"]
    assert room["rate"]["amount"] == 95.5


@pytest.mark.parametrize(
    "value",
    [
        "€ -,--",
        "100 EUR per person",
        "€ 100 for 3 nights",
        "€100 - €120",
        "€50 supplement",
        "Depósito de albornoz 20 €/ud",
        "Forfait 120 €",
        "Kaution 30 €",
        "USD -10",
    ],
)
def test_no_price_inference(value):
    assert rate(value, value) is None


def test_new_brand_scopes_rooms_to_current_property():
    page = parse_page(
        """<a href="/en/harbor-hotel-west/rooms/">Rooms</a>
        <a href="/en/harbor-hotel-east/rooms/">Rooms</a>""",
        URL + "en/harbor-hotel-west/",
        STAY,
    )
    assert [href for _, href in page["links"]] == [URL + "en/harbor-hotel-west/rooms/"]


def test_room_cards_with_nested_and_sibling_prices():
    page = parse_page(
        """<div class="room-box"><h3>Garden Suite</h3><img src="/suite.jpg">
        <p class="room-description">Quiet terrace with a sea view</p>
        <p class="box-price">From <span class="mirai-price">€125</span> per night</p></div>
        <article><img src="/simple.jpg"><h2>Chambre Simple</h2>
        <h3>À partir de 43 € / nuit</h3></article>
        <article><h2>Restauration en chambre</h2><img src="/meal.jpg"></article>
        <article><h2>Meeting Room</h2><img src="/table.jpg"></article>""",
        URL,
        STAY,
    )
    suite, simple = page["rooms"]
    assert suite["image"] == URL + "suite.jpg"
    assert suite["rate"] == dict(
        amount=125, currency="EUR", per_night=True, from_price=True
    )
    assert simple["name"] == "Chambre Simple"
    assert simple["rate"] == dict(
        amount=43, currency="EUR", per_night=True, from_price=True
    )


def test_audit_counts_partial_room_data_and_unavailable_sites(tmp_path, monkeypatch):
    from travel.planning import hotel_audit

    monkeypatch.setattr(hotel_audit, "enrich_photos", lambda stays: stays)
    other = place("Unknown", website="https://unknown.example/")
    page = parse_page(
        """<article><h2>Double Room</h2><p>Quiet garden view</p>
        <img src="/bed.jpg"><span class="price">€125</span></article>
        <article><h2>Family Suite</h2><span class="price">Check rates</span></article>
        <a href="/booking/">Book now</a>""",
        URL,
        STAY,
    )
    evidence = {
        STAY.id: hotel_sites.merge_pages([page]),
        other.id: {"issues": ["Site deadline"]},
    }
    _, result = hotel_audit.report([(1, STAY), (2, other)], evidence, tmp_path)
    assert result["sample_size"] == 2 and result["status"] == {
        "inspected": 1,
        "timed_out": 1,
    }
    assert result["checks"]["different_room_categories"] == 1
    assert result["checks"]["individual_room_images"] == 0
    assert result["checks"]["room_descriptions"] == 0
    assert result["priced_rooms"] == 1 and result["nightly_rates"] == 0
    assert result["booking_links"] == 1 and result["checks"]["booking_and_offers"] == 0
    assert not result["all_ten"]


def test_bulk_size_is_only_available_for_offline_audits():
    from pydantic import ValidationError
    from travel.planning.hotel_audit import sample
    from travel.planning.service import _plan
    from travel.search.intent import SearchRequest

    with pytest.raises(ValidationError):
        SearchRequest(limit=120)
    with pytest.raises(ValueError, match="offline"):
        _plan(SearchRequest(live_data=True), audit_limit=120)
    for count in (99, 1001):
        with pytest.raises(ValueError, match="100–1000"):
            sample(SearchRequest(), count)


def test_no_off_site_or_private_requests(monkeypatch):
    for link in [
        "javascript:alert(1)",
        "file:///etc/passwd",
        "http://127.0.0.1/",
        "https://a:b@host.example",
        "https://localhost/",
    ]:
        assert hotel_http.absolute(URL, link) is None
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **kw: [(None, None, None, None, ("10.0.0.1", 443))],
    )
    with pytest.raises(ValueError, match="Non-public"):
        hotel_http.public_address("hotel.example", 443)
    client = hotel_http.Site(URL)
    try:
        monkeypatch.setattr(
            client,
            "_get",
            lambda url, robots: (200, b"User-agent: *\nDisallow: /closed")
            if robots
            else (302, "https://different.example"),
        )
        with pytest.raises(ValueError, match="Disallowed"):
            client.get(URL + "closed")
        with pytest.raises(ValueError, match="Off-site"):
            client.get(URL)
    finally:
        client.client.close()


def test_expiry_and_offline_cache(monkeypatch, tmp_path):
    monkeypatch.setattr(
        hotel_sites, "cache_path", lambda s: tmp_path / (s.id + ".json")
    )
    page = parse_page('<img src="facade.jpg">', URL, STAY)
    monkeypatch.setattr(
        hotel_sites, "crawl", lambda s, seconds, **kwargs: hotel_sites.merge_pages([page])
    )
    data = hotel_sites.collect(STAY, 1)
    monkeypatch.setattr(
        hotel_sites, "collect", lambda *args: pytest.fail("unexpected network")
    )
    assert hotel_sites.enrich_shortlist([STAY], live=False)[0].photos == [
        URL + "facade.jpg"
    ]
    hotel_sites.cache_path(STAY).write_text(
        json.dumps(dict(data, timestamp=time() - 86500))
    )
    assert hotel_sites.enrich_shortlist([STAY], live=False) == [STAY]


def test_slow_tariff_keeps_verified_preview_and_completes_once(monkeypatch, tmp_path):
    from threading import Event
    from travel.planning.import_guides import build

    monkeypatch.setattr(hotel_sites.settings, "search_data_dir", tmp_path)
    build(tmp_path / "places.sqlite", [STAY])
    release, published = Event(), Event()
    calls = []

    def crawl(stay, seconds, *, progress):
        calls.append(stay.id)
        preview = parse_page('<article><h3>Lake Suite</h3><img src="/lake.jpg"></article>', URL, stay)
        progress(hotel_sites.merge_pages([preview]))
        published.set()
        release.wait(3)
        preview["rooms"][0]["rate"] = rate("€135", "per night")
        return hotel_sites.merge_pages([preview])

    def wait_preview(tasks, timeout):
        assert published.wait(2)
        return set(), set(tasks)

    monkeypatch.setattr(hotel_sites, "crawl", crawl)
    monkeypatch.setattr(hotel_sites, "wait", wait_preview)
    try:
        for _ in range(2):
            row, = hotel_sites.enrich_shortlist([STAY], live=True)
            assert row.details["room_refresh_pending"]
            assert row.details["official_site"]["checked_at"]
            assert row.details["official_site"]["rooms"][0]["image"] == URL + "lake.jpg"
            assert not hotel_sites.cached_room_updates([STAY.id])
    finally:
        release.set()
    task, _ = hotel_sites._pending[hotel_sites.cache_path(STAY).name]
    task.result(timeout=3)
    assert calls == [STAY.id]
    assert hotel_sites.cached_room_updates([STAY.id])[STAY.id][0]["rate"]["amount"] == 135
    details = hotel_sites.cached_room_updates([STAY.id], include_details=True)[STAY.id]
    assert details["rooms"][0]["rate"]["amount"] == 135
    assert details["website_status"] == "inspected" and details["official_site"]["sources"]
    assert "quote" not in details


def test_step_free_requires_positive_entrance_evidence():
    html = """<ul><li>Wheelchair accessible room</li><li>Not a step-free entrance</li>
        <li class="unavailable">Step-free entrance</li></ul>
        <script type="application/ld+json">
        {"@type":"Hotel","name":"International Hotel","amenityFeature":
        [{"name":"Step-free entrance","value":"No"}]}</script>"""
    assert "Step-free entrance" not in parse_page(html, URL, STAY)["amenities"]
    html += "<ul><li>Entrée sans marche</li></ul>"
    assert "Step-free entrance" in parse_page(html, URL, STAY)["amenities"]


def test_all_ten_stays_are_checked_even_when_they_share_a_domain(monkeypatch, tmp_path):
    hotels = [
        place(str(i), website=f"https://chain.example/hotel/{i}") for i in range(10)
    ]
    monkeypatch.setattr(
        hotel_sites, "cache_path", lambda s: tmp_path / (s.id + ".json")
    )
    visited = []

    def fetch(stay, seconds, **kwargs):
        visited.append(stay.id)
        if stay.id == "5":
            raise ValueError("HTTP 403 on robots.txt")
        return hotel_sites.merge_pages(
            [parse_page(f'<img src="/{stay.id}.jpg">', stay.website, stay)]
        )

    monkeypatch.setattr(hotel_sites, "crawl", fetch)
    results = hotel_sites.enrich_shortlist(hotels, live=True)
    assert sorted(visited) == [s.id for s in hotels]
    for h in results:
        if h.id == "5":
            assert h.details["website_status"] == "access_restricted" and not h.photos
        else:
            assert h.photos == [f"https://chain.example/{h.id}.jpg"]
    assert hotel_sites.enrich_shortlist(hotels, live=True) == results
    assert len(visited) == 10


def test_new_domain_automatic_cache_survives_failure_without_stale_offers(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(hotel_sites.settings, "search_data_dir", tmp_path)
    start = time()
    now = [start]
    monkeypatch.setattr(hotel_sites, "time", lambda: now[0])
    hotel = place(
        "never-listed", name="Northwind Hotel", website="https://northwind.example/"
    )

    def get(client, url, robots):
        if now[0] != start:
            return 403, ""
        if robots:
            return 404, b""
        return (
            200,
            b"""<title>Northwind Hotel</title>
            <article><h2>Double Room</h2><img src="bed.jpg"><span class="price">EUR 155 per night</span></article>
            <a href="/offers">Offers</a><a href="/book">Book now</a>""",
        )

    monkeypatch.setattr(hotel_http.Site, "_get", get)
    monkeypatch.setattr(hotel_http, "sleep", lambda _: None)
    (live,) = hotel_sites.enrich_shortlist([hotel], live=True)
    meta = live.details["official_site"]
    assert meta["rooms"][0]["rate"]["amount"] == 155 and meta["offers"]
    now[0] += 86401
    (restored,) = hotel_sites.enrich_shortlist([hotel], live=True)
    snapshot = restored.details["official_site"]
    assert restored.details["website_status"] == "cached"
    assert snapshot["cached_at"] == meta["checked_at"]
    assert restored.photos == live.photos and restored.room_types == live.room_types
    assert "rate" not in snapshot["rooms"][0] and not snapshot["offers"]
    assert not restored.booking_url and not restored.quote
    assert not hotel_sites.cached(hotel.model_copy(update={"website": URL}))
    now[0] += 29 * 86400
    (expired,) = hotel_sites.enrich_shortlist([hotel], live=True)
    assert (
        not expired.photos and expired.details["website_status"] == "access_restricted"
    )


def test_new_contact_redirect_requires_new_robots_and_property_location(monkeypatch):
    hotel = place("Northwind", website=URL, city="Bergen")
    target = "https://brand.example/hotels/northwind/"
    seen = []

    def get(client, url, robots):
        seen.append(url)
        if robots:
            return 200, b"User-agent: *\nDisallow: /closed"
        if url == URL:
            return 301, target
        return 200, b"<title>Northwind Hotel Bergen</title><img src='terrace.jpg'>"

    monkeypatch.setattr(hotel_http.Site, "_get", get)
    monkeypatch.setattr(hotel_http, "sleep", lambda _: None)
    assert hotel_sites.crawl(hotel)["photos"] == [target + "terrace.jpg"]
    assert seen == [URL + "robots.txt", URL, "https://brand.example/robots.txt", target]
    wrong = hotel.model_copy(update={"city": "Vienna"})
    assert "identity" in hotel_sites.crawl(wrong)["issues"][0]
    target = "https://brand.example/closed"
    assert "Disallowed" in hotel_sites.crawl(hotel)["issues"][0]
    assert target not in seen


@pytest.mark.parametrize("kind", ["provider", "email", "wikidata"])
def test_new_hotel_can_discover_second_contact_on_first_search(
    monkeypatch, tmp_path, kind
):
    monkeypatch.setattr(hotel_sites.settings, "search_data_dir", tmp_path)
    alternate = "https://northwind.example/"
    details = {
        "provider": {"foursquare": {"website": alternate}},
        "email": {"email": "desk@northwind.example"},
    }.get(kind, {})
    hotel = place(
        "wv:Q456" if kind == "wikidata" else "unlisted",
        name="Northwind",
        city="Lyon",
        website=URL,
        details=details,
    )

    def lookup(url, params, **kwargs):
        assert params["entity"] == "Q456" and params["property"] == "P856"
        return hotel_http.httpx.Response(
            200,
            request=hotel_http.httpx.Request("GET", url),
            json={
                "claims": {"P856": [{"mainsnak": {"datavalue": {"value": alternate}}}]}
            },
        )

    monkeypatch.setattr(hotel_sites.httpx, "get", lookup)

    def get(client, url, robots):
        if url == URL + "robots.txt":
            return 403, ""
        if robots:
            return 404, b""
        assert url == alternate
        return (
            200,
            b"<title>Northwind Lyon</title><article><h2>Superior Suite</h2><img src='suite.jpg'></article>",
        )

    monkeypatch.setattr(hotel_http.Site, "_get", get)
    (result,) = hotel_sites.enrich_shortlist([hotel], live=True)
    assert result.photos == [alternate + "suite.jpg"] and result.room_types == [
        "Superior Suite"
    ]
    assert result.details["official_site"]["sources"] == [alternate]


def test_redirected_contact_and_bad_media_are_not_misrepresented():
    assert (
        hotel_http.absolute(
            "http://www.\u00adhotel.example", "http://www.\u00adhotel.example"
        )
        == "http://www.hotel.example"
    )
    page = parse_page(
        """<img src="/translate.webp"><img src="/sep.png"><img nitro-lazy-src="/lounge.jpg">
      <a href="https://reservation.example/this-property">Book now</a>
      <a href="/offers">Special offers</a>
      <article><h3>Meeting room</h3><img src="/meeting.jpg"></article>
      <div><h3>Standard Double</h3><h3>Standard Double</h3>
      <img src="bed.jpg"><p>City view</p><span class="price">From €76 per night</span></div>""",
        URL,
        STAY,
    )
    site = hotel_sites.merge_pages([page])
    assert site["photos"][0] == URL + "lounge.jpg"
    assert site["booking"] == "https://reservation.example/this-property"
    assert site["offers"] == [{"name": "Special offers", "link": URL + "offers"}]
    (room,) = site["rooms"]
    assert room["description"] == "City view" and room["rate"]["per_night"]
    assert not any("reservation.example" in link for _, link in page["links"])
    with pytest.raises(ValueError, match="Parked"):
        parse_page("<title>Domain for sale</title>", URL, STAY, home=True)


def test_former_transport_qualifier_requires_address_match():
    hotel = place("Mercure Hotel Tempelhof Airport", address="Hermannstrasse 214-216")
    html = """<script type="application/ld+json">
        {"@type":"Hotel","name":"Mercure Hotel Berlin Tempelhof",
        "address":{"streetAddress":"Hermannstrasse  214-216, Berlin"},
        "aggregateRating":{"ratingValue":"4.6","reviewCount":"1318"}}</script>"""
    assert parse_page(html, URL, hotel, home=True)["rating"]["count"] == 1318
    with pytest.raises(ValueError, match="identity"):
        parse_page(html.replace("214-216", "76"), URL, hotel, home=True)


def test_room_sitemap_is_scoped_to_matching_single_property():
    from types import SimpleNamespace

    root = "https://example.org/"
    sitemap = root + "sitemap.xml"
    room = root + "en/rooms-suites/loft"
    sites = {
        sitemap: f"<urlset><loc>{room}</loc><loc>https://other.org/rooms/queen</loc><loc>{root}spa</loc></urlset>".encode()
    }
    client = SimpleNamespace(
        robots={root: SimpleNamespace(site_maps=lambda: [sitemap])},
        get=lambda url: (url, sites[url]),
    )
    assert hotel_sites.sitemap_rooms(client, {"source": root}) == []
    assert (
        hotel_sites.sitemap_rooms(
            client, {"source": root + "hotels/123", "matched_hotel": True}
        )
        == []
    )
    assert hotel_sites.sitemap_rooms(
        client, {"source": root, "matched_hotel": True}
    ) == [(2, room)]


def test_split_links_preserve_room_photos_and_ignore_stale_booking_dates():
    page = parse_page(
        """<ul>
    <li><a href="#"><img src="/garden.jpg"></a><a href="#"><h3>Garden Queen</h3><p>Quiet garden.</p></a>
        <a href="/book?dateIn=2023-01-01">Check rates</a><a href="/rooms/queen">Details</a></li>
    <li><a href="#"><img src="/garden.jpg"></a><a href="#"><h3>Deluxe Twin</h3></a>
        <a href="/rooms/twin">Details</a></li>
    <li><h3>Lake Room</h3><img src="/lake.jpg"><span class="price">€190 / night</span></li>
    </ul>""",
        URL,
        STAY,
    )
    queen, twin, lake = hotel_sites.clean_rooms(hotel_sites.merge_pages([page]))[
        "rooms"
    ]
    assert (
        queen["link"] == URL + "rooms/queen" and queen["description"] == "Quiet garden."
    )
    assert queen["image"] == twin["image"] == URL + "garden.jpg"
    assert not queen.get("rate") and not twin.get("rate")
    assert lake["image"] == URL + "lake.jpg" and lake["rate"]["amount"] == 190


def test_room_price_qualifiers_survive_duplicate_offer_but_not_conflicting_amounts():
    listing = parse_page(
        '<article><h3>Double Room</h3><div class="price">From €73 / night</div></article>',
        URL,
        STAY,
    )
    detail = parse_page(
        """<script type="application/ld+json">
      {"@type":"HotelRoom","name":"Double Room","image":{"contentUrl":"/double.jpg"},
      "offers":{"price":73,"priceCurrency":"EUR"}}</script>""",
        URL,
        STAY,
    )
    for pages in ([listing, detail], [detail, listing]):
        (room,) = hotel_sites.merge_pages(pages)["rooms"]
        assert room["image"] == URL + "double.jpg"
        assert room["rate"] == dict(
            amount=73, currency="EUR", per_night=True, from_price=True
        )
    detail["rooms"][0]["rate"]["amount"] = 97
    assert not hotel_sites.merge_pages([listing, detail])["rooms"][0].get("rate")


def test_distinct_occupancies_and_shared_photo_on_priced_cards():
    page = parse_page(
        """<article><h3>Chambre PMR</h3><img src="/bed.jpg"><h4>53€ / nuit</h4>2 personnes</article>
    <article><h3>Chambre PMR</h3><img src="/bed.jpg"><h4>75€ / nuit</h4>3 personnes</article>""",
        URL,
        STAY,
    )
    rooms = hotel_sites.clean_rooms(hotel_sites.merge_pages([page]))["rooms"]
    assert [(r["guests"], r["rate"]["amount"], r["image"]) for r in rooms] == [
        (2, 53, URL + "bed.jpg"),
        (3, 75, URL + "bed.jpg"),
    ]


def test_shared_category_gallery_is_not_a_variant_photo():
    page = parse_page(
        """<div class="w-tabs-section"><div class="w-tabs-section-title">Single room</div>
    <div class="g-cols"><div class="w-pricing-item"><div class="w-pricing-item-title">Standard single room</div>
    <a href="/book">Book</a></div>
    <div class="w-pricing-item"><div class="w-pricing-item-title">Superior single room</div>
    <a href="/book">Book</a></div>
    <img src="/single.jpg"></div></div>""",
        URL,
        STAY,
    )
    rooms = hotel_sites.merge_pages([page])["rooms"]
    assert len(rooms) == 2
    for room in rooms:
        assert not room.get("image")
        assert room["category_name"] == "Single room"
        assert room["category_image"] == URL + "single.jpg"


def test_shared_preview_is_not_a_room_specific_photo():
    image = URL + "preview.jpg"
    data = {
        "photos": [image],
        "rooms": [
            {"name": "Double | Hotel", "image": image},
            {"name": "Twin | Hotel", "image": image},
            {"name": "Suite", "image": URL + "suite.jpg"},
        ],
    }
    site = hotel_sites.clean_rooms(data)
    assert site["photos"] == [image]
    assert site["rooms"][:2] == [{"name": "Double"}, {"name": "Twin"}]
    assert site["rooms"][2]["image"] == URL + "suite.jpg"


def test_local_script_identity_and_separate_rate_heading():
    hotel = place("Marina Hotel", details={"alt": "マリーナホテル"})
    html = """<title>マリーナホテル</title><div class="roomContainer item">
    <div><h2>Double Room</h2></div><h3>Rate from</h3>
    <div><img src="/bed.jpg"></div><p>Two double beds</p></div>"""
    page = parse_page(html, URL, hotel, home=True)
    (room,) = page["rooms"]
    assert room["image"] == URL + "bed.jpg" and not room.get("rate")


def test_property_gallery_uses_only_exact_linked_category(monkeypatch):
    from travel.planning import stay_details

    def get(url, params, **kwargs):
        if params["action"] == "wbgetentities":
            result = {
                "entities": {
                    "Q999": {
                        "sitelinks": {
                            "commonswiki": {"title": "Category:Northwind Bay Hotel"}
                        }
                    }
                }
            }
        else:
            assert params["cmtitle"] == "Category:Northwind Bay Hotel"
            result = {
                "query": {
                    "categorymembers": [
                        {"title": "File:" + name}
                        for name in [
                            "Northwind Bay patio.jpg",
                            "Northwind Bay logo.png",
                            "Bay restaurant.jpg",
                            "Northwind Bay.pdf",
                        ]
                    ]
                }
            }
        return hotel_http.httpx.Response(
            200, request=hotel_http.httpx.Request("GET", url), json=result
        )

    monkeypatch.setattr(stay_details.httpx, "get", get)
    images = stay_details._images.__wrapped__(("Q999", "Q998"), 0)
    assert images == {"Q999": ["Northwind Bay patio.jpg"], "Q998": []}
